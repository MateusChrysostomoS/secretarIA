# ruff: noqa: F811 - `_worker`/`_ctx` are fixtures/helpers imported from test_visit_merge
"""TASK-107 S2: the FORCED join keeps what the patient is in the middle of - REAL continuations.

The forced mode (the browser already switched to the account, or the request is older than 24 h)
joins a visit that has a payment/question in flight. Each test starts from the real factories
(`_payment_after_code`, the post-booking Pix hook, the real inbound ladder
`_persist_brain_message_inbound`, `FakeProvider`/`NeedyProvider`, `FakeRedis`), joins the visit
through the real job, and then continues as the patient does - with the ACCOUNT's identifier:

  * H01: the CPF question / the other-time picker (no consultation, no payment yet) is in the
    account's conversation and the answer goes on to the Pix / the booking;
  * H02: the "this answer is for consultation X" pointer (and the value already given) follow;
  * H03: a payment step is handed over even to a chat that looks "in use"; not over a human, not
    over the account's own payment;
  * H04: the post-booking Pix hook follows the consultation when the visit was joined meanwhile;
  * M03: the "sinal recebido" notice reaches the conversation the charge names NOW, once;
  * L01: "Mudar e-mail" does not reappear in the account; the 24 h ceiling joins WITH the flow.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from sqlalchemy import func, select, update

from secretaria.config import Settings
from secretaria.core.database import Base  # noqa: F401 - imported for the metadata
from secretaria.models import (
    Appointment,
    AppointmentStatus,
    BookingHold,
    Conversation,
    FlowState,
    HandoverState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    PixDeposit,
    PortalVisitMerge,
)
from secretaria.plugins import pix_deposit, post_booking, registry as plugin_registry
from secretaria.plugins.base import PostBookingContext
from secretaria.services import (
    booking_hold as holds,
    booking_promotion,
    email,
    flow_router as fr,
)
from secretaria.services.payments import (
    booking_charge,
    deposit_failure_notice,
    deposit_lifecycle,
    fulfillment,
    jobs,
    notify,
    payer_data as pdata,
    registry,
)
from secretaria.services.payments.deposit_gate import DepositQuote
from secretaria.services.payments.provider import ChargeState, PaymentStatus
from secretaria.services.pending_identity import (
    EMAIL_REQUEST_MESSAGE,
    RequestCodeOutcome,
    RequestCodeResult,
)
from secretaria.workers import tasks
from secretaria.workers.portal import attachments as attachments_module
from secretaria.workers.shared.draft_resolution import _turn_booking_gate
from tests._patching import workers_ns
from tests.before_support import (
    SLOT_END,
    SLOT_START,
    entitlement_summary,
    make_world,
    new_charge,
    recorded_logs,
)
from tests.payments_support import FakeRedis, make_sessionmaker
from tests.test_payer_data_after import FakeWhatsApp, NeedyProvider
from tests.test_visit_merge import ACCOUNT, _ctx, _JoinRedis, _row

QUOTE = DepositQuote(
    "required",
    "required",
    amount_cents=6000,
    provider="asaas",
    ttl_minutes=30,
    service_label="Consulta",
)
REAL_DELIVER = notify.deliver
DOCUMENT = "52998224725"  # a well-known valid test number, never a real person's
TYPED_DOCUMENT = "529.982.247-25"
CODE_FACING = "Digite o código que enviei para o seu e-mail"


@pytest_asyncio.fixture
async def db(monkeypatch):
    engine, maker = await make_sessionmaker()
    for module in (workers_ns, holds, booking_charge, notify, pix_deposit, post_booking):
        monkeypatch.setattr(module, "async_session_factory", maker)
    monkeypatch.setattr(workers_ns, "get_settings", lambda: Settings(BOT_ALLOWLIST_WA_IDS=""))

    async def entitled(tenant_id, redis):
        return entitlement_summary()

    async def no_ledger(key):
        return True

    monkeypatch.setattr(workers_ns, "get_entitlements", entitled)
    monkeypatch.setattr(workers_ns, "_claim_event", no_ledger)
    yield maker
    await engine.dispose()


class Env:
    def __init__(self) -> None:
        self.provider = NeedyProvider(name="asaas")
        self.provider.needs = ("document",)
        self.provider.created_charge = new_charge()
        self.provider.state = ChargeState(PaymentStatus.PENDING)
        self.code_outcome = RequestCodeOutcome.NOT_PENDING  # the visitor is already verified
        self.waived: list[dict] = []


@pytest.fixture
def env(monkeypatch) -> Env:
    e = Env()

    async def request_code(tenant_id, external_id):
        return RequestCodeResult(e.code_outcome, email_masked="m***a@gmail.com")

    async def send_email(to_email, clinic_name, code):
        return None

    async def notice(**kwargs):
        e.waived.append(kwargs)

    monkeypatch.setattr(holds, "request_code", request_code)
    monkeypatch.setattr(email, "send_payment_alert", send_email)
    monkeypatch.setattr(deposit_failure_notice, "notify_deposit_failure", notice)
    monkeypatch.setitem(registry._PROVIDERS, "asaas", e.provider)
    monkeypatch.setattr(deposit_lifecycle, "WhatsAppClient", FakeWhatsApp)
    return e


# --- the world --------------------------------------------------------------------------------


async def _visit_world(db, *, timing="before", **kw):
    """A Portal visit that accepted the terms and talked (so it is NOT a "simple" visit)."""
    async with db() as session:
        world = await make_world(
            session, channel="brain_message", timing=timing, is_active=True, **kw
        )
        world.patient.lgpd_accepted_at = datetime.now(UTC)
        session.add(
            Message(
                conversation_id=world.conversation.id,
                direction=MessageDirection.INBOUND,
                sender=MessageSender.PATIENT,
                body="quero marcar",
                created_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
        await session.commit()
    return world


async def _account(db, tenant_id, *, in_use=True, **conversation_fields):
    """The account's record at this clinic WITH content (it accepted the terms: Rule B). With
    `in_use` its chat spoke seconds ago - what the switch of screen's opening leaves behind."""
    async with db() as session:
        account = Patient(
            tenant_id=tenant_id,
            channel="brain_message",
            external_id=ACCOUNT,
            wa_id=None,
            name="Maria",
            lgpd_accepted_at=datetime.now(UTC) - timedelta(days=30),
        )
        session.add(account)
        await session.flush()
        conversation = Conversation(tenant_id=tenant_id, patient_id=account.id)
        for field, value in conversation_fields.items():
            setattr(conversation, field, value)
        session.add(conversation)
        await session.flush()
        if in_use:
            session.add(
                Message(
                    conversation_id=conversation.id,
                    direction=MessageDirection.OUTBOUND,
                    sender=MessageSender.BOT,
                    body="Menu da conta",
                    created_at=datetime.now(UTC) - timedelta(seconds=5),
                )
            )
        await session.commit()
        return account, conversation


async def _tenant(db, world):
    async with db() as session:
        return await session.get(type(world.tenant), world.tenant_id)


async def _conversation_of(db, patient_id) -> Conversation:
    async with db() as session:
        return await session.scalar(
            select(Conversation).where(Conversation.patient_id == patient_id)
        )


async def _bodies(db, conversation_id) -> list[str]:
    async with db() as session:
        return list(
            await session.scalars(
                select(Message.body)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.created_at)
            )
        )


async def _join(db, world, redis=None, *, forced=True):
    """The forced join, through the real job: the browser already switched to the account."""
    redis = redis if redis is not None else _JoinRedis()
    if forced:
        await _row(db, world.tenant, visit=world.patient.external_id, browser_completed=True)
    await tasks.merge_brain_message_visit(
        _ctx(redis), str(world.tenant_id), world.patient.external_id, ACCOUNT
    )
    async with db() as session:
        return await session.scalar(select(PortalVisitMerge))


