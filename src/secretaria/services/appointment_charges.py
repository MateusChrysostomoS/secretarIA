"""Per-appointment billing ledger: write side (TASK-115 Plano 3).

The bot's booking paths call these inside THEIR transaction; nothing here commits. One
`AppointmentCharge` row per appointment booked by the secretary (see
`models/appointment_charge.py`); a worker cron reports pending rows to brain-api.

A row may only be re-pointed or voided while it is untouched: `pending` and `event_id IS
NULL` (the cron freezes `event_id` on the first attempt, after which brain-api may already
hold the event, so the row is no longer ours to change).
"""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.models.appointment import Appointment
from secretaria.models.appointment_charge import (
    CHARGE_SOURCE_AGENT,
    CHARGE_SOURCE_CODE_GATE,
    CHARGE_SOURCE_FLOW,
    CHARGE_SOURCE_PIX_BEFORE,
    CHARGE_SOURCES,
    CHARGE_STATUS_PENDING,
    CHARGE_STATUS_SENT,
    CHARGE_STATUS_VOID,
    AppointmentCharge,
)

SOURCE_AGENT = CHARGE_SOURCE_AGENT
SOURCE_FLOW = CHARGE_SOURCE_FLOW
SOURCE_CODE_GATE = CHARGE_SOURCE_CODE_GATE
SOURCE_PIX_BEFORE = CHARGE_SOURCE_PIX_BEFORE

STATUS_PENDING = CHARGE_STATUS_PENDING
STATUS_SENT = CHARGE_STATUS_SENT
STATUS_VOID = CHARGE_STATUS_VOID

# Why a row was voided (`void_reason`).
VOID_CANCELLED = "cancelled"
VOID_REPLACED = "replaced"
VOID_BLOCK = "block"
VOID_DELETED = "deleted"
VOID_EXCLUDED = "excluded_tenant"
VOID_BILLING_DISABLED = "billing_disabled"

# The brain-api usage feature this ledger reports.
FEATURE_BOOKED_APPOINTMENTS = "booked_appointments"


def charge_event_id(appointment_id: UUID) -> str:
    """The idempotency key brain-api dedupes on, frozen on the row at the first attempt."""
    return f"appt:{appointment_id}"


async def record_pending_charge(
    session: AsyncSession, appointment: Appointment, *, source: str
) -> None:
    """Write the ledger row for a secretary booking, inside the caller's transaction.

    A no-op when the appointment already has a row (a replayed turn or a retried promotion
    must never double-charge). Flushes first when the appointment has no id yet. Never commits.
    """
    if source not in CHARGE_SOURCES:
        raise ValueError(f"unknown appointment charge source: {source!r}")
    if appointment.id is None:
        await session.flush()
    existing = await session.scalar(
        select(AppointmentCharge.id).where(AppointmentCharge.appointment_id == appointment.id)
    )
    if existing is not None:
        return
    session.add(
        AppointmentCharge(
            tenant_id=appointment.tenant_id,
            appointment_id=appointment.id,
            source=source,
            status=STATUS_PENDING,
            attempts=0,
        )
    )
    await session.flush()


async def move_pending_charge(
    session: AsyncSession, *, from_appointment_id: UUID, to_appointment: Appointment
) -> bool:
    """ "Manter": re-point an untouched pending row to the replacement appointment.

    Only a `pending` row with no `event_id` of the same tenant moves; returns whether one did.
    Never commits.
    """
    if to_appointment.id is None:
        await session.flush()
    result = await session.execute(
        update(AppointmentCharge)
        .where(
            AppointmentCharge.appointment_id == from_appointment_id,
            AppointmentCharge.tenant_id == to_appointment.tenant_id,
            AppointmentCharge.status == STATUS_PENDING,
            AppointmentCharge.event_id.is_(None),
        )
        .values(appointment_id=to_appointment.id)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


async def void_pending_charge(
    session: AsyncSession, appointment_id: UUID, *, reason: str, now: datetime
) -> bool:
    """Void an untouched pending row ("Marcar outra", cancellation); returns whether one was.

    Never commits.
    """
    result = await session.execute(
        update(AppointmentCharge)
        .where(
            AppointmentCharge.appointment_id == appointment_id,
            AppointmentCharge.status == STATUS_PENDING,
            AppointmentCharge.event_id.is_(None),
        )
        .values(status=STATUS_VOID, void_reason=reason, voided_at=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1
