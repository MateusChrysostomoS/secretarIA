"""TASK-112: the clinic registers a patient -> they are in the Chat, and the terms wait for them.

Owner, 2026-12-03. Two promises:

* a patient registered in "Nova consulta" shows up in the clinic's Chat at once, with nothing sent;
* the "✅ Concordo" is asked once per Portal ACCOUNT, of whoever never gave it: after the greeting
  and before anything with buttons, then straight on to what the patient's context calls for (the
  consultation the clinic booked). An account that already accepted anywhere is never asked again.

The harness is the one of tests/test_brain_message_open.py (real ASGI app, in-memory SQLite).
"""

import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import func, select

from secretaria.config import Settings
from secretaria.models import (
    Appointment,
    AppointmentStatus,
    ConsentEvent,
    Conversation,
    HandoverState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
)
from secretaria.models.conversation import FlowState
from secretaria.services import pending_identity
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.services.greeting_template import (
    CONSENT_ACCEPTED_MESSAGE,
    CONSENT_BUTTON_LABEL,
    CONSENT_RECORDED_MESSAGE,
    CONSENT_REMINDER_MESSAGE,
    LGPD_CONSENT_MESSAGE,
    render_greeting,
)
from secretaria.services.patient_context import resolve_patient_opening_state
from secretaria.services.patient_name import (
    NAME_CHANGE_BUTTON_LABEL,
    NAME_INVALID_MESSAGE,
    NAME_REQUEST_MESSAGE,
)
from secretaria.services.pending_identity import EMAIL_REQUEST_MESSAGE, IdentityState
from secretaria.workers import tasks
from secretaria.workers.portal import merge as merge_job
from tests._patching import workers_ns
from tests.test_brain_message_open import (  # noqa: F401 - fixtures
    EXTERNAL_ID,
    GOOD_KEY,
    _bodies,
    _claim_held,
    _consent_kinds,
    _conversation,
    _open,
    _patient,
    _say,
    _seed_tenant,
    _wire,
    api,
    db,
    state,
)

REGISTERED = "/internal/brain-message/registered-patients"


@pytest.fixture(autouse=True)
def accepted(monkeypatch: pytest.MonkeyPatch) -> list[tuple]:
    """Every acceptance handed to brain-api (`report_terms_acceptance`)."""
    calls: list[tuple] = []

    async def _report(tenant_id, external_id):
        calls.append((tenant_id, external_id))
        return True

    monkeypatch.setattr(workers_ns, "report_terms_acceptance", _report)
    return calls


async def _register(client, tenant, **changes):
    body = {
        "tenant_id": str(tenant.id),
        "external_id": EXTERNAL_ID,
        "name": "Maria Silva",
        "email": "maria@exemplo.com",
        **changes,
    }
    return await client.post(REGISTERED, headers={"X-Internal-Api-Key": GOOD_KEY}, json=body)


async def _book(db, tenant, start: datetime) -> None:  # noqa: F811
    """What "Nova consulta" leaves behind: a live consultation of the registered patient."""
    async with db() as session:
        patient = await session.scalar(select(Patient))
        conversation = await session.scalar(select(Conversation))
        session.add(
            Appointment(
                tenant_id=tenant.id,
                patient_id=patient.id,
                conversation_id=conversation.id,
                google_event_id=f"evt-{uuid4().hex[:8]}",
                appointment_type="Primeira Consulta",
                start_at=start,
                end_at=start + timedelta(minutes=30),
                status=AppointmentStatus.SCHEDULED,
            )
        )
        await session.commit()


async def _take_over(db, state_: HandoverState = HandoverState.HUMAN_ACTIVE) -> None:  # noqa: F811
    """A person of the clinic took the chat ("Assumir", or a message sent from the console)."""
    async with db() as session:
        conversation = await session.scalar(select(Conversation))
        conversation.handover_state = state_
        conversation.last_human_message_at = datetime.now(UTC)
        await session.commit()


