"""The two inline identity steps, and the WhatsApp path proving it never sees them.

Origin: z_prompts/PROMPT_BRAIN_MESSAGE_SECRETARIA_EMAIL_OTP_INLINE.md (wave 2 of
PLANO_LOGIN_SEM_GATE_PACIENTE_NOVO.md). The owner fixed the order:

    link -> chat -> greeting (no LGPD) -> e-mail -> LGPD -> booking -> code

What most of this file defends is the NEGATIVE space around that sentence. Three
things must stay exactly as they were, and each has a test whose only job is to
fail loudly if this feature leaks into it:

  * WhatsApp still greets and asks for consent in the same two messages, in the
    same order, and never makes a single brain-api call on the identity leg;
  * a visitor who already proved an address is never asked again;
  * the post-booking PreCheck handoff (feat36-40) still fires on exactly the
    bookings it fired on before, including on the same event that now also
    triggers the code notice.

Ordering assertions read the outbound `Message` rows rather than a mock's call
list. On Brain-Message the row IS the delivery (`services/channel_sender.py`),
so the rows are literally what the patient's console renders, in the order it
renders them — a stronger statement than "the sender was called".

Fixtures follow tests/test_brain_message_pipeline.py (in-memory SQLite on a
StaticPool).
"""
import json
import os

from tests._patching import workers_ns

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("META_APP_SECRET", "test-app-secret")
os.environ.setdefault("META_VERIFY_TOKEN", "test-verify-token")
os.environ.setdefault("META_ACCESS_TOKEN", "test-access-token")
os.environ.setdefault("META_PHONE_NUMBER_ID", "1234567890")
os.environ.setdefault("ENCRYPTION_KEY", "gBSpATEZoI21UX0_59nHvxdUDJ4drCttg2RAEaPJc1w=")
os.environ["INTERNAL_API_KEY"] = "test-internal-key"

from datetime import UTC, datetime, timedelta  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from uuid import uuid4  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy import select, text, update as sa_update  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool  # noqa: E402

from secretaria.ai.formatter import TextBubble  # noqa: E402
from secretaria.config import Settings  # noqa: E402
from secretaria.core.database import Base  # noqa: E402
from secretaria.models import (  # noqa: E402
    Appointment,
    ConsentEvent,
    Conversation,
    FlowState,
    Message,
    MessageDirection,
    Patient,
    ProcessedEvent,
    Tenant,
)
from secretaria.plugins import (
    pending_identity as plugin,  # noqa: E402
    precheck_handoff,  # noqa: E402
)
from secretaria.plugins.base import PostBookingContext  # noqa: E402
from secretaria.services import pending_identity as pending_service  # noqa: E402
from secretaria.services.answer_masks import CODE_MASK  # noqa: E402
from secretaria.services.channel_sender import (  # noqa: E402
    CHANNEL_BRAIN_MESSAGE,
    CHANNEL_WHATSAPP,
    interactive_history_body,
)
from secretaria.services.entitlements_client import EntitlementSummary  # noqa: E402
from secretaria.services.flow_router import FlowRouterResult  # noqa: E402
from secretaria.services.greeting_template import (  # noqa: E402
    CONSENT_ACCEPTED_MESSAGE,
    CONSENT_BUTTON_LABEL,
    LGPD_CONSENT_MESSAGE,
)
from secretaria.services.patient_name import (  # noqa: E402
    NAME_REQUEST_AFTER_EMAIL_MESSAGE,
    NAME_REQUEST_MESSAGE,
)
from secretaria.services.pending_identity import (  # noqa: E402
    CODE_ACCEPTED_MESSAGE,
    CODE_GIVE_UP_MESSAGE,
    CODE_GIVE_UP_UNCONFIRMED_MESSAGE,
    CODE_INVALID_MESSAGE,
    CODE_LATER_MESSAGE,
    CODE_NOTICE_BUTTONS,
    CODE_NOTICE_MESSAGE,
    EMAIL_CLAIM_RETRY_MESSAGE,
    EMAIL_INVALID_MESSAGE,
    EMAIL_REQUEST_MESSAGE,
    IDENTITY_BACK_ACTION,
    IDENTITY_CHANGE_EMAIL_ACTION,
    IDENTITY_MISSING_CODE_ACTION,
    IDENTITY_RESEND_ACTION,
    ClaimOutcome,
    ClaimResult,
    IdentityState,
    RequestCodeOutcome,
    RequestCodeResult,
    VerifyOutcome,
    VerifyResult,
    code_notice_body,
    masked_email_or_none,
    parse_code,
    parse_email,
)
from secretaria.workers import tasks  # noqa: E402

PHONE_NUMBER_ID = "1234567890"
WA_ID = "5511988887777"
EXTERNAL_ID = "00000000-0000-4000-8000-000000000001"
EMAIL = "maria@exemplo.com"
# What brain-api hands back for `EMAIL` (TASK-003 §3): first character, ***,
# last character of the local part, then the whole domain. The ONLY form of an
# address this repo is allowed to put in a transcript.
EMAIL_MASKED = "m***a@exemplo.com"
# The answer to "Prazer! Qual é o seu nome?" (services/patient_name.py), which
# since 2026-09-21 sits between a NEW address and the LGPD notice.
NAME = "Maria Silva"


def _code_notice_row(email_masked: str | None = EMAIL_MASKED) -> str:
    """The code notice AS STORED on Brain-Message.

    A card is recorded flattened — body plus "(opções: ...)" — for the reason
    `LGPD_ROW` below records: the next agent turn is rebuilt from the
    `messages` table and a bare body would hide what was offered. So this, not
    the bare constant, is what the patient's console renders.
    """
    return interactive_history_body(
        code_notice_body(email_masked), [title for _, title in CODE_NOTICE_BUTTONS]
    )


# The LGPD notice AS STORED on the Brain-Message channel. A card is recorded
# flattened — body plus "(opções: ...)" — because the next agent turn is
# rebuilt from the `messages` table and a bare body would hide what was
# offered (`services/channel_sender.py::interactive_history_body`). So this,
# not the bare constant, is what the patient's console renders, and asserting
# on it is the stronger statement. WhatsApp assertions still use the raw
# constant: there the row is a history copy and the SEND is the delivery.
EMAIL_CHANGE_OPTION = "\n(opções: 📩 Mudar e-mail)"
LGPD_ROW = interactive_history_body(LGPD_CONSENT_MESSAGE, [CONSENT_BUTTON_LABEL])
LGPD_NAME_ROW = interactive_history_body(
    LGPD_CONSENT_MESSAGE, [CONSENT_BUTTON_LABEL, "✏️ Mudar nome"]
)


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


class _Calls:
    """What the identity leg was asked to do this test, in order.

    A recorder rather than a Mock so each assertion names the thing it cares
    about — `calls.claimed == [EMAIL]` reads as the claim that was made.
    """

    def __init__(self) -> None:
        self.probed: list[str] = []
        self.claimed: list[str] = []
        self.verified: list[str] = []
        self.code_requests: list[str] = []
        self.cancelled: list[str] = []


@pytest.fixture
def calls() -> _Calls:
    return _Calls()


@pytest.fixture(autouse=True)
def _wire(monkeypatch: pytest.MonkeyPatch, db, calls):
    monkeypatch.setattr(workers_ns, "async_session_factory", db)
    monkeypatch.setattr(plugin, "async_session_factory", db)
    monkeypatch.setattr(workers_ns, "get_settings", lambda: Settings(BOT_ALLOWLIST_WA_IDS=""))

    async def _fake_resolve(session, tenant_id, patient_id, **kwargs):
        return None

    async def _fake_token(session, tenant_id):
        return "decrypted-waba-token"

    async def _fake_entitlements(tenant_id, redis):
        return EntitlementSummary(
            tenant_id=str(tenant_id),
            status="active",
            active=True,
            secretaria_enabled=True,
            plan="bronze",
            secretaria_tier="basico",
            addons={},
            limits={},
        )

    monkeypatch.setattr(workers_ns, "resolve_patient_opening_state", _fake_resolve)
    monkeypatch.setattr(workers_ns, "get_waba_token", _fake_token)
    monkeypatch.setattr(workers_ns, "get_entitlements", _fake_entitlements)

    # Default identity leg: a brand-new visit that owes an address, every call
    # succeeding. Individual tests override one function at a time, so what a
    # test overrides is exactly what it is about.
    async def _probe(tenant_id, external_id):
        calls.probed.append(external_id)
        return IdentityState.PENDING_UNCLAIMED

    async def _claim(tenant_id, external_id, email):
        calls.claimed.append(email)
        return ClaimResult(ClaimOutcome.CLAIMED)

    async def _verify(tenant_id, external_id, code):
        calls.verified.append(code)
        return VerifyResult(VerifyOutcome.VERIFIED if code == "123456" else VerifyOutcome.INVALID)

    async def _request(tenant_id, external_id):
        calls.code_requests.append(external_id)
        return RequestCodeResult(RequestCodeOutcome.SENT, email_masked=EMAIL_MASKED)

    async def _cancel(tenant_id, external_id):
        calls.cancelled.append(external_id)
        return True

    monkeypatch.setattr(workers_ns, "probe_identity", _probe)
    monkeypatch.setattr(workers_ns, "claim_email", _claim)
    monkeypatch.setattr(workers_ns, "verify_code", _verify)
    monkeypatch.setattr(workers_ns, "request_code", _request)
    monkeypatch.setattr(plugin, "request_code", _request)
    monkeypatch.setattr(workers_ns, "cancel_pending_code", _cancel)

    async def _report(tenant_id, external_id, name):
        # The name-to-brain-api leg (2026-09-24): no network from this suite.
        return True

    monkeypatch.setattr(workers_ns, "report_name", _report)
    yield