async def _the_account(db, tenant_id) -> tuple[Patient, Conversation]:
    async with db() as session:
        account = await session.scalar(
            select(Patient).where(Patient.tenant_id == tenant_id, Patient.external_id == ACCOUNT)
        )
        conversation = await session.scalar(
            select(Conversation).where(Conversation.patient_id == account.id)
        )
    return account, conversation


def _reply_for(world, **fields):
    return tasks._ReplyContext(
        conversation_id=world.conversation.id,
        patient_ref=world.patient.external_id,
        inbound_body="123456",
        channel="brain_message",
        tenant_id=world.tenant_id,
        **fields,
    )


class _Calendar:
    tzinfo = ZoneInfo("America/Sao_Paulo")

    def __init__(self) -> None:
        self.created: list = []

    async def create_event(self, start, end, summary, description="", **kwargs):
        self.created.append(start)
        return {"id": "evt-1"}


async def _after_the_code_the_provider_wants_the_cpf(db, world, redis):
    """The visit chose a slot, proved the code, and the provider asked for the CPF: the REAL
    `_payment_after_code` frees the reservation, keeps the choice and asks - the whole turn."""
    async with db() as session:
        conversation = await session.get(Conversation, world.conversation.id)
        conversation.flow_state = FlowState.AWAITING_EMAIL_CODE
        conversation.flow_selected_type = "Consulta"
        conversation.flow_selected_insurance = "Particular"
        conversation.flow_insurance_auto = True
        await session.commit()
    held = await holds.place_hold(
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        patient_id=world.patient.id,
        professional_id=None,
        appointment_type="Consulta",
        insurance="Particular",
        start_at=SLOT_START,
        end_at=SLOT_END,
    )
    assert held is not None
    tenant = await _tenant(db, world)
    reply = _reply_for(world)
    result = await tasks._payment_after_code(reply, tenant=tenant, redis=redis)
    assert result.flow_state is FlowState.AWAITING_PAYER_DATA
    await tasks._apply_flow_result(reply, result, None, redis=redis, tenant=tenant, waba_token=None)
    return result


# --- H01: the question and the kept choice go along -------------------------------------------


async def test_h01_the_cpf_question_follows_the_visit_and_the_answer_issues_the_pix(
    db, env
) -> None:
    redis = FakeRedis()
    world = await _visit_world(db)
    await _after_the_code_the_provider_wants_the_cpf(db, world, redis)
    visit_bodies = await _bodies(db, world.conversation.id)
    assert pdata.ask_text("document", "asaas") in visit_bodies[-1]
    async with (
        db() as session
    ):  # the reservation was released while asking: nothing booked, nothing held
        assert list(await session.scalars(select(BookingHold))) == []
        assert list(await session.scalars(select(Appointment))) == []
    await _account(db, world.tenant_id)

    row = await _join(db, world)

    assert (row.state, row.outcome) == ("merged", "carried")
    account, conversation = await _the_account(db, world.tenant_id)
    assert (conversation.flow_state, conversation.flow_step) == (
        FlowState.AWAITING_PAYER_DATA,
        pdata.step_for("before", "document", 0),
    )
    assert conversation.flow_selected_slot == "2030-03-04T10:00"  # the kept choice
    assert conversation.flow_selected_insurance == "Particular"
    bodies = await _bodies(db, conversation.id)
    assert pdata.ask_text("document", "asaas") in bodies  # the question is in the account's chat
    async with db() as session:
        assert (
            await session.scalar(select(Patient).where(Patient.id == world.patient.id)) is None
        )  # the visit is gone

    # The patient answers as the ACCOUNT: the real ladder reads it as the CPF the question asked.
    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id, external_id=ACCOUNT, text=TYPED_DOCUMENT
    )
    assert reply is not None and reply.payer_data_answer == DOCUMENT
    assert reply.conversation_id == conversation.id
    tenant = await _tenant(db, world)
    assert await tasks._keep_payer_data(reply, tenant=tenant, redis=redis)
    async with db() as session:
        replayed = await session.get(Conversation, conversation.id)
    assert (replayed.flow_state, replayed.flow_step) == (
        FlowState.SERVICE_CATALOG,
        fr.STEP_AWAITING_CONFIRMATION,
    )
    result = await fr._handle_confirmation(
        replayed,
        tenant,
        _Calendar(),
        fr.LABEL_CONFIRM,
        "Maria",
        professionals=[],
        gate=_turn_booking_gate(reply, tenant, redis=redis),
    )
    assert result.flow_state is FlowState.AWAITING_DEPOSIT
    await tasks._apply_flow_result(reply, result, None, redis=redis, tenant=tenant, waba_token=None)

    async with db() as session:
        (deposit,) = list(await session.scalars(select(PixDeposit)))
        (hold,) = list(await session.scalars(select(BookingHold)))
        final = await session.get(Conversation, conversation.id)
    assert env.provider.calls[-1][1].payer_document == DOCUMENT  # only the provider received it
    assert (deposit.patient_id, deposit.conversation_id) == (account.id, conversation.id)
    assert (hold.phase, hold.conversation_id, hold.patient_id) == (
        "payment",
        conversation.id,
        account.id,
    )  # the reservation is back, in the account's conversation
    assert final.flow_state == FlowState.AWAITING_DEPOSIT
    assert any("PIXCOPIAECOLA" in body for body in await _bodies(db, conversation.id))


class _AgendaCalendar:
    """Two free days (the 4th and the 5th), one 10:00 slot on each."""

    tzinfo = ZoneInfo("America/Sao_Paulo")

    async def check_availability(self, start, end, max_results=50):
        return []

    async def list_available_days(self, start_day, days, slot_minutes=None, **kwargs):
        day = SLOT_START.astimezone(self.tzinfo).replace(hour=0, minute=0, second=0, microsecond=0)
        return [day, day + timedelta(days=1)]

    async def list_free_slots(self, day, slot_minutes=None, max_slots=None, **kwargs):
        local = datetime(day.year, day.month, day.day, 10, 0, tzinfo=self.tzinfo)
        return [
            {
                "start": local.isoformat(),
                "end": (local + timedelta(minutes=30)).isoformat(),
                "label": local.strftime("%H:%M"),
            }
        ]

    async def create_event(self, *args, **kwargs):
        return {"id": "evt"}


async def _tap(db, conversation_id, prefix: str):
    """The patient taps the first option of the conversation's LAST card whose id starts with
    `prefix`: (title, id) - read from what is actually on the account's screen."""
    async with db() as session:
        cards = list(
            await session.scalars(
                select(Message.interactive)
                .where(Message.conversation_id == conversation_id, Message.interactive.is_not(None))
                .order_by(Message.created_at)
            )
        )
    options = cards[-1]["options"]
    option = next(option for option in options if option["id"].startswith(prefix))
    return option["title"], option["id"]


async def _turn(db, world, redis, calendar, *, text=None, reply_id=None):
    """One real turn as the ACCOUNT: the inbound ladder, then the flow router and its persistence
    - what `_send_bot_reply` does for an ordinary booking turn."""
    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id, external_id=ACCOUNT, text=text, interactive_reply_id=reply_id
    )
    assert reply is not None
    tenant = await _tenant(db, world)
    async with db() as session:
        conversation = await session.get(Conversation, reply.conversation_id)
    result = await fr.route(
        conversation,
        tenant,
        calendar,
        reply.inbound_body,
        "Maria",
        professionals=[],
        gate=_turn_booking_gate(reply, tenant, redis=redis),
    )
    await tasks._apply_flow_result(reply, result, None, redis=redis, tenant=tenant, waba_token=None)
    return reply, result


