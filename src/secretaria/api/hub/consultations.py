"""Doctor hub - the agenda's "Nova consulta" (TASK-112).

GET  /tenants/me/calendar/consultation-terms  - what a service means with a professional.
POST /tenants/me/calendar/consultations       - book it, linked to patient, service and convênio.

The rules live in services/staff_consultation.py; who may book for whom, whose agenda it is and the
Pix holds are the hub's own (api/hub/calendar.py), reused here so the two create routes can never
disagree. POST /tenants/me/calendar/appointments stays for consoles older than this screen.
"""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.hub.calendar import (
    _appointment_read,
    _calendar_for_professional,
    _creation_professional,
    _detail,
    _refuse_if_slot_is_held,
)
from secretaria.api.hub.deps import get_agenda_viewer, get_current_tenant
from secretaria.core.database import get_session
from secretaria.models import Tenant
from secretaria.schemas.calendar import AppointmentWriteRead
from secretaria.schemas.staff_consultation import (
    ConsultationCreate,
    ConsultationTermsRead,
    ConsultationUnitOption,
)
from secretaria.services import reminder_hooks, staff_consultation
from secretaria.services.agenda_visibility import AgendaViewer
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
        )
    except StaffEditError as exc:
        raise _http(exc) from None
    read = _appointment_read(booked.appointment)
    if reminder_hooks.enabled_for(tenant):
        await reminder_hooks.after_appointment_booked(booked.appointment.id)
    return AppointmentWriteRead(
        **read.model_dump(), conflicts_other_agenda=booked.conflicts_other_agenda
    )