async def _seed_tenant(
    db, phone_number_id: str | None = PHONE_NUMBER_ID, *, is_active: bool = True
) -> Tenant:
    async with db() as session:
        tenant = Tenant(
            id=uuid4(),
            clinic_name="Clinic",
            phone_number_id=phone_number_id,
            is_active=is_active,
            clinic_description="Oftalmologia.",
            initial_flows={},
        )
        session.add(tenant)
        await session.commit()
        await session.refresh(tenant)
        return tenant


async def _bm_turn(tenant: Tenant, body: str, external_id: str = EXTERNAL_ID, *, redis=None):
    """One inbound on the Brain-Message channel, decided AND delivered."""
    reply = await tasks._persist_brain_message_inbound(
        tenant_id=tenant.id,
        external_id=external_id,
        text=body,
        patient_name="Maria",
    )
    if reply is not None:
        await tasks._send_bot_reply(reply, redis=redis)
    return reply


async def _outbound(db, tenant: Tenant) -> list[str]:
    """Every bot message this tenant's conversation has sent, in order."""
    async with db() as session:
        rows = (
            await session.scalars(
                select(Message.body)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Conversation.tenant_id == tenant.id,
                    Message.direction == MessageDirection.OUTBOUND,
                )
                # `created_at` alone is not a total order: two bubbles of the
                # same turn land in the same millisecond, and `Message.id` is a
                # random UUID, so tie-breaking on it shuffles them. SQLite's
                # implicit `rowid` is insertion order, which IS the order the
                # patient's console renders — and render order is the whole
                # point of this file. Test-only, and SQLite-only by
                # construction (these fixtures never run on Postgres).
                .order_by(Message.created_at, text("messages.rowid"))
            )
        ).all()
    return list(rows)


async def _inbound(db, tenant: Tenant) -> list[str]:
    async with db() as session:
        rows = (
            await session.scalars(
                select(Message.body)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Conversation.tenant_id == tenant.id,
                    Message.direction == MessageDirection.INBOUND,
                )
                .order_by(Message.created_at, text("messages.rowid"))
            )
        ).all()
    return list(rows)


async def _flow_state(db, tenant: Tenant) -> FlowState:
    async with db() as session:
        return await session.scalar(
            select(Conversation.flow_state).where(Conversation.tenant_id == tenant.id)
        )


async def _patient(db, tenant: Tenant, channel: str = CHANNEL_BRAIN_MESSAGE) -> Patient:
    async with db() as session:
        return await session.scalar(
            select(Patient).where(Patient.tenant_id == tenant.id, Patient.channel == channel)
        )


# --------------------------------------------------------------------------
# 1. Pure: what counts as an address, what counts as a code
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("maria@exemplo.com", "maria@exemplo.com"),
        ("  Maria@Exemplo.COM  ", "maria@exemplo.com"),
        ("mailto:maria@exemplo.com", "maria@exemplo.com"),
        ("meu e-mail é maria@exemplo.com", None),
        ("maria@exemplo", None),
        ("maria arroba exemplo", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_email_accepts_an_address_and_only_an_address(raw, expected) -> None:
    """A sentence CONTAINING an address is not an answer to "qual é o seu e-mail?".

    "meu e-mail antigo era x@y.com, não use esse" is the case that makes
    fishing an address out of prose wrong, not merely imprecise.
    """
    assert parse_email(raw) == expected


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("123456", "123456"),
        ("123 456", "123456"),
        ("123-456", "123456"),
        ("12345", None),
        ("1234567", None),
        ("o código é 123456", None),
        ("oi", None),
    ],
)
def test_parse_code_accepts_six_digits_and_nothing_else(raw, expected) -> None:
    """A None is what lets a patient say something else instead of the code."""
    assert parse_code(raw) == expected


