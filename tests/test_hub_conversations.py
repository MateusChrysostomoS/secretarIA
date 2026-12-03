"""Tests for api/hub/conversations.py — per-conversation manual handover.

Uses the `client` fixture from conftest.py (ASGITransport, no real DB) with
`get_session` overridden to a real in-memory sqlite DB and `get_current_tenant`
overridden to a canned Tenant — the same override-the-FastAPI-dependency
pattern as test_hub_professionals.py, with a REAL session since these
endpoints actually read/write rows.
"""

import os

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("META_APP_SECRET", "test-app-secret")
os.environ.setdefault("META_VERIFY_TOKEN", "test-verify-token")
os.environ.setdefault("META_ACCESS_TOKEN", "test-access-token")
os.environ.setdefault("META_PHONE_NUMBER_ID", "1234567890")
os.environ.setdefault("ENCRYPTION_KEY", "gBSpATEZoI21UX0_59nHvxdUDJ4drCttg2RAEaPJc1w=")

from datetime import UTC, datetime, timedelta  # noqa: E402
from uuid import uuid4  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import AsyncClient  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.exc import SQLAlchemyError  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool  # noqa: E402

from secretaria.api.hub import conversations as hub_conversations  # noqa: E402
from secretaria.api.hub.deps import get_current_tenant  # noqa: E402
from secretaria.core.database import Base, get_session  # noqa: E402
from secretaria.models import Conversation, HandoverState, Message, Patient, Tenant  # noqa: E402
from secretaria.models.message import MessageDirection, MessageSender  # noqa: E402
from secretaria.services.channel_sender import (  # noqa: E402
    RECORDED_MESSAGE_ID,
    BrainMessageSender,
)
from secretaria.services.handover import HandoverManager  # noqa: E402

ENDPOINT = "/tenants/me/conversations"


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield maker
    await engine.dispose()


@pytest_asyncio.fixture
async def tenant(db) -> Tenant:
    async with db() as session:
        t = Tenant(id=uuid4(), clinic_name="Clinic", phone_number_id=str(uuid4())[:12])
        session.add(t)
        await session.commit()
        await session.refresh(t)
        return t


@pytest.fixture(autouse=True)
def _override(db, tenant):
    from secretaria.main import app

    async def _fake_get_session():
        async with db() as session:
            yield session

    async def _fake_get_current_tenant():
        return tenant

    app.dependency_overrides[get_session] = _fake_get_session
    app.dependency_overrides[get_current_tenant] = _fake_get_current_tenant
    yield
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_current_tenant, None)


async def _seed_patient(db, tenant: Tenant, **overrides) -> Patient:
    fields = dict(tenant_id=tenant.id, wa_id="5511999999999", name="Ana Paciente")
    fields.update(overrides)
    async with db() as session:
        patient = Patient(**fields)
        session.add(patient)
        await session.commit()
        await session.refresh(patient)
        return patient


async def _seed_conversation(db, tenant: Tenant, patient: Patient, **overrides) -> Conversation:
    fields = dict(
        tenant_id=tenant.id, patient_id=patient.id, handover_state=HandoverState.BOT_ACTIVE
    )
    fields.update(overrides)
    async with db() as session:
        conv = Conversation(**fields)
        session.add(conv)
        await session.commit()
        await session.refresh(conv)
        return conv


async def _seed_message(
    db, conversation: Conversation, created_at: datetime, **overrides
) -> Message:
    fields = dict(
        conversation_id=conversation.id,
        direction=MessageDirection.INBOUND,
        sender=MessageSender.PATIENT,
        body="oi",
        created_at=created_at,
    )
    fields.update(overrides)
    async with db() as session:
        msg = Message(**fields)
        session.add(msg)
        await session.commit()
        await session.refresh(msg)
        return msg


async def _get_conversation_row(db, conversation_id) -> Conversation:
    async with db() as session:
        return await session.get(Conversation, conversation_id)


async def _get_message_rows(db, conversation_id) -> list[Message]:
    async with db() as session:
        rows = await session.scalars(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.asc())
        )
        return list(rows.all())


class _FakeWhatsAppClient:
    """Records constructed instances + sends; installed in place of the real
    client — same idiom as test_deposit_lifecycle.py's fake."""

    # Mirrors WhatsAppClient: the CALLER records the outbound row.
    persists_outbound = False

    created: list["_FakeWhatsAppClient"] = []

    def __init__(self, access_token=None, phone_number_id=None):
        self._access_token = access_token
        self._phone_number_id = phone_number_id
        self.sent: list[tuple] = []
        _FakeWhatsAppClient.created.append(self)

    @classmethod
    def for_tenant(cls, tenant, waba_token):
        return cls(access_token=waba_token, phone_number_id=tenant.phone_number_id)

    async def send_text_message(self, to, body):
        self.sent.append((to, body))
        return {"messages": [{"id": "wamid.console.1"}]}


class _FailingWhatsAppClient:
    """Every send raises — proves a failed delivery never gets persisted."""

    @classmethod
    def for_tenant(cls, tenant, waba_token):
        return cls()

    async def send_text_message(self, to, body):
        raise httpx.ConnectError("whatsapp down")


class _SpyBrainMessageSender(BrainMessageSender):
    """The REAL Brain-Message sender, remembering how it was built and what it sent.

    Every write is delegated to `BrainMessageSender`, so the row a test asserts on
    is the one production writes — the spy only proves the endpoint went through it.
    """

    built: list["_SpyBrainMessageSender"] = []

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.kwargs = kwargs
        self.sent: list[tuple] = []
        _SpyBrainMessageSender.built.append(self)

    async def send_text_message(self, to, body):
        self.sent.append((to, body))
        return await super().send_text_message(to=to, body=body)


