# ruff: noqa: F811 - `db`/`env`/`_worker` are pytest fixtures imported from other test modules
"""TASK-107 S1, L02: what the patient does AFTER the join, with the REAL factories.

The earlier merge tests simulated the turn with INSERTs and a hook with a UUID that had no row.
These start from the real thing - `begin_payment`, the real inbound ladder
(`_persist_brain_message_inbound`), the real payment promotion, the real post-booking job - join
the visit, and then continue as the patient would, with the ACCOUNT's identifier:

  * Rule A (adoption): the visit's record BECOMES the account's, so a Pix wait, a question for
    the CPF, a consultation being confirmed all go on exactly where they were - same UUIDs;
  * Rule B (quiet join): a payment still being confirmed holds the join; when it is over the
    consultation, the confirmation and the payment notice are in the account's conversation and
    "Suas consultas" lists the consultation.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from arq import Retry
from sqlalchemy import delete, select, update

from secretaria.models import (
    Appointment,
    AppointmentStatus,
    BookingHold,
    Conversation,
    FlowState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    PixDeposit,
    PortalVisitMerge,
)
from secretaria.models.pix_deposit import FULFILLMENT_CONFIRMED, PixDepositStatus
from secretaria.plugins import post_booking
from secretaria.services.patient_context import load_upcoming_appointments
from secretaria.services.payments import (
    booking_charge,
    fulfillment,
    notify,
    payer_data as pdata,
    registry,
)
from secretaria.services.payments.provider import ChargeState, PaymentStatus
from secretaria.workers import tasks
from tests.before_support import SLOT_END, SLOT_START, make_world, new_charge
from tests.payments_support import FakeRedis
from tests.test_before_fulfillment import QUOTE, _paid_charge, db, env  # noqa: F401 - fixtures
from tests.test_payer_data_after import NeedyProvider
from tests.test_visit_merge import (  # noqa: F401 - fixtures
    ACCOUNT,
    _ctx,
    _JoinRedis,
    _worker,
)

REAL_DELIVER = notify.deliver
REAL_ENQUEUE = post_booking.enqueue_post_booking_hooks
DOCUMENT = "52998224725"  # a well-known valid test number, never a real person's


async def _portal_world(db, *, timing="before", provider="asaas", **kw):
    async with db() as session:
        world = await make_world(
            session, channel="brain_message", timing=timing, provider=provider, **kw
        )
        world.patient.lgpd_accepted_at = datetime.now(UTC)
        session.add(
            Message(
                conversation_id=world.conversation.id,
                direction=MessageDirection.INBOUND,
                sender=MessageSender.PATIENT,
                body="oi",
            )
        )
        await session.commit()
    return world


async def _begin_pix(db, world):
    started = await booking_charge.begin_payment(
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        patient_id=world.patient.id,
        quote=QUOTE,
        professional_id=None,
        appointment_type="Consulta",
        insurance=None,
        attendee_name=None,
        start_at=SLOT_START,
        end_at=SLOT_END,
    )
    async with db() as session:
        conversation = await session.get(Conversation, world.conversation.id)
        conversation.flow_state = FlowState.AWAITING_DEPOSIT
        conversation.flow_selected_type = "Consulta"
        conversation.flow_selected_day = "2030-03-04"
        conversation.flow_selected_slot = "2030-03-04T10:00"
        await session.commit()
    return started.deposit_id


async def _account(db, tenant_id) -> tuple[Patient, Conversation]:
    """The account's record at this clinic: it accepted the terms, so it has CONTENT (Rule B)."""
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
        session.add(conversation)
        await session.commit()
        return account, conversation


async def _row(db) -> PortalVisitMerge:
    async with db() as session:
        return await session.scalar(select(PortalVisitMerge))


def _ledger_free(monkeypatch) -> None:
    from tests._patching import workers_ns

    async def _claim(key):
        return True

    monkeypatch.setattr(workers_ns, "_claim_event", _claim)


# --- Rule A -------------------------------------------------------------------------------


