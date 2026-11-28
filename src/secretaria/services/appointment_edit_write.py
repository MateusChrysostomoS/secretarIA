"""Write an edit onto the SAME appointment row (TASK-032 R6, shared with R7).

Two callers, one writer, so the patient's "Alterar Dados"
(workers/shared/appointment_edit_apply.py) and the clinic's "Editar/Remarcar"
(services/staff_appointment_edit.py) can never disagree about what an edit does to a
row: the convênio plan ids re-resolved by the TASK-006/008 catalogue rules, the
service / doctor / attendee / event fields, the end, and - only when the start moved -
the new start plus the RESCHEDULED status (a logged transition with the caller's
source). Each caller keeps its own guards (the patient's Pix limits; the clinic's
live/tenant checks), its own outbox decision and its own transaction: this function
never commits.
"""

from datetime import UTC
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.models import Appointment, AppointmentStatus
from secretaria.services import open_slot
from secretaria.services.appointment_edit import EditDraft
from secretaria.services.appointment_status import log_status_transition
from secretaria.services.insurance_catalog import resolve_booking_plan_ids
from secretaria.services.patient_context import as_utc
from secretaria.services.service_catalog import normalize


def row_draft(appointment, timezone: str | None) -> EditDraft:
    """The appointment row as an `EditDraft` in the clinic's zone (current == original)."""
    return EditDraft.from_appointment(
        {
            "id": str(appointment.id),
            "appointment_type": appointment.appointment_type,
            "professional_id": appointment.professional_id,
            "google_calendar_source": appointment.google_calendar_source,
            "start_at": appointment.start_at,
            "end_at": appointment.end_at,
            "insurance": appointment.insurance,
            "attendee_name": appointment.attendee_name,
            # Same optional key the patient's snapshot carries (`EditDraft.from_appointment`),
            # so a draft's `original` still equals the row's.
            "unit_id": getattr(appointment, "unit_id", None),
        },
        ZoneInfo(timezone or "America/Sao_Paulo"),
    )


async def write_appointment_edit(
    session: AsyncSession,
    appointment: Appointment,
    *,
    tenant_id: UUID,
    timezone: str | None,
    edit: dict,
    source: str,
    idempotency_key: str,
) -> list[str]:
    """Apply `edit` (R6's dict shape) to the caller-locked row; returns what changed.

    The names are R6's (`EditDraft.changed()`: data, horário, serviço, médico,
    convênio, paciente) - what the doctor e-mail outbox records.
    """
    before = row_draft(appointment, timezone)
    previous = appointment.status
    window_before = (appointment.start_at, appointment.end_at, appointment.professional_id)
    # TASK-090 Adendo 1 (C7): an edit that KEEPS the booking's convênio and doctor keeps the row
    # it was booked with even when the clinic has since switched that "Outro" OFF; a NEW choice
    # only ever matches an active convênio.
    keeps_plan = normalize(edit["insurance"]) == normalize(appointment.insurance) and str(
        edit["professional_id"]
    ) == str(appointment.professional_id)
    plan_id, professional_plan_id = await resolve_booking_plan_ids(
        session, tenant_id, edit["insurance"], edit["professional_id"], active_only=not keeps_plan
    )
    appointment.appointment_type = edit["appointment_type"] or appointment.appointment_type
    appointment.professional_id = edit["professional_id"]
    appointment.insurance = edit["insurance"]
    appointment.insurance_plan_id = plan_id
    appointment.insurance_professional_plan_id = professional_plan_id
    appointment.attendee_name = edit["attendee_name"]
    # TASK-083: only an edit that moves the booking's unit (a doctor change) carries the key;
    # every other edit leaves the unit exactly as it is.
    if "unit_id" in edit:
        appointment.unit_id = edit["unit_id"]
    appointment.google_event_id = edit["google_event_id"]
    if edit.get("calendar_changed", edit["doctor_changed"]):
        appointment.google_event_link = edit.get("google_event_link")
        appointment.google_calendar_source = (
            "professional" if edit["professional_id"] is not None else "clinic"
        )
    appointment.end_at = as_utc(edit["end_at"]).astimezone(UTC)
    if edit["time_changed"]:
        appointment.start_at = as_utc(edit["start_at"]).astimezone(UTC)
        appointment.status = AppointmentStatus.RESCHEDULED
        log_status_transition(
            appointment_id=appointment.id,
            tenant_id=tenant_id,
            old_status=previous,
            new_status=AppointmentStatus.RESCHEDULED,
            source=source,
            idempotency_key=idempotency_key,
        )
    if (appointment.start_at, appointment.end_at, appointment.professional_id) != window_before:
        # TASK-101: the edited window (or agenda) takes an open consultation's slot in the
        # caller's transaction, and this one is no longer "em aberto" (services/open_slot.py).
        await open_slot.take_slot(session, appointment)
    after = row_draft(appointment, timezone)
    return EditDraft(str(appointment.id), after.current, before.current).changed()