class _FailingBrainMessageSender(BrainMessageSender):
    """The Brain-Message write itself fails — this service's own database, not an upstream."""

    async def _record(self, body, interactive=None):
        raise SQLAlchemyError("database unavailable")


class _SpyHandoverManager(HandoverManager):
    """The real manager, recording which conversations a send took over."""

    taken_over: list = []

    async def set_human_active(self, conversation):
        _SpyHandoverManager.taken_over.append(conversation.id)
        await super().set_human_active(conversation)


class _ExplodingHandoverManager(HandoverManager):
    """The takeover fails AFTER the reply was already written into the session."""

    async def set_human_active(self, conversation):
        raise SQLAlchemyError("connection dropped before the commit")


# --------------------------------------------------------------------------
# GET — list
# --------------------------------------------------------------------------


async def test_list_returns_only_own_tenant_conversations_with_correct_shape(
    client: AsyncClient, db, tenant
) -> None:
    now = datetime.now(UTC)

    # Conversation with 2 messages -> last_message_at is the newest one.
    patient_a = await _seed_patient(db, tenant, wa_id="5511111111111", name="Paciente A")
    conv_a = await _seed_conversation(
        db, tenant, patient_a, handover_state=HandoverState.BOT_ACTIVE
    )
    await _seed_message(db, conv_a, created_at=now - timedelta(minutes=10))
    await _seed_message(db, conv_a, created_at=now - timedelta(minutes=1))

    # Conversation with no messages -> last_message_at is None.
    patient_b = await _seed_patient(db, tenant, wa_id="5511222222222", name=None)
    conv_b = await _seed_conversation(
        db, tenant, patient_b, handover_state=HandoverState.HUMAN_ACTIVE
    )

    # A conversation belonging to a DIFFERENT tenant must never show up.
    other_tenant = Tenant(id=uuid4(), clinic_name="Other Clinic", phone_number_id=str(uuid4())[:12])
    async with db() as session:
        session.add(other_tenant)
        await session.commit()
    patient_c = await _seed_patient(db, other_tenant, wa_id="5511333333333", name="Paciente C")
    await _seed_conversation(db, other_tenant, patient_c)

    response = await client.get(ENDPOINT)
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 2

    # Newest-first ordering, None (no messages) last.
    assert body[0]["id"] == str(conv_a.id)
    assert body[1]["id"] == str(conv_b.id)

    assert body[0]["patient_wa_id"] == "5511111111111"
    assert body[0]["patient_name"] == "Paciente A"
    assert body[0]["handover_state"] == "BOT_ACTIVE"
    assert body[0]["last_message_at"] is not None

    assert body[1]["patient_wa_id"] == "5511222222222"
    assert body[1]["patient_name"] is None
    assert body[1]["handover_state"] == "HUMAN_ACTIVE"
    assert body[1]["last_message_at"] is None
    # A conversation with no message yet (a patient the clinic registered) still has an instant
    # of its own, which is what the console dates and sorts that row by.
    assert all(row["created_at"] is not None for row in body)


async def test_list_includes_brain_message_patient_with_no_wa_id(
    client: AsyncClient, db, tenant
) -> None:
    """A brain_message-channel patient has wa_id=None by construction (no
    WhatsApp number) — the list must still serialize, not 500. Regression
    test for the ConversationRead.patient_wa_id non-optional-str bug."""
    patient = await _seed_patient(
        db,
        tenant,
        wa_id=None,
        channel="brain_message",
        external_id=str(uuid4()),
        name="Paciente Brain-Message",
    )
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    response = await client.get(ENDPOINT)
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 1
    assert body[0]["id"] == str(conv.id)
    assert body[0]["patient_wa_id"] is None
    assert body[0]["patient_name"] == "Paciente Brain-Message"


async def test_list_carries_the_patients_email_for_the_console_context(
    client: AsyncClient, db, tenant
) -> None:
    """The clinic's patient context shows the address the patient gave (owner, 2026-10-30):
    present once saved, NULL (never an empty string) before."""
    with_email = await _seed_patient(
        db, tenant, wa_id="5511444444444", name="Com e-mail", email="maria@exemplo.com"
    )
    without_email = await _seed_patient(db, tenant, wa_id="5511555555555", name="Sem e-mail")
    conv_with = await _seed_conversation(db, tenant, with_email)
    conv_without = await _seed_conversation(db, tenant, without_email)

    body = (await client.get(ENDPOINT)).json()
    by_id = {row["id"]: row for row in body}
    assert by_id[str(conv_with.id)]["patient_email"] == "maria@exemplo.com"
    assert by_id[str(conv_without.id)]["patient_email"] is None


async def test_list_is_empty_for_a_tenant_with_no_conversations(client: AsyncClient) -> None:
    response = await client.get(ENDPOINT)
    assert response.status_code == 200
    assert response.json() == []


# --------------------------------------------------------------------------
# GET list — the console signals (needs_human, unread_count, preview)
# --------------------------------------------------------------------------


def _staff(**overrides) -> dict:
    return dict(direction=MessageDirection.OUTBOUND, sender=MessageSender.HUMAN, **overrides)


def _bot(**overrides) -> dict:
    return dict(direction=MessageDirection.OUTBOUND, sender=MessageSender.BOT, **overrides)


async def _row(client: AsyncClient, conversation_id) -> dict:
    body = (await client.get(ENDPOINT)).json()
    return next(row for row in body if row["id"] == str(conversation_id))


