"""TASK-115 Plano 3: "Manter horario" moves the pending charge, "Marcar outra" voids it.

`accept_keep` is a staff action (API): it only MOVES an existing row, never records one.
"Marcar outra" cancels the replaced appointment (the new booking gets its own row).
Real SQLite rows, no mocks of the ledger.
"""

from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select

from secretaria.ai.formatter import TextBubble
from secretaria.models import Appointment, AppointmentCharge, FlowState, Tenant
from secretaria.models.deposit_release_offer import DepositReleaseOffer
from secretaria.services import (
    appointment_charges,
    booking_promotion,
    release_keep as rk,
    release_offer as ro,
)
from secretaria.services.flow_router import FlowRouterResult
from secretaria.workers import tasks
from tests._reminder_fixtures import db as flow_db  # noqa: F401
from tests._reminders_r3 import set_conversation, wire
from tests._reminders_v2 import WA_ID, seed_world
from tests.payments_support import make_sessionmaker
from tests.release_offer_support import T, make_released

TAP = T + timedelta(hours=1)
NOW = T + timedelta(hours=2)


class _Calendar:
    async def check_availability(self, start, end, max_results=50):
        return []

    async def create_event(
        self, start, end, summary, description="", reminders=None, *, event_id=None
    ):
        return {"id": event_id, "htmlLink": f"https://calendar.google.com/{event_id}"}

    async def cancel_event(self, event_id):
        return None


# ---------------------------------------------------------------- "Manter horario"


@pytest_asyncio.fixture
async def kdb():
    engine, maker = await make_sessionmaker()
    yield maker
    await engine.dispose()


@pytest.fixture
def calendar(monkeypatch) -> _Calendar:
    owner = _Calendar()

    async def _for_booking(session, tenant, professional_id):
        return owner

    monkeypatch.setattr(booking_promotion, "calendar_for_booking", _for_booking)
    return owner


async def _requested(kdb, *, with_charge: bool):
    async with kdb() as session:
        released = await make_released(session)
        if with_charge:
            await appointment_charges.record_pending_charge(
                session, released.appointment, source=appointment_charges.SOURCE_FLOW
            )
        offer = await ro.open_offer(
            session,
            tenant=released.tenant,
            appointment=released.appointment,
            deposit=released.deposit,
            now=T,
        )
        await ro.request_keep(session, offer=offer, now=TAP)
        await session.commit()
    return released, offer


async def _accept(kdb, released, offer_id):
    async with kdb() as session:
        offer = await session.get(DepositReleaseOffer, offer_id)
        tenant = await session.get(Tenant, released.tenant_id)
        return await rk.accept_keep(session, tenant=tenant, offer=offer, resolved_by="Ana", now=NOW)


async def _all_charges(maker) -> list[AppointmentCharge]:
    async with maker() as session:
        return list(await session.scalars(select(AppointmentCharge)))


async def test_keep_moves_the_pending_charge_to_the_new_row(kdb, calendar):
    released, offer = await _requested(kdb, with_charge=True)

    result = await _accept(kdb, released, offer.id)

    assert result.outcome == rk.ACCEPT_KEPT
    (charge,) = await _all_charges(kdb)
    assert charge.appointment_id == result.appointment.id
    assert charge.appointment_id != released.appointment.id
    assert charge.status == appointment_charges.STATUS_PENDING
    assert charge.event_id is None


async def test_keep_of_a_staff_booking_creates_no_charge(kdb, calendar):
    released, offer = await _requested(kdb, with_charge=False)

    result = await _accept(kdb, released, offer.id)

    assert result.outcome == rk.ACCEPT_KEPT
    assert await _all_charges(kdb) == []


async def test_keep_lost_claim_moves_nothing(kdb, calendar, monkeypatch):
    released, offer = await _requested(kdb, with_charge=True)

    async def _lost(*args, **kwargs):
        return False

    monkeypatch.setattr(rk.release_offer, "claim_keep", _lost)

    result = await _accept(kdb, released, offer.id)

    assert result.outcome != rk.ACCEPT_KEPT
    (charge,) = await _all_charges(kdb)
    assert charge.appointment_id == released.appointment.id
    assert charge.status == appointment_charges.STATUS_PENDING


# ---------------------------------------------------------------- "Marcar outra"


@pytest.fixture
def flow_calendar(monkeypatch, flow_db):  # noqa: F811
    return wire(monkeypatch, flow_db)


def _future(days: int = 3) -> datetime:
    return datetime.now(UTC) + timedelta(days=days)


def _booking(event_id: str, start: datetime) -> FlowRouterResult:
    return FlowRouterResult(
        action="reply",
        bubbles=[TextBubble(body="ok")],
        flow_state=FlowState.IDLE,
        appointment={
            "google_event_id": event_id,
            "appointment_type": "Consulta",
            "start_at": start,
            "end_at": start + timedelta(minutes=30),
        },
    )


async def _confirm(world, result) -> None:
    reply = tasks._ReplyContext(
        conversation_id=world.conversation.id, patient_ref=WA_ID, inbound_body="Confirmar"
    )
    await tasks._apply_flow_result(reply, result, WA_ID, tenant=world.tenant, waba_token="t")


async def test_marcar_outra_voids_old_and_new_gets_its_own(flow_db, flow_calendar):  # noqa: F811
    world = await seed_world(flow_db, start_at=_future(), google_event_id="evt-seed")
    # The bot booked the original consultation: it has its own pending row.
    await _confirm(world, _booking("evt-old", _future(4)))
    async with flow_db() as session:
        old = await session.scalar(
            select(Appointment).where(Appointment.google_event_id == "evt-old")
        )
    await set_conversation(
        flow_db,
        world,
        flow_state=FlowState.SERVICE_CATALOG,
        flow_replaces_appointment_id=old.id,
    )

    await _confirm(world, _booking("evt-new", _future(8)))

    async with flow_db() as session:
        new = await session.scalar(
            select(Appointment).where(Appointment.google_event_id == "evt-new")
        )
        rows = {row.appointment_id: row for row in await session.scalars(select(AppointmentCharge))}
    assert set(rows) == {old.id, new.id}
    assert rows[old.id].status == appointment_charges.STATUS_VOID
    assert rows[old.id].void_reason == appointment_charges.VOID_REPLACED
    assert rows[old.id].voided_at is not None
    assert rows[new.id].status == appointment_charges.STATUS_PENDING
    assert rows[new.id].source == appointment_charges.SOURCE_FLOW