async def test_h01_the_other_time_picker_follows_the_visit_and_the_booking_goes_on(
    db, env, monkeypatch
) -> None:
    """The chosen time became unavailable while the code was typed: the REAL `_payment_after_code`
    answers with the day picker and the kept booking. Joined (forced), the picker is in the
    account's chat; the patient picks another day and time AS THE ACCOUNT and the Pix is issued."""
    from secretaria.workers.shared import deposit_turn

    env.provider.needs = ()  # no CPF in this scenario
    calendar = _AgendaCalendar()

    async def taken(reply, tenant, held, cal):
        return True

    async def held_calendar(tenant, held):
        return calendar

    monkeypatch.setattr(deposit_turn, "_held_slot_unavailable", taken)
    monkeypatch.setattr(deposit_turn, "_held_calendar", held_calendar)
    redis = FakeRedis()
    world = await _visit_world(db)
    async with db() as session:
        conversation = await session.get(Conversation, world.conversation.id)
        conversation.flow_state = FlowState.AWAITING_EMAIL_CODE
        conversation.flow_selected_type = "Consulta"
        await session.commit()
    held = await holds.place_hold(
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        patient_id=world.patient.id,
        professional_id=None,
        appointment_type="Consulta",
        insurance=None,
        start_at=SLOT_START,
        end_at=SLOT_END,
    )
    assert held is not None
    tenant = await _tenant(db, world)
    reply = _reply_for(world)
    result = await tasks._payment_after_code(reply, tenant=tenant, redis=redis)
    assert (result.flow_state, result.flow_step) == (
        FlowState.SERVICE_CATALOG,
        fr.STEP_AWAITING_DAY,
    )
    await tasks._apply_flow_result(reply, result, None, redis=redis, tenant=tenant, waba_token=None)
    await _account(db, world.tenant_id)

    row = await _join(db, world)

    assert (row.state, row.outcome) == ("merged", "carried")
    account, conversation = await _the_account(db, world.tenant_id)
    assert (conversation.flow_state, conversation.flow_step) == (
        FlowState.SERVICE_CATALOG,
        fr.STEP_AWAITING_DAY,
    )
    assert conversation.flow_selected_type == "Consulta"  # the kept booking
    # As the account: another day, another time, confirm - every tap validated against the cards
    # that are NOW in the account's conversation.
    title, option_id = await _tap(db, conversation.id, "day|")
    _, result = await _turn(db, world, redis, calendar, text=title, reply_id=option_id)
    assert result.flow_step == fr.STEP_AWAITING_SLOT
    title, option_id = await _tap(db, conversation.id, "slot|")
    _, result = await _turn(db, world, redis, calendar, text=title, reply_id=option_id)
    assert result.flow_step == fr.STEP_AWAITING_CONFIRMATION
    reply, result = await _turn(db, world, redis, calendar, text=fr.LABEL_CONFIRM)
    assert result.flow_state is FlowState.AWAITING_DEPOSIT

    async with db() as session:
        (deposit,) = list(await session.scalars(select(PixDeposit)))
        (hold,) = list(await session.scalars(select(BookingHold)))
        final = await session.get(Conversation, conversation.id)
    assert (deposit.patient_id, deposit.conversation_id) == (account.id, conversation.id)
    assert (hold.phase, hold.conversation_id) == ("payment", conversation.id)
    assert final.flow_state == FlowState.AWAITING_DEPOSIT
    assert any("PIXCOPIAECOLA" in body for body in await _bodies(db, conversation.id))


# --- H02: "this answer is for consultation X" follows ------------------------------------------


async def _booked_visit_on_after(db):
    """A clinic on `after` timing: the visit BOOKED (its consultation exists, confirmed)."""
    world = await _visit_world(db, timing="after")
    async with db() as session:
        appointment = Appointment(
            id=uuid4(),
            tenant_id=world.tenant_id,
            patient_id=world.patient.id,
            conversation_id=world.conversation.id,
            google_event_id="evt-1",
            appointment_type="Consulta",
            status=AppointmentStatus.SCHEDULED,
            start_at=SLOT_START,
            end_at=SLOT_END,
        )
        session.add(appointment)
        await session.commit()
    return world, appointment


async def _pix_hook(db, world, appointment, redis):
    """The REAL post-booking Pix hook, run with the context the job built (the visit's rows)."""
    tenant = await _tenant(db, world)
    async with db() as session:
        patient = await session.get(Patient, world.patient.id)
    await pix_deposit._post_booking(
        PostBookingContext(
            tenant=tenant,
            patient=patient,
            appointment=appointment,
            waba_token="wt",
            source="flow",
            redis=redis,
        )
    )


async def _pix_hook_asks_for_the_cpf(db, env, redis):
    env.provider.needs = ("document",)
    world, appointment = await _booked_visit_on_after(db)
    await _pix_hook(db, world, appointment, redis)
    conversation = await _conversation_of(db, world.patient.id)
    assert conversation.flow_state == FlowState.AWAITING_PAYER_DATA  # the hook really asked
    assert conversation.flow_step == pdata.step_for("after", "document", 0)
    return world, appointment


def _keys(tenant_id, conversation_id) -> dict[str, str]:
    return {
        "pending": f"payer_pending:{tenant_id}:{conversation_id}",
        "email": f"payer_data:email:{tenant_id}:{conversation_id}",
    }


async def test_h02_the_consultation_pointer_follows_and_the_cpf_issues_that_pix(db, env) -> None:
    redis = _JoinRedis()
    world, appointment = await _pix_hook_asks_for_the_cpf(db, env, redis)
    old = _keys(world.tenant_id, world.conversation.id)
    assert await pdata.remember(  # a value already given in this question: it follows too
        redis,
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        kind="email",
        value="maria@example.com",
    )
    await redis.expire(old["pending"], 400)
    await redis.expire(old["email"], 300)
    await _account(db, world.tenant_id)

    row = await _join(db, world, redis)

    assert (row.state, row.outcome) == ("merged", "carried")
    account, conversation = await _the_account(db, world.tenant_id)
    new = _keys(world.tenant_id, conversation.id)
    assert await redis.get(new["pending"]) == str(appointment.id)  # the pointer, same consultation
    assert 390 <= await redis.ttl(new["pending"]) <= 400  # the REMAINING life, not a fresh 15 min
    assert 290 <= await redis.ttl(new["email"]) <= 300
    assert await redis.get(old["pending"]) is None and await redis.get(old["email"]) is None
    assert (conversation.flow_state, conversation.flow_step) == (
        FlowState.AWAITING_PAYER_DATA,
        pdata.step_for("after", "document", 0),
    )

    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id, external_id=ACCOUNT, text=TYPED_DOCUMENT
    )
    assert (reply.payer_data_action, reply.payer_data_timing) == ("captured_after", "after")
    assert reply.conversation_id == conversation.id
    tenant = await _tenant(db, world)
    with recorded_logs() as logs:
        await tasks._handle_payer_data(reply, tenant=tenant, waba_token="wt", redis=redis)

    async with db() as session:
        (deposit,) = list(await session.scalars(select(PixDeposit)))
        final = await session.get(Conversation, conversation.id)
    assert deposit.appointment_id == appointment.id  # the RIGHT consultation, not "nothing pending"
    assert deposit.patient_id == account.id and deposit.deposit_timing == "after"
    assert final.handover_state != HandoverState.HUMAN_ACTIVE
    assert any("PIXCOPIAECOLA" in body for body in await _bodies(db, conversation.id))
    assert [log for log in logs if log.get("verdict") == "nothing_pending"] == []


async def _row_state(db) -> str:
    async with db() as session:
        return (await session.scalar(select(PortalVisitMerge))).state