async def test_a_handoff_the_automation_started_reads_as_needing_a_person(
    client: AsyncClient, db, tenant
) -> None:
    """The patient asked for a person; secretarIA said so and went quiet (HUMAN_ACTIVE).
    Nobody at the clinic has written: the row must say the patient is waiting."""
    now = datetime.now(UTC)
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.HUMAN_ACTIVE)
    await _seed_message(db, conv, now - timedelta(minutes=5), body="quero falar com alguém")
    await _seed_message(db, conv, now - timedelta(minutes=4), **_bot(body="Vou chamar a equipe."))

    row = await _row(client, conv.id)

    assert row["needs_human"] is True
    assert row["unread_count"] == 0  # secretarIA's message came after it
    assert row["last_message_preview"] == "Vou chamar a equipe."
    assert row["last_message_sender"] == "bot"

    # The patient insists: still waiting, now with two messages nobody answered.
    await _seed_message(db, conv, now - timedelta(minutes=3), body="alô?")
    await _seed_message(db, conv, now - timedelta(minutes=2), body="tem alguém aí?")
    row = await _row(client, conv.id)
    assert (row["needs_human"], row["unread_count"]) == (True, 2)
    assert row["last_message_preview"] == "tem alguém aí?"
    assert row["last_message_sender"] == "patient"

    # Staff answers: nobody is waiting any more.
    await _seed_message(db, conv, now - timedelta(minutes=1), **_staff(body="Oi, sou a Ana."))
    row = await _row(client, conv.id)
    assert (row["needs_human"], row["unread_count"]) == (False, 0)
    assert (row["last_message_preview"], row["last_message_sender"]) == ("Oi, sou a Ana.", "human")


async def test_a_patient_writing_after_staff_in_a_human_conversation_needs_a_person(
    client: AsyncClient, db, tenant
) -> None:
    now = datetime.now(UTC)
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.HUMAN_ACTIVE)
    await _seed_message(db, conv, now - timedelta(minutes=3), **_staff(body="Pode vir às 10h."))
    await _seed_message(db, conv, now - timedelta(minutes=1), body="combinado")

    row = await _row(client, conv.id)

    assert (row["needs_human"], row["unread_count"]) == (True, 1)


async def test_the_automation_conducting_never_needs_a_person(
    client: AsyncClient, db, tenant
) -> None:
    """BOT_ACTIVE: secretarIA answers. A patient message it has not answered yet still
    counts as unread, but the row does not claim the patient asked for a person."""
    now = datetime.now(UTC)
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)
    await _seed_message(db, conv, now - timedelta(minutes=3), body="oi")
    await _seed_message(db, conv, now - timedelta(minutes=2), **_bot(body="Olá!"))
    await _seed_message(db, conv, now - timedelta(minutes=1), body="quero marcar")

    row = await _row(client, conv.id)

    assert (row["needs_human"], row["unread_count"]) == (False, 1)
    assert row["last_message_sender"] == "patient"


async def test_the_preview_is_one_short_line_and_absent_without_messages(
    client: AsyncClient, db, tenant
) -> None:
    now = datetime.now(UTC)
    long_text = "linha um\n\n  linha   dois " + "x" * 400
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient)
    await _seed_message(db, conv, now, body=long_text)
    empty = await _seed_conversation(
        db, tenant, await _seed_patient(db, tenant, wa_id="5511000000001")
    )

    row = await _row(client, conv.id)
    blank = await _row(client, empty.id)

    assert row["last_message_preview"].startswith("linha um linha dois xxx")
    assert len(row["last_message_preview"]) == 200
    assert blank["last_message_preview"] is None and blank["last_message_sender"] is None
    assert (blank["needs_human"], blank["unread_count"]) == (False, 0)


async def test_a_staff_read_clears_the_count_but_not_the_wait(
    client: AsyncClient, db, tenant
) -> None:
    """Brain-Message: the console marking the thread read zeroes the count (the badge);
    the patient is still waiting for a person until someone answers."""
    now = datetime.now(UTC)
    patient = await _seed_patient(db, tenant, channel="brain_message", wa_id=None,
        external_id=str(uuid4()))
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.HUMAN_ACTIVE)
    first = await _seed_message(db, conv, now - timedelta(minutes=2), body="oi")
    await _seed_message(db, conv, now - timedelta(minutes=1), body="alguém?")
    assert (await _row(client, conv.id))["unread_count"] == 2

    response = await client.post(
        f"{ENDPOINT}/{conv.id}/messages/read", json={"up_to_message_id": str(first.id)}
    )
    assert response.json()["applied"] is True
    row = await _row(client, conv.id)
    assert (row["needs_human"], row["unread_count"]) == (True, 1)


async def test_another_clinics_messages_never_reach_the_signals(
    client: AsyncClient, db, tenant
) -> None:
    now = datetime.now(UTC)
    other = Tenant(id=uuid4(), clinic_name="Other Clinic", phone_number_id=str(uuid4())[:12])
    async with db() as session:
        session.add(other)
        await session.commit()
    theirs = await _seed_conversation(
        db, other, await _seed_patient(db, other, wa_id="5511333333333"),
        handover_state=HandoverState.HUMAN_ACTIVE,
    )
    await _seed_message(db, theirs, now, body="segredo de outra clínica")
    ours = await _seed_conversation(db, tenant, await _seed_patient(db, tenant))

    body = (await client.get(ENDPOINT)).json()

    assert [row["id"] for row in body] == [str(ours.id)]
    assert "segredo" not in str(body)


async def test_the_handover_answer_carries_the_same_signals(
    client: AsyncClient, db, tenant
) -> None:
    now = datetime.now(UTC)
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient)
    await _seed_message(db, conv, now - timedelta(minutes=1), body="preciso de ajuda")

    response = await client.post(f"{ENDPOINT}/{conv.id}/handover", json={"state": "HUMAN_ACTIVE"})

    assert response.status_code == 200
    body = response.json()
    assert (body["needs_human"], body["unread_count"]) == (True, 1)
    assert body["last_message_preview"] == "preciso de ajuda"