async def test_wire_contract_matches_brain_api_internal_endpoints(monkeypatch) -> None:
    """Consumer contract: exact paths, key header and minimal typed payloads."""
    seen: list[tuple[str, dict, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append((request.url.path, payload, request.headers.get("X-Internal-Api-Key")))
        status = {
            "/internal/brain-message/pending-identity": "pending_unclaimed",
            "/internal/brain-message/pending-email": "pending",
            "/internal/brain-message/pending-otp/request": "sent",
            "/internal/brain-message/pending-otp/verify": "verified",
        }[request.url.path]
        return httpx.Response(200, json={"status": status})

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        pending_service,
        "get_settings",
        lambda: Settings(
            BRAIN_API_BASE_URL="https://brain-api.test",
            INTERNAL_API_KEY="contract-key",
        ),
    )
    monkeypatch.setattr(
        pending_service.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    tenant_id = uuid4()

    assert (
        await pending_service.probe_identity(tenant_id, EXTERNAL_ID)
        is IdentityState.PENDING_UNCLAIMED
    )
    claim = await pending_service.claim_email(tenant_id, EXTERNAL_ID, EMAIL)
    assert claim.outcome is ClaimOutcome.CLAIMED
    # A brain-api that predates `account_exists` (this handler sends only a
    # status) reads as a NEW address, never as an error.
    assert claim.account_exists is False and claim.email_masked is None
    request = await pending_service.request_code(tenant_id, EXTERNAL_ID)
    assert request.outcome is RequestCodeOutcome.SENT
    result = await pending_service.verify_code(tenant_id, EXTERNAL_ID, "123456")
    assert result.outcome is VerifyOutcome.VERIFIED

    assert [row[0] for row in seen] == [
        "/internal/brain-message/pending-identity",
        "/internal/brain-message/pending-email",
        "/internal/brain-message/pending-otp/request",
        "/internal/brain-message/pending-otp/verify",
    ]
    assert all(row[2] == "contract-key" for row in seen)
    assert seen[2][1] == {"tenant_id": str(tenant_id), "external_id": EXTERNAL_ID}
    assert seen[3][1] == {
        "tenant_id": str(tenant_id),
        "external_id": EXTERNAL_ID,
        "code": "123456",
    }


# --------------------------------------------------------------------------
# 2. The happy path, message by message, in order
# --------------------------------------------------------------------------


async def test_first_contact_asks_the_email_between_the_greeting_and_the_lgpd(db, calls) -> None:
    """CHECKLIST: greeting without LGPD -> e-mail question -> LGPD -> normal flow.

    The exact messages, in the exact order. This is the owner's sentence
    rendered as an assertion, and the reason the bodies are compared in full
    rather than with `in`: a regression that appended the LGPD text to the
    greeting would pass a substring check.
    """
    tenant = await _seed_tenant(db)

    await _bm_turn(tenant, "oi")

    sent = await _outbound(db, tenant)
    assert len(sent) == 2, sent
    assert sent[0].startswith("👋 Olá! Bem-vindo(a) à Clinic!")
    assert LGPD_CONSENT_MESSAGE not in sent[0]
    assert sent[1] == EMAIL_REQUEST_MESSAGE
    assert calls.probed == [EXTERNAL_ID]
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL

    await _bm_turn(tenant, EMAIL)

    sent = await _outbound(db, tenant)
    assert calls.claimed == [EMAIL], "the address must reach brain-api before consent"
    # A NEW address (brain-api said no account) earns the name question, and
    # the LGPD notice waits for its answer (services/patient_name.py).
    assert sent[2] == NAME_REQUEST_AFTER_EMAIL_MESSAGE + EMAIL_CHANGE_OPTION
    assert LGPD_ROW not in sent
    assert await _flow_state(db, tenant) == FlowState.AWAITING_NAME

    await _bm_turn(tenant, NAME)

    sent = await _outbound(db, tenant)
    assert sent[3] == LGPD_NAME_ROW
    assert await _flow_state(db, tenant) == FlowState.IDLE
    assert (await _patient(db, tenant)).name == NAME

    # ...and the ordinary flow resumes: accepting the terms opens the menu,
    # exactly as it does on WhatsApp. The identity step added messages BEFORE
    # the booking flow and changed nothing inside it.
    await _bm_turn(tenant, CONSENT_BUTTON_LABEL)
    sent = await _outbound(db, tenant)
    assert sent[4].startswith(CONSENT_ACCEPTED_MESSAGE)
    patient = await _patient(db, tenant)
    assert patient.lgpd_accepted_at is not None


async def test_brain_message_does_not_inherit_the_whatsapp_activation_gate(db, calls) -> None:
    """A portal-only clinic can converse without a live WhatsApp number.

    `Tenant.is_active` is set by the WhatsApp activation path, whose contract
    requires `phone_number_id`.  The Brain-Message channel is instead gated by
    the subscription/secretaria entitlement in `_send_bot_reply`; coupling it
    to this flag used to acknowledge the queued job and then drop every reply
    because no conversation existed for `BrainMessageSender`.
    """
    tenant = await _seed_tenant(db, phone_number_id=None, is_active=False)

    reply = await _bm_turn(tenant, "oi")

    assert reply is not None
    assert reply.channel == CHANNEL_BRAIN_MESSAGE
    assert reply.service_unavailable is False
    assert reply.conversation_id is not None
    sent = await _outbound(db, tenant)
    assert len(sent) == 2, sent
    assert sent[0].startswith("👋 Olá! Bem-vindo(a) à Clinic!")
    assert sent[1] == EMAIL_REQUEST_MESSAGE
    assert calls.probed == [EXTERNAL_ID]
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL


async def test_an_unreadable_answer_reasks_and_does_not_advance(db, calls) -> None:
    """No address claimed, no consent sent, still waiting. The re-ask is the turn."""
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")

    await _bm_turn(tenant, "prefiro não dizer")

    sent = await _outbound(db, tenant)
    assert sent[2] == EMAIL_INVALID_MESSAGE
    assert LGPD_ROW not in sent
    assert calls.claimed == []
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL

    # And a correct address afterwards still works — the re-ask is a loop, not
    # a dead end.
    await _bm_turn(tenant, EMAIL)
    assert calls.claimed == [EMAIL]
    name_question = NAME_REQUEST_AFTER_EMAIL_MESSAGE + EMAIL_CHANGE_OPTION
    assert (await _outbound(db, tenant))[3] == name_question


async def test_a_brain_api_outage_on_the_claim_does_not_advance_to_consent(
    db, calls, monkeypatch
) -> None:
    """The owner's claim -> LGPD order is strict, including during an outage."""
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")

    async def _down(tenant_id, external_id, email):
        calls.claimed.append(email)
        return ClaimResult(ClaimOutcome.UNAVAILABLE)

    monkeypatch.setattr(workers_ns, "claim_email", _down)
    await _bm_turn(tenant, EMAIL)

    assert calls.claimed == [EMAIL]
    sent = await _outbound(db, tenant)
    assert sent[2] == EMAIL_CLAIM_RETRY_MESSAGE
    assert LGPD_ROW not in sent
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL


async def test_claim_race_reprobes_and_accepts_an_already_verified_account(
    db, calls, monkeypatch
) -> None:
    """Another tab can verify between the initial probe and the e-mail claim."""
    states = iter([IdentityState.PENDING_UNCLAIMED, IdentityState.VERIFIED])

    async def _probe(tenant_id, external_id):
        calls.probed.append(external_id)
        return next(states)

    async def _already_done(tenant_id, external_id, email):
        calls.claimed.append(email)
        return ClaimResult(ClaimOutcome.NOT_PENDING)

    monkeypatch.setattr(workers_ns, "probe_identity", _probe)
    monkeypatch.setattr(workers_ns, "claim_email", _already_done)
    tenant = await _seed_tenant(db)

    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)

    sent = await _outbound(db, tenant)
    assert calls.probed == [EXTERNAL_ID, EXTERNAL_ID]
    assert calls.claimed == [EMAIL]
    assert LGPD_ROW not in sent
    assert sent[-1].startswith("Como posso te ajudar?")
    assert await _flow_state(db, tenant) == FlowState.MENU


# --------------------------------------------------------------------------
# 3. The patient who already proved an address
# --------------------------------------------------------------------------


async def test_a_verified_visitor_skips_both_email_and_account_lgpd(db, calls, monkeypatch) -> None:
    """CHECKLIST: a verified account enters the normal menu immediately."""

    async def _probe(tenant_id, external_id):
        calls.probed.append(external_id)
        return IdentityState.VERIFIED

    monkeypatch.setattr(workers_ns, "probe_identity", _probe)
    tenant = await _seed_tenant(db)

    await _bm_turn(tenant, "oi")

    sent = await _outbound(db, tenant)
    assert len(sent) == 2, sent
    assert sent[1].startswith("Como posso te ajudar?")
    assert EMAIL_REQUEST_MESSAGE not in sent
    assert LGPD_ROW not in sent
    assert await _flow_state(db, tenant) == FlowState.MENU
    assert (await _patient(db, tenant)).lgpd_accepted_at is not None
    async with db() as session:
        event = await session.scalar(
            select(ConsentEvent).where(ConsentEvent.kind == "account_terms_verified")
        )
    assert event is not None


@pytest.mark.parametrize("state", [IdentityState.PENDING_CLAIMED, IdentityState.UNKNOWN])
async def test_a_non_verified_visitor_with_no_email_step_still_gets_lgpd(
    db, calls, monkeypatch, state
) -> None:
    async def _probe(tenant_id, external_id):
        calls.probed.append(external_id)
        return state

    monkeypatch.setattr(workers_ns, "probe_identity", _probe)
    tenant = await _seed_tenant(db)

    await _bm_turn(tenant, "oi")

    sent = await _outbound(db, tenant)
    assert sent[1] == LGPD_ROW
    assert EMAIL_REQUEST_MESSAGE not in sent


async def test_an_unreachable_probe_falls_back_to_todays_behaviour(db, monkeypatch) -> None:
    """If we cannot ask, consent is the thing that must still happen."""

    async def _probe(tenant_id, external_id):
        return IdentityState.UNAVAILABLE

    monkeypatch.setattr(workers_ns, "probe_identity", _probe)
    tenant = await _seed_tenant(db)

    await _bm_turn(tenant, "oi")

    assert (await _outbound(db, tenant))[1] == LGPD_ROW


# --------------------------------------------------------------------------
# 4. WhatsApp: the non-regression this feature is measured against
# --------------------------------------------------------------------------


async def test_whatsapp_first_contact_is_byte_for_byte_unchanged(db, calls) -> None:
    """CHECKLIST: the WhatsApp channel never gains an e-mail step.

    Greeting then the NAME question (services/patient_name.py, 2026-09-21 —
    the one deliberate change on this channel), then LGPD after the answer,
    and — the load-bearing part — the e-mail identity leg is never called.
    Not "called and ignored": never reached. On WhatsApp the phone number IS
    the identity, and a brain-api round trip per first contact would be a cost
    and a failure mode this channel never had.
    """
    tenant = await _seed_tenant(db)

    sent_bodies: list[str] = []

    class _RecordingClient:
        persists_outbound = False

        async def send_text_message(self, to, body):
            sent_bodies.append(body)
            return {}

        async def send_buttons(self, to, body, buttons):
            sent_bodies.append(body)
            return {}

    original = tasks._tenant_client
    workers_ns._tenant_client = lambda tenant_, waba_token: _RecordingClient()
    try:
        reply = await tasks._persist_inbound_message(
            phone_number_id=tenant.phone_number_id,
            wa_id=WA_ID,
            patient_name="Maria",
            wam_id="wamid.identity.regression",
            body="oi",
        )
        assert reply is not None
        await tasks._send_bot_reply(reply, redis=None)
        name_reply = await tasks._persist_inbound_message(
            phone_number_id=tenant.phone_number_id,
            wa_id=WA_ID,
            patient_name="Maria",
            wam_id="wamid.identity.regression.name",
            body=NAME,
        )
        assert name_reply is not None
        await tasks._send_bot_reply(name_reply, redis=None)
    finally:
        workers_ns._tenant_client = original

    assert len(sent_bodies) == 3, sent_bodies
    assert sent_bodies[0].startswith("👋 Olá! Bem-vindo(a) à Clinic!")
    assert sent_bodies[1] == NAME_REQUEST_MESSAGE
    assert sent_bodies[2] == LGPD_CONSENT_MESSAGE
    assert EMAIL_REQUEST_MESSAGE not in sent_bodies
    assert NAME_REQUEST_AFTER_EMAIL_MESSAGE not in sent_bodies
    assert calls.probed == [], "WhatsApp reached the identity leg"
    assert calls.claimed == []
    assert calls.verified == []


async def test_the_whatsapp_gate_ignores_a_stranded_identity_state(db, calls) -> None:
    """A WhatsApp conversation carrying one of the new states is not intercepted.

    Unreachable in production — nothing writes these states on the WhatsApp
    path — but the gate's guard is a channel check, and this pins that the
    check is what does the work, not the state value. If the guard were ever
    loosened, a WhatsApp patient's "123456" would be eaten as a code.
    """
    tenant = await _seed_tenant(db)
    reply = await tasks._persist_inbound_message(
        phone_number_id=tenant.phone_number_id,
        wa_id=WA_ID,
        patient_name="Maria",
        wam_id="wamid.stranded.1",
        body="oi",
    )
    assert reply is not None

    async with db() as session:
        async with session.begin():
            conversation = await session.scalar(
                select(Conversation).where(Conversation.tenant_id == tenant.id)
            )
            conversation.flow_state = FlowState.AWAITING_EMAIL_CODE
            patient = await session.scalar(select(Patient).where(Patient.tenant_id == tenant.id))
            patient.lgpd_accepted_at = datetime.now(UTC)

    follow_up = await tasks._persist_inbound_message(
        phone_number_id=tenant.phone_number_id,
        wa_id=WA_ID,
        patient_name="Maria",
        wam_id="wamid.stranded.2",
        body="123456",
    )

    assert follow_up is not None
    assert follow_up.pending_code is None
    assert calls.verified == []


# --------------------------------------------------------------------------
# 5. The code, after the appointment is already committed
# --------------------------------------------------------------------------


async def _ready_for_code(db, tenant: Tenant) -> None:
    """Get a Brain-Message conversation to the state the post-booking hook leaves."""
    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)
    await _bm_turn(tenant, NAME)
    await _bm_turn(tenant, CONSENT_BUTTON_LABEL)
    async with db() as session:
        async with session.begin():
            conversation = await session.scalar(
                select(Conversation).where(Conversation.tenant_id == tenant.id)
            )
            conversation.flow_state = FlowState.AWAITING_EMAIL_CODE


async def test_the_right_code_activates_the_account_and_ends_the_wait(db, calls) -> None:
    """CHECKLIST: the correct code confirms the account."""
    tenant = await _seed_tenant(db)
    await _ready_for_code(db, tenant)

    await _bm_turn(tenant, "123456")

    assert calls.verified == ["123456"]
    assert (await _outbound(db, tenant))[-1] == CODE_ACCEPTED_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.IDLE
    assert "123456" not in await _inbound(db, tenant)
    assert (await _inbound(db, tenant))[-1] == CODE_MASK