async def test_h02_a_redis_that_cannot_copy_stops_the_join_and_nothing_is_deleted(db, env) -> None:
    class _CannotCopy(_JoinRedis):
        async def ttl(self, key):
            if str(key).startswith("payer_"):
                raise ConnectionError("redis went away")
            return await super().ttl(key)

    redis = _CannotCopy()
    world, appointment = await _pix_hook_asks_for_the_cpf(db, env, redis)
    await _account(db, world.tenant_id)

    row = await _join(db, world, redis)

    assert (row.state, row.failed_attempts) == ("waiting", 1)
    assert row.next_attempt_at is not None  # backed off, as any real failure
    async with db() as session:
        visit = await session.get(Patient, world.patient.id)
        moved = await session.get(Appointment, appointment.id)
        visit_conversation = await session.get(Conversation, world.conversation.id)
    assert visit is not None and moved.patient_id == world.patient.id  # nothing moved
    assert visit_conversation.flow_state == FlowState.AWAITING_PAYER_DATA  # nothing deleted
    keys = _keys(world.tenant_id, world.conversation.id)
    assert await redis.get(keys["pending"]) == str(appointment.id)  # the old pointer still stands
    account, conversation = await _the_account(db, world.tenant_id)
    assert await redis.get(_keys(world.tenant_id, conversation.id)["pending"]) is None
    assert conversation.flow_state != FlowState.AWAITING_PAYER_DATA

    # the cause goes away: the next attempt joins (the backoff has passed)
    async with db() as session:
        await session.execute(update(PortalVisitMerge).values(next_attempt_at=None))
        await session.commit()
    healthy = _JoinRedis()
    await healthy.set(keys["pending"], str(appointment.id), ex=500)
    await tasks.merge_brain_message_visit(
        _ctx(healthy), str(world.tenant_id), world.patient.external_id, ACCOUNT
    )
    assert await _row_state(db) == "merged"
    new_pending = _keys(world.tenant_id, conversation.id)["pending"]
    assert await healthy.get(new_pending) == str(appointment.id)


async def test_h02_the_key_move_keeps_the_ttl_forgets_on_finish_and_undoes_on_failure() -> None:
    tenant_id, source, target = uuid4(), uuid4(), uuid4()
    redis = FakeRedis()
    await redis.set(f"payer_pending:{tenant_id}:{source}", "x", ex=700)
    await redis.set(f"payer_data:document:{tenant_id}:{source}", "ciphertext", ex=100)

    move = pdata.ConversationKeyMove(redis, tenant_id)
    await move.copy(source=source, target=target)
    assert redis.ttls[f"payer_pending:{tenant_id}:{target}"] == 700
    assert redis.ttls[f"payer_data:document:{tenant_id}:{target}"] == 100
    await move.undo()  # the commit did not happen: the new keys go, the old ones stay
    assert f"payer_pending:{tenant_id}:{target}" not in redis.store
    assert f"payer_pending:{tenant_id}:{source}" in redis.store

    move = pdata.ConversationKeyMove(redis, tenant_id)
    await move.copy(source=source, target=target)
    await move.finish()  # the commit happened: the old keys go
    assert f"payer_pending:{tenant_id}:{source}" not in redis.store
    assert f"payer_pending:{tenant_id}:{target}" in redis.store
    with pytest.raises(pdata.PayerKeyMoveFailed):
        await pdata.ConversationKeyMove(None, tenant_id).copy(source=source, target=target)


# --- H03: a payment step is handed over even to a chat "in use" -------------------------------


async def _visit_waiting_for_the_pix(db, env, redis):
    """The REAL turn that ends in a Pix wait: the code verified, the Pix issued and its card
    (with the buttons) sent in the visit's conversation."""
    env.provider.needs = ()
    world = await _visit_world(db)
    async with db() as session:
        conversation = await session.get(Conversation, world.conversation.id)
        conversation.flow_state = FlowState.AWAITING_EMAIL_CODE
        conversation.flow_selected_type = "Consulta"
        await session.commit()
    held = await holds.place_hold(
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        patient_id=world.patient.id,
        professional_id=None,
        appointment_type="Consulta",
        insurance=None,
        start_at=SLOT_START,
        end_at=SLOT_END,
    )
    assert held is not None
    tenant = await _tenant(db, world)
    reply = _reply_for(world)
    result = await tasks._payment_after_code(reply, tenant=tenant, redis=redis)
    assert result.flow_state is FlowState.AWAITING_DEPOSIT
    await tasks._apply_flow_result(reply, result, None, redis=redis, tenant=tenant, waba_token=None)
    return world


async def test_h03_the_pix_card_buttons_work_in_an_account_chat_that_looks_in_use(db, env) -> None:
    redis = FakeRedis()
    world = await _visit_waiting_for_the_pix(db, env, redis)
    await _account(db, world.tenant_id, in_use=True)  # the opening of the switch just spoke

    row = await _join(db, world)

    assert (row.state, row.outcome) == ("merged", "carried")
    account, conversation = await _the_account(db, world.tenant_id)
    assert conversation.flow_state == FlowState.AWAITING_DEPOSIT  # the step came over
    async with db() as session:
        (deposit,) = list(await session.scalars(select(PixDeposit)))
    title, option_id = await _tap(db, conversation.id, "")
    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id,
        external_id=ACCOUNT,
        text=title,
        interactive_reply_id=option_id,
    )
    assert reply is not None
    assert reply.deposit_wait_action is not None  # the Pix wait's turn, for THAT charge
    assert reply.deposit_wait_id == deposit.id
    assert reply.conversation_id == conversation.id
    assert (deposit.patient_id, deposit.conversation_id) == (account.id, conversation.id)


@pytest.mark.parametrize(
    ("account_fields", "reason"),
    [
        ({"handover_state": HandoverState.HUMAN_ACTIVE}, "human_active"),
        (
            {"flow_state": FlowState.SERVICE_CATALOG, "flow_step": fr.STEP_AWAITING_CONFIRMATION},
            "account_in_payment_flow",
        ),
    ],
)
async def test_h03_the_lines_come_over_but_not_the_step_over_a_human_or_the_accounts_own_payment(
    db, env, account_fields, reason
) -> None:
    redis = FakeRedis()
    world = await _visit_waiting_for_the_pix(db, env, redis)
    await _account(db, world.tenant_id, in_use=True, **account_fields)

    with recorded_logs() as logs:
        row = await _join(db, world)

    assert (row.state, row.outcome) == ("merged", "carried")
    account, conversation = await _the_account(db, world.tenant_id)
    async with db() as session:
        (deposit,) = list(await session.scalars(select(PixDeposit)))
    assert (deposit.patient_id, deposit.conversation_id) == (account.id, conversation.id)  # lines
    assert conversation.flow_state != FlowState.AWAITING_DEPOSIT  # ...but not the step
    skipped = [log for log in logs if log["event"] == "brain_message_merge_step_not_inherited"]
    assert [log["reason"] for log in skipped] == [reason]
    assert any("Pix" in body or "PIX" in body for body in await _bodies(db, conversation.id))


# --- H04: the post-booking hook follows the consultation ---------------------------------------