# --------------------------------------------------------------------------
# POST /handover — success both directions
# --------------------------------------------------------------------------


async def test_handover_bot_to_human_stamps_last_human_message_at(
    client: AsyncClient, db, tenant
) -> None:
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)
    assert conv.last_human_message_at is None

    response = await client.post(f"{ENDPOINT}/{conv.id}/handover", json={"state": "HUMAN_ACTIVE"})
    assert response.status_code == 200
    body = response.json()
    assert body["handover_state"] == "HUMAN_ACTIVE"

    persisted = await _get_conversation_row(db, conv.id)
    assert persisted.handover_state == HandoverState.HUMAN_ACTIVE
    assert persisted.last_human_message_at is not None


async def test_handover_human_to_bot(client: AsyncClient, db, tenant) -> None:
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.HUMAN_ACTIVE)

    response = await client.post(f"{ENDPOINT}/{conv.id}/handover", json={"state": "BOT_ACTIVE"})
    assert response.status_code == 200
    body = response.json()
    assert body["handover_state"] == "BOT_ACTIVE"

    persisted = await _get_conversation_row(db, conv.id)
    assert persisted.handover_state == HandoverState.BOT_ACTIVE


async def test_handover_is_idempotent(client: AsyncClient, db, tenant) -> None:
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    response = await client.post(f"{ENDPOINT}/{conv.id}/handover", json={"state": "BOT_ACTIVE"})
    assert response.status_code == 200
    assert response.json()["handover_state"] == "BOT_ACTIVE"


# --------------------------------------------------------------------------
# POST /handover — 404s, same message regardless of reason
# --------------------------------------------------------------------------


async def test_handover_for_other_tenant_conversation_is_404(
    client: AsyncClient, db, tenant
) -> None:
    other_tenant = Tenant(id=uuid4(), clinic_name="Other Clinic", phone_number_id=str(uuid4())[:12])
    async with db() as session:
        session.add(other_tenant)
        await session.commit()
    patient = await _seed_patient(db, other_tenant)
    conv = await _seed_conversation(db, other_tenant, patient)

    response = await client.post(f"{ENDPOINT}/{conv.id}/handover", json={"state": "HUMAN_ACTIVE"})
    assert response.status_code == 404
    assert response.json()["detail"] == "Conversation not found"


async def test_handover_for_random_uuid_is_404(client: AsyncClient) -> None:
    response = await client.post(f"{ENDPOINT}/{uuid4()}/handover", json={"state": "HUMAN_ACTIVE"})
    assert response.status_code == 404
    assert response.json()["detail"] == "Conversation not found"


async def test_handover_for_malformed_id_is_404(client: AsyncClient) -> None:
    response = await client.post(f"{ENDPOINT}/not-a-uuid/handover", json={"state": "HUMAN_ACTIVE"})
    assert response.status_code == 404
    assert response.json()["detail"] == "Conversation not found"


# --------------------------------------------------------------------------
# 401 — invalid/missing token (get_current_tenant is NOT overridden here;
# instead verify_subscription_token is monkeypatched to fail, same idiom as
# test_hub_deps.py).
# --------------------------------------------------------------------------


async def test_list_without_token_is_401(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from secretaria.api.hub import deps as hub_deps
    from secretaria.main import app

    app.dependency_overrides.pop(get_current_tenant, None)

    async def _fake_verify(token: str):
        return None

    monkeypatch.setattr(hub_deps, "verify_subscription_token", _fake_verify)

    response = await client.get(ENDPOINT)
    assert response.status_code == 401


async def test_post_handover_without_token_is_401(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from secretaria.api.hub import deps as hub_deps
    from secretaria.main import app

    app.dependency_overrides.pop(get_current_tenant, None)

    async def _fake_verify(token: str):
        return None

    monkeypatch.setattr(hub_deps, "verify_subscription_token", _fake_verify)

    response = await client.post(f"{ENDPOINT}/{uuid4()}/handover", json={"state": "HUMAN_ACTIVE"})
    assert response.status_code == 401


# --------------------------------------------------------------------------
# 422 — invalid state value
# --------------------------------------------------------------------------


async def test_handover_invalid_state_value_is_422(client: AsyncClient, db, tenant) -> None:
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient)

    response = await client.post(f"{ENDPOINT}/{conv.id}/handover", json={"state": "NOT_A_STATE"})
    assert response.status_code == 422


async def test_handover_missing_state_is_422(client: AsyncClient, db, tenant) -> None:
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient)

    response = await client.post(f"{ENDPOINT}/{conv.id}/handover", json={})
    assert response.status_code == 422


# --------------------------------------------------------------------------
# GET /messages — full thread
# --------------------------------------------------------------------------


async def test_list_messages_returns_full_thread_oldest_first(
    client: AsyncClient, db, tenant
) -> None:
    now = datetime.now(UTC)
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient)

    await _seed_message(
        db,
        conv,
        created_at=now - timedelta(minutes=5),
        sender=MessageSender.PATIENT,
        direction=MessageDirection.INBOUND,
        body="oi, quero marcar",
    )
    await _seed_message(
        db,
        conv,
        created_at=now - timedelta(minutes=4),
        sender=MessageSender.BOT,
        direction=MessageDirection.OUTBOUND,
        body="Claro! Qual serviço?",
    )
    await _seed_message(
        db,
        conv,
        created_at=now - timedelta(minutes=1),
        sender=MessageSender.HUMAN,
        direction=MessageDirection.OUTBOUND,
        body="Oi, aqui é a recepção",
    )

    response = await client.get(f"{ENDPOINT}/{conv.id}/messages")
    assert response.status_code == 200
    body = response.json()
    assert len(body) == 3
    assert [m["sender"] for m in body] == ["patient", "bot", "human"]
    assert [m["direction"] for m in body] == ["inbound", "outbound", "outbound"]
    assert body[0]["body"] == "oi, quero marcar"
    assert body[2]["body"] == "Oi, aqui é a recepção"
    assert all(m["id"] and m["created_at"] for m in body)