async def test_the_claimed_email_is_saved_on_the_patient_for_the_console(db, calls) -> None:
    """The clinic's patient context shows the address as soon as it is saved (owner, 2026-10-30)."""
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)

    async with db() as session:
        patient = await session.scalar(select(Patient).where(Patient.tenant_id == tenant.id))
    assert patient is not None and patient.email == EMAIL
    # And the conversation keeps what the visitor typed (owner, 2026-12-22).
    assert EMAIL in await _inbound(db, tenant)


async def test_a_wrong_code_reprompts_and_keeps_the_patient_able_to_retry(db, calls) -> None:
    """CHECKLIST: a wrong code allows another attempt, within brain-api's budget.

    The state SURVIVES a rejection — that is what makes the next six digits
    read as a code rather than a menu tap. The attempt budget itself is
    brain-api's and is deliberately not mirrored here, so this test asserts the
    retry is POSSIBLE, never how many remain.
    """
    tenant = await _seed_tenant(db)
    await _ready_for_code(db, tenant)

    await _bm_turn(tenant, "000000")

    assert calls.verified == ["000000"]
    assert (await _outbound(db, tenant))[-1] == CODE_INVALID_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL_CODE

    await _bm_turn(tenant, "123456")

    assert calls.verified == ["000000", "123456"]
    assert (await _outbound(db, tenant))[-1] == CODE_ACCEPTED_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.IDLE


async def test_a_dead_end_says_the_appointment_stands_and_frees_the_conversation(
    db, monkeypatch
) -> None:
    """NOT_PENDING / NO_EMAIL / UNAVAILABLE: nothing the patient can act on.

    The state is dropped rather than held, because holding it would trap a
    patient in a prompt no answer can satisfy.
    """

    async def _gone(tenant_id, external_id, code):
        return VerifyResult(VerifyOutcome.UNAVAILABLE)

    monkeypatch.setattr(workers_ns, "verify_code", _gone)
    tenant = await _seed_tenant(db)
    await _ready_for_code(db, tenant)
    # The booking this sentence reassures about. It used to be implied by the
    # state alone; since the code gate it has to EXIST (live test, 2026-10-05).
    await _booked(db, tenant, await _patient(db, tenant))

    await _bm_turn(tenant, "123456")

    assert (await _outbound(db, tenant))[-1] == CODE_GIVE_UP_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.IDLE


async def test_a_dead_end_without_a_booking_never_claims_one(db, monkeypatch) -> None:
    """Live test, 2026-10-05: the gate's code wait has NO appointment behind it.

    Since `b0c43a9` a Portal slot is only held until the code is verified, so
    a dead end there must say the slot was not confirmed - never "sua consulta
    continua marcada" - and point the patient back to choosing one.
    """

    async def _gone(tenant_id, external_id, code):
        return VerifyResult(VerifyOutcome.UNAVAILABLE)

    monkeypatch.setattr(workers_ns, "verify_code", _gone)
    tenant = await _seed_tenant(db)
    await _ready_for_code(db, tenant)

    await _bm_turn(tenant, "123456")

    last = (await _outbound(db, tenant))[-1]
    assert last == CODE_GIVE_UP_UNCONFIRMED_MESSAGE
    assert "continua marcada" not in last
    assert await _flow_state(db, tenant) == FlowState.IDLE


async def test_saying_something_else_leaves_the_code_state_immediately(db, calls) -> None:
    """The second, non-clock exit: the account is an offer, not a gate.

    A patient who wants to ask something after booking must not have to answer
    the code prompt first. Nothing is verified, no code message is re-sent, and
    the turn routes normally.
    """
    tenant = await _seed_tenant(db)
    await _ready_for_code(db, tenant)
    before = await _outbound(db, tenant)

    await _bm_turn(tenant, "quero remarcar")

    assert calls.verified == []
    after = await _outbound(db, tenant)
    assert CODE_INVALID_MESSAGE not in after[len(before) :]
    assert _code_notice_row() not in after[len(before) :]
    assert await _flow_state(db, tenant) != FlowState.AWAITING_EMAIL_CODE


# --------------------------------------------------------------------------
# 6. The time-bounded exits (conversation-flow-state's invariant)
# --------------------------------------------------------------------------


@pytest.mark.parametrize("state", [FlowState.AWAITING_EMAIL, FlowState.AWAITING_EMAIL_CODE])
def test_both_new_states_expire_on_silence_alone(state) -> None:
    """CHECKLIST: each state has an exit that needs neither patient nor agent.

    `Conversation` is one row per (tenant, patient) forever, so a state nobody
    clears is permanent, not merely long-lived — the failure the LLM floor was
    added to close. Asserted directly on the floor function so the clock is an
    argument rather than something to freeze.
    """
    conversation = SimpleNamespace(flow_state=state)
    tenant = SimpleNamespace(initial_flows={})

    fresh = datetime.now(UTC) - timedelta(minutes=5)
    assert tasks._expire_stale_pending_identity_state(conversation, tenant, fresh) is False
    assert conversation.flow_state == state

    stale = datetime.now(UTC) - timedelta(hours=3)
    assert tasks._expire_stale_pending_identity_state(conversation, tenant, stale) is True
    assert conversation.flow_state == FlowState.IDLE


@pytest.mark.parametrize("state", [FlowState.IDLE, FlowState.LLM, FlowState.SERVICE_CATALOG])
def test_the_floor_touches_nothing_it_does_not_own(state) -> None:
    """`FlowState.LLM` has its OWN floor with its own budget; this one must not race it."""
    conversation = SimpleNamespace(flow_state=state)
    tenant = SimpleNamespace(initial_flows={})
    stale = datetime.now(UTC) - timedelta(days=7)

    assert tasks._expire_stale_pending_identity_state(conversation, tenant, stale) is False
    assert conversation.flow_state == state


async def test_an_abandoned_email_step_offers_a_bounded_resume(db) -> None:
    """After the budget, exit the state and ask explicitly before re-entering."""
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL

    # Age every message in the conversation: `last_activity_at` is
    # max(Message.created_at), read before this turn's inbound is written.
    async with db() as session:
        async with session.begin():
            for message in (await session.scalars(select(Message))).all():
                message.created_at = datetime.now(UTC) - timedelta(hours=5)

    await _bm_turn(tenant, "oi de novo")

    offer = (await _outbound(db, tenant))[-1]
    assert "última conversa" in offer
    assert "✅ Sim" in offer and "❌ Não" in offer
    assert await _flow_state(db, tenant) == FlowState.IDLE

    await _bm_turn(tenant, "Sim")

    assert (await _outbound(db, tenant))[-1] == EMAIL_REQUEST_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL


async def test_an_abandoned_code_step_can_stop_without_touching_the_booking(db) -> None:
    """The post-booking wait expires, offers Sim/Não, and a No keeps the visit."""
    tenant = await _seed_tenant(db)
    await _ready_for_code(db, tenant)
    patient = await _patient(db, tenant)
    appointment = await _booked(db, tenant, patient)

    async with db() as session:
        async with session.begin():
            for message in (await session.scalars(select(Message))).all():
                message.created_at = datetime.now(UTC) - timedelta(hours=5)

    await _bm_turn(tenant, "voltei")

    offer = (await _outbound(db, tenant))[-1]
    assert "consulta continua marcada" in offer
    assert await _flow_state(db, tenant) == FlowState.IDLE

    await _bm_turn(tenant, "Não")

    assert (await _outbound(db, tenant))[-1] == CODE_GIVE_UP_MESSAGE
    async with db() as session:
        assert await session.get(Appointment, appointment.id) is not None


async def test_an_abandoned_code_step_without_a_booking_says_it_was_not_confirmed(db) -> None:
    """The same expiry with nothing booked: the offer and the "Não" tell the truth.

    Live test, 2026-10-05: a Portal patient whose slot was only HELD (the code
    gate) came back to "Sua consulta continua marcada." - there was none.
    """
    tenant = await _seed_tenant(db)
    await _ready_for_code(db, tenant)
    await _age_conversation(db, hours=5)

    await _bm_turn(tenant, "voltei")

    offer = (await _outbound(db, tenant))[-1]
    assert "continua marcada" not in offer
    assert "não chegou a ser confirmado" in offer
    assert "última conversa" in offer
    assert await _flow_state(db, tenant) == FlowState.IDLE

    await _bm_turn(tenant, "Não")

    assert (await _outbound(db, tenant))[-1] == CODE_GIVE_UP_UNCONFIRMED_MESSAGE


async def test_resuming_a_code_wait_without_a_booking_does_not_confirm_one(db, calls) -> None:
    """"Sim" re-sends the code card - without "Sua consulta já está confirmada!".

    The card that follows the honest offer above must not contradict it: with
    no appointment and no live hold, the code only activates the account.
    """
    tenant = await _seed_tenant(db)
    await _ready_for_code(db, tenant)
    await _age_conversation(db, hours=5)
    await _bm_turn(tenant, "voltei")

    await _bm_turn(tenant, "Sim")

    card = (await _outbound(db, tenant))[-1]
    assert "já está confirmada" not in card
    assert "ativar a sua conta" in card
    assert EMAIL_MASKED in card
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL_CODE


async def _age_conversation(db, hours: int) -> None:
    """Push every message `hours` into the past: `last_activity_at` is
    max(Message.created_at), read before the next inbound is written."""
    async with db() as session:
        async with session.begin():
            for message in (await session.scalars(select(Message))).all():
                message.created_at = datetime.now(UTC) - timedelta(hours=hours)


