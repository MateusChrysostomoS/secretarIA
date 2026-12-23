"""Doctor hub - the agenda's "Nova consulta" (TASK-112).

GET  /tenants/me/calendar/consultation-terms  - what a service means with a professional.
POST /tenants/me/calendar/consultations       - book it, linked to patient, service and convênio;
                                                or, without a patient, under a typed name.
GET  /tenants/me/calendar/consultations/unlinked      - those still without a patient (TASK-133).
PUT  /tenants/me/calendar/consultations/{id}/contact  - correct the typed name and e-mail.
POST /tenants/me/calendar/consultations/{id}/link     - make it a registered patient's.

The rules live in services/staff_consultation.py; who may book for whom, whose agenda it is and the
Pix holds are the hub's own (api/hub/calendar.py), reused here so the two create routes can never
disagree. POST /tenants/me/calendar/appointments stays for consoles older than this screen.
"""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.hub.calendar import (
    _appointment_read,
    _calendar_for_professional,
    _creation_professional,
    _detail,
    _owning_calendar,
    _refuse_if_slot_is_held,
)
from secretaria.api.hub.deps import get_agenda_viewer, get_current_tenant
from secretaria.core.database import get_session
from secretaria.models import Appointment, Tenant
from secretaria.schemas.calendar import AppointmentRead, AppointmentWriteRead
from secretaria.schemas.staff_consultation import (
    ConsultationCreate,
    ConsultationTermsRead,
    ConsultationUnitOption,
    ContactUpdate,
    PatientLink,
    UnlinkedConsultationRead,
    UnlinkedConsultationsRead,
)
from secretaria.services import reminder_hooks, staff_consultation, unlinked_consultation
from secretaria.services.agenda_visibility import AgendaViewer
from secretaria.services.patient_context import as_utc
from secretaria.services.staff_appointment_edit import StaffEditError

router = APIRouter(prefix="/tenants/me/calendar", tags=["hub-calendar"])


def _http(exc: StaffEditError) -> HTTPException:
    return HTTPException(exc.status_code, _detail(exc.code, exc.message, **exc.extra))


@router.get("/consultation-terms", response_model=ConsultationTermsRead)
async def consultation_terms(
    service: str = Query(min_length=1, max_length=120),
    professional_id: UUID | None = None,
    unit_id: UUID | None = None,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> ConsultationTermsRead:
    owner_id = await _creation_professional(session, tenant, viewer, professional_id)
    try:
        terms = await staff_consultation.consultation_terms(
            session, tenant, professional_id=owner_id, service=service, unit_id=unit_id
        )
    except StaffEditError as exc:
        raise _http(exc) from None
    return ConsultationTermsRead(
        duration_min=terms.duration_min,
        price=terms.price,
        units=[ConsultationUnitOption(id=str(u.id), name=u.name) for u in terms.units],
        unit_required=terms.unit_required,
        insurances=terms.insurances,
    )


@router.post(
    "/consultations", response_model=AppointmentWriteRead, status_code=status.HTTP_201_CREATED
)
async def create_consultation(
    body: ConsultationCreate,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AppointmentWriteRead:
    professional_id = await _creation_professional(session, tenant, viewer, body.professional_id)
    try:
        terms = await staff_consultation.consultation_terms(
            session,
            tenant,
            professional_id=professional_id,
            service=body.service,
            unit_id=body.unit_id,
        )
        # A patient paying the Pix of this time is never squeezed out, not even by an "encaixe".
        await _refuse_if_slot_is_held(
            session,
            tenant,
            body.start,
            staff_consultation.end_of(body.start, terms),
            professional_id=professional_id or "any",
        )
        booked = await staff_consultation.book_consultation(
            session,
            tenant,
            patient_ref=body.patient_ref,
            professional_id=professional_id,
            calendar=await _calendar_for_professional(session, tenant, professional_id),
            terms=terms,
            start=body.start,
            insurance=body.insurance,
            notes=body.notes,
            allow_overlap=body.allow_overlap,
            contact=(
                staff_consultation.Contact(body.contact_name, body.contact_email)
                if body.contact_name is not None
                else None
            ),
        )
    except StaffEditError as exc:
        raise _http(exc) from None
    read = _appointment_read(booked.appointment)
    # Under a typed name there is nobody to remind yet: linking the patient plans them.
    if booked.appointment.patient_id is not None and reminder_hooks.enabled_for(tenant):
        await reminder_hooks.after_appointment_booked(booked.appointment.id)
    return AppointmentWriteRead(
        **read.model_dump(), conflicts_other_agenda=booked.conflicts_other_agenda
    )


# --------------------------------------------------------------------------
# Consultations without a patient (TASK-133)
# --------------------------------------------------------------------------
# None of these takes the agenda viewer, on purpose: the owner wants ANY person of the clinic to
# find and finish them, a doctor restricted to the own agenda included. The clinic is the token's.


def _unlinked_read(
    row: Appointment, professional_name: str | None = None, unit_name: str | None = None
) -> UnlinkedConsultationRead:
    return UnlinkedConsultationRead(
        appointment_id=row.id,
        contact_name=row.contact_name or "",
        contact_email=row.contact_email,
        service=row.appointment_type,
        start=as_utc(row.start_at) if row.start_at else None,
        end=as_utc(row.end_at) if row.end_at else None,
        professional_name=professional_name,
        unit_name=unit_name,
        status=row.status,
    )


@router.get("/consultations/unlinked", response_model=UnlinkedConsultationsRead)
async def unlinked_consultations(
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> UnlinkedConsultationsRead:
    page = await unlinked_consultation.list_unlinked(session, tenant, now=datetime.now(UTC))
    return UnlinkedConsultationsRead(
        items=[_unlinked_read(row, doctor, unit) for row, doctor, unit in page.rows],
        total=page.total,
    )


@router.put("/consultations/{appointment_id}/contact", response_model=UnlinkedConsultationRead)
async def update_consultation_contact(
    appointment_id: UUID,
    body: ContactUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> UnlinkedConsultationRead:
    try:
        row = await unlinked_consultation.save_contact(
            session,
            tenant,
            appointment_id,
            staff_consultation.Contact(body.name, body.email),
            calendar_of=lambda appt: _owning_calendar(session, tenant, appt),
        )
    except StaffEditError as exc:
        raise _http(exc) from None
    return _unlinked_read(row)


@router.post("/consultations/{appointment_id}/link", response_model=AppointmentRead)
async def link_consultation(
    appointment_id: UUID,
    body: PatientLink,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> AppointmentRead:
    """From here on it is the patient's: their history shows it and its reminders are planned."""
    try:
        row = await unlinked_consultation.link_patient(
            session,
            tenant,
            appointment_id,
            body.patient_ref,
            calendar_of=lambda appt: _owning_calendar(session, tenant, appt),
        )
    except StaffEditError as exc:
        raise _http(exc) from None
    read = _appointment_read(row)
    if reminder_hooks.enabled_for(tenant):
        await reminder_hooks.after_appointment_booked(row.id)
    return read
