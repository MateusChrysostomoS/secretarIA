"""Turning a paid reservation into a consultation (spec sections 4.2 item 2, 9 and 10).

In `before` timing the appointment does not exist until the deposit is paid. This module is the
promotion core, free of any inbound message: the caller is a payment (`fulfillment.py`, driven
by a webhook, the reconciliation job or a sweep), never a turn of the conversation.

The promotion is IDEMPOTENT by construction, which is the whole point:

* the Google event id is DETERMINISTIC (the deposit id in hex), so a retry - a replayed
  webhook, the sweep after a crash - finds the event it already created instead of duplicating
  it (`CalendarService.create_event(event_id=...)` treats Google's 409 as success);
* the `Appointment` row is written in the same transaction as the atomic claim
  `UPDATE pix_deposits SET appointment_id = :id WHERE appointment_id IS NULL`: two workers can
  both insert a row, exactly ONE claim wins and the loser rolls its row back;
* before anything is created the slot is REVALIDATED against Google and against the live holds
  of other reservations (a doctor may have typed an event straight into Google, or a late
  payment may find the slot gone): a taken slot is never double-booked, it becomes an attention
  item for the clinic (`fulfillment.py`).

Nothing here sends a message or enqueues a hook: `promote` returns what happened and the
caller does the rest, each step behind its own idempotency guard.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.logging import get_logger
from secretaria.models import (
    Appointment,
    AppointmentStatus,
    Patient,
    PixDeposit,
    Professional,
    Tenant,
)
from secretaria.services import appointment_charges, booking_hold, open_slot, unit_booking
from secretaria.services.calendar import (
    CalendarService,
    build_event_description,
    build_patient_calendar_link,
    build_patient_link_details,
)
from secretaria.services.insurance_acceptance import booking_refused_by_ids, log_refusal
from secretaria.services.insurance_catalog import resolve_booking_plan_ids
from secretaria.services.local_calendar import LocalCalendarService, create_event_exclusive
from secretaria.services.service_catalog import (
    entry_service_id,
    load_service_catalog,
    normalize as normalize_service_name,
)
from secretaria.services.tenant_config import (
    active_appointment_types,
    load_tenant_config,
    professional_appointment_types,
    resolve_professional_calendar,
)

logger = get_logger(__name__)


@dataclass(frozen=True)
class BookingSnapshot:
    """What the promotion needs, read from `pix_deposits.booking_snapshot` (the hold may
    already have been swept by another conversation). Never carries the patient's name."""

    tenant_id: UUID
    conversation_id: UUID | None
    patient_id: UUID | None
    professional_id: UUID | None
    appointment_type: str
    insurance: str | None
    attendee_name: str | None
    start_at: datetime
    end_at: datetime
    # TASK-083 spec §8: the unit the patient chose (absent from snapshots without one).
    unit_id: UUID | None = None

    @classmethod
    def from_deposit(cls, deposit: PixDeposit) -> "BookingSnapshot | None":
        """None when the snapshot is missing or unreadable (an orphan payment, spec 10)."""
        raw = deposit.booking_snapshot
        if not isinstance(raw, dict):
            return None
        try:
            start_at = datetime.fromisoformat(raw["start_at"])
            end_at = datetime.fromisoformat(raw["end_at"])
            professional_id = raw.get("professional_id")
            conversation_id = raw.get("conversation_id")
            appointment_type = str(raw.get("appointment_type") or "Consulta")
            unit_id = UUID(raw["unit_id"]) if raw.get("unit_id") else None
        except (KeyError, TypeError, ValueError):
            return None
        return cls(
            tenant_id=deposit.tenant_id,
            conversation_id=UUID(conversation_id) if conversation_id else None,
            patient_id=deposit.patient_id,
            professional_id=UUID(professional_id) if professional_id else None,
            appointment_type=appointment_type,
            insurance=raw.get("insurance"),
            attendee_name=raw.get("attendee_name"),
            start_at=start_at,
            end_at=end_at,
            unit_id=unit_id,
        )