async def test_a_returning_portal_patient_gets_the_resume_offer_on_the_portal(db) -> None:
    """The generic "quer continuar?" leaves by Brain-Message, not by WhatsApp.

    Live test, 2026-10-05: a Portal patient back after 6h of silence with a
    resumable state (LLM here) never saw the question - `_reactivation_offer`
    built its reply on the `_ReplyContext` default channel and `_reply_sender`
    handed it to the WhatsApp client. The WhatsApp client is replaced by a
    recorder so the old behaviour fails here instead of reaching Meta.
    """
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)
    await _bm_turn(tenant, NAME)
    await _bm_turn(tenant, CONSENT_BUTTON_LABEL)
    async with db() as session:
        async with session.begin():
            conversation = await session.scalar(
                select(Conversation).where(Conversation.tenant_id == tenant.id)
            )
            conversation.flow_state = FlowState.LLM
    await _age_conversation(db, hours=7)

    whatsapp_sends: list[str] = []

    class _WhatsAppRecorder:
        persists_outbound = False

        async def send_text_message(self, to, body):
            whatsapp_sends.append(body)
            return {}

        async def send_buttons(self, to, body, buttons):
            whatsapp_sends.append(body)
            return {}

    original = tasks._tenant_client
    workers_ns._tenant_client = lambda tenant_, waba_token: _WhatsAppRecorder()
    try:
        reply = await _bm_turn(tenant, "oi de novo")
    finally:
        workers_ns._tenant_client = original

    assert reply is not None and reply.channel == CHANNEL_BRAIN_MESSAGE
    assert whatsapp_sends == []
    offer = (await _outbound(db, tenant))[-1]
    assert "última conversa" in offer
    assert "✅ Sim" in offer and "❌ Não" in offer


# --------------------------------------------------------------------------
# 7. The post-booking hook, and the PreCheck handoff beside it
# --------------------------------------------------------------------------


async def _booked(db, tenant: Tenant, patient: Patient) -> Appointment:
    async with db() as session:
        appointment = Appointment(
            id=uuid4(),
            tenant_id=tenant.id,
            patient_id=patient.id,
            start_at=datetime.now(UTC) + timedelta(days=1),
            end_at=datetime.now(UTC) + timedelta(days=1, minutes=30),
            appointment_type="Consulta",
            # NOT NULL on this table: an appointment exists because it is on a
            # calendar. Synthetic here — nothing in these tests reads it.
            google_event_id=f"gcal-{uuid4().hex[:12]}",
        )
        session.add(appointment)
        await session.commit()
        await session.refresh(appointment)
        return appointment


def _ctx(tenant, patient, appointment) -> PostBookingContext:
    return PostBookingContext(
        tenant=tenant,
        patient=patient,
        appointment=appointment,
        waba_token=None,
        source="flow",
    )


async def test_a_booking_by_an_unverified_visitor_gets_the_code_notice(db, calls) -> None:
    """CHECKLIST: appointment committed with no proven address -> the code notice.

    And the conversation ENTERS the state in the same breath, so the next six
    digits the patient types are read as a code.
    """
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)
    await _bm_turn(tenant, NAME)
    patient = await _patient(db, tenant)
    appointment = await _booked(db, tenant, patient)

    await plugin._post_booking(_ctx(tenant, patient, appointment))

    assert calls.code_requests == [EXTERNAL_ID]
    assert (await _outbound(db, tenant))[-1] == _code_notice_row()
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL_CODE


async def test_the_code_notice_is_sent_at_most_once_per_appointment(db, calls) -> None:
    """An arq retry of run_post_booking_hooks must not mail a second code."""
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)
    await _bm_turn(tenant, NAME)
    patient = await _patient(db, tenant)
    appointment = await _booked(db, tenant, patient)
    ctx = _ctx(tenant, patient, appointment)

    await plugin._post_booking(ctx)
    await plugin._post_booking(ctx)

    assert calls.code_requests == [EXTERNAL_ID]
    assert (await _outbound(db, tenant)).count(_code_notice_row()) == 1


@pytest.mark.parametrize(
    "outcome",
    [
        RequestCodeOutcome.NOT_PENDING,
        RequestCodeOutcome.NO_EMAIL,
        RequestCodeOutcome.UNAVAILABLE,
    ],
)
async def test_no_code_no_message_and_the_claim_goes_back(db, monkeypatch, outcome) -> None:
    """Silence is the failure mode: never promise a code that was not mailed.

    The ledger row is RELEASED so an arq retry gets a real second chance —
    asserted directly, because a held claim would turn one bad minute into a
    permanently missing account.
    """

    async def _no(tenant_id, external_id):
        return RequestCodeResult(outcome)

    monkeypatch.setattr(plugin, "request_code", _no)
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)
    await _bm_turn(tenant, NAME)
    patient = await _patient(db, tenant)
    appointment = await _booked(db, tenant, patient)

    await plugin._post_booking(_ctx(tenant, patient, appointment))

    assert _code_notice_row() not in await _outbound(db, tenant)
    assert await _flow_state(db, tenant) != FlowState.AWAITING_EMAIL_CODE
    async with db() as session:
        held = await session.scalar(
            select(ProcessedEvent.id).where(
                ProcessedEvent.event_id == f"pending_identity:{appointment.id}"
            )
        )
    assert held is None, "the claim was kept although nothing was sent"


async def test_a_whatsapp_booking_never_reaches_the_identity_leg(db, calls) -> None:
    """CHECKLIST (WhatsApp non-regression, post-booking half).

    The guard is the first statement in the hook, so a WhatsApp booking cannot
    cost a network call, a ledger row or a message.
    """
    tenant = await _seed_tenant(db)
    reply = await tasks._persist_inbound_message(
        phone_number_id=tenant.phone_number_id,
        wa_id=WA_ID,
        patient_name="Maria",
        wam_id="wamid.booking.wa",
        body="oi",
    )
    assert reply is not None
    patient = await _patient(db, tenant, channel=CHANNEL_WHATSAPP)
    appointment = await _booked(db, tenant, patient)

    await plugin._post_booking(_ctx(tenant, patient, appointment))

    assert calls.code_requests == []
    async with db() as session:
        held = await session.scalar(
            select(ProcessedEvent.id).where(
                ProcessedEvent.event_id == f"pending_identity:{appointment.id}"
            )
        )
    assert held is None


async def test_the_precheck_handoff_still_fires_exactly_as_before(db, calls, monkeypatch) -> None:
    """CHECKLIST: feat36-40 is untouched on WhatsApp, and TASK-003 added a second door.

    Both hooks are run against the same committed appointment, twice, once per
    channel. What the two channels share is the ledger and the SEED call; what
    they must never share is the delivery:

      * WhatsApp: named to brain-api by `phone_number`, invited with a `wa.me`
        deep link through `WhatsAppClient` — byte for byte what feat36-40
        shipped;
      * Portal: named by `external_id` (and NEVER by a phone), invited inside
        the conversation, with no `wa.me` anywhere in the transcript.

    Before TASK-003 the Portal half of this test asserted silence, because the
    hook skipped on `no_patient_phone`. That skip is the thing this task
    removed, so the assertion now pins the pair of branches instead of the
    absence of one.
    """
    handoffs: list[tuple[str | None, str | None]] = []
    sent_wa: list[str] = []

    async def _handoff(tenant_id, phone=None, *, external_id=None, **kwargs):
        handoffs.append((phone, external_id))
        return SimpleNamespace(outcome=precheck_handoff.HandoffOutcome.SEEDED)

    class _Client:
        @classmethod
        def for_tenant(cls, tenant_, token):
            return cls()

        async def send_text_message(self, to, body):
            sent_wa.append(body)
            return {}

    monkeypatch.setattr(precheck_handoff, "async_session_factory", db)
    monkeypatch.setattr(precheck_handoff, "request_precheck_handoff", _handoff)
    monkeypatch.setattr(precheck_handoff, "WhatsAppClient", _Client)
    monkeypatch.setattr(
        precheck_handoff,
        "get_settings",
        lambda: Settings(PRECHECK_WHATSAPP_NUMBER="5511900000000"),
    )

    tenant = await _seed_tenant(db)

    # --- WhatsApp booking: PreCheck speaks, the identity hook is silent ---
    wa_reply = await tasks._persist_inbound_message(
        phone_number_id=tenant.phone_number_id,
        wa_id=WA_ID,
        patient_name="Maria",
        wam_id="wamid.pair.wa",
        body="oi",
    )
    assert wa_reply is not None
    wa_patient = await _patient(db, tenant, channel=CHANNEL_WHATSAPP)
    wa_appointment = await _booked(db, tenant, wa_patient)
    wa_ctx = _ctx(tenant, wa_patient, wa_appointment)

    await plugin._post_booking(wa_ctx)
    await precheck_handoff._post_booking(wa_ctx)

    assert handoffs == [(WA_ID, None)], "the PreCheck handoff stopped firing on WhatsApp"
    assert len(sent_wa) == 1
    assert "wa.me/" in sent_wa[0]
    assert calls.code_requests == []

    # --- Brain-Message booking: the identity hook speaks, PreCheck is silent ---
    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)
    await _bm_turn(tenant, NAME)
    bm_patient = await _patient(db, tenant)
    bm_appointment = await _booked(db, tenant, bm_patient)
    bm_ctx = _ctx(tenant, bm_patient, bm_appointment)

    await plugin._post_booking(bm_ctx)
    await precheck_handoff._post_booking(bm_ctx)

    assert calls.code_requests == [EXTERNAL_ID]
    portal_rows = await _outbound(db, tenant)
    assert _code_notice_row() in portal_rows
    assert handoffs == [
        (WA_ID, None),
        (None, EXTERNAL_ID),
    ], "the Portal hand-off must name the visitor by external_id, never by a phone"
    assert len(sent_wa) == 1, "a Portal patient must never be sent to over WhatsApp"
    assert not any("wa.me/" in row for row in portal_rows), (
        "a wa.me link reached a patient who has no WhatsApp"
    )


