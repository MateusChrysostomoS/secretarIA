"""TASK-115 Plano 3: the Portal code gate and the Pix-before promotion write one pending charge row.

Both write it in the SAME transaction that creates the appointment. A retried promotion
(`booking_promotion.promote` answering `created=False`) and a promotion that lost the deposit
claim to another worker never write a second row (Review Focus 4). Real SQLite rows, no mocks
of the ledger.
"""

from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from secretaria.config import Settings
from secretaria.models import (
    Appointment,
    AppointmentCharge,
    PixDeposit,
    PixDepositStatus,
    Tenant,
)
from secretaria.services import (
    appointment_charges,
    booking_hold as holds,
    booking_promotion,
    release_carry_check,
)
from secretaria.workers import tasks
from tests._patching import workers_ns
from tests.before_support import SLOT_END, SLOT_START, make_world
from tests.payments_support import make_sessionmaker


@pytest_asyncio.fixture
async def db(monkeypatch):
    engine, maker = await make_sessionmaker()
    for module in (workers_ns, holds, release_carry_check):
        monkeypatch.setattr(module, "async_session_factory", maker)
    monkeypatch.setattr(workers_ns, "get_settings", lambda: Settings(BOT_ALLOWLIST_WA_IDS=""))
    yield maker
    await engine.dispose()


class _Calendar:
    """Records the events it was asked to create; the slot is always free."""

    def __init__(self) -> None:
        self.created: list[str] = []

    async def has_conflict(self, start, end, ignore_event_id=None):
        return False

    async def create_event(self, start, end, summary, description="", **kwargs):
        event_id = kwargs.get("event_id") or f"evt-{len(self.created) + 1}"
        self.created.append(event_id)
        return {"id": event_id, "htmlLink": None}


async def _rows(db, model) -> list:
    async with db() as session:
        return list(await session.scalars(select(model)))


# ---- Portal code gate (`workers/shared/booking_hold.py::_promote_booking_hold`) ---------------


async def test_code_gate_promotion_writes_one_code_gate_charge(db, monkeypatch):
    calendar = _Calendar()

    async def appointment_calendar(*args, **kwargs):
        return calendar

    monkeypatch.setattr(workers_ns, "_appointment_calendar", appointment_calendar)
    async with db() as session:
        world = await make_world(session, channel="brain_message", timing="after")
    assert await holds.place_hold(
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        patient_id=world.patient.id,
        professional_id=None,
        appointment_type="Consulta",
        insurance=None,
        start_at=SLOT_START,
        end_at=SLOT_END,
    )
    async with db() as session:
        tenant = await session.get(Tenant, world.tenant_id)
    reply = tasks._ReplyContext(
        conversation_id=world.conversation.id,
        patient_ref=world.patient.external_id,
        inbound_body="123456",
        channel="brain_message",
        tenant_id=world.tenant_id,
    )

    extra = await tasks._promote_booking_hold(reply, tenant=tenant, waba_token=None, redis=None)

    assert "está confirmado" in extra
    (appointment,) = await _rows(db, Appointment)
    (charge,) = await _rows(db, AppointmentCharge)
    assert charge.appointment_id == appointment.id
    assert charge.tenant_id == world.tenant_id
    assert charge.source == appointment_charges.SOURCE_CODE_GATE
    assert charge.status == appointment_charges.STATUS_PENDING
    assert charge.event_id is None


# ---- Pix-before promotion (`services/booking_promotion.py::promote`) --------------------------


async def _paid_deposit(db):
    """A paid `before` deposit with no appointment yet, and the snapshot it promotes."""
    async with db() as session:
        world = await make_world(session)
        deposit = PixDeposit(
            id=uuid4(),
            tenant_id=world.tenant_id,
            patient_id=world.patient.id,
            conversation_id=world.conversation.id,
            asaas_payment_id=f"pay_{uuid4().hex[:8]}",
            provider="asaas",
            amount_cents=6000,
            percent_applied=30,
            status=PixDepositStatus.PAID,
        )
        session.add(deposit)
        await session.commit()
    snapshot = booking_promotion.BookingSnapshot(
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        patient_id=world.patient.id,
        professional_id=None,
        appointment_type="Consulta",
        insurance=None,
        attendee_name=None,
        start_at=SLOT_START,
        end_at=SLOT_END,
    )
    return world, deposit.id, snapshot