def event_id_for(deposit_id: UUID, *, calendar: CalendarService | None = None) -> str:
    """The deterministic Google event id of a deposit: 32 lowercase hex characters, inside
    Google's base32hex alphabet (a-v, 0-9) and its 5..1024 length rule."""
    if isinstance(calendar, LocalCalendarService):
        return f"loc_{deposit_id.hex}"
    return deposit_id.hex


async def calendar_for_booking(
    session: AsyncSession, tenant: Tenant, professional_id: UUID | None
) -> CalendarService | None:
    """The calendar the booking belongs to (the professional's own, else the clinic's), or None
    when it cannot be built. The same construction `workers/tasks.py::_appointment_calendar`
    uses, without the worker context."""
    try:
        config = await load_tenant_config(session, tenant)
        if professional_id is not None:
            professional = await session.get(Professional, professional_id)
            if professional is None or professional.tenant_id != tenant.id:
                return None
            return await resolve_professional_calendar(
                session, tenant, professional, tenant_config=config
            )
        if not config:
            return None
        return CalendarService.from_tenant_config(config)
    except Exception as exc:  # noqa: BLE001
        logger.warning("promotion_calendar_failed", error_type=type(exc).__name__)
        return None


async def slot_conflict(
    session: AsyncSession,
    calendar: CalendarService,
    snapshot: BookingSnapshot,
    *,
    deposit: PixDeposit,
) -> str | None:
    """Why the slot is no longer bookable, or None when it is free.

    `"past"`: the slot has already started. `"calendar"`: an event of somebody else overlaps
    it on Google (OUR deterministic event does
    not count: it is the retry of a promotion that already got that far). `"hold"`: another
    reservation holds an overlapping window. Raises `CalendarUnavailableError` untouched: the
    caller retries, it does not guess.
    """
    start = snapshot.start_at
    started = start if start.tzinfo else start.replace(tzinfo=UTC)
    if started <= datetime.now(UTC):
        # A payment that arrives after the slot began (a Pix that outlived it, or a late payment
        # of a voided charge) must never create a consultation in the past: the clinic decides.
        return "past"
    own_event = event_id_for(deposit.id, calendar=calendar)
    events = await calendar.check_availability(snapshot.start_at, snapshot.end_at)
    if any(event.get("id") != own_event for event in events):
        return "calendar"
    if await booking_hold.live_hold_overlaps(
        session,
        snapshot.tenant_id,
        snapshot.start_at,
        snapshot.end_at,
        professional_id=snapshot.professional_id,
        exclude_charge_id=deposit.id,
    ):
        return "hold"
    return None


async def booking_service_id(
    session: AsyncSession,
    tenant_id: UUID,
    professional_id: UUID | None,
    service_name: str | None,
) -> UUID | None:
    """The catalog service a booking's service NAME points at, as this doctor offers it.

    TASK-086: a booking (hold, Pix snapshot) carries the service by name; the acceptance matrix
    is keyed by the catalog service id. Resolved the way the flow and the hub edit see it - the
    doctor's own entries (`professional_appointment_types`, catalog-resolved), else the clinic's
    - so an unlinked legacy entry, an unknown name or another clinic's doctor answers None
    ("outside the matrix": never refused). Tenant-scoped reads only.
    """
    if not service_name or not str(service_name).strip():
        return None
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return None
    owner = await session.get(Professional, professional_id) if professional_id else None
    if owner is not None and owner.tenant_id != tenant_id:
        return None
    catalog = await load_service_catalog(session, tenant_id)
    offered = (
        professional_appointment_types(owner, tenant, catalog or None)
        if owner is not None
        else active_appointment_types(tenant, catalog or None)
    )
    key = normalize_service_name(service_name)
    entry = next((e for e in offered if normalize_service_name(e.get("name")) == key), None)
    return entry_service_id(entry) if entry is not None else None


@dataclass(frozen=True)
class Promotion:
    appointment: Appointment
    created: bool  # False: a previous attempt already made it (retry)