async def test_a_portal_booking_records_no_phone_number(db, calls) -> None:
    """The Portal's `patient_ref` is an id, not a phone, and is not stored as one.

    `Appointment.phone` exists so a later cancel or reschedule can still reach
    the patient on WhatsApp (models/appointment.py).  The channel-neutral send
    handle `patient_wa` is a different thing: on Brain-Message it falls back to
    `patient_ref`, a 36-character UUID that does not fit this VARCHAR(32)
    column.  Writing it there made Postgres reject the INSERT and roll the
    whole transaction back - flow state AND appointment - after the Google
    Calendar event had already been created, so the clinic kept an orphaned
    event and the patient was told only that the agenda was unavailable.

    The assertion is on the VALUE rather than on the write succeeding: SQLite
    does not enforce the column width, so a "did it insert?" test passes here
    and still fails in production.  The agent path already resolves it this
    way (ai/tools.py::_persist_appointment).
    """
    assert len(EXTERNAL_ID) > Appointment.__table__.c.phone.type.length

    tenant = await _seed_tenant(db)
    reply = await _bm_turn(tenant, "oi")
    assert reply is not None and reply.conversation_id is not None

    start = datetime.now(UTC) + timedelta(days=7)
    result = FlowRouterResult(
        action="reply",
        bubbles=[TextBubble(body="Pronto! Seu agendamento está confirmado. ✅")],
        flow_state=FlowState.IDLE,
        appointment={
            "google_event_id": "evt-portal-1",
            "google_event_link": None,
            "appointment_type": "Consulta",
            "start_at": start,
            "end_at": start + timedelta(minutes=30),
        },
    )

    handled = await tasks._apply_flow_result(
        reply, result, reply.patient_ref, redis=None, tenant=tenant
    )

    assert handled is True
    async with db() as session:
        appointment = await session.scalar(
            select(Appointment).where(Appointment.tenant_id == tenant.id)
        )
    assert appointment is not None, "the booking was rolled back instead of persisted"
    assert appointment.phone is None


# --------------------------------------------------------------------------
# 9. The code notice as a CARD: the masked inbox and the three exits (TASK-003)
# --------------------------------------------------------------------------


async def _bm_tap(tenant: Tenant, title: str, reply_id: str, external_id: str = EXTERNAL_ID):
    """One TAP on the Portal, through the real validation the channel applies.

    Goes in as a title plus a raw id, exactly as the switchboard relays a tap
    from the patient's browser, so `_validated_brain_message_reply_id` gets to
    refuse an id this conversation never offered — which is the property half
    of these tests turn on.
    """
    reply = await tasks._persist_brain_message_inbound(
        tenant_id=tenant.id,
        external_id=external_id,
        text=title,
        interactive_reply_id=reply_id,
    )
    if reply is not None:
        await tasks._send_bot_reply(reply, redis=None)
    return reply


async def _last_card(db, tenant: Tenant) -> dict | None:
    """The `Message.interactive` of the newest outbound row, as stored."""
    async with db() as session:
        rows = (
            await session.scalars(
                select(Message)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Conversation.tenant_id == tenant.id,
                    Message.direction == MessageDirection.OUTBOUND,
                )
                .order_by(Message.created_at, text("messages.rowid"))
            )
        ).all()
    return rows[-1].interactive if rows else None


async def _card_state(db, tenant: Tenant):
    """A Portal conversation parked on a REAL code-notice card.

    Built through the plugin rather than by writing `flow_state` by hand
    (`_ready_for_code`), because these tests are about the card: the ids have
    to be on a recorded `Message.interactive` or no tap can be honoured.
    """
    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)
    await _bm_turn(tenant, NAME)
    await _bm_turn(tenant, CONSENT_BUTTON_LABEL)
    patient = await _patient(db, tenant)
    appointment = await _booked(db, tenant, patient)
    await plugin._post_booking(_ctx(tenant, patient, appointment))
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL_CODE
    return patient, appointment


def test_the_three_button_titles_fit_the_reply_button_cap() -> None:
    """20 code units is the cap `interactive_buttons_record` applies.

    Pinned because two of the three titles carry a variation selector and one
    is an astral emoji, so their cost is not their glyph count: a title over
    the cap is silently CUT, and a cut label is what a patient reads.
    """
    from secretaria.core.whatsapp_limits import MAX_BUTTON_LABEL_CHARS

    assert [action for action, _ in CODE_NOTICE_BUTTONS] == [
        IDENTITY_CHANGE_EMAIL_ACTION,
        IDENTITY_RESEND_ACTION,
        IDENTITY_MISSING_CODE_ACTION,
    ]
    for _action, title in CODE_NOTICE_BUTTONS:
        assert len(title) <= MAX_BUTTON_LABEL_CHARS, title


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("m***a@exemplo.com", "m***a@exemplo.com"),
        ("  m***a@exemplo.com ", "m***a@exemplo.com"),
        ("a***@exemplo.com", "a***@exemplo.com"),
        # Everything below is REFUSED, and the first row is the one that
        # matters: an unmasked address must never reach a transcript, whoever
        # sent it.
        ("maria@exemplo.com", None),
        ("m***a exemplo.com", None),
        ("m***a@", None),
        ("***", None),
        ("", None),
        (None, None),
    ],
)
def test_only_a_visibly_masked_address_is_allowed_into_the_copy(raw, expected) -> None:
    assert masked_email_or_none(raw) == expected


def test_the_body_names_the_mask_and_degrades_without_one() -> None:
    """No mask must never become an invented address, or an empty slot."""
    assert EMAIL_MASKED in code_notice_body(EMAIL_MASKED)
    assert EMAIL not in code_notice_body(EMAIL_MASKED)
    assert code_notice_body(None) == CODE_NOTICE_MESSAGE
    # A brain-api bug that sent the raw address falls back too, rather than
    # printing it.
    assert code_notice_body(EMAIL) == CODE_NOTICE_MESSAGE


async def test_request_code_reads_the_optional_mask_off_the_200(monkeypatch) -> None:
    """Additive field, additive behaviour: absent is SENT without a mask."""
    bodies = [
        {"status": "sent", "email_masked": EMAIL_MASKED},
        {"status": "sent"},
        {"status": "sent", "email_masked": EMAIL},
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bodies.pop(0))

    real_client = httpx.AsyncClient
    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        pending_service,
        "get_settings",
        lambda: Settings(
            BRAIN_API_BASE_URL="https://brain-api.test",
            INTERNAL_API_KEY="contract-key",
        ),
    )
    monkeypatch.setattr(
        pending_service.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=transport, **kwargs),
    )
    tenant_id = uuid4()

    masked = await pending_service.request_code(tenant_id, EXTERNAL_ID)
    plain = await pending_service.request_code(tenant_id, EXTERNAL_ID)
    leaky = await pending_service.request_code(tenant_id, EXTERNAL_ID)

    assert masked.outcome is RequestCodeOutcome.SENT
    assert masked.email_masked == EMAIL_MASKED
    assert plain.outcome is RequestCodeOutcome.SENT and plain.email_masked is None
    # The code WAS mailed; only the cosmetic half was unusable.
    assert leaky.outcome is RequestCodeOutcome.SENT and leaky.email_masked is None


async def test_the_code_notice_is_a_card_with_three_ids_and_the_mask(db) -> None:
    """CHECKLIST (§3 + §4): the body names the masked inbox, the card has 3 buttons."""
    tenant = await _seed_tenant(db)

    await _card_state(db, tenant)

    card = await _last_card(db, tenant)
    assert card is not None, "the code notice went out as plain text"
    assert card["kind"] == "buttons"
    assert EMAIL_MASKED in card["body"]
    assert EMAIL not in card["body"]
    assert [option["id"] for option in card["options"]] == [
        IDENTITY_CHANGE_EMAIL_ACTION,
        IDENTITY_RESEND_ACTION,
        IDENTITY_MISSING_CODE_ACTION,
    ]
    assert [option["title"] for option in card["options"]] == [
        title for _, title in CODE_NOTICE_BUTTONS
    ]
    # And the raw address is nowhere in the transcript, card or not.
    assert not any(EMAIL in row for row in await _outbound(db, tenant))


async def test_resend_asks_for_a_new_code_and_re_emits_the_same_card(db, calls) -> None:
    """CHECKLIST (§4): `identity_resend` -> request_code again, same card."""
    tenant = await _seed_tenant(db)
    await _card_state(db, tenant)
    assert calls.code_requests == [EXTERNAL_ID]

    await _bm_tap(tenant, "Reenviar codigo", IDENTITY_RESEND_ACTION)

    assert calls.code_requests == [EXTERNAL_ID, EXTERNAL_ID]
    assert (await _outbound(db, tenant))[-1] == _code_notice_row()
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL_CODE
    card = await _last_card(db, tenant)
    assert card is not None and EMAIL_MASKED in card["body"]


async def test_a_resend_that_cannot_be_mailed_frees_the_conversation(db, monkeypatch) -> None:
    """Never park a patient on a prompt for a code that was not sent."""
    tenant = await _seed_tenant(db)
    await _card_state(db, tenant)

    async def _no(tenant_id, external_id):
        return RequestCodeResult(RequestCodeOutcome.UNAVAILABLE)

    monkeypatch.setattr(workers_ns, "request_code", _no)

    await _bm_tap(tenant, "Reenviar codigo", IDENTITY_RESEND_ACTION)

    assert (await _outbound(db, tenant))[-1] == CODE_GIVE_UP_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.IDLE