async def test_list_messages_is_empty_for_conversation_with_no_messages(
    client: AsyncClient, db, tenant
) -> None:
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient)

    response = await client.get(f"{ENDPOINT}/{conv.id}/messages")
    assert response.status_code == 200
    assert response.json() == []


async def test_list_messages_for_other_tenant_conversation_is_404(
    client: AsyncClient, db, tenant
) -> None:
    other_tenant = Tenant(id=uuid4(), clinic_name="Other Clinic", phone_number_id=str(uuid4())[:12])
    async with db() as session:
        session.add(other_tenant)
        await session.commit()
    patient = await _seed_patient(db, other_tenant)
    conv = await _seed_conversation(db, other_tenant, patient)
    await _seed_message(db, conv, created_at=datetime.now(UTC))

    response = await client.get(f"{ENDPOINT}/{conv.id}/messages")
    assert response.status_code == 404
    assert response.json()["detail"] == "Conversation not found"


async def test_list_messages_for_random_uuid_is_404(client: AsyncClient) -> None:
    response = await client.get(f"{ENDPOINT}/{uuid4()}/messages")
    assert response.status_code == 404
    assert response.json()["detail"] == "Conversation not found"


async def test_list_messages_without_token_is_401(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from secretaria.api.hub import deps as hub_deps
    from secretaria.main import app

    app.dependency_overrides.pop(get_current_tenant, None)

    async def _fake_verify(token: str):
        return None

    monkeypatch.setattr(hub_deps, "verify_subscription_token", _fake_verify)

    response = await client.get(f"{ENDPOINT}/{uuid4()}/messages")
    assert response.status_code == 401


# --------------------------------------------------------------------------
# POST /messages — staff sends a message
# --------------------------------------------------------------------------


async def test_send_message_persists_as_human_and_delivers_via_whatsapp(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeWhatsAppClient.created.clear()
    monkeypatch.setattr(hub_conversations, "WhatsAppClient", _FakeWhatsAppClient)

    patient = await _seed_patient(db, tenant, wa_id="5511987654321")
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    response = await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "Pode vir às 15h"})
    assert response.status_code == 200
    body = response.json()
    assert body["sender"] == "human"
    assert body["direction"] == "outbound"
    assert body["body"] == "Pode vir às 15h"

    # Delivery actually happened - the whole point of this endpoint.
    assert len(_FakeWhatsAppClient.created) == 1
    fake_client = _FakeWhatsAppClient.created[-1]
    assert fake_client.sent == [("5511987654321", "Pode vir às 15h")]

    # Persisted with the same shape smb_message_echoes already uses.
    rows = await _get_message_rows(db, conv.id)
    assert len(rows) == 1
    assert rows[0].sender == MessageSender.HUMAN
    assert rows[0].direction == MessageDirection.OUTBOUND
    assert rows[0].body == "Pode vir às 15h"
    assert rows[0].wam_id == "wamid.console.1"

    # Never diverges from the echo path: a human send takes the conversation over.
    persisted_conv = await _get_conversation_row(db, conv.id)
    assert persisted_conv.handover_state == HandoverState.HUMAN_ACTIVE
    assert persisted_conv.last_human_message_at is not None


async def test_send_message_for_other_tenant_conversation_is_404_and_never_sends(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeWhatsAppClient.created.clear()
    monkeypatch.setattr(hub_conversations, "WhatsAppClient", _FakeWhatsAppClient)

    other_tenant = Tenant(id=uuid4(), clinic_name="Other Clinic", phone_number_id=str(uuid4())[:12])
    async with db() as session:
        session.add(other_tenant)
        await session.commit()
    patient = await _seed_patient(db, other_tenant)
    conv = await _seed_conversation(db, other_tenant, patient)

    response = await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "oi"})
    assert response.status_code == 404
    assert response.json()["detail"] == "Conversation not found"
    assert _FakeWhatsAppClient.created == []  # isolation is checked before any send


async def test_send_message_without_token_is_401(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from secretaria.api.hub import deps as hub_deps
    from secretaria.main import app

    app.dependency_overrides.pop(get_current_tenant, None)

    async def _fake_verify(token: str):
        return None

    monkeypatch.setattr(hub_deps, "verify_subscription_token", _fake_verify)

    response = await client.post(f"{ENDPOINT}/{uuid4()}/messages", json={"body": "oi"})
    assert response.status_code == 401


async def test_send_message_empty_body_is_422(client: AsyncClient, db, tenant) -> None:
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient)

    response = await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": ""})
    assert response.status_code == 422


async def test_send_message_delivery_failure_is_502_and_persists_nothing(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hub_conversations, "WhatsAppClient", _FailingWhatsAppClient)

    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    response = await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "oi"})
    assert response.status_code == 502

    rows = await _get_message_rows(db, conv.id)
    assert rows == []
    persisted_conv = await _get_conversation_row(db, conv.id)
    assert persisted_conv.handover_state == HandoverState.BOT_ACTIVE  # untouched on failure


async def test_send_message_missing_whatsapp_credentials_is_502(
    client: AsyncClient, db, tenant
) -> None:
    # No monkeypatch: the REAL WhatsAppClient.for_tenant, against a tenant with
    # no waba token provisioned in tenant_credentials -> fails closed
    # (PROMPT_FIX_21), same as every worker send path.
    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient)

    response = await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "oi"})
    assert response.status_code == 502

    rows = await _get_message_rows(db, conv.id)
    assert rows == []