async def test_h04_the_pix_hook_asks_the_deposit_on_the_account_when_the_visit_was_joined_meanwhile(
    db, env, monkeypatch
) -> None:
    """`run_post_booking_hooks` loaded the visit's rows; the join runs between the job's start and
    the Pix hook. The hook re-reads the consultation and goes on with its CURRENT patient and
    conversation (the account's) instead of leaving with `row_missing`."""
    env.provider.needs = ()
    world, appointment = await _booked_visit_on_after(db)
    await _account(db, world.tenant_id)
    await _row(db, world.tenant, visit=world.patient.external_id, browser_completed=True)
    redis = _JoinRedis()
    joined: list[bool] = []

    async def entitlements_then_the_join(tenant_id, redis_):
        # the window between "the job read the rows" and "the hooks run"
        await tasks.merge_brain_message_visit(
            _ctx(redis), str(world.tenant_id), world.patient.external_id, ACCOUNT
        )
        joined.append(True)
        return entitlement_summary()

    monkeypatch.setattr(post_booking, "get_entitlements", entitlements_then_the_join)
    monkeypatch.setattr(
        plugin_registry, "enabled_plugins", lambda summary: [pix_deposit.PIX_DEPOSIT_SPEC]
    )

    with recorded_logs() as logs:
        await post_booking.run_post_booking_hooks(
            {"redis": redis}, str(world.tenant_id), str(appointment.id), "flow"
        )

    assert joined == [True]
    account, conversation = await _the_account(db, world.tenant_id)
    async with db() as session:
        assert await session.get(Patient, world.patient.id) is None  # the visit is really gone
        (deposit,) = list(await session.scalars(select(PixDeposit)))
    assert (deposit.appointment_id, deposit.patient_id) == (appointment.id, account.id)
    assert any("PIXCOPIAECOLA" in body for body in await _bodies(db, conversation.id))
    assert [log for log in logs if log["event"] == "pix_deposit_post_booking_row_missing"] == []


async def test_h04_the_pix_hook_still_gives_up_when_the_consultation_itself_is_gone(
    db, env
) -> None:
    env.provider.needs = ()
    world, appointment = await _booked_visit_on_after(db)
    async with db() as session:
        await session.delete(await session.get(Appointment, appointment.id))
        await session.commit()
    with recorded_logs() as logs:
        await _pix_hook(db, world, appointment, FakeRedis())
    assert [log["event"] for log in logs if "row_missing" in log["event"]] == [
        "pix_deposit_post_booking_row_missing"
    ]
    async with db() as session:
        assert list(await session.scalars(select(PixDeposit))) == []


# --- M01: a file for a joined visit is filed under the account's record ------------------------


async def _joined_visit(db):
    """A visit of the Portal joined (Rule B, quiet) into an account."""
    world = await _visit_world(db)
    await _account(db, world.tenant_id, in_use=False)
    row = await _join(db, world)
    assert (row.state, row.outcome) == ("merged", "discarded")
    return world


async def test_m01_a_file_for_a_joined_visit_is_moved_under_the_accounts_prefix(
    db, monkeypatch
) -> None:
    from secretaria.schemas.tenant_patient_cleanup import CleanupRequest  # noqa: F401
    from secretaria.services import media_storage
    from secretaria.services.tenant_patient_cleanup import cleanup_patients

    world = await _joined_visit(db)
    account, conversation = await _the_account(db, world.tenant_id)
    copies: list[tuple[str, str]] = []
    forgotten: list[str] = []

    async def copy_object(source, target):
        copies.append((source, target))

    async def delete_object(key):
        forgotten.append(key)

    monkeypatch.setattr(media_storage, "copy_object", copy_object)
    monkeypatch.setattr(media_storage, "delete_object", delete_object)
    monkeypatch.setattr(media_storage, "is_configured", lambda: True)
    visit_prefix = media_storage.object_key_prefix(world.tenant_id, world.patient.id)
    account_prefix = media_storage.object_key_prefix(world.tenant_id, account.id)
    attachment = {
        "r2_object_key": f"{visit_prefix}abc123",
        "filename": "exame.pdf",
        "content_type": "application/pdf",
        "size_bytes": 1000,
    }

    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id,
        external_id=world.patient.external_id,  # the joined visit's old handle
        text=None,
        attachment=attachment,
    )

    assert reply is not None and reply.attachment_received and not reply.attachment_lost
    assert reply.conversation_id == conversation.id
    ((source, target),) = copies
    assert source == f"{visit_prefix}abc123" and target.startswith(account_prefix)
    assert forgotten == [source]  # the visit-scoped original goes after the commit
    async with db() as session:
        row = await session.scalar(
            select(Message).where(
                Message.conversation_id == conversation.id, Message.attachment.is_not(None)
            )
        )
        result = await cleanup_patients(session, world.tenant_id)
    assert row.attachment["r2_object_key"] == target
    assert "attachment_scope_invalid" not in result.blockers  # the clinic cleanup is not blocked


async def test_m01_a_storage_that_cannot_copy_keeps_the_message_without_the_file(
    db, monkeypatch
) -> None:
    from secretaria.services import media_storage
    from secretaria.services.tenant_patient_cleanup import cleanup_patients

    world = await _joined_visit(db)
    _, conversation = await _the_account(db, world.tenant_id)

    async def cannot_copy(source, target):
        raise media_storage.MediaStorageUnavailable("the worker holds no storage credentials")

    monkeypatch.setattr(media_storage, "copy_object", cannot_copy)
    monkeypatch.setattr(media_storage, "is_configured", lambda: True)
    visit_key = media_storage.object_key_prefix(world.tenant_id, world.patient.id) + "abc123"
    attachment = {
        "r2_object_key": visit_key,
        "filename": "exame.pdf",
        "content_type": "application/pdf",
        "size_bytes": 1000,
    }

    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id,
        external_id=world.patient.external_id,
        text=None,
        attachment=attachment,
    )

    assert reply is not None and reply.attachment_lost and not reply.attachment_received
    async with db() as session:
        rows = list(
            await session.scalars(
                select(Message).where(
                    Message.conversation_id == conversation.id,
                    Message.direction == MessageDirection.INBOUND,
                )
            )
        )
        result = await cleanup_patients(session, world.tenant_id)
    assert [row.attachment for row in rows] == [None]  # recorded, with no file attached
    assert "exame.pdf" in rows[0].body  # staff still see that a file was sent
    assert "attachment_scope_invalid" not in result.blockers
    # and the patient is asked to send it again, not told it was received
    sent: list[str] = []

    async def spy(to, body, client=None):
        sent.append(body)

    monkeypatch.setattr(attachments_module, "_send_simple_text", spy)
    await tasks._handle_attachment_received(reply, redis=None)
    assert sent == [attachments_module.ATTACHMENT_RESEND_MESSAGE]


# --- M03: the payment notice is not lost between two runs --------------------------------------


class _Calendar30:
    def __init__(self) -> None:
        self.created: list = []

    async def check_availability(self, start, end, max_results=50):
        return []

    async def create_event(self, start, end, summary, description="", *, event_id=None):
        self.created.append(start)
        return {"id": event_id or "evt", "htmlLink": "https://calendar.google.com/x"}


async def _paid_before_charge_of_a_visit(db, env, monkeypatch):
    """A visit that paid its `before` Pix (PAID, `promoting`); the account exists (Rule B)."""
    from tests.test_before_fulfillment import _paid_charge

    env.provider.needs = ()
    calendar = _Calendar30()

    async def calendar_for_booking(session, tenant, professional_id):
        return calendar

    monkeypatch.setattr(booking_promotion, "calendar_for_booking", calendar_for_booking)
    world = await _visit_world(db)
    await _account(db, world.tenant_id, in_use=False)
    deposit_id = await _paid_charge(db, world)
    return world, deposit_id


async def _forced_row_long_ago(db, world):
    """The browser switched long ago: the worker blockers no longer hold the join."""
    await _row(
        db,
        world.tenant,
        visit=world.patient.external_id,
        browser_completed=True,
        browser_completed_at=datetime.now(UTC) - timedelta(minutes=10),
    )


def _confirmations(bodies: list[str]) -> list[str]:
    return [body for body in bodies if "Pagamento recebido" in body and "04/03/2030" in body]