async def test_the_pix_card_tap_after_adoption_reaches_the_wait_of_that_very_charge(
    db, env, _worker
) -> None:
    """A visit that asked for a Pix and is waiting for the payment is adopted by an account with
    no record. The patient, now known as the ACCOUNT, taps "Já paguei": the turn is the Pix
    wait's turn for THAT charge, in the SAME conversation."""
    world = await _portal_world(db)
    deposit_id = await _begin_pix(db, world)
    visit_handle = world.patient.external_id

    await tasks.merge_brain_message_visit(_ctx(), str(world.tenant_id), visit_handle, ACCOUNT)

    assert (await _row(db)).outcome == "adopted"
    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id, external_id=ACCOUNT, text="Já paguei"
    )
    assert reply is not None
    assert reply.deposit_wait_action == "paid"
    assert reply.deposit_wait_id == deposit_id
    assert reply.conversation_id == world.conversation.id
    assert reply.patient_ref == ACCOUNT
    async with db() as session:
        conversation = await session.get(Conversation, world.conversation.id)
        deposit = await session.get(PixDeposit, deposit_id)
    assert conversation.flow_state == FlowState.AWAITING_DEPOSIT  # not reset to a menu
    assert deposit.conversation_id == world.conversation.id


async def test_the_cpf_answered_as_the_account_after_adoption_issues_the_charge(
    db, env, _worker, monkeypatch
) -> None:
    """A visit booked, and was asked for the CPF before the Pix (`after` timing). The account
    adopts it. The patient answers the CPF as the ACCOUNT: the Redis pointer "this answer is for
    consultation X" (keyed by the conversation's UUID) still works, so the charge is created
    and the Pix lands in the same conversation."""
    provider = NeedyProvider(name="asaas")
    provider.needs = ("document",)
    provider.created_charge = new_charge()
    provider.state = ChargeState(PaymentStatus.PENDING)
    monkeypatch.setitem(registry._PROVIDERS, "asaas", provider)
    monkeypatch.setattr(notify, "deliver", REAL_DELIVER)
    world = await _portal_world(db, timing="after")
    redis = FakeRedis()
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
        conversation = await session.get(Conversation, world.conversation.id)
        conversation.flow_state = FlowState.AWAITING_PAYER_DATA
        conversation.flow_step = pdata.step_for("after", "document", 0)
        await session.commit()
    assert await pdata.remember_pending(
        redis,
        appointment_id=appointment.id,
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
    )

    await tasks.merge_brain_message_visit(
        _ctx(), str(world.tenant_id), world.patient.external_id, ACCOUNT
    )
    assert (await _row(db)).outcome == "adopted"

    reply = await tasks._persist_brain_message_inbound(
        tenant_id=world.tenant_id, external_id=ACCOUNT, text="529.982.247-25"
    )
    assert (reply.payer_data_action, reply.payer_data_timing) == ("captured_after", "after")
    assert reply.conversation_id == world.conversation.id
    async with db() as session:
        tenant = await session.get(type(world.tenant), world.tenant_id)
    await tasks._handle_payer_data(reply, tenant=tenant, waba_token="wt", redis=redis)

    async with db() as session:
        (deposit,) = list(await session.scalars(select(PixDeposit)))
        bodies = list(
            await session.scalars(
                select(Message.body).where(Message.conversation_id == world.conversation.id)
            )
        )
    assert deposit.appointment_id == appointment.id and deposit.deposit_timing == "after"
    assert provider.calls[-1][1].payer_document == DOCUMENT  # only the provider received it
    assert any("PIXCOPIAECOLA" in body for body in bodies)  # the Pix is in the same conversation
    assert redis.store == {}


# --- Rule B ---------------------------------------------------------------------------------