async def _promote(db, world, deposit_id, snapshot, calendar):
    async with db() as session:
        tenant = await session.get(Tenant, world.tenant_id)
        deposit = await session.get(PixDeposit, deposit_id)
        return await booking_promotion.promote(session, tenant, deposit, snapshot, calendar)


async def test_pix_promotion_writes_one_pix_before_charge(db):
    world, deposit_id, snapshot = await _paid_deposit(db)

    promoted = await _promote(db, world, deposit_id, snapshot, _Calendar())

    assert promoted.created is True
    (appointment,) = await _rows(db, Appointment)
    assert appointment.id == promoted.appointment.id
    (charge,) = await _rows(db, AppointmentCharge)
    assert charge.appointment_id == appointment.id
    assert charge.tenant_id == world.tenant_id
    assert charge.source == appointment_charges.SOURCE_PIX_BEFORE
    assert charge.status == appointment_charges.STATUS_PENDING
    assert charge.event_id is None


async def test_a_failed_charge_insert_rolls_the_pix_promotion_back(db, monkeypatch):
    """Same transaction as the claim: no charge row means no appointment and no claim either (the
    payment job retries the whole promotion)."""
    world, deposit_id, snapshot = await _paid_deposit(db)

    async def _boom(*args, **kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(appointment_charges, "record_pending_charge", _boom)

    with pytest.raises(RuntimeError):
        await _promote(db, world, deposit_id, snapshot, _Calendar())

    assert await _rows(db, Appointment) == []
    assert await _rows(db, AppointmentCharge) == []
    (deposit,) = await _rows(db, PixDeposit)
    assert deposit.appointment_id is None


async def test_pix_promotion_retry_writes_no_second_charge(db):
    """Review Focus 4: a replayed webhook / the sweep after a crash promotes again."""
    world, deposit_id, snapshot = await _paid_deposit(db)
    calendar = _Calendar()
    first = await _promote(db, world, deposit_id, snapshot, calendar)
    (charge_before,) = await _rows(db, AppointmentCharge)

    again = await _promote(db, world, deposit_id, snapshot, calendar)

    assert first.created is True
    assert again.created is False
    assert again.appointment.id == first.appointment.id
    assert [row.id for row in await _rows(db, Appointment)] == [first.appointment.id]
    (charge_after,) = await _rows(db, AppointmentCharge)
    assert charge_after.id == charge_before.id
    assert charge_after.appointment_id == first.appointment.id
    assert charge_after.source == appointment_charges.SOURCE_PIX_BEFORE


async def test_lost_promotion_claim_leaves_no_charge(db):
    """Two workers promote the same deposit: the one whose claim loses rolls its appointment back
    and leaves no charge of its own - the only row is the winner's."""
    world, deposit_id, snapshot = await _paid_deposit(db)
    calendar = _Calendar()
    async with db() as loser:
        # The losing worker read the deposit while it still pointed at no appointment...
        tenant = await loser.get(Tenant, world.tenant_id)
        stale_deposit = await loser.get(PixDeposit, deposit_id)
        assert stale_deposit.appointment_id is None
        # ...and the winning worker promoted and committed before the loser's claim ran.
        winner = await _promote(db, world, deposit_id, snapshot, calendar)

        lost = await booking_promotion.promote(loser, tenant, stale_deposit, snapshot, calendar)

    assert winner.created is True
    assert lost.created is False
    assert lost.appointment.id == winner.appointment.id
    # The loser DID reach the event and its own appointment row before the claim (the same
    # deterministic event id); the lost claim rolled that row back, so exactly the winner's
    # appointment and charge remain.
    assert calendar.created == [deposit_id.hex, deposit_id.hex]
    assert [row.id for row in await _rows(db, Appointment)] == [winner.appointment.id]
    (charge,) = await _rows(db, AppointmentCharge)
    assert charge.appointment_id == winner.appointment.id
    assert charge.source == appointment_charges.SOURCE_PIX_BEFORE