async def test_m03_the_run_that_claimed_the_notice_resends_to_the_conversation_that_exists_now(
    db, env, monkeypatch
) -> None:
    """The REVIEW's sequence: run A promotes and claims the notice; the join moves the charge and
    the conversation under it; A's send to the conversation it knew fails; A re-reads the charge,
    tries ONCE in the current conversation and the notice lands there - exactly once."""
    world, deposit_id = await _paid_before_charge_of_a_visit(db, env, monkeypatch)
    await _forced_row_long_ago(db, world)
    redis = _JoinRedis()
    calls: list[str] = []

    async def deliver(session, tenant, patient, messages, *, conversation_id=None, **kwargs):
        calls.append(str(conversation_id))
        if len(calls) == 1:
            # between A's claim and its send the visit is joined into the account
            await tasks.merge_brain_message_visit(
                _ctx(redis), str(world.tenant_id), world.patient.external_id, ACCOUNT
            )
            raise notify.DeliveryError("send_failed")  # the conversation A knew is gone
        return await REAL_DELIVER(
            session, tenant, patient, messages, conversation_id=conversation_id, **kwargs
        )

    monkeypatch.setattr(notify, "deliver", deliver)

    async with db() as session:
        outcome = await fulfillment.fulfill_paid_charge(session, deposit_id=deposit_id)
    assert outcome == "promoted"

    account, conversation = await _the_account(db, world.tenant_id)
    assert calls[0] == str(world.conversation.id) and calls[1] == str(conversation.id)
    assert len(calls) == 2
    assert (
        len(_confirmations(await _bodies(db, conversation.id))) == 1
    )  # exactly once, in the account
    async with db() as session:
        deposit = await session.get(PixDeposit, deposit_id)
        assert deposit.paid_notice_sent_at is not None
        assert (deposit.patient_id, deposit.conversation_id) == (account.id, conversation.id)
    # a second run (the sweep) finds nothing left to say
    async with db() as session:
        sent = await jobs.recover_paid_notices(
            session, now=datetime.now(UTC) + timedelta(minutes=5)
        )
    assert sent == 0
    assert len(_confirmations(await _bodies(db, conversation.id))) == 1


async def test_m03_a_confirmed_charge_without_its_notice_is_recovered_in_the_current_conversation(
    db, env, monkeypatch
) -> None:
    """The other half: run B had already concluded the charge (`confirmed`) when A gave the claim
    back - nobody would send it. The recovery sweep now sees a paid `before` charge with no notice
    even though it is `confirmed`, and sends it to the conversation the charge names today."""
    world, deposit_id = await _paid_before_charge_of_a_visit(db, env, monkeypatch)

    async def undeliverable(session, tenant, patient, messages, **kwargs):
        raise notify.DeliveryError("send_failed")

    monkeypatch.setattr(notify, "deliver", undeliverable)
    async with db() as session:
        with pytest.raises(fulfillment.PromotionRetry):
            await fulfillment.fulfill_paid_charge(session, deposit_id=deposit_id)
    async with db() as session:
        # "B" concluded it meanwhile
        await session.execute(
            update(PixDeposit)
            .where(PixDeposit.id == deposit_id)
            .values(fulfillment_status="confirmed", paid_notice_sent_at=None)
        )
        await session.commit()
        assert (await session.get(PixDeposit, deposit_id)).paid_notice_sent_at is None
    monkeypatch.setattr(notify, "deliver", REAL_DELIVER)
    await _forced_row_long_ago(db, world)
    await tasks.merge_brain_message_visit(
        _ctx(), str(world.tenant_id), world.patient.external_id, ACCOUNT
    )
    account, conversation = await _the_account(db, world.tenant_id)
    assert _confirmations(await _bodies(db, conversation.id)) == []  # nobody told her yet

    async with db() as session:
        sent = await jobs.recover_paid_notices(
            session, now=datetime.now(UTC) + timedelta(minutes=5)
        )

    assert sent == 1
    assert len(_confirmations(await _bodies(db, conversation.id))) == 1
    async with db() as session:
        deposit = await session.get(PixDeposit, deposit_id)
        assert deposit.paid_notice_sent_at is not None
        assert deposit.conversation_id == conversation.id
        again = await jobs.recover_paid_notices(
            session, now=datetime.now(UTC) + timedelta(minutes=9)
        )
    assert again == 0


# --- L01: "Mudar e-mail" does not appear in the account ---------------------------------------


async def test_l01_the_change_email_question_is_not_carried_into_the_account(
    db, env, monkeypatch
) -> None:
    from secretaria.services.pending_identity import IDENTITY_CHANGE_EMAIL_ACTION
    from secretaria.workers.portal import identity

    async def cancelled(tenant_id, external_id):
        return None

    monkeypatch.setattr(identity, "cancel_pending_code", cancelled)
    world, appointment = await _booked_visit_on_after(db)
    async with db() as session:
        session.add(
            Message(
                conversation_id=world.conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="Sua consulta está confirmada! ✅",
                created_at=datetime.now(UTC) + timedelta(seconds=2),  # after the booking
            )
        )
        await session.commit()
    tenant = await _tenant(db, world)
    # the patient taps "Mudar e-mail" on the code card: the REAL handler asks for the address
    await tasks._handle_identity_card_action(
        _reply_for(world, identity_action=IDENTITY_CHANGE_EMAIL_ACTION),
        tenant=tenant,
        waba_token=None,
        professionals=[],
        patient_wa=None,
        redis=None,
    )
    assert EMAIL_REQUEST_MESSAGE in await _bodies(db, world.conversation.id)
    await _account(db, world.tenant_id)

    row = await _join(db, world)

    assert (row.state, row.outcome) == ("merged", "carried")
    _, conversation = await _the_account(db, world.tenant_id)
    bodies = await _bodies(db, conversation.id)
    assert "Sua consulta está confirmada! ✅" in bodies  # what the account must have
    assert EMAIL_REQUEST_MESSAGE not in bodies  # and not a question already answered in the visit


# --- the 24 h ceiling, and the unforced join still waits ---------------------------------------


async def test_the_24_hour_ceiling_joins_with_the_flow_in_progress(db, env) -> None:
    redis = FakeRedis()
    world = await _visit_world(db)
    await _after_the_code_the_provider_wants_the_cpf(db, world, redis)
    await _account(db, world.tenant_id)
    await _row(
        db,
        world.tenant,
        visit=world.patient.external_id,
        requested_at=datetime.now(UTC) - timedelta(hours=25),
    )  # never `browser_completed`: only the ceiling forces it

    await tasks.merge_brain_message_visit(
        _ctx(), str(world.tenant_id), world.patient.external_id, ACCOUNT
    )

    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "carried")
    _, conversation = await _the_account(db, world.tenant_id)
    assert conversation.flow_state == FlowState.AWAITING_PAYER_DATA
    assert pdata.ask_text("document", "asaas") in await _bodies(db, conversation.id)


async def test_a_join_that_is_not_forced_still_waits_for_the_question_to_be_answered(
    db, env
) -> None:
    redis = FakeRedis()
    world = await _visit_world(db)
    await _after_the_code_the_provider_wants_the_cpf(db, world, redis)
    await _account(db, world.tenant_id)
    await _row(db, world.tenant, visit=world.patient.external_id)  # fresh, no browser switch

    await tasks.merge_brain_message_visit(
        _ctx(), str(world.tenant_id), world.patient.external_id, ACCOUNT
    )

    row = await _the_row(db)
    assert (row.state, row.wait_reason) == ("waiting", "flow")
    async with db() as session:
        assert await session.get(Patient, world.patient.id) is not None  # nothing moved
        visit_conversation = await session.get(Conversation, world.conversation.id)
    assert visit_conversation.flow_state == FlowState.AWAITING_PAYER_DATA


async def _the_row(db) -> PortalVisitMerge:
    async with db() as session:
        return await session.scalar(select(PortalVisitMerge))


# --- S4 (A3, H-07): the Pix card must act on the charge that is OPEN ---------------------------