async def test_send_message_to_brain_message_patient_persists_without_touching_whatsapp(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Staff replying on the Brain-Message channel must not call the Graph API.

    Regression for the bug reproduced live on 2026-09-09: `_send_via_whatsapp`
    called `send_text_message(to=patient.wa_id)` unconditionally, and a
    brain_message patient has `wa_id=None` by design (migration `c7e1a4b9d0f3`).
    Meta answered 400 to the null `to`, which this router maps to 502 — so staff
    could not answer a single patient on the new channel.

    The row IS the delivery here (the patient's console polls
    `/internal/brain-message/conversations/{external_id}/messages`, which filters
    by conversation and not by sender), so the assertions that matter are that a
    HUMAN row exists and that no WhatsApp client was ever built.
    """
    _FakeWhatsAppClient.created.clear()
    monkeypatch.setattr(hub_conversations, "WhatsAppClient", _FakeWhatsAppClient)

    patient = await _seed_patient(
        db,
        tenant,
        wa_id=None,
        channel="brain_message",
        external_id=str(uuid4()),
        name="Paciente Brain-Message",
    )
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    response = await client.post(
        f"{ENDPOINT}/{conv.id}/messages", json={"body": "Bom dia, pode vir às 15h"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["sender"] == "human"
    assert body["direction"] == "outbound"
    assert body["body"] == "Bom dia, pode vir às 15h"

    # The whole point: no Graph API call was even attempted.
    assert _FakeWhatsAppClient.created == []

    rows = await _get_message_rows(db, conv.id)
    assert len(rows) == 1
    assert rows[0].sender == MessageSender.HUMAN
    assert rows[0].direction == MessageDirection.OUTBOUND
    # No Meta id exists for a message Meta never carried.
    assert rows[0].wam_id is None

    # Handover still flips, exactly as on the WhatsApp path.
    persisted_conv = await _get_conversation_row(db, conv.id)
    assert persisted_conv.handover_state == HandoverState.HUMAN_ACTIVE
    assert persisted_conv.last_human_message_at is not None


# --------------------------------------------------------------------------
# POST /messages — channel dispatch through services/channel_sender.py
# --------------------------------------------------------------------------


async def test_send_message_to_whatsapp_patient_never_builds_a_brain_message_sender(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-regression for the dispatch itself, on the channel in production today.

    A WhatsApp patient's reply still leaves over the Graph API — never "delivered"
    into a table only the portal reads, which would be silence for a WhatsApp
    patient — and the endpoint still writes the one history row, with the wamid.
    """
    _FakeWhatsAppClient.created.clear()
    _SpyBrainMessageSender.built.clear()
    monkeypatch.setattr(hub_conversations, "WhatsAppClient", _FakeWhatsAppClient)
    monkeypatch.setattr(hub_conversations, "BrainMessageSender", _SpyBrainMessageSender)

    patient = await _seed_patient(db, tenant, wa_id="5511987654321")
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    response = await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "Pode vir às 15h"})
    assert response.status_code == 200

    assert _SpyBrainMessageSender.built == []
    assert [c.sent for c in _FakeWhatsAppClient.created] == [[("5511987654321", "Pode vir às 15h")]]
    rows = await _get_message_rows(db, conv.id)
    assert len(rows) == 1
    assert response.json()["id"] == str(rows[0].id)
    assert rows[0].sender == MessageSender.HUMAN
    assert rows[0].wam_id == "wamid.console.1"


async def test_send_message_to_brain_message_patient_goes_through_its_channel_sender(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Brain-Message staff reply is dispatched by `BrainMessageSender`, as HUMAN.

    The row that sender writes IS the delivery (`persists_outbound`), so the
    endpoint must not write a second one and must answer with THAT row. And a
    staff reply is a human turn: the handover flips and stamps the human clock,
    while the bot's clock — which the same sender stamps on the bot path — stays
    untouched.
    """
    _FakeWhatsAppClient.created.clear()
    _SpyBrainMessageSender.built.clear()
    monkeypatch.setattr(hub_conversations, "WhatsAppClient", _FakeWhatsAppClient)
    monkeypatch.setattr(hub_conversations, "BrainMessageSender", _SpyBrainMessageSender)

    external_id = str(uuid4())
    patient = await _seed_patient(
        db,
        tenant,
        wa_id=None,
        channel="brain_message",
        external_id=external_id,
        name="Paciente Brain-Message",
    )
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    response = await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "Pode vir às 15h"})
    assert response.status_code == 200
    body = response.json()

    # Dispatched by the channel's own sender, as the clinic — no network leg.
    assert len(_SpyBrainMessageSender.built) == 1
    sender = _SpyBrainMessageSender.built[0]
    assert sender.kwargs["conversation_id"] == conv.id
    assert sender.kwargs["author"] == MessageSender.HUMAN
    assert sender.sent == [(external_id, "Pode vir às 15h")]
    assert _FakeWhatsAppClient.created == []

    # Exactly one row — the sender's — and the endpoint answers with it.
    rows = await _get_message_rows(db, conv.id)
    assert len(rows) == 1
    assert body["id"] == str(rows[0].id)
    assert body["sender"] == "human"
    assert rows[0].sender == MessageSender.HUMAN
    assert rows[0].direction == MessageDirection.OUTBOUND
    assert rows[0].body == "Pode vir às 15h"
    assert rows[0].wam_id is None

    persisted_conv = await _get_conversation_row(db, conv.id)
    assert persisted_conv.handover_state == HandoverState.HUMAN_ACTIVE
    assert persisted_conv.last_human_message_at is not None
    assert persisted_conv.last_bot_message_at is None


@pytest.mark.parametrize("channel", ["whatsapp", "brain_message"])
async def test_send_message_takes_the_conversation_over_on_both_channels(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch, channel: str
) -> None:
    """`HandoverManager.set_human_active` runs once per staff send, on every channel."""
    _SpyHandoverManager.taken_over.clear()
    monkeypatch.setattr(hub_conversations, "WhatsAppClient", _FakeWhatsAppClient)
    monkeypatch.setattr(hub_conversations, "HandoverManager", _SpyHandoverManager)

    if channel == "brain_message":
        patient = await _seed_patient(
            db, tenant, wa_id=None, channel="brain_message", external_id=str(uuid4())
        )
    else:
        patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    response = await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "oi"})
    assert response.status_code == 200
    assert _SpyHandoverManager.taken_over == [conv.id]


async def test_send_message_brain_message_write_failure_persists_nothing_and_is_not_a_502(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Brain-Message send is a write to this service's own database, not an upstream call.

    So its failure is not mapped to the WhatsApp-worded 502: it propagates as the
    server error it is (the app raises here; over HTTP that is a 500). And exactly
    as with a failed WhatsApp send, nothing is persisted and the conversation is not
    taken over.
    """
    _FakeWhatsAppClient.created.clear()
    monkeypatch.setattr(hub_conversations, "WhatsAppClient", _FakeWhatsAppClient)
    monkeypatch.setattr(hub_conversations, "BrainMessageSender", _FailingBrainMessageSender)

    patient = await _seed_patient(
        db, tenant, wa_id=None, channel="brain_message", external_id=str(uuid4())
    )
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    with pytest.raises(SQLAlchemyError):
        await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "oi"})

    assert _FakeWhatsAppClient.created == []
    assert await _get_message_rows(db, conv.id) == []
    persisted_conv = await _get_conversation_row(db, conv.id)
    assert persisted_conv.handover_state == HandoverState.BOT_ACTIVE
    assert persisted_conv.last_human_message_at is None