@pytest.mark.parametrize("action", [IDENTITY_RESEND_ACTION, IDENTITY_MISSING_CODE_ACTION, None])
@pytest.mark.parametrize("pre_consent", [False, True])
async def test_expired_address_is_requested_again_on_explicit_resume(
    db, calls, monkeypatch, action, pre_consent
) -> None:
    tenant = await _seed_tenant(db)
    if pre_consent:
        async def _known(tenant_id, external_id, email):
            calls.claimed.append(email)
            return ClaimResult(ClaimOutcome.CLAIMED, account_exists=True)

        monkeypatch.setattr(workers_ns, "claim_email", _known)
        await _bm_turn(tenant, "oi")
        await _bm_turn(tenant, EMAIL)
    else:
        await _card_state(db, tenant)

    async def _expired(tenant_id, external_id):
        return RequestCodeResult(RequestCodeOutcome.NO_EMAIL)

    with monkeypatch.context() as expired:
        expired.setattr(workers_ns, "request_code", _expired)
        if action is None:
            await _age_conversation(db, hours=5)
            await _bm_turn(tenant, "voltei")
            await _bm_turn(tenant, "Sim")
        else:
            await _bm_tap(tenant, dict(CODE_NOTICE_BUTTONS)[action], action)

    assert (await _outbound(db, tenant))[-1] == EMAIL_REQUEST_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL
    assert calls.cancelled == [EXTERNAL_ID]
    requests = list(calls.code_requests)
    await _bm_turn(tenant, "outro@exemplo.com")
    assert calls.claimed[-1] == "outro@exemplo.com"
    assert calls.code_requests == [*requests, EXTERNAL_ID]
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL_CODE
    await _bm_turn(tenant, "123456")
    assert calls.verified == ["123456"]
    assert await _flow_state(db, tenant) != FlowState.AWAITING_EMAIL_CODE


async def test_change_email_goes_back_to_the_address_question(db, calls) -> None:
    """CHECKLIST (§4): `identity_change_email` -> AWAITING_EMAIL + the ask.

    And the next valid address is CLAIMED, which is the half that makes the
    button worth having: a typo is recoverable inside the same visit.

    Regression (owner, 2026-09-25, reported live): the OLD address's code
    wait must be cancelled on brain-api too, or the Portal composer keeps
    reading `otp_sent` and locks the field to 6 digits while this very
    message is asking for an e-mail.
    """
    tenant = await _seed_tenant(db)
    await _card_state(db, tenant)
    claimed_before = list(calls.claimed)

    await _bm_tap(tenant, "Mudar e-mail", IDENTITY_CHANGE_EMAIL_ACTION)

    assert (await _outbound(db, tenant))[-1] == EMAIL_REQUEST_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL
    assert calls.cancelled == [EXTERNAL_ID]
    assert calls.verified == []

    await _bm_turn(tenant, "outra@exemplo.com")

    assert calls.claimed == [*claimed_before, "outra@exemplo.com"]


async def test_back_leaves_for_the_menu_without_touching_the_appointment(db, calls) -> None:
    """CHECKLIST (§4): `identity_back` -> IDLE/MENU and the menu is shown."""
    tenant = await _seed_tenant(db)
    _patient_row, appointment = await _card_state(db, tenant)
    from secretaria.services.channel_sender import BrainMessageSender

    async with db() as session:
        conversation_id = await session.scalar(
            select(Conversation.id).where(Conversation.tenant_id == tenant.id)
        )
    await BrainMessageSender(
        conversation_id=conversation_id, session_factory=db
    ).send_buttons(EXTERNAL_ID, "Código", [(IDENTITY_BACK_ACTION, "Voltar")])
    before = await _outbound(db, tenant)

    await _bm_tap(tenant, "Voltar", IDENTITY_BACK_ACTION)

    after = await _outbound(db, tenant)
    assert len(after) > len(before), "no menu was sent"
    assert await _flow_state(db, tenant) in (FlowState.IDLE, FlowState.MENU)
    assert calls.verified == []
    async with db() as session:
        still_there = await session.get(Appointment, appointment.id)
    assert still_there is not None, "leaving the code prompt cancelled the appointment"


async def test_typing_the_code_still_works_with_the_card_on_screen(db, calls) -> None:
    """Non-regression: the buttons are an addition, not a replacement."""
    tenant = await _seed_tenant(db)
    await _card_state(db, tenant)

    await _bm_turn(tenant, "123456")

    assert calls.verified == ["123456"]
    assert (await _outbound(db, tenant))[-1] == CODE_ACCEPTED_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.IDLE
    # The redaction survived the card: the code is not in the transcript.
    assert "123456" not in await _inbound(db, tenant)


async def test_a_forged_card_id_is_ignored_and_routed_as_text(db, calls) -> None:
    """The tap id is the patient's browser's word for it, not Meta's.

    A conversation that never showed the card cannot be driven by its ids —
    `_validated_brain_message_reply_id` drops them, and the turn falls through
    to the ordinary text routing.
    """
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")
    await _bm_turn(tenant, EMAIL)
    await _bm_turn(tenant, NAME)
    await _bm_turn(tenant, CONSENT_BUTTON_LABEL)
    before = len(calls.code_requests)

    await _bm_tap(tenant, "Reenviar codigo", IDENTITY_RESEND_ACTION)

    assert len(calls.code_requests) == before, "a forged id reached the identity leg"


async def test_whatsapp_never_sees_a_code_card(db, calls) -> None:
    """CHECKLIST (WhatsApp non-regression): the whole card leg is Portal-only.

    A WhatsApp conversation cannot even enter `AWAITING_EMAIL_CODE` — the gate
    is inside a channel check — so forcing the state and then tapping must
    change nothing on the identity leg.
    """
    tenant = await _seed_tenant(db)
    await tasks._persist_inbound_message(
        phone_number_id=tenant.phone_number_id,
        wa_id=WA_ID,
        patient_name="Maria",
        wam_id="wamid.card.1",
        body="oi",
    )
    async with db() as session:
        async with session.begin():
            conversation = await session.scalar(
                select(Conversation).where(Conversation.tenant_id == tenant.id)
            )
            conversation.flow_state = FlowState.AWAITING_EMAIL_CODE

    await tasks._persist_inbound_message(
        phone_number_id=tenant.phone_number_id,
        wa_id=WA_ID,
        patient_name="Maria",
        wam_id="wamid.card.2",
        body="Reenviar codigo",
    )

    assert calls.code_requests == []
    assert calls.probed == []
    assert calls.verified == []


async def test_missing_code_help_pause_and_what_the_clinic_reads(db, calls, monkeypatch):
    """The real wire, worker and model prompt: the clinic reads the address, the model does not."""
    from fakeredis.aioredis import FakeRedis
    from fastapi import FastAPI
    from langchain_core.messages import AIMessage
    from structlog.testing import capture_logs

    from secretaria.ai import graph
    from secretaria.api.internal import require_internal_api_key, router
    from secretaria.core.database import get_session
    from secretaria.services.portal_otp import OtpConversation, help_body

    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")
    app = FastAPI()
    app.include_router(router)

    async def session_override():
        async with db() as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[require_internal_api_key] = lambda: None

    async with FakeRedis() as redis:
        jobs = []

        async def enqueue(name, *args, **kwargs):
            jobs.append((name, args, kwargs))

        redis.enqueue_job = enqueue
        app.state.arq_pool = redis
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            scope = {"tenant_id": str(tenant.id), "external_id": EXTERNAL_ID}

            async def turn(label, action=None):
                response = await client.post(
                    "/internal/brain-message/inbound",
                    json={**scope, "text": label, "interactive_reply_id": action},
                )
                assert response.status_code == 202
                if response.json() == {"status": "paused"}:
                    assert not jobs
                    return
                name, args, kwargs = jobs.pop()
                assert name == "process_brain_message_inbound"
                await tasks.process_brain_message_inbound({"redis": redis}, *args, **kwargs)

            async def get_thread():
                return await client.get(
                    f"/internal/brain-message/conversations/{EXTERNAL_ID}/messages",
                    params={"tenant_id": scope["tenant_id"]},
                )

            with capture_logs() as logs:
                await turn(EMAIL)
                await turn(NAME)
                await turn(CONSENT_BUTTON_LABEL)
                patient = await _patient(db, tenant)
                appointment = await _booked(db, tenant, patient)
                await plugin._post_booking(_ctx(tenant, patient, appointment))
                await turn("Não recebi o código", IDENTITY_MISSING_CODE_ACTION)
                assert calls.code_requests == [EXTERNAL_ID, EXTERNAL_ID]

                thread = await get_thread()
                last = next(
                    row for row in thread.json()["data"]
                    if row["interactive"] and row["interactive"]["body"].startswith("📧 Confirme")
                )
                assert last["interactive"]["body"] == help_body(EMAIL, sent=True)
                assert [item["id"] for item in last["interactive"]["options"]] == [
                    action for action, _ in CODE_NOTICE_BUTTONS
                ]

                async with db() as session:
                    conversation_id = await session.scalar(
                        select(Conversation.id).where(Conversation.tenant_id == tenant.id)
                    )
                    messages = (
                        await session.scalars(
                            select(Message).where(Message.conversation_id == conversation_id)
                        )
                    ).all()
                    assert patient.email == EMAIL
                    assert any(row.body == EMAIL for row in messages)
                    assert any(EMAIL_MASKED in (row.body or "") for row in messages)
                    saved_help = next(
                        row.body for row in messages if (row.body or "").startswith("📧 Confirme")
                    )
                    assert saved_help.startswith(help_body(EMAIL, sent=True))

                prompts = []

                class ModelDouble:
                    async def ainvoke(self, inputs):
                        history = inputs["messages"]
                        prompt = graph._prompt_with_today({"messages": history})
                        prompts.append([message.content for message in prompt])
                        return {"messages": [*history, AIMessage(content="Tudo certo.")]}

                monkeypatch.setattr(graph, "async_session_factory", db)
                monkeypatch.setattr(graph, "build_agent", lambda *_args, **_kwargs: ModelDouble())
                await graph.run_agent(
                    "Qual é o endereço da clínica?",
                    {"conversation_id": str(conversation_id)},
                    channel=CHANNEL_BRAIN_MESSAGE,
                )
                assert prompts and EMAIL not in repr(prompts)
                for _ in range(3):
                    await turn("Reenviar código", IDENTITY_RESEND_ACTION)
                assert len(calls.code_requests) == 4
                paused_thread = (await get_thread()).json()
                assert paused_thread["paused"] is True
                # Only the tap that opened the pause leaves its card usable. Counted, not read off
                # the last row: SQLite stamps whole seconds, so rows of one second tie.
                resends = [
                    row["interactive_reply_id"]
                    for row in paused_thread["data"]
                    if row["body"] == "Reenviar código"
                ]
                assert sorted(resends, key=str) == [None, *[IDENTITY_RESEND_ACTION] * 2]
                scope_check = await client.get("/internal/brain-message/otp-silence", params=scope)
                assert scope_check.json() == {"paused": True}
                second_clinic = await _seed_tenant(db, phone_number_id=None)
                assert (await client.get(
                    "/internal/brain-message/otp-silence",
                    params={**scope, "tenant_id": str(second_clinic.id)},
                )).json() == {"paused": False}
                previous = await _outbound(db, tenant)
                await turn("123456")
                await tasks.process_brain_message_inbound(
                    {"redis": redis}, str(tenant.id), EXTERNAL_ID, text="123456"
                )
                opening = await client.post("/internal/brain-message/open", json=scope)
                assert opening.status_code == 200 and opening.json()["status"] == "exists"
                assert not jobs
                upload = await client.post(
                    "/internal/brain-message/inbound",
                    data=scope,
                    files={"file": ("local.pdf", b"never saved", "application/pdf")},
                )
                assert upload.status_code == 202 and upload.json()["status"] == "paused"
                assert not jobs
                assert await _outbound(db, tenant) == previous
                assert calls.verified == []
                otp = OtpConversation(redis, tenant.id, EXTERNAL_ID)
                await redis.delete(otp.pause_key)
                assert (await get_thread()).json()["paused"] is False
                await turn("Reenviar código", IDENTITY_RESEND_ACTION)
                assert len(calls.code_requests) == 5
                assert (await get_thread()).json()["paused"] is False
                assert EMAIL not in repr(logs)


