"""Consultations the clinic booked without saying which registered patient they are for (TASK-133).

The front desk knows a name, sometimes a guess of the e-mail, and nobody has proved a code. The
consultation is real (it holds the slot) and keeps what was typed in `Appointment.contact_name` /
`contact_email`. While it is unlinked nobody is reminded and no patient history shows it. Neither
column is ever proof of who someone is: only a patient brain-api says is REGISTERED here (the
e-mail code) can be linked, and linking clears both, so the patient's own record is what remains.

The whole team sees and links these, a doctor restricted to the own agenda included (owner,
2026-12-23): whoever recognises the name must be able to finish it. Logs carry ids only.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Row, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.logging import get_logger
from secretaria.models import Appointment, AppointmentStatus, Patient, Professional, Tenant, Unit
from secretaria.services import staff_consultation
from secretaria.services.clinic_patients import link_registered_patient, patient_conversation
from secretaria.services.patient_context import as_utc
from secretaria.services.staff_appointment_edit import StaffEditError, _summary

logger = get_logger(__name__)

LIST_LIMIT = 200
RETITLE_ATTEMPTS = 2

CalendarOf = Callable[[Appointment], Awaitable[Any]]


@dataclass(frozen=True)
class UnlinkedPage:
    rows: list[Row]
    total: int


def unlinked_clause(tenant_id: UUID) -> ColumnElement[bool]:
    """The one definition of "without a patient". A cancelled consultation needs nobody."""
    return and_(
        Appointment.tenant_id == tenant_id,
        Appointment.patient_id.is_(None),
        Appointment.contact_name.is_not(None),
        Appointment.status != AppointmentStatus.CANCELLED,
    )


async def list_unlinked(session: AsyncSession, tenant: Tenant, *, now: datetime) -> UnlinkedPage:
    """The next ones first, then the past ones from the most recent."""
    base = (
        select(
            Appointment,
            Professional.name.label("professional_name"),
            Unit.name.label("unit_name"),
        )
        .outerjoin(
            Professional,
            and_(
                Professional.id == Appointment.professional_id, Professional.tenant_id == tenant.id
            ),
        )
        .outerjoin(Unit, and_(Unit.id == Appointment.unit_id, Unit.tenant_id == tenant.id))
        .where(unlinked_clause(tenant.id))
        .limit(LIST_LIMIT)
    )
    upcoming = await session.execute(
        base.where(Appointment.start_at >= now).order_by(Appointment.start_at, Appointment.id)
    )
    past = await session.execute(
        base.where(Appointment.start_at < now).order_by(
            Appointment.start_at.desc(), Appointment.id
        )
    )
    total = await session.scalar(
        select(func.count()).select_from(Appointment).where(unlinked_clause(tenant.id))
    )
    rows = [*upcoming.all(), *past.all()][:LIST_LIMIT]
    return UnlinkedPage(rows=rows, total=int(total or 0))


async def _locked(session: AsyncSession, tenant: Tenant, appointment_id: UUID) -> Appointment:
    """The clinic's own unlinked consultation, locked. Another clinic's id is simply not found."""
    row = await session.scalar(
        select(Appointment)
        .where(Appointment.id == appointment_id, Appointment.tenant_id == tenant.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None or (row.patient_id is None and row.contact_name is None):
        raise StaffEditError(404, "consultation_not_found", "Esta consulta não foi encontrada.")
    if row.patient_id is not None:
        raise StaffEditError(409, "already_linked", "Esta consulta já foi vinculada a um paciente.")
    if row.status == AppointmentStatus.CANCELLED:
        raise StaffEditError(409, "not_live", "Esta consulta foi cancelada.")
    return row


async def _retitle(row: Appointment, name: str, calendar_of: CalendarOf) -> None:
    """The agenda event says the new name. Title only: a move made at the same moment stands.
    Best effort, tried twice: the row is the truth and is already committed."""
    if not row.google_event_id:
        return
    title = _summary(row.appointment_type, row.attendee_name, name)
    for attempt in range(1, RETITLE_ATTEMPTS + 1):
        try:
            calendar = await calendar_of(row)
            await calendar.rename_event(row.google_event_id, title)
            return
        except Exception as exc:  # noqa: BLE001 - never undoes what the clinic just saved
            logger.warning(
                "unlinked_consultation_event_not_retitled",
                appointment_id=str(row.id),
                attempt=attempt,
                error_type=type(exc).__name__,
            )


async def save_contact(
    session: AsyncSession,
    tenant: Tenant,
    appointment_id: UUID,
    contact: staff_consultation.Contact,
    *,
    calendar_of: CalendarOf,
) -> Appointment:
    """Correct the typed name and the e-mail to try later. Proves and sends nothing. Commits."""
    row = await _locked(session, tenant, appointment_id)
    renamed = row.contact_name != contact.name
    row.contact_name, row.contact_email = contact.name, contact.email
    await session.commit()
    await session.refresh(row)
    if renamed:
        await _retitle(row, contact.name, calendar_of)
    logger.info("unlinked_consultation_contact_saved", appointment_id=str(appointment_id))
    return row


async def link_patient(
    session: AsyncSession,
    tenant: Tenant,
    appointment_id: UUID,
    patient_ref: UUID,
    *,
    calendar_of: CalendarOf,
) -> Appointment:
    """The consultation becomes this registered patient's. Commits; the caller plans reminders."""
    # Asked before any lock: it is a network call.
    registered = await staff_consultation.registered_patient(tenant, patient_ref)
    external_id = str(registered.external_id)
    try:
        row = await _locked(session, tenant, appointment_id)
        patient: Patient = await link_registered_patient(
            session,
            tenant,
            external_id=external_id,
            name=registered.name,
            email=registered.email,
        )
        # Brain's name wins everywhere, over an older one kept here and over what the clinic typed
        # (owner, 2026-12-23): the clinic never renames a patient.
        patient.name = registered.name
        # Same rule and same lock as the booking (book_consultation): never twice at one time.
        await session.execute(
            select(Patient.id).where(Patient.id == patient.id).with_for_update(key_share=True)
        )
        if row.start_at is not None:
            await staff_consultation.refuse_if_already_booked(
                session, tenant, patient, row.professional_id, as_utc(row.start_at)
            )
        conversation = await patient_conversation(session, tenant, patient)
        row.patient_id, row.conversation_id = patient.id, conversation.id
        row.contact_name = row.contact_email = None
        await session.commit()
    except Exception:
        await session.rollback()
        raise
    await session.refresh(row)
    await _retitle(row, str(registered.name), calendar_of)
    logger.info("unlinked_consultation_linked", appointment_id=str(appointment_id))
    return row
