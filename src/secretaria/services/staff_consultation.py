"""The clinic books a consultation with everything linked (TASK-112, "Nova consulta").

Until now the console's booking was a title and a phone typed by hand: no patient, no service, no
convênio. That consultation never reached the patient's history and nothing could ever recognise
it as a "Primeira Consulta". Here every part is resolved against what the clinic configured:

* patient - someone REGISTERED at this clinic; brain-api, the identity authority, confirms it on
  every booking, because the handle came from a browser. Or nobody yet (TASK-133): only the name the
  clinic typed, linked later (services/unlinked_consultation.py);
* service - one the chosen professional offers, with THAT professional's own duration and price
  (and the unit's exception, services/service_terms.py);
* unit - one where that professional does that service;
* convênio - optional; "Particular" or one accepted for exactly that combination
  (services/insurance_catalog.py + services/insurance_acceptance.py).

The agenda first, fail closed; the rows after, in one transaction; a failed write takes the event
back. No deposit is charged (the clinic decides in person, as before). Logs carry ids only.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.logging import get_logger
from secretaria.models import (
    Appointment,
    AppointmentStatus,
    Patient,
    Professional,
    Tenant,
)
from secretaria.models.appointment import LIVE_APPOINTMENT_STATUSES
from secretaria.services import brain_patients, open_slot
from secretaria.services.appointment_calendar_origin import (
    CALENDAR_SOURCE_CLINIC,
    CALENDAR_SOURCE_PROFESSIONAL,
)
from secretaria.services.calendar import (
    CalendarSlotTakenError,
    CalendarUnavailableError,
    GoogleTokenRevokedError,
    build_event_description,
    overlaps_other_agenda,
    own_agenda_view,
)
from secretaria.services.clinic_patients import (
    known_patient,
    link_registered_patient,
    patient_conversation,
)
from secretaria.services.event_notes import with_notes
from secretaria.services.flow_router import LABEL_INSURANCE_PARTICULAR
from secretaria.services.insurance_acceptance import EMPTY, is_accepted
from secretaria.services.insurance_catalog import (
    load_tenant_insurance,
    match_plan,
    resolve_booking_plan_ids,
)
from secretaria.services.local_calendar import create_event_exclusive
from secretaria.services.service_catalog import entry_service_id
from secretaria.services.service_terms import resolve_entry_at_unit
from secretaria.services.staff_appointment_edit import (
    StaffEditError,
    _calendar_reconnect,
    _calendar_unavailable,
    _offered_service,
    _slot_taken,
    _summary,
)
from secretaria.services.tenant_config import list_active_professionals
from secretaria.services.unit_booking import (
    UnitOption,
    event_unit_fields,
    scoped_calendar,
    service_offered_at_unit,
    unit_options_for,
)

logger = get_logger(__name__)

DEFAULT_DURATION_MIN = 30


@dataclass(frozen=True)
class ConsultationTerms:
    """A service with a professional (at a unit), as the clinic configured it."""

    entry: dict
    duration_min: int
    price: str | None
    units: list[UnitOption]
    unit: UnitOption | None
    insurances: list[str]

    @property
    def unit_required(self) -> bool:
        return bool(self.units) and self.unit is None


@dataclass(frozen=True)
class Contact:
    """Who the clinic says a consultation is for when no registered patient was chosen."""

    name: str
    email: str | None = None


@dataclass(frozen=True)
class BookedConsultation:
    appointment: Appointment
    conflicts_other_agenda: bool


def _refused(code: str, message: str, status_code: int = 422) -> StaffEditError:
    return StaffEditError(status_code, code, message)


def end_of(start: datetime, terms: ConsultationTerms) -> datetime:
    return start + timedelta(minutes=terms.duration_min)


async def _professional(
    session: AsyncSession, tenant: Tenant, professional_id: UUID | None
) -> Professional | None:
    """The professional of the booking, already checked by the route (its own clinic, active).

    None only in a clinic that has no professional at all: otherwise the consultation would have
    no owner, no configured duration and no agenda patients read.
    """
    if professional_id is None:
        if await list_active_professionals(session, tenant.id):
            raise _refused("professional_required", "Escolha o profissional da consulta.")
        return None
    return await session.scalar(
        select(Professional).where(
            Professional.id == professional_id, Professional.tenant_id == tenant.id
        )
    )


async def accepted_insurances(
    session: AsyncSession,
    tenant: Tenant,
    professional_id: UUID | None,
    service_id: UUID | None,
    unit_id: UUID | None,
) -> list[str]:
    """The clinic's convênios this (professional, service, unit) accepts, in the clinic's order.

    Same sources the patient's flow uses: the plans of the clinic's mode, the professional's own
    choice (`accepted_by`) and the acceptance matrix. A professional who never chose accepts every
    clinic plan, except where each professional keeps their own list ("independent"). That holds
    for a clinic that chose no mode too: there the chat only leaves the doctor unmarked, it still
    books the plan with them.
    """
    lists = await load_tenant_insurance(session, tenant.id)
    own = lists.accepted_by.get(str(professional_id)) if professional_id is not None else None
    if tenant.insurance_mode == "shared" or professional_id is None:
        own = None
    elif own is None and tenant.insurance_mode == "independent":
        own = frozenset()
    refused = lists.refused or EMPTY
    names: list[str] = []
    for plan in lists.plans:
        plan_id = plan.get("id")
        if plan_id is not None:
            if own is not None and str(plan_id) not in own:
                continue
            if not is_accepted(refused, professional_id, service_id, unit_id, plan_id):
                continue
        name = str(plan.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


async def consultation_terms(
    session: AsyncSession,
    tenant: Tenant,
    *,
    professional_id: UUID | None,
    service: str,
    unit_id: UUID | None,
) -> ConsultationTerms:
    """Everything the choice of service + professional (+ unit) decides. Raises `StaffEditError`."""
    professional = await _professional(session, tenant, professional_id)
    entry = await _offered_service(session, tenant, professional_id, service)
    if entry is None:
        raise _refused("service_not_offered", "Este profissional não atende o serviço escolhido.")
    service_id = entry_service_id(entry)
    units: list[UnitOption] = []
    if professional is not None:
        options = await unit_options_for(session, tenant, [professional], usable_only=False)
        attended = options.get(professional.id, [])
        units = [
            option
            for option in attended
            if await service_offered_at_unit(session, professional.id, service_id, option.id)
        ]
        if attended and not units:
            raise _refused(
                "unit_service_not_offered",
                "Este profissional não faz esse serviço em nenhuma unidade ativa. "
                "Confira o cadastro de serviços.",
            )
    unit: UnitOption | None = None
    if unit_id is not None:
        unit = next((option for option in units if option.id == unit_id), None)
        if unit is None:
            raise _refused(
                "unit_not_available", "Este profissional não faz esse serviço nessa unidade."
            )
    elif len(units) == 1:
        unit = units[0]
    chosen = unit.id if unit is not None else None
    terms = await resolve_entry_at_unit(session, tenant.id, professional_id, entry, chosen)
    return ConsultationTerms(
        entry=entry,
        duration_min=int(
            terms.duration_min or tenant.appointment_duration_min or DEFAULT_DURATION_MIN
        ),
        price=terms.price,
        units=units,
        unit=unit,
        insurances=await accepted_insurances(session, tenant, professional_id, service_id, chosen),
    )


def _insurance(terms: ConsultationTerms, wanted: str | None) -> str | None:
    """The convênio as the clinic spells it, or None when the clinic did not say one."""
    if wanted is None:
        return None
    plans = [{"name": name} for name in (LABEL_INSURANCE_PARTICULAR, *terms.insurances)]
    matched = match_plan(plans, wanted)
    if matched is None:
        raise _refused(
            "insurance_not_accepted",
            "Este convênio não é aceito para esse serviço com esse profissional.",
        )
    return str(matched["name"])


async def registered_patient(tenant: Tenant, patient_ref: UUID) -> brain_patients.RegisteredPatient:
    result = await brain_patients.fetch_registered_patient(tenant.id, patient_ref)
    if not result.available:
        raise _refused(
            "patient_lookup_unavailable",
            "Não foi possível confirmar o cadastro do paciente agora. Tente de novo em instantes.",
            503,
        )
    if result.patient is None:
        raise _refused("patient_not_registered", "Este paciente não tem cadastro nesta clínica.")
    if not result.patient.name:
        raise _refused("patient_name_missing", "Complete o cadastro: falta o nome do paciente.")
    return result.patient


async def refuse_if_already_booked(
    session: AsyncSession,
    tenant: Tenant,
    patient: Patient | None,
    professional_id: UUID | None,
    start: datetime,
) -> None:
    """The same consultation twice is a double click, never an "encaixe"."""
    if patient is None:
        return
    found = await session.scalar(
        select(Appointment.id)
        .where(
            Appointment.tenant_id == tenant.id,
            Appointment.patient_id == patient.id,
            Appointment.start_at == start,
            Appointment.professional_id == professional_id
            if professional_id is not None
            else Appointment.professional_id.is_(None),
            Appointment.status.in_(LIVE_APPOINTMENT_STATUSES),
        )
        .limit(1)
    )
    if found is not None:
        raise _refused(
            "already_booked",
            "Este paciente já tem uma consulta com este profissional neste horário.",
            409,
        )


async def _refuse_same_contact(
    session: AsyncSession,
    tenant: Tenant,
    contact: Contact,
    professional_id: UUID | None,
    start: datetime,
) -> None:
    """The unlinked twin of `refuse_if_already_booked`: same name, professional and time."""
    names = await session.scalars(
        select(Appointment.contact_name).where(
            Appointment.tenant_id == tenant.id,
            Appointment.patient_id.is_(None),
            Appointment.contact_name.is_not(None),
            Appointment.start_at == start,
            Appointment.professional_id == professional_id
            if professional_id is not None
            else Appointment.professional_id.is_(None),
            Appointment.status.in_(LIVE_APPOINTMENT_STATUSES),
        )
    )
    if contact.name.casefold() in {str(name).casefold() for name in names}:
        raise _refused(
            "already_booked",
            "Já existe uma consulta com este nome, com este profissional, neste horário.",
            409,
        )


async def _write_event(
    calendar: Any,
    start: datetime,
    end: datetime,
    summary: str,
    description: str,
    *,
    allow_overlap: bool,
) -> dict:
    try:
        if allow_overlap:
            return await calendar.create_event(
                start=start, end=end, summary=summary, description=description
            )
        own = own_agenda_view(calendar)
        if not await own.is_slot_free(start, end):
            if start <= datetime.now(UTC):
                raise _refused("slot_unavailable", "Este horário já passou.", 409)
            raise _slot_taken()
        return await create_event_exclusive(
            own, start=start, end=end, summary=summary, description=description
        )
    except CalendarSlotTakenError:
        raise _slot_taken() from None
    except GoogleTokenRevokedError as exc:
        raise _calendar_reconnect() from exc
    except CalendarUnavailableError as exc:
        raise _calendar_unavailable() from exc


async def _take_event_back(calendar: Any, event_id: str) -> None:
    """The rows were not written: an event without a consultation would hold the slot forever."""
    try:
        await calendar.cancel_event(event_id)
    except Exception as exc:  # noqa: BLE001 - the original failure is what the caller raises
        logger.error("staff_consultation_event_orphaned", error_type=type(exc).__name__)


async def book_consultation(
    session: AsyncSession,
    tenant: Tenant,
    *,
    patient_ref: UUID | None,
    professional_id: UUID | None,
    calendar: Any,
    terms: ConsultationTerms,
    start: datetime,
    insurance: str | None,
    notes: str | None,
    allow_overlap: bool,
    contact: Contact | None = None,
) -> BookedConsultation:
    """Write the consultation, for a registered patient (`patient_ref`) or for a typed name
    (`contact`): exactly one of the two. `calendar` is the agenda that owns it; `terms` from
    `consultation_terms`. Commits. Raises `StaffEditError` with nothing written."""
    if terms.unit_required:
        raise _refused("unit_required", "Escolha a unidade da consulta.")
    start = start.astimezone(UTC)
    end = end_of(start, terms)
    plan_name = _insurance(terms, insurance)
    service = str(terms.entry.get("name") or "").strip()
    registered: brain_patients.RegisteredPatient | None = None
    if contact is not None:
        await _refuse_same_contact(session, tenant, contact, professional_id, start)
        name = contact.name
    elif patient_ref is not None:
        registered = await registered_patient(tenant, patient_ref)
        name = registered.name
        known = await known_patient(session, tenant.id, str(registered.external_id))
        await refuse_if_already_booked(session, tenant, known, professional_id, start)
    else:
        raise ValueError("a consultation needs a patient or a contact")

    professional = await _professional(session, tenant, professional_id)
    description = with_notes(
        build_event_description(
            service=service,
            insurance=plan_name,
            **event_unit_fields(terms.unit, professional),
        ),
        notes,
    )
    agenda = scoped_calendar(calendar, terms.unit)
    conflicts = await overlaps_other_agenda(agenda, start, end)
    event = await _write_event(
        agenda,
        start,
        end,
        _summary(service, None, name),
        description,
        allow_overlap=allow_overlap,
    )
    event_id = str(event.get("id") or "")
    try:
        patient_id = conversation_id = None
        if registered is not None:
            patient = await link_registered_patient(
                session,
                tenant,
                external_id=str(registered.external_id),
                name=registered.name,
                email=registered.email,
            )
            # Two clicks at once both passed the check above; here the second waits for the first.
            # key_share: rows that only point at the patient (a message arriving) are never held up.
            await session.execute(
                select(Patient.id).where(Patient.id == patient.id).with_for_update(key_share=True)
            )
            await refuse_if_already_booked(session, tenant, patient, professional_id, start)
            conversation = await patient_conversation(session, tenant, patient)
            patient_id, conversation_id = patient.id, conversation.id
        elif contact is not None:
            # The same second look for a typed name. There is no patient row to queue on, so the
            # clinic's own row is held for these few statements (key_share: inserts pass).
            await session.execute(
                select(Tenant.id).where(Tenant.id == tenant.id).with_for_update(key_share=True)
            )
            await _refuse_same_contact(session, tenant, contact, professional_id, start)
        plan_id, professional_plan_id = await resolve_booking_plan_ids(
            session, tenant.id, plan_name, professional_id
        )
        appointment = Appointment(
            tenant_id=tenant.id,
            patient_id=patient_id,
            conversation_id=conversation_id,
            contact_name=contact.name if contact is not None else None,
            contact_email=contact.email if contact is not None else None,
            professional_id=professional_id,
            google_calendar_source=(
                CALENDAR_SOURCE_PROFESSIONAL
                if professional_id is not None
                else CALENDAR_SOURCE_CLINIC
            ),
            google_event_id=event_id,
            google_event_link=event.get("htmlLink"),
            appointment_type=service,
            start_at=start,
            end_at=end,
            insurance=plan_name,
            insurance_plan_id=plan_id,
            insurance_professional_plan_id=professional_plan_id,
            unit_id=terms.unit.id if terms.unit is not None else None,
            status=AppointmentStatus.SCHEDULED,
        )
        session.add(appointment)
        # TASK-101: whoever was "em aberto" on this window loses it in this same transaction.
        await open_slot.take_slot(
            session, appointment, calendar_owner=getattr(calendar, "_owner_professional_id", None)
        )
        await session.commit()
    except Exception:
        await session.rollback()
        await _take_event_back(calendar, event_id)
        raise
    await session.refresh(appointment)
    logger.info(
        "staff_consultation_created",
        appointment_id=str(appointment.id),
        professional_id=str(professional_id) if professional_id else None,
        linked=patient_id is not None,
        overlap=allow_overlap,
    )
    return BookedConsultation(appointment=appointment, conflicts_other_agenda=conflicts)