async def _write(db, sender: MessageSender, body: str) -> None:  # noqa: F811
    direction = (
        MessageDirection.INBOUND if sender == MessageSender.PATIENT else MessageDirection.OUTBOUND
    )
    async with db() as session:
        conversation = await session.scalar(select(Conversation))
        session.add(
            Message(
                conversation_id=conversation.id, direction=direction, sender=sender, body=body
            )
        )
        await session.commit()


async def _enter(tenant, **kwargs) -> None:
    await tasks.process_brain_message_enter({"redis": None}, str(tenant.id), EXTERNAL_ID, **kwargs)


async def _sent(db, tenant) -> list[str]:  # noqa: F811
    return await _bodies(db, tenant, MessageDirection.OUTBOUND)


def _is_terms(body: str) -> bool:
    return body.startswith(LGPD_CONSENT_MESSAGE) and CONSENT_BUTTON_LABEL in body


# --- The Chat shows who was registered --------------------------------------------------------


async def test_a_registered_patient_gets_an_empty_conversation_and_nothing_is_said(
    api, db  # noqa: F811
) -> None:
    client, pool = api
    tenant = await _seed_tenant(db)

    for _ in range(2):  # the same patient looked up again changes nothing
        response = await _register(client, tenant)
        assert (response.status_code, response.json()) == (200, {"status": "ready"})

    patient, conversation = await _patient(db), await _conversation(db)
    assert (patient.channel, patient.external_id) == (CHANNEL_BRAIN_MESSAGE, EXTERNAL_ID)
    assert (patient.name, patient.email) == ("Maria Silva", "maria@exemplo.com")
    assert patient.lgpd_accepted is False
    assert conversation.patient_id == patient.id
    assert conversation.handover_state == HandoverState.BOT_ACTIVE
    assert await _consent_kinds(db) == ["first_contact_service"]
    async with db() as session:
        for model in (Patient, Conversation, ConsentEvent):
            assert await session.scalar(select(func.count()).select_from(model)) == 1
        assert await session.scalar(select(func.count()).select_from(Message)) == 0
    assert pool.jobs == []


async def test_registering_never_overwrites_what_the_patient_told_the_clinic(
    api, db  # noqa: F811
) -> None:
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant, name="Maria", email="dela@exemplo.com")

    await _register(client, tenant, name="Outro Nome", email="outro@exemplo.com")

    patient = await _patient(db)
    assert (patient.name, patient.email) == ("Maria", "dela@exemplo.com")


async def test_an_unknown_clinic_creates_nothing(api, db) -> None:  # noqa: F811
    client, _ = api
    tenant = await _seed_tenant(db)

    response = await _register(client, tenant, tenant_id=str(uuid4()))

    assert response.status_code == 404
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(Patient)) == 0


async def test_the_route_needs_the_key_and_the_exact_body(api, db) -> None:  # noqa: F811
    client, _ = api
    tenant = await _seed_tenant(db)
    body = {"tenant_id": str(tenant.id), "external_id": EXTERNAL_ID, "name": "M", "email": "m@x.co"}

    assert (await client.post(REGISTERED, json=body)).status_code == 401
    for broken in ({"external_id": "x" * 65}, {"external_id": ""}, {"name": ""}, {"text": "oi"}):
        assert (await _register(client, tenant, **broken)).status_code == 422, broken


# --- The terms are pending until somebody accepts ----------------------------------------------


async def test_the_first_entry_greets_while_it_holds_the_conversation_turn(
    api, db, state  # noqa: F811
) -> None:
    """TASK-130: the entry job holds the visit's turn lock (TASK-109). The greeting has to run
    inside it; queueing behind its own lock would retry forever and greet nobody."""
    from fakeredis.aioredis import FakeRedis

    client, _ = api
    state.answer = IdentityState.VERIFIED_TERMS_PENDING
    tenant = await _seed_tenant(db)
    assert (await _register(client, tenant)).status_code == 200

    async with FakeRedis() as redis:
        await tasks.process_brain_message_enter({"redis": redis}, str(tenant.id), EXTERNAL_ID)
        assert not [key for key in await redis.keys("*") if key.endswith(b":turn")]

    greeting, terms = await _sent(db, tenant)
    assert greeting == render_greeting(tenant.clinic_name, tenant.clinic_description)
    assert _is_terms(terms)