async def promote(
    session: AsyncSession,
    tenant: Tenant,
    deposit: PixDeposit,
    snapshot: BookingSnapshot,
    calendar: CalendarService,
) -> Promotion:
    """Create the event (deterministic id) and the appointment, and claim them on the deposit.

    Commits. If the deposit already points at an appointment the call is a no-op returning it.
    A `CalendarUnavailableError` from Google propagates before anything is written.
    """
    if deposit.appointment_id is not None:
        existing = await session.get(Appointment, deposit.appointment_id)
        if existing is not None:
            return Promotion(existing, created=False)

    patient = await session.get(Patient, snapshot.patient_id) if snapshot.patient_id else None
    # TASK-083: the chosen unit's id on a secretarIA event, its location on a Google event.
    unit = await unit_booking.tenant_unit(session, tenant.id, snapshot.unit_id)
    calendar = unit_booking.scoped_calendar(calendar, unit, with_hours=False)
    display = snapshot.attendee_name or (patient.name if patient is not None else None)
    summary = (
        f"{snapshot.appointment_type} - {display}" if display else snapshot.appointment_type
    )
    # TASK-083 follow-up: a paid booking AT A UNIT gets the event description every other booking
    # path writes, with where and with whom. Without a unit it stays exactly as before (none).
    where = await unit_booking.booking_unit_fields(
        session, tenant.id, snapshot.unit_id, snapshot.professional_id
    )
    description = (
        build_event_description(
            service=snapshot.appointment_type,
            insurance=snapshot.insurance,
            attendee_name=snapshot.attendee_name,
            **where,
        )
        if where
        else ""
    )
    event = await create_event_exclusive(
        calendar,
        start=snapshot.start_at,
        end=snapshot.end_at,
        summary=summary,
        description=description,
        event_id=event_id_for(deposit.id, calendar=calendar),
    )
    google_event_id = event.get("id") or event_id_for(deposit.id, calendar=calendar)

    plan_id, professional_plan_id = await resolve_booking_plan_ids(
        session, tenant.id, snapshot.insurance, snapshot.professional_id
    )
    appointment = Appointment(
        id=uuid4(),
        tenant_id=tenant.id,
        patient_id=snapshot.patient_id,
        conversation_id=snapshot.conversation_id,
        google_event_id=google_event_id,
        google_event_link=event.get("htmlLink"),
        appointment_type=snapshot.appointment_type[:120],
        start_at=snapshot.start_at,
        end_at=snapshot.end_at,
        # A Portal patient has no phone (`appointments.phone` is VARCHAR(32): never a UUID).
        phone=patient.wa_id if patient is not None else None,
        professional_id=snapshot.professional_id,
        insurance=snapshot.insurance,
        insurance_plan_id=plan_id,
        insurance_professional_plan_id=professional_plan_id,
        attendee_name=snapshot.attendee_name,
        status=AppointmentStatus.SCHEDULED,
        unit_id=unit.id if unit is not None else None,
    )
    session.add(appointment)
    await session.flush()
    claimed = await session.execute(
        update(PixDeposit)
        .where(
            PixDeposit.id == deposit.id,
            PixDeposit.tenant_id == tenant.id,
            PixDeposit.appointment_id.is_(None),
        )
        .values(appointment_id=appointment.id, calendar_event_id=google_event_id)
        .returning(PixDeposit.id)
        .execution_options(synchronize_session=False)
    )
    if claimed.scalar_one_or_none() is None:
        # Another worker got there first: its appointment stands, ours is discarded.
        await session.rollback()
        await session.refresh(deposit)  # a rollback expires every loaded row
        existing = (
            await session.get(Appointment, deposit.appointment_id)
            if deposit.appointment_id
            else None
        )
        if existing is None:  # pragma: no cover - the winner's commit is atomic with its claim
            raise RuntimeError("promotion claim lost but no appointment found")
        return Promotion(existing, created=False)
    # TASK-101: an open consultation on this window is cancelled here.
    await open_slot.take_slot(session, appointment)
    # TASK-115: the billing ledger row, in the claim's transaction. Only the claim's winner gets
    # here, so a retried or lost promotion (`created=False`) never writes a second row.
    await appointment_charges.record_pending_charge(
        session, appointment, source=appointment_charges.SOURCE_PIX_BEFORE
    )
    await session.commit()
    await session.refresh(deposit)
    await _log_if_no_longer_accepted(session, tenant.id, appointment, snapshot)
    return Promotion(appointment, created=True)