async def test_send_message_brain_message_reply_and_takeover_commit_together(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The Brain-Message reply and the takeover land in one commit, or neither does.

    Found by the independent review of this change (2026-09-18): with the sender
    committing on its own connection, a failure between that commit and the
    handover commit left the reply delivered to the patient while the bot stayed
    in charge — and the staff, seeing an error, would send it again. The sender
    now writes into the request's session, so a failed takeover takes the reply
    with it.
    """
    monkeypatch.setattr(hub_conversations, "HandoverManager", _ExplodingHandoverManager)

    patient = await _seed_patient(
        db, tenant, wa_id=None, channel="brain_message", external_id=str(uuid4())
    )
    conv = await _seed_conversation(db, tenant, patient, handover_state=HandoverState.BOT_ACTIVE)

    with pytest.raises(SQLAlchemyError):
        await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "oi"})

    assert await _get_message_rows(db, conv.id) == []
    persisted_conv = await _get_conversation_row(db, conv.id)
    assert persisted_conv.handover_state == HandoverState.BOT_ACTIVE


# --------------------------------------------------------------------------
# BrainMessageSender — the authorship / row-id contract this endpoint relies on
# (services/channel_sender.py; the bot path keeps the BOT default)
# --------------------------------------------------------------------------


async def _seed_brain_message_conversation(db, tenant: Tenant) -> tuple[Patient, Conversation]:
    patient = await _seed_patient(
        db, tenant, wa_id=None, channel="brain_message", external_id=str(uuid4())
    )
    return patient, await _seed_conversation(db, tenant, patient)


async def test_brain_message_sender_default_author_is_still_the_bot(db, tenant) -> None:
    """The bot path passes no author: its rows stay BOT and still start the bot's clock."""
    patient, conv = await _seed_brain_message_conversation(db, tenant)
    sender = BrainMessageSender(conversation_id=conv.id, session_factory=db)

    response = await sender.send_text_message(to=patient.external_id, body="Olá!")

    rows = await _get_message_rows(db, conv.id)
    assert [row.sender for row in rows] == [MessageSender.BOT]
    assert response == {RECORDED_MESSAGE_ID: str(rows[0].id)}
    assert (await _get_conversation_row(db, conv.id)).last_bot_message_at is not None


async def test_brain_message_sender_human_author_leaves_the_bot_clock_alone(db, tenant) -> None:
    patient, conv = await _seed_brain_message_conversation(db, tenant)
    sender = BrainMessageSender(
        conversation_id=conv.id, session_factory=db, author=MessageSender.HUMAN
    )

    await sender.send_text_message(to=patient.external_id, body="Aqui é a recepção")

    rows = await _get_message_rows(db, conv.id)
    assert [row.sender for row in rows] == [MessageSender.HUMAN]
    assert (await _get_conversation_row(db, conv.id)).last_bot_message_at is None


async def test_brain_message_sender_with_a_session_leaves_the_commit_to_the_caller(
    db, tenant
) -> None:
    """Built with the caller's `session`, the sender only flushes: the caller's
    rollback takes the row with it — what makes the console's send atomic."""
    patient, conv = await _seed_brain_message_conversation(db, tenant)
    async with db() as session:
        sender = BrainMessageSender(
            conversation_id=conv.id, session=session, author=MessageSender.HUMAN
        )
        await sender.send_text_message(to=patient.external_id, body="oi")
        await session.rollback()

    assert await _get_message_rows(db, conv.id) == []


def test_brain_message_sender_refuses_a_patient_authored_outbound() -> None:
    with pytest.raises(ValueError):
        BrainMessageSender(
            conversation_id=uuid4(), session_factory=None, author=MessageSender.PATIENT
        )


def test_recorded_message_id_never_reads_as_a_wamid() -> None:
    """The row id travels outside `messages[0].id`, so no caller can store it as `wam_id`."""
    assert hub_conversations._extract_wam_id({RECORDED_MESSAGE_ID: str(uuid4())}) is None


@pytest.mark.parametrize("mode", ["manual", "text"])
async def test_a_staff_takeover_sends_no_handoff_alert_but_a_later_handoff_still_does(
    client, db, tenant, monkeypatch, mode
):
    """The "a secretária virtual não conseguiu resolver" mail is a FALSE alarm when the
    clinic itself takes over ("Assumir" or a reply from the console). A handoff the
    automation starts afterwards (the patient asked for a person) is still alerted."""
    from secretaria.services import handoff_notification as hn
    from secretaria.services.email import EmailOutcome
    from secretaria.workers.shared import handover as worker_handover

    tenant.contact_email = "clinic@example.com"
    async with db() as session:
        row = await session.get(Tenant, tenant.id)
        row.contact_email = tenant.contact_email
        await session.commit()
    patient = await _seed_patient(db, tenant, channel="brain_message", wa_id=None,
        external_id=str(uuid4()))
    conv = await _seed_conversation(db, tenant, patient)
    sent = []
    async def send(to, template, variables):
        sent.append((to, template, variables["reason"]))
        return EmailOutcome.SENT
    monkeypatch.setattr(hn, "async_session_factory", db)
    monkeypatch.setattr(hn, "send_transactional_email_result", send)
    monkeypatch.setattr(worker_handover, "async_session_factory", db)
    async def takeover():
        if mode == "manual":
            return await client.post(f"{ENDPOINT}/{conv.id}/handover",
                json={"state": "HUMAN_ACTIVE"})
        return await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "staff text"})

    assert (await takeover()).status_code == 200
    assert (await _get_conversation_row(db, conv.id)).handover_state == HandoverState.HUMAN_ACTIVE
    assert (await takeover()).status_code == 200
    assert sent == []

    assert (await client.post(f"{ENDPOINT}/{conv.id}/handover",
        json={"state": "BOT_ACTIVE"})).status_code == 200
    # The automation hands the patient to a person (workers/shared/handover.py).
    await worker_handover._set_conversation_human_active(
        conv.id, reason="patient_requested_human"
    )
    assert sent == [
        ("clinic@example.com", "human_handoff_alert", "O paciente pediu para falar com uma pessoa.")
    ]