async def _account_pix(db, tenant_id, account, conversation, *, status, expires_in=20, **fields):
    """A `before` Pix of the ACCOUNT in its own conversation, newer than the visit's."""
    async with db() as session:
        deposit = PixDeposit(
            tenant_id=tenant_id,
            patient_id=account.id,
            conversation_id=conversation.id,
            amount_cents=6000,
            percent_applied=30,
            status=status,
            provider="asaas",
            provider_charge_id=f"pay_{uuid4().hex[:8]}",
            deposit_timing="before",
            created_at=datetime.now(UTC) + timedelta(seconds=30),
            expires_at=datetime.now(UTC) + timedelta(minutes=expires_in),
            **fields,
        )
        session.add(deposit)
        await session.commit()
        return deposit


async def test_h07_a_newer_cancelled_pix_of_the_account_does_not_steal_the_card_tap(
    db, env
) -> None:
    from secretaria.models.pix_deposit import PixDepositStatus

    redis = FakeRedis()
    world = await _visit_waiting_for_the_pix(db, env, redis)
    account, account_conversation = await _account(db, world.tenant_id, in_use=True)
    cancelled = await _account_pix(
        db,
        world.tenant_id,
        account,
        account_conversation,
        status=PixDepositStatus.CANCELLED_REFUNDED,
    )

    row = await _join(db, world)

    assert (row.state, row.outcome) == ("merged", "carried")
    _, conversation = await _the_account(db, world.tenant_id)
    assert conversation.flow_state == FlowState.AWAITING_DEPOSIT  # the visit's step came over
    async with db() as session:
        open_one = await session.scalar(select(PixDeposit).where(PixDeposit.id != cancelled.id))
    title, option_id = await _tap(db, conversation.id, "")
    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id,
        external_id=ACCOUNT,
        text=title,
        interactive_reply_id=option_id,
    )
    assert reply is not None
    # the OLDER, still open charge of the visit - never the newer one that is already dead
    assert reply.deposit_wait_id == open_one.id != cancelled.id


async def test_h07_two_open_pix_never_share_a_conversation_the_join_waits(db, env) -> None:
    from secretaria.models.pix_deposit import PixDepositStatus

    redis = FakeRedis()
    world = await _visit_waiting_for_the_pix(db, env, redis)
    account, account_conversation = await _account(
        db, world.tenant_id, in_use=True, flow_state=FlowState.AWAITING_DEPOSIT
    )
    own = await _account_pix(
        db, world.tenant_id, account, account_conversation, status=PixDepositStatus.AWAITING
    )

    # the browser already switched (forced): the patient blockers are ignored - not this one
    row = await _join(db, world)
    assert (row.state, row.wait_reason) == ("waiting", "account_paying")
    async with db() as session:
        visit_deposit = await session.scalar(select(PixDeposit).where(PixDeposit.id != own.id))
        assert visit_deposit.patient_id == world.patient.id  # nothing moved
        assert await session.get(Patient, world.patient.id) is not None

    # not even the 24 h ceiling lifts it
    async with db() as session:
        stale = await session.scalar(select(PortalVisitMerge))
        stale.requested_at = datetime.now(UTC) - timedelta(hours=30)
        stale.next_attempt_at = None
        await session.commit()
    row = await _join(db, world, forced=False)
    assert (row.state, row.wait_reason) == ("waiting", "account_paying")

    # ...and the join goes ahead as soon as the account's own Pix is over
    async with db() as session:
        (await session.get(PixDeposit, own.id)).status = PixDepositStatus.CANCELLED_REFUNDED
        await session.commit()
    row = await _join(db, world, forced=False)
    assert (row.state, row.outcome) == ("merged", "carried")


async def test_h07_a_human_handling_the_account_keeps_the_old_exception(db, env) -> None:
    """HUMAN_ACTIVE: the lines come over, the step does not (H03, unchanged)."""
    from secretaria.models.pix_deposit import PixDepositStatus

    redis = FakeRedis()
    world = await _visit_waiting_for_the_pix(db, env, redis)
    account, account_conversation = await _account(
        db, world.tenant_id, in_use=True, handover_state=HandoverState.HUMAN_ACTIVE
    )
    await _account_pix(
        db, world.tenant_id, account, account_conversation, status=PixDepositStatus.AWAITING
    )
    row = await _join(db, world)
    assert (row.state, row.outcome) == ("merged", "carried")


# --- S4 (A4c, H-09): the Pix "depois" that finds its patient gone ------------------------------


def _refuse_deposits_of(monkeypatch_events, gone_ids):
    """Postgres would refuse a `pix_deposits` row naming a patient whose record the join deleted
    (the foreign key); SQLite does not check it, so the same refusal is raised on flush."""
    from sqlalchemy import event
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.orm import Session

    def _check(session, flush_context, instances):
        for row in session.new:
            if isinstance(row, PixDeposit) and row.patient_id in gone_ids:
                raise IntegrityError("INSERT pix_deposits", {}, Exception("foreign key"))

    event.listen(Session, "before_flush", _check)
    monkeypatch_events.append(lambda: event.remove(Session, "before_flush", _check))


async def _join_during_the_provider_call(db, env, world, monkeypatch, *, gone: set, cleanup: list):
    redis = _JoinRedis()
    await _row(db, world.tenant, visit=world.patient.external_id, browser_completed=True)
    original = env.provider.create_pix_charge

    async def create_then_join(account, request):
        charge = await original(account, request)
        await tasks.merge_brain_message_visit(
            _ctx(redis), str(world.tenant_id), world.patient.external_id, ACCOUNT
        )
        return charge

    monkeypatch.setattr(env.provider, "create_pix_charge", create_then_join)
    gone.add(world.patient.id)
    _refuse_deposits_of(cleanup, gone)
    return redis


async def test_h09_a_visit_joined_while_the_provider_answers_still_gets_its_pix_row(
    db, env, monkeypatch
) -> None:
    env.provider.needs = ()
    world, appointment = await _booked_visit_on_after(db)
    await _account(db, world.tenant_id)
    cleanup: list = []
    try:
        redis = await _join_during_the_provider_call(
            db, env, world, monkeypatch, gone=set(), cleanup=cleanup
        )
        with recorded_logs() as logs:
            await _pix_hook(db, world, appointment, redis)
    finally:
        for undo in cleanup:
            undo()
    account, conversation = await _the_account(db, world.tenant_id)
    async with db() as session:
        assert await session.get(Patient, world.patient.id) is None  # joined, really gone
        (deposit,) = list(await session.scalars(select(PixDeposit)))
    assert (deposit.appointment_id, deposit.patient_id) == (appointment.id, account.id)
    assert env.provider.called("cancel_charge") == 0  # the charge lives, with its row
    assert any("PIXCOPIAECOLA" in body for body in await _bodies(db, conversation.id))
    assert any(log["event"] == "pix_deposit_row_followed_the_consultation" for log in logs)
    assert world.patient.external_id not in repr(logs)


async def test_h09_when_the_row_cannot_be_stored_the_charge_is_cancelled_at_the_provider(
    db, env, monkeypatch
) -> None:
    env.provider.needs = ()
    world, appointment = await _booked_visit_on_after(db)
    account, _ = await _account(db, world.tenant_id)
    cleanup: list = []
    try:
        redis = await _join_during_the_provider_call(
            db, env, world, monkeypatch, gone={account.id}, cleanup=cleanup
        )
        with recorded_logs() as logs:
            await _pix_hook(db, world, appointment, redis)
    finally:
        for undo in cleanup:
            undo()
    async with db() as session:
        assert list(await session.scalars(select(PixDeposit))) == []  # no row...
    # ...so no charge left at the provider: exactly the one it created is cancelled
    cancelled = [call for call in env.provider.calls if call[0] == "cancel_charge"]
    assert cancelled == [("cancel_charge", env.provider.created_charge.provider_charge_id)]
    assert any(log["event"] == "pix_deposit_orphan_charge_cancelled" for log in logs)
    assert world.patient.external_id not in repr(logs) and ACCOUNT not in repr(logs)


