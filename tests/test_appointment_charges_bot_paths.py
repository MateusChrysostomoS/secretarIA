"""TASK-115 Plano 3: the LLM tool and the deterministic flow write one pending charge row.

Both paths write it in the SAME transaction that creates the appointment, so a failed
charge insert takes the appointment down with it. Real SQLite rows, no mocks of the ledger.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from secretaria.ai import tools
from secretaria.ai.formatter import TextBubble
from secretaria.models import Appointment, AppointmentCharge, FlowState
from secretaria.services import appointment_charges
from secretaria.services.flow_router import FlowRouterResult
from secretaria.workers import tasks
from tests._reminder_fixtures import db  # noqa: F401
from tests._reminders_r3 import wire
from tests._reminders_v2 import WA_ID, seed_world


@pytest.fixture(autouse=True)
def _wire(monkeypatch, db):  # noqa: F811
    wire(monkeypatch, db)


def _future() -> datetime:
    return datetime.now(UTC) + timedelta(days=3)


async def _charges(db, tenant_id) -> list[AppointmentCharge]:  # noqa: F811
    async with db() as session:
        rows = await session.scalars(
            select(AppointmentCharge).where(AppointmentCharge.tenant_id == tenant_id)
        )
        return list(rows)


async def _appointments(db, tenant_id, google_event_id) -> list[Appointment]:  # noqa: F811
    async with db() as session:
        rows = await session.scalars(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id,
                Appointment.google_event_id == google_event_id,
            )
        )
        return list(rows)


async def _llm_book(world, event_id: str, start: datetime) -> None:
    tenant_token = tools._tenant_id_ctx.set(world.tenant.id)
    conv_token = tools._conversation_id_ctx.set(world.conversation.id)
    try:
        await tools._persist_appointment(
            {"id": event_id}, start, start + timedelta(minutes=30), "Consulta"
        )
    finally:
        tools._conversation_id_ctx.reset(conv_token)
        tools._tenant_id_ctx.reset(tenant_token)


def _flow_reply(world) -> tasks._ReplyContext:
    return tasks._ReplyContext(
        conversation_id=world.conversation.id, patient_ref=WA_ID, inbound_body="Confirmar"
    )


async def _flow_book(world, event_id: str, start: datetime) -> None:
    result = FlowRouterResult(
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
    await tasks._apply_flow_result(
        _flow_reply(world), result, WA_ID, tenant=world.tenant, waba_token="t"
    )


async def test_llm_tool_booking_writes_one_agent_charge(db):  # noqa: F811
    world = await seed_world(db, start_at=_future())
    start = _future() + timedelta(days=1)

    await _llm_book(world, "evt-llm", start)

    booked = await _appointments(db, world.tenant.id, "evt-llm")
    assert len(booked) == 1
    charges = await _charges(db, world.tenant.id)
    # The seeded appointment is staff-side fixture data: only the bot booking has a row.
    assert len(charges) == 1
    assert charges[0].appointment_id == booked[0].id
    assert charges[0].source == appointment_charges.SOURCE_AGENT
    assert charges[0].status == appointment_charges.STATUS_PENDING


async def test_flow_booking_writes_one_flow_charge(db):  # noqa: F811
    world = await seed_world(db, start_at=_future())
    start = _future() + timedelta(days=1)

    await _flow_book(world, "evt-flow", start)

    booked = await _appointments(db, world.tenant.id, "evt-flow")
    assert len(booked) == 1
    charges = await _charges(db, world.tenant.id)
    assert len(charges) == 1
    assert charges[0].appointment_id == booked[0].id
    assert charges[0].source == appointment_charges.SOURCE_FLOW
    assert charges[0].status == appointment_charges.STATUS_PENDING


async def test_flow_reschedule_writes_no_new_charge(db):  # noqa: F811
    """The reschedule UPDATEs the same appointment row in place, so nothing moves or is added."""
    world = await seed_world(db, start_at=_future())
    start = _future() + timedelta(days=1)
    await _flow_book(world, "evt-resched", start)
    before = await _charges(db, world.tenant.id)
    assert len(before) == 1

    new_start = start + timedelta(days=2)
    result = FlowRouterResult(
        action="reply",
        bubbles=[],
        appointment_reschedule={
            "google_event_id": "evt-resched",
            "start_at": new_start,
            "end_at": new_start + timedelta(minutes=30),
        },
    )
    await tasks._apply_flow_result(
        _flow_reply(world), result, WA_ID, tenant=world.tenant, waba_token="t"
    )

    after = await _charges(db, world.tenant.id)
    assert len(after) == 1
    assert after[0].id == before[0].id
    assert after[0].appointment_id == before[0].appointment_id
    booked = await _appointments(db, world.tenant.id, "evt-resched")
    assert [row.id for row in booked] == [after[0].appointment_id]
    assert booked[0].start_at.replace(tzinfo=UTC) == new_start


async def test_a_failed_charge_insert_rolls_the_appointment_back_too(db, monkeypatch):  # noqa: F811
    """Same transaction: no charge row means no appointment row either."""
    world = await seed_world(db, start_at=_future())

    async def _boom(*args, **kwargs):
        raise RuntimeError("ledger down")

    monkeypatch.setattr(appointment_charges, "record_pending_charge", _boom)

    await _llm_book(world, "evt-rollback", _future() + timedelta(days=1))

    assert await _appointments(db, world.tenant.id, "evt-rollback") == []
    assert await _charges(db, world.tenant.id) == []