@pytest_asyncio.fixture
async def typing_pool(monkeypatch):
    from secretaria.main import app
    from tests.test_typing_indicator import _Redis

    pool = _Redis()
    monkeypatch.setattr(app.state, "arq_pool", pool, raising=False)
    return pool


async def test_hub_typing_read_and_staff_heartbeat(client, db, tenant, typing_pool):
    from secretaria.services import typing_indicator as ti

    patient = await _seed_patient(
        db, tenant, channel="brain_message", external_id="typing-hub", wa_id=None
    )
    conv = await _seed_conversation(db, tenant, patient)
    url = f"{ENDPOINT}/{conv.id}/typing"
    assert (await client.get(url)).json() == {"typing": False, "by": None}
    assert (await client.post(url)).json() == {"applied": True}
    assert await ti.typing_by(typing_pool, conv.id, viewer="patient") == "staff"
    assert (await client.get(url)).json() == {"typing": False, "by": None}
    await ti.mark_typing(typing_pool, conv.id, "patient")
    assert (await client.get(url)).json() == {"typing": True, "by": "patient"}
    await ti.mark_typing(typing_pool, conv.id, "automation")
    assert (await client.get(url)).json() == {"typing": True, "by": "automation"}


async def test_hub_whatsapp_typing_is_never_exposed(client, db, tenant, typing_pool):
    from secretaria.services import typing_indicator as ti

    patient = await _seed_patient(db, tenant)
    conv = await _seed_conversation(db, tenant, patient)
    url = f"{ENDPOINT}/{conv.id}/typing"
    assert (await client.post(url)).json() == {"applied": False}
    assert typing_pool.data == {}
    await ti.mark_typing(typing_pool, conv.id, "automation")
    assert (await client.get(url)).json() == {"typing": False, "by": None}


async def test_hub_typing_cross_tenant_is_404(client, db, typing_pool):
    async with db() as session:
        other = Tenant(id=uuid4(), clinic_name="Other", phone_number_id="typing-other")
        session.add(other)
        await session.commit()
    patient = await _seed_patient(db, other)
    conv = await _seed_conversation(db, other, patient)
    url = f"{ENDPOINT}/{conv.id}/typing"
    assert (await client.get(url)).status_code == 404
    assert (await client.post(url)).status_code == 404


async def test_successful_staff_send_clears_typing(client, db, tenant, typing_pool):
    from secretaria.services import typing_indicator as ti

    patient = await _seed_patient(
        db, tenant, channel="brain_message", external_id="typing-send", wa_id=None
    )
    conv = await _seed_conversation(db, tenant, patient)
    await ti.mark_typing(typing_pool, conv.id, "staff")
    resp = await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "Test reply"})
    assert resp.status_code == 200
    assert await ti.typing_by(typing_pool, conv.id, viewer="patient") is None


async def test_failed_staff_send_does_not_clear_typing(
    client, db, tenant, typing_pool, monkeypatch
):
    from secretaria.services import typing_indicator as ti

    monkeypatch.setattr(hub_conversations, "BrainMessageSender", _FailingBrainMessageSender)
    patient = await _seed_patient(
        db, tenant, channel="brain_message", external_id="typing-fail", wa_id=None
    )
    conv = await _seed_conversation(db, tenant, patient)
    await ti.mark_typing(typing_pool, conv.id, "staff")
    with pytest.raises(SQLAlchemyError):
        await client.post(f"{ENDPOINT}/{conv.id}/messages", json={"body": "Test reply"})
    assert await ti.typing_by(typing_pool, conv.id, viewer="patient") == "staff"