async def test_a_visit_whose_payment_is_confirmed_then_joins_and_the_account_has_everything(
    db, env, _worker, monkeypatch
) -> None:
    """The visit marked with a `before` Pix, paid it (REAL promotion: the consultation, the
    confirmation and the payment notice are written into the visit's conversation, the hooks
    job is enqueued). The join first waits for the payment being confirmed, then for the hooks
    job, then joins: the account has the consultation, the confirmation and the notice, and
    "Suas consultas" lists it."""
    monkeypatch.setattr(notify, "deliver", REAL_DELIVER)
    monkeypatch.setattr(post_booking, "enqueue_post_booking_hooks", REAL_ENQUEUE)
    _ledger_free(monkeypatch)
    world = await _portal_world(db)
    account, account_conv = await _account(db, world.tenant_id)
    deposit_id = await _paid_charge(db, world)  # PAID, fulfillment `promoting`
    redis = _JoinRedis()
    visit_handle = world.patient.external_id

    # 1. the payment is still being confirmed: the join waits, nothing moves
    await tasks.merge_brain_message_visit(_ctx(redis), str(world.tenant_id), visit_handle, ACCOUNT)
    assert (await _row(db)).wait_reason == "paid_unconfirmed"

    # 2. the REAL promotion runs; its hooks job holds the visit
    async with db() as session:
        outcome = await fulfillment.fulfill_paid_charge(session, deposit_id=deposit_id, redis=redis)
    assert outcome == "promoted"
    ((job_name, job_args, job_kwargs),) = redis.jobs
    assert job_name == "run_post_booking_hooks" and job_kwargs["portal_ref"] == visit_handle
    with pytest.raises(Retry):
        await tasks.merge_brain_message_visit(
            _ctx(redis), str(world.tenant_id), visit_handle, ACCOUNT
        )
    assert (await _row(db)).wait_reason == "busy"

    # 3. the hooks job runs and lets go; now the visit is quiet
    async def _hooks(ctx, tenant_id, appointment_id, source="agent"):
        return None

    monkeypatch.setattr(post_booking, "_run_post_booking_hooks", _hooks)
    monkeypatch.setattr(post_booking, "async_session_factory", db)
    await post_booking.run_post_booking_hooks({"redis": redis}, *job_args, **job_kwargs)
    await tasks.merge_brain_message_visit(_ctx(redis), str(world.tenant_id), visit_handle, ACCOUNT)

    row = await _row(db)
    assert (row.state, row.outcome) == ("merged", "carried")
    async with db() as session:
        (appointment,) = list(await session.scalars(select(Appointment)))
        deposit = await session.get(PixDeposit, deposit_id)
        bodies = list(
            await session.scalars(
                select(Message.body)
                .where(Message.conversation_id == account_conv.id)
                .order_by(Message.created_at)
            )
        )
        upcoming = await load_upcoming_appointments(session, world.tenant_id, account.id)
    assert deposit.fulfillment_status == FULFILLMENT_CONFIRMED
    assert (appointment.patient_id, appointment.conversation_id) == (account.id, account_conv.id)
    assert any("Pagamento recebido" in body for body in bodies)  # the payment notice
    assert any("04/03/2030" in body for body in bodies)  # the confirmation, in the account
    # "Suas consultas" as the account lists the consultation
    assert [row["id"] for row in upcoming] == [str(appointment.id)]


async def test_a_visit_in_the_pix_wait_is_not_joined_until_the_wait_is_over(
    db, env, _worker, monkeypatch
) -> None:
    """While the Pix is open (its window still has 20 minutes) the visit waits; when the window
    ends unpaid and the expiry cleared the step, the very next evaluation joins it (the dead
    charge alone follows the account, as it always did)."""
    _ledger_free(monkeypatch)
    world = await _portal_world(db)
    account, _ = await _account(db, world.tenant_id)
    deposit_id = await _begin_pix(db, world)
    visit_handle = world.patient.external_id
    async with db() as session:
        await session.execute(
            update(PixDeposit)
            .where(PixDeposit.id == deposit_id)
            .values(expires_at=datetime.now(UTC) + timedelta(minutes=20))
        )
        await session.commit()

    await tasks.merge_brain_message_visit(_ctx(), str(world.tenant_id), visit_handle, ACCOUNT)
    row = await _row(db)
    assert (row.state, row.wait_reason) == ("waiting", "flow")
    async with db() as session:
        assert (await session.get(PixDeposit, deposit_id)).patient_id == world.patient.id

    # the window ends unpaid: the expiry job's effects (charge expired, step cleared, hold gone)
    async with db() as session:
        await session.execute(
            update(PixDeposit)
            .where(PixDeposit.id == deposit_id)
            .values(
                expires_at=datetime.now(UTC) - timedelta(minutes=1), status=PixDepositStatus.EXPIRED
            )
        )
        await session.execute(
            update(Conversation)
            .where(Conversation.id == world.conversation.id)
            .values(flow_state=FlowState.IDLE, flow_step=None)
        )
        await session.execute(delete(BookingHold))
        await session.commit()
    await tasks.merge_brain_message_visit(_ctx(), str(world.tenant_id), visit_handle, ACCOUNT)
    row = await _row(db)
    assert row.state == "merged"
    async with db() as session:
        assert (await session.get(PixDeposit, deposit_id)).patient_id == account.id