async def _log_if_no_longer_accepted(
    session: AsyncSession, tenant_id: UUID, appointment: Appointment, snapshot: BookingSnapshot
) -> None:
    """TASK-086 A20: the paid booking stands even when the clinic stopped accepting its
    convênio for this (service, unit) while the Pix was being paid - refusing would mean a
    refund, and the flow's guard already ran before the Pix was asked. Only logged (ids only),
    AFTER the commit, so this read can never undo or fail the paid booking."""
    try:
        service_id = await booking_service_id(
            session, tenant_id, snapshot.professional_id, snapshot.appointment_type
        )
        refused = await booking_refused_by_ids(
            session,
            tenant_id=tenant_id,
            professional_id=snapshot.professional_id,
            service_id=service_id,
            unit_id=appointment.unit_id,
            tenant_plan_id=appointment.insurance_plan_id,
            professional_plan_id=appointment.insurance_professional_plan_id,
        )
    except Exception as exc:  # noqa: BLE001 - a log line must never touch a paid booking
        await session.rollback()
        logger.warning("booking_promotion_insurance_check_failed", error_type=type(exc).__name__)
        return
    if refused:
        log_refusal(
            "booking_promotion_insurance_no_longer_accepted",
            tenant_id=tenant_id,
            appointment_id=appointment.id,
            professional_id=snapshot.professional_id,
            service_id=service_id,
            unit_id=appointment.unit_id,
        )


def confirmation_text(
    tenant: Tenant,
    snapshot: BookingSnapshot,
    patient_name: str | None,
    *,
    late_reopened: bool,
    unit: Any | None = None,
    professional_name: str | None = None,
) -> str:
    """The "consulta confirmada" bubble, sent only once the payment was identified.

    `unit` (TASK-083): the booking's unit row, or None. With one, the text names the doctor (when
    known), the unit and its address on their own lines, and the patient's add-to-calendar link
    carries the same details in its "Detalhes" (follow-up, owner 2026-11-13)."""
    from zoneinfo import ZoneInfo

    try:
        tz = ZoneInfo(tenant.timezone or "America/Sao_Paulo")
    except Exception:  # noqa: BLE001
        tz = ZoneInfo("America/Sao_Paulo")
    local_start = snapshot.start_at.astimezone(tz)
    local_end = snapshot.end_at.astimezone(tz)
    display = snapshot.attendee_name or patient_name
    summary = f"{snapshot.appointment_type} - {display}" if display else snapshot.appointment_type
    location = (
        unit_booking.unit_location(getattr(unit, "name", None), getattr(unit, "address", None))
        if unit is not None
        else None
    )
    lines = []
    if late_reopened:
        from secretaria.services.payments.deposit_lifecycle import before_late_reopened_text

        lines.append(before_late_reopened_text())
    lines.append(
        "Pagamento recebido! Seu agendamento está confirmado. ✅\n\n"
        f"{snapshot.appointment_type}\n"
        + (f"Paciente: {snapshot.attendee_name}\n" if snapshot.attendee_name else "")
        + f"{local_start.strftime('%d/%m/%Y às %H:%M')}\n"
        + unit_booking.confirmation_unit_lines(unit, professional_name)
        + "\nAdicionar à sua agenda:\n"
        + build_patient_calendar_link(
            local_start,
            local_end,
            summary,
            build_patient_link_details(
                service=snapshot.appointment_type,
                insurance=snapshot.insurance,
                start=local_start,
                tz=tz,
                attendee_name=snapshot.attendee_name,
                professional=professional_name,
                **unit_booking.unit_fields(unit),
            ),
            tz=tz,
            location=location,
        )
    )
    from secretaria.services.payments.deposit_lifecycle import reschedule_rules_text

    lines.append(reschedule_rules_text(tenant))
    return "\n\n".join(lines)


__all__ = [
    "BookingSnapshot",
    "booking_service_id",
    "Promotion",
    "calendar_for_booking",
    "confirmation_text",
    "event_id_for",
    "promote",
    "slot_conflict",
]