# --- S4 (A8, M-11): the payer's keys already in the account's conversation ---------------------


async def test_m11_a_key_the_target_already_has_is_never_overwritten_nor_undone() -> None:
    tenant_id, source, target = uuid4(), uuid4(), uuid4()
    redis = FakeRedis()
    pending_target = f"payer_pending:{tenant_id}:{target}"
    await redis.set(f"payer_pending:{tenant_id}:{source}", "visit-consultation", ex=700)
    await redis.set(f"payer_data:document:{tenant_id}:{source}", "visit-cipher", ex=100)
    await redis.set(pending_target, "account-consultation", ex=300)  # the account's own flow

    move = pdata.ConversationKeyMove(redis, tenant_id)
    assert await move.pending_conflict(source=source, target=target) is True
    await move.copy(source=source, target=target)
    assert redis.store[pending_target] == "account-consultation"  # not overwritten
    assert redis.ttls[pending_target] == 300
    assert redis.store[f"payer_data:document:{tenant_id}:{target}"] == "visit-cipher"  # copied

    await move.undo()  # the commit did not happen: only what THIS copy created goes
    assert redis.store[pending_target] == "account-consultation"  # the account's value survives
    assert f"payer_data:document:{tenant_id}:{target}" not in redis.store
    assert f"payer_pending:{tenant_id}:{source}" in redis.store  # the visit's keys still stand


async def test_m11_a_key_another_turn_writes_during_the_copy_is_not_erased_by_the_undo() -> None:
    tenant_id, source, target = uuid4(), uuid4(), uuid4()
    pending_target = f"payer_pending:{tenant_id}:{target}"

    class _TurnWritesFirst(FakeRedis):
        async def set(self, key, value, ex=None, nx=False):
            if key == pending_target and pending_target not in self.store:
                self.store[pending_target] = "written-by-another-turn"  # the race
            return await super().set(key, value, ex=ex, nx=nx)

    redis = _TurnWritesFirst()
    await redis.set(f"payer_pending:{tenant_id}:{source}", "visit-consultation", ex=700)
    move = pdata.ConversationKeyMove(redis, tenant_id)
    await move.copy(source=source, target=target)
    await move.undo()
    assert redis.store[pending_target] == "written-by-another-turn"


async def test_m11_the_accounts_own_payer_question_keeps_its_pointer_and_its_step(db, env) -> None:
    redis = _JoinRedis()
    world, appointment = await _pix_hook_asks_for_the_cpf(db, env, redis)
    account, account_conversation = await _account(db, world.tenant_id)
    own = _keys(world.tenant_id, account_conversation.id)["pending"]
    await redis.set(own, "the-accounts-own-consultation", ex=500)

    with recorded_logs() as logs:
        row = await _join(db, world, redis)

    assert (row.state, row.outcome) == ("merged", "carried")
    _, conversation = await _the_account(db, world.tenant_id)
    assert await redis.get(own) == "the-accounts-own-consultation"  # the account's value survives
    assert conversation.flow_state != FlowState.AWAITING_PAYER_DATA  # the step was not handed over
    skipped = [log for log in logs if log["event"] == "brain_message_merge_step_not_inherited"]
    assert [log["reason"] for log in skipped] == ["account_payer_pending"]
    assert str(appointment.id) not in repr(logs)


# --- S4 (A9, M-13): a file the join drops is still found by the clinic cleanup -----------------


async def _confirmed_cleanup(db, world, monkeypatch):
    """Run the clinic's patient cleanup for real, with a storage that records its deletions."""
    from secretaria.models import PortalOrphanedMedia
    from secretaria.schemas.tenant_patient_cleanup import CleanupRequest
    from secretaria.services import media_storage
    from secretaria.services.tenant_patient_cleanup import cleanup_patients

    deleted: list[str] = []

    async def delete_required(key):
        deleted.append(key)

    monkeypatch.setattr(media_storage, "is_configured", lambda: True)
    monkeypatch.setattr(media_storage, "delete_object_required", delete_required)
    async with db() as session:
        tenant = await session.get(type(world.tenant), world.tenant_id)
        result = await cleanup_patients(
            session,
            world.tenant_id,
            payload=CleanupRequest(confirm=True, clinic_name=tenant.clinic_name),
        )
    async with db() as session:
        left = list(await session.scalars(select(PortalOrphanedMedia.object_key)))
    return result, deleted, left


async def test_m13_a_file_message_deleted_with_the_visit_is_remembered_and_cleaned(
    db, env, monkeypatch
) -> None:
    from secretaria.models import PortalOrphanedMedia
    from secretaria.services import media_storage

    world = await _visit_world(db)
    key = media_storage.object_key_prefix(world.tenant_id, world.patient.id) + "forgotten"
    async with db() as session:
        session.add(
            Message(
                conversation_id=world.conversation.id,
                direction=MessageDirection.INBOUND,
                sender=MessageSender.PATIENT,
                body="[arquivo]",
                attachment={"r2_object_key": key, "filename": "exame.pdf"},
                created_at=datetime.now(UTC) - timedelta(minutes=4),
            )
        )
        await session.commit()
    await _account(db, world.tenant_id, in_use=False)
    # a file message makes the visit not "empty", but Rule B joins it all the same (forced)
    row = await _join(db, world)
    assert row.state == "merged"
    async with db() as session:
        remembered = list(await session.execute(select(PortalOrphanedMedia)))
    assert [(r.object_key, r.reason) for (r,) in remembered] == [(key, "visit_deleted")]

    result, deleted, left = await _confirmed_cleanup(db, world, monkeypatch)
    assert result.status == "completed"
    assert deleted == [key]  # the object that no message pointed at is deleted...
    assert left == []  # ...and only then its row


async def test_m13_the_original_of_a_file_the_worker_cannot_move_is_remembered_and_cleaned(
    db, monkeypatch
) -> None:
    from secretaria.models import PortalOrphanedMedia
    from secretaria.services import media_storage

    world = await _joined_visit(db)

    async def cannot_copy(source, target):
        raise media_storage.MediaStorageUnavailable("no credentials")

    monkeypatch.setattr(media_storage, "copy_object", cannot_copy)
    visit_key = media_storage.object_key_prefix(world.tenant_id, world.patient.id) + "abc123"
    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id,
        external_id=world.patient.external_id,
        text=None,
        attachment={"r2_object_key": visit_key, "filename": "exame.pdf"},
    )
    assert reply is not None and reply.attachment_lost
    async with db() as session:
        remembered = list(await session.execute(select(PortalOrphanedMedia)))
    assert [(r.object_key, r.reason) for (r,) in remembered] == [(visit_key, "rescope_unavailable")]
    assert world.patient.external_id not in repr(remembered[0][0].object_key)

    result, deleted, left = await _confirmed_cleanup(db, world, monkeypatch)
    assert result.status == "completed" and deleted == [visit_key] and left == []


async def test_m13_a_cleanup_without_storage_keeps_the_orphan_rows(db, monkeypatch) -> None:
    from secretaria.models import PortalOrphanedMedia
    from secretaria.services import media_storage
    from secretaria.services.tenant_patient_cleanup import cleanup_patients

    world = await _joined_visit(db)
    async with db() as session:
        session.add(
            PortalOrphanedMedia(
                tenant_id=world.tenant_id,
                object_key=f"brain-message/{world.tenant_id}/{uuid4()}/k",
                reason="visit_deleted",
            )
        )
        await session.commit()
    monkeypatch.setattr(media_storage, "is_configured", lambda: False)
    async with db() as session:
        result = await cleanup_patients(session, world.tenant_id)
    assert result.status == "blocked" and "attachment_storage_unconfigured" in result.blockers
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(PortalOrphanedMedia)) == 1