@pytest.mark.parametrize("transient_resend", [False, True])
async def test_three_mixed_failures_guide_and_verification_clears_the_wait(
    db, calls, monkeypatch, transient_resend
):
    from fakeredis.aioredis import FakeRedis

    from secretaria.services.portal_otp import (
        OtpAction,
        OtpConversation,
        help_body,
    )

    tenant = await _seed_tenant(db)
    await _card_state(db, tenant)
    if transient_resend:

        async def retry_later(tenant_id, external_id):
            calls.code_requests.append(external_id)
            return RequestCodeResult(RequestCodeOutcome.RETRYABLE)

        monkeypatch.setattr(workers_ns, "request_code", retry_later)
    async with FakeRedis() as redis:
        otp = OtpConversation(redis, tenant.id, EXTERNAL_ID)

        async def resend():
            await tasks.process_brain_message_inbound(
                {"redis": redis},
                str(tenant.id),
                EXTERNAL_ID,
                text="Reenviar código",
                interactive_reply_id=IDENTITY_RESEND_ACTION,
            )

        await _bm_turn(tenant, "222222", redis=redis)
        await resend()
        assert "cheque o spam" not in (await _last_card(db, tenant))["body"]
        assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL_CODE
        await _bm_turn(tenant, "333333", redis=redis)
        assert (await _last_card(db, tenant))["body"] == help_body(
            EMAIL, sent=not transient_resend
        )
        assert len(calls.code_requests) == 3

        await resend()
        await _bm_turn(tenant, "123456", redis=redis)
        assert (await _outbound(db, tenant))[-1] == CODE_ACCEPTED_MESSAGE
        assert await otp.record_failure() is OtpAction.ALLOW
        assert await otp.record_failure() is OtpAction.ALLOW
        assert await otp.record_failure() is OtpAction.SHOW_HELP


@pytest.mark.parametrize("mask", [EMAIL_MASKED, None])
async def test_help_without_the_address_on_the_record_still_guides(db, calls, monkeypatch, mask):
    from fakeredis.aioredis import FakeRedis

    from secretaria.services.portal_otp import help_body

    tenant = await _seed_tenant(db)
    await _card_state(db, tenant)
    async with db() as session, session.begin():
        await session.execute(
            sa_update(Patient).where(Patient.tenant_id == tenant.id).values(email=None)
        )

    async def resend(tenant_id, external_id):
        return RequestCodeResult(RequestCodeOutcome.SENT, email_masked=mask)

    monkeypatch.setattr(workers_ns, "request_code", resend)
    async with FakeRedis() as redis:
        await tasks.process_brain_message_inbound(
            {"redis": redis}, str(tenant.id), EXTERNAL_ID,
            text="Não recebi o código", interactive_reply_id=IDENTITY_MISSING_CODE_ACTION,
        )
    assert (await _last_card(db, tenant))["body"] == help_body(
        mask or "que você digitou", sent=True
    )


async def test_post_help_resends_without_mail_still_end_in_silence(db, calls, monkeypatch):
    from fakeredis.aioredis import FakeRedis

    from secretaria.services.portal_otp import OtpConversation

    tenant = await _seed_tenant(db)
    await _card_state(db, tenant)

    async def hit_cap(tenant_id, external_id):
        calls.code_requests.append(external_id)
        return RequestCodeResult(RequestCodeOutcome.UNAVAILABLE)

    monkeypatch.setattr(workers_ns, "request_code", hit_cap)
    async with FakeRedis() as redis:
        async def tap(action):
            await tasks.process_brain_message_inbound(
                {"redis": redis}, str(tenant.id), EXTERNAL_ID,
                text="Pedido de código", interactive_reply_id=action,
            )

        await tap(IDENTITY_MISSING_CODE_ACTION)
        assert "Mandamos" not in (await _last_card(db, tenant))["body"]
        await tap(IDENTITY_RESEND_ACTION)
        await tap(IDENTITY_RESEND_ACTION)
        before = await _outbound(db, tenant)
        await tap(IDENTITY_RESEND_ACTION)
        assert await OtpConversation(redis, tenant.id, EXTERNAL_ID).is_paused()
        assert await _outbound(db, tenant) == before
        assert len(calls.code_requests) == 4


async def test_help_copy_is_the_same_before_and_after_the_booking(db, calls, monkeypatch):
    from fakeredis.aioredis import FakeRedis

    known = await _seed_tenant(db)
    new = await _seed_tenant(db, phone_number_id=None)

    async def claim(tenant_id, external_id, address):
        return ClaimResult(ClaimOutcome.CLAIMED, account_exists=tenant_id == known.id)

    monkeypatch.setattr(workers_ns, "claim_email", claim)
    async with FakeRedis() as redis:
        await _bm_turn(known, "oi", redis=redis)
        await _bm_turn(known, EMAIL, redis=redis)
        assert "já está no nosso sistema" in (await _last_card(db, known))["body"]

        await _card_state(db, new)
        for tenant in (known, new):
            await tasks.process_brain_message_inbound(
                {"redis": redis}, str(tenant.id), EXTERNAL_ID,
                text="Não recebi o código", interactive_reply_id=IDENTITY_MISSING_CODE_ACTION,
            )
        assert (await _last_card(db, known)) == (await _last_card(db, new))


@pytest.mark.parametrize("resumed", [False, True])
async def test_a_known_account_past_the_code_limit_keeps_waiting(db, calls, monkeypatch, resumed):
    """TASK-130: brain-api's 429 is a wait, not a dead end - also before consent."""
    tenant = await _seed_tenant(db)

    async def known(tenant_id, external_id, email):
        return ClaimResult(ClaimOutcome.CLAIMED, account_exists=True)

    async def limited(tenant_id, external_id):
        return RequestCodeResult(RequestCodeOutcome.RETRYABLE)

    monkeypatch.setattr(workers_ns, "claim_email", known)
    await _bm_turn(tenant, "oi")
    with monkeypatch.context() as limit:
        if resumed:
            await _bm_turn(tenant, EMAIL)
            await _age_conversation(db, hours=5)
            await _bm_turn(tenant, "voltei")
            limit.setattr(workers_ns, "request_code", limited)
            await _bm_turn(tenant, "Sim")
        else:
            limit.setattr(workers_ns, "request_code", limited)
            await _bm_turn(tenant, EMAIL)
        assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL_CODE
        card = await _last_card(db, tenant)
        assert card["body"] == CODE_LATER_MESSAGE
        assert IDENTITY_RESEND_ACTION in [option["id"] for option in card["options"]]
    await _bm_tap(tenant, dict(CODE_NOTICE_BUTTONS)[IDENTITY_RESEND_ACTION], IDENTITY_RESEND_ACTION)
    await _bm_turn(tenant, "123456")
    assert calls.verified == ["123456"]