async def test_a_registered_patient_is_greeted_and_then_asked_for_the_terms(
    api, db, state  # noqa: F811
) -> None:
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING

    await _open(tenant, name=None)

    greeting, terms = await _sent(db, tenant)
    assert greeting == render_greeting(tenant.clinic_name, tenant.clinic_description)
    assert _is_terms(terms)
    patient = await _patient(db)
    assert patient.lgpd_accepted is False
    assert await _consent_kinds(db) == ["first_contact_service"]
    assert (await _conversation(db)).flow_state in (None, FlowState.IDLE)


async def test_accepting_opens_the_consultation_the_clinic_booked(
    api, db, state, accepted, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    await _book(db, tenant, datetime.now(UTC) + timedelta(days=3))
    monkeypatch.setattr(workers_ns, "resolve_patient_opening_state", resolve_patient_opening_state)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING
    await _open(tenant, name=None)
    opened = await _sent(db, tenant)

    await _say(tenant, CONSENT_BUTTON_LABEL)

    thanks, card = (await _sent(db, tenant))[len(opened) :]
    assert thanks == CONSENT_RECORDED_MESSAGE
    assert "Primeira Consulta" in card and "Confirmar" in card
    assert accepted == [(tenant.id, EXTERNAL_ID)]
    assert (await _patient(db)).lgpd_accepted is True
    assert await _consent_kinds(db) == ["first_contact_service", "terms_accepted"]
    assert (await _conversation(db)).flow_state == FlowState.MENU


async def test_accepting_with_nothing_booked_is_answered_exactly_as_before(
    db, state, accepted  # noqa: F811
) -> None:
    tenant = await _seed_tenant(db)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING
    await _open(tenant)
    opened = await _sent(db, tenant)

    await _say(tenant, CONSENT_BUTTON_LABEL)

    (answer,) = (await _sent(db, tenant))[len(opened) :]
    assert answer.startswith(CONSENT_ACCEPTED_MESSAGE)
    assert accepted == [(tenant.id, EXTERNAL_ID)]


async def test_a_second_tap_on_the_old_button_never_breaks_a_booking_in_progress(
    api, db, state, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    await _book(db, tenant, datetime.now(UTC) + timedelta(days=3))
    monkeypatch.setattr(workers_ns, "resolve_patient_opening_state", resolve_patient_opening_state)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING
    await _open(tenant, name=None)
    await _say(tenant, CONSENT_BUTTON_LABEL)
    async with db() as session:
        conversation = await session.scalar(select(Conversation))
        conversation.flow_state = FlowState.SERVICE_CATALOG
        await session.commit()

    await _say(tenant, CONSENT_BUTTON_LABEL)

    assert (await _conversation(db)).flow_state == FlowState.SERVICE_CATALOG
    assert await _consent_kinds(db) == ["first_contact_service", "terms_accepted"]


async def test_brain_api_not_answering_never_holds_the_patient(
    db, state, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    async def _lost(tenant_id, external_id):
        return False

    monkeypatch.setattr(workers_ns, "report_terms_acceptance", _lost)
    tenant = await _seed_tenant(db)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING
    await _open(tenant)

    await _say(tenant, CONSENT_BUTTON_LABEL)

    assert (await _sent(db, tenant))[-1].startswith(CONSENT_ACCEPTED_MESSAGE)
    assert (await _patient(db)).lgpd_accepted is True


async def test_whoever_answers_something_else_is_reminded_of_the_terms(
    db, state  # noqa: F811
) -> None:
    tenant = await _seed_tenant(db)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING
    await _open(tenant)

    await _say(tenant, "quero marcar")

    assert (await _sent(db, tenant))[-1].startswith(CONSENT_REMINDER_MESSAGE)
    assert (await _patient(db)).lgpd_accepted is False


async def test_an_account_without_a_name_gives_it_before_the_terms(
    db, state, monkeypatch: pytest.MonkeyPatch  # noqa: F811
) -> None:
    async def _report(tenant_id, external_id, name):
        return True

    monkeypatch.setattr(workers_ns, "report_name", _report)
    tenant = await _seed_tenant(db)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING

    await _open(tenant, name=None)
    assert (await _sent(db, tenant))[-1] == NAME_REQUEST_MESSAGE
    await _say(tenant, "Ana Souza")

    assert _is_terms((await _sent(db, tenant))[-1])
    assert (await _patient(db)).lgpd_accepted is False


async def test_the_name_is_not_asked_again_once_the_terms_are_waiting(
    db, state  # noqa: F811
) -> None:
    """Two unreadable names lead to the terms; the next message must not go back to the name."""
    tenant = await _seed_tenant(db)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING
    await _open(tenant, name=None)
    await _say(tenant, "123")
    await _say(tenant, "456")
    assert _is_terms((await _sent(db, tenant))[-1])

    await _say(tenant, "oi")

    assert (await _sent(db, tenant))[-1].startswith(CONSENT_REMINDER_MESSAGE)


async def test_a_proven_email_is_never_offered_for_change(api, db, state) -> None:  # noqa: F811
    """The address is the account's: "Mudar e-mail" would ask for another and drop it."""
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING
    await _open(tenant, name=None)

    await _say(tenant, NAME_CHANGE_BUTTON_LABEL)
    assert (await _sent(db, tenant))[-1] == NAME_REQUEST_MESSAGE
    await _say(tenant, "123")
    assert (await _sent(db, tenant))[-1] == NAME_INVALID_MESSAGE


async def test_an_account_that_accepted_elsewhere_is_not_asked_here(
    api, db, state  # noqa: F811
) -> None:
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    state.answer = IdentityState.VERIFIED

    await _open(tenant, name=None)

    assert not any(_is_terms(body) for body in await _sent(db, tenant))
    assert await _consent_kinds(db) == ["account_terms_verified", "first_contact_service"]


# --- The first entry when the clinic's reminder got to the chat before the patient did ---------


# The reminder is signed by the bot; "a clínica alterou sua consulta", sent by the agenda on its
# own, is signed as the clinic although nobody took the chat.
@pytest.mark.parametrize("sender", [MessageSender.BOT, MessageSender.HUMAN])
async def test_an_automatic_notice_in_the_chat_does_not_hide_the_greeting_and_the_terms(
    api, db, state, sender  # noqa: F811
) -> None:
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    await _write(db, sender, "Lembrete da sua consulta")
    state.answer = IdentityState.VERIFIED_TERMS_PENDING

    for _ in range(2):  # a refresh greets nobody twice
        await _enter(tenant)

    reminder, greeting, terms = await _sent(db, tenant)
    assert reminder == "Lembrete da sua consulta"
    assert greeting == render_greeting(tenant.clinic_name, tenant.clinic_description)
    assert _is_terms(terms)


async def test_a_greeting_that_failed_over_a_reminder_is_tried_again(
    api, db, state  # noqa: F811
) -> None:
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    await _write(db, MessageSender.BOT, "Lembrete da sua consulta")
    state.answer = IdentityState.VERIFIED_TERMS_PENDING
    state.entitled = False

    await _enter(tenant)

    assert await _sent(db, tenant) == ["Lembrete da sua consulta"]
    assert not await _claim_held(db, tenant)


@pytest.mark.parametrize("sender", [MessageSender.PATIENT, MessageSender.HUMAN])
async def test_a_conversation_between_people_is_not_greeted(
    api, db, state, sender  # noqa: F811
) -> None:
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    await _write(db, sender, "Olá")
    if sender == MessageSender.HUMAN:
        await _take_over(db, HandoverState.BOT_ACTIVE)  # wrote, and gave the chat back since
    before = await _sent(db, tenant)

    await _enter(tenant)

    assert await _sent(db, tenant) == before


async def test_the_clinic_answering_in_person_keeps_the_bot_quiet(
    api, db, state  # noqa: F811
) -> None:
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    await _take_over(db)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING

    await _enter(tenant)
    await _open(tenant, name=None)  # what the screen asks for while nothing was written
    await merge_job._after_merge({"redis": None}, tenant.id, str(tenant.id), EXTERNAL_ID)

    assert await _sent(db, tenant) == []
    # The bot is back: the greeting was only put off, never lost.
    await _take_over(db, HandoverState.BOT_ACTIVE)
    await _open(tenant, name=None)
    assert _is_terms((await _sent(db, tenant))[-1])


@pytest.mark.parametrize("sender", [MessageSender.BOT, MessageSender.HUMAN])
async def test_joining_a_visit_also_greets_the_registered_account_and_asks_for_the_terms(
    api, db, state, sender  # noqa: F811
) -> None:
    """The patient opened the link logged out and proved the e-mail in the chat: the screen moves
    to the account's own conversation, where so far only the clinic's reminder is written."""
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    await _write(db, sender, "Lembrete da sua consulta")
    state.answer = IdentityState.VERIFIED_TERMS_PENDING

    await merge_job._after_merge({"redis": None}, tenant.id, str(tenant.id), EXTERNAL_ID)

    _, greeting, terms = await _sent(db, tenant)
    assert greeting == render_greeting(tenant.clinic_name, tenant.clinic_description)
    assert _is_terms(terms)


# --- The wire ---------------------------------------------------------------------------------


@pytest.fixture
def wire(monkeypatch: pytest.MonkeyPatch):
    """brain-api behind a fake transport: `answers` by path, and what was asked."""
    seen: list[tuple[str, dict]] = []
    answers: dict[str, httpx.Response] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, json.loads(request.content)))
        return answers[request.url.path]

    real = httpx.AsyncClient
    transport = httpx.MockTransport(_handler)
    monkeypatch.setattr(
        pending_identity,
        "get_settings",
        lambda: Settings(BRAIN_API_BASE_URL="https://brain-api.test", INTERNAL_API_KEY="k"),
    )
    monkeypatch.setattr(
        pending_identity.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw)
    )
    return seen, answers


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"status": "verified", "terms_pending": True}, IdentityState.VERIFIED_TERMS_PENDING),
        ({"status": "verified", "terms_pending": False}, IdentityState.VERIFIED),
        # An older brain-api does not know the field: today's behaviour, message for message.
        ({"status": "verified"}, IdentityState.VERIFIED),
        ({"status": "pending_unclaimed", "terms_pending": True}, IdentityState.PENDING_UNCLAIMED),
        # Derived here, never a status brain-api may send.
        ({"status": "verified_terms_pending"}, IdentityState.UNKNOWN),
    ],
)
async def test_the_probe_reads_whether_the_terms_are_pending(wire, payload, expected) -> None:
    _, answers = wire
    answers["/internal/brain-message/pending-identity"] = httpx.Response(200, json=payload)

    assert await pending_identity.probe_identity(uuid4(), EXTERNAL_ID) is expected


@pytest.mark.parametrize(("status", "ok"), [(200, True), (404, False), (500, False)])
async def test_the_acceptance_is_reported_without_ever_raising(wire, status, ok) -> None:
    seen, answers = wire
    path = "/internal/brain-message/terms-acceptance"
    answers[path] = httpx.Response(status, json={})
    tenant_id = uuid4()

    assert await pending_identity.report_terms_acceptance(tenant_id, EXTERNAL_ID) is ok
    assert seen == [(path, {"tenant_id": str(tenant_id), "external_id": EXTERNAL_ID})]


async def test_the_email_question_is_never_part_of_this(api, db, state) -> None:  # noqa: F811
    """A registered account proved its e-mail with the clinic: only the terms are missing."""
    client, _ = api
    tenant = await _seed_tenant(db)
    await _register(client, tenant)
    state.answer = IdentityState.VERIFIED_TERMS_PENDING

    await _open(tenant, name=None)

    assert EMAIL_REQUEST_MESSAGE not in await _sent(db, tenant)
