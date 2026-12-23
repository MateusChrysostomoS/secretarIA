"""Doctor hub — calendar platform endpoints (authenticated).

GET   /tenants/me/calendar/viewer                      - who is looking (role scope).
GET   /tenants/me/calendar/events                      - agenda read model.
POST  /tenants/me/calendar/appointments                - create consultation.
POST  /tenants/me/calendar/appointments/{id}/cancel    - cancel + notify patient.
POST  /tenants/me/calendar/appointments/{id}/release    - free an unconfirmed slot.
POST  /tenants/me/calendar/appointments/{id}/message    - write to the patient (any channel).
POST  /tenants/me/calendar/appointments/{id}/reschedule - reschedule + notify.
POST  /tenants/me/calendar/appointments/{id}/edit       - Editar/Remarcar + notify (R7).
POST  /tenants/me/calendar/blocks                      - block slot (no notification).
POST  /tenants/me/calendar/blocks/batch                - several days and/or every active doctor.
POST  /tenants/me/calendar/blocks/remove               - remove a block (no notification).
PATCH /tenants/me/calendar/appointments/{id}/status    - mark attended / no-show / etc.

Native agenda (founder's decision 2026-10-20): a clinic without Google is served by the
secretarIA's own agenda (services/local_calendar.py) through the very same calendar
objects, so every route below works unchanged in both modes - the factories choose the
backend (services/calendar.py::CalendarService.from_tenant_config). Nothing here answers
"Google not connected" any more; a revoked Google token still fails as it did
(`GoogleTokenRevokedError`), it never falls back to the local agenda.

Whose Google agenda (owner's decision 2026-10-19, replacing "the hub reads only the
clinic's agenda" - docs/CHECKPOINT_lembretes_r7.md decision 9): in a clinic with one
agenda per doctor, everything that has a doctor lives on THAT doctor's agenda - the only
one patient availability reads (`CalendarService.check_availability` is single-agenda).
So the console creates and blocks there (`google_calendar_source` "professional"), and
only what has no doctor stays on the clinic's agenda ("clinic"). Every action on an
existing appointment goes to the agenda that owns its event
(services/appointment_calendar_origin.py); cancel/release/reschedule also look on the
clinic's agenda for a LEGACY row whose doctor's agenda does not hold it (Portal bookings
written there by mistake before 75b4a63). GET /events lists the clinic's agenda together
with every active doctor's.
"""

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import Row, and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.hub.deps import get_agenda_viewer, get_current_tenant
from secretaria.config import get_settings
from secretaria.core.database import get_session
from secretaria.core.logging import get_logger
from secretaria.models import (
    TERMINAL_APPOINTMENT_STATUSES,
    Appointment,
    AppointmentReminder,
    AppointmentStatus,
    PixDeposit,
    Professional,
    Tenant,
    Unit,
)
from secretaria.models.appointment import LIVE_APPOINTMENT_STATUSES
from secretaria.models.appointment_reminder import REMINDER_KIND_PRICE_CHANGE
from secretaria.models.deposit_adjustment import (
    MODE_SUSPEND,
    STATUS_OLD_SLOT_LOST,
    SUSPENDED_STATUSES,
    DepositAdjustment,
)
from secretaria.models.patient import Patient
from secretaria.models.pix_deposit import PixDepositStatus
from secretaria.schemas.calendar import (
    AgendaViewerRead,
    AppointmentActionRead,
    AppointmentCancel,
    AppointmentCancelRead,
    AppointmentCreate,
    AppointmentEdit,
    AppointmentEditRead,
    AppointmentRead,
    AppointmentRelease,
    AppointmentReleaseRead,
    AppointmentReschedule,
    AppointmentServiceChangeRead,
    AppointmentStatusUpdate,
    AppointmentWriteRead,
    AwaitingPaymentRead,
    BlockBatchCreate,
    BlockCreate,
    BlockRemove,
    CalendarDepositRead,
    CalendarEventRead,
    CalendarInsurancePlanRead,
    CalendarReminderRead,
    CancelPreviewRead,
    StaffMessageRead,
    StaffMessageRequest,
)
from secretaria.services import (
    appointment_release,
    booking_hold,
    cancellation_notice,
    clinic_action_notice,
    open_slot,
    open_slot_state,
    release_offer,
    reminder_hooks,
    reminder_schedule,
    staff_appointment_edit,
    staff_patient_message,
)
from secretaria.services.agenda_visibility import AgendaViewer
from secretaria.services.appointment_calendar_origin import (
    CALENDAR_SOURCE_CLINIC,
    CALENDAR_SOURCE_PROFESSIONAL,
    CalendarOriginUnresolved,
    calendar_professional_id,
)
from secretaria.services.appointment_status import (
    SOURCE_HUB,
    StaffTransitionRefused,
    log_status_transition,
    staff_transition,
)
from secretaria.services.calendar import (
    GOOGLE_RECONNECT_AGENDA_MESSAGE,
    GOOGLE_RECONNECT_CODE,
    CalendarService,
    GoogleTokenRevokedError,
    build_event_description,
    is_event_not_found,
    overlaps_other_agenda,
)
from secretaria.services.clinic_blocks import (
    BlockAllFailed,
    BlockTarget,
    block_all,
    block_row,
    is_block,
    remove_blocks,
)
from secretaria.services.event_notes import carried_notes, with_notes
from secretaria.services.insurance_catalog import AppointmentPlan, load_appointment_plans
from secretaria.services.local_calendar import LocalCalendarService, list_unpushed_events
from secretaria.services.patient_context import as_utc
from secretaria.services.payments import (
    adjustment_queries,
    deposit_lifecycle,
    failure_reason,
    old_slot,
    service_change,
)
from secretaria.services.tenant_config import (
    TenantRuntimeConfig,
    list_active_professionals,
    load_tenant_config,
    resolve_professional_calendar,
)
from secretaria.services.unit_booking import (
    UnitRefused,
    booking_unit_fields,
    calendar_at_unit,
    check_unit,
    scoped_calendar,
    service_offered_at_unit,
)
from secretaria.workers.shared.appointment_edit_apply import AppliedEdit
from secretaria.workers.shared.appointment_edit_notification import (
    enqueue_professional_edit_notification,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/tenants/me/calendar", tags=["hub-calendar"])


SLOT_HELD_MESSAGE = (
    "Este horário está reservado: um paciente está pagando o sinal e a consulta será "
    "confirmada assim que o pagamento cair. Escolha outro horário."
)


async def _refuse_if_slot_is_held(
    session: AsyncSession,
    tenant: Tenant,
    start: datetime,
    end: datetime,
    *,
    professional_id: UUID | None | str = "any",
) -> None:
    """409 when a live hold (a code or a Pix pending) overlaps the window (decision D4).

    A manual booking needs no deposit - a human decides, the money may have changed hands at the
    front desk - but it must never take the slot somebody is paying for. The hub's create route
    has no professional, so ANY live hold of the clinic blocks it.
    """
    if await booking_hold.live_hold_overlaps(
        session, tenant.id, start, end, professional_id=professional_id
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={"code": "slot_held_awaiting_payment", "message": SLOT_HELD_MESSAGE},
        )


async def _refuse_if_suspended(
    session: AsyncSession, tenant: Tenant, appt: Appointment, *, rebook: bool = False
) -> DepositAdjustment | None:
    """TASK-085 R D-R10 (mapa-u §1.6): a consultation waiting for the Pix of the difference of a
    change (the patient's or the clinic's) is SUSPENDED - it left the agenda while the patient
    pays, and the clinic has nothing to do with it: edit, reschedule, cancel, release and every
    status change are 409 `appointment_suspended`, raised before Google, the money or the patient
    are touched (D-R9's "Liberar horário" no longer exists for it).

    The exception (D-R11): a change in `old_slot_lost` - the old slot was taken while the patient
    did not pay, and the clinic must reschedule or cancel with the patient. With `rebook=True`
    (POST /reschedule and /cancel only) that change is RETURNED instead of refused; any other
    route still answers 409, with a message saying what the clinic can do. None = not
    suspended (today's behaviour)."""
    change = await adjustment_queries.open_suspension(
        session, tenant_id=tenant.id, appointment_id=appt.id
    )
    if change is None:
        return None
    rebook_due = change.status == STATUS_OLD_SLOT_LOST
    if rebook and rebook_due:
        return change
    refused = staff_appointment_edit.suspended_error(rebook_due=rebook_due)
    raise HTTPException(
        status.HTTP_409_CONFLICT, detail=_detail(refused.code, refused.message)
    )


async def _refuse_stale_rebook(
    session: AsyncSession, tenant: Tenant, appt: Appointment, wanted: UUID | None
) -> None:
    """TASK-085 R UH2 (UF review I2): the clinic acted from a GET /awaiting-payment "rebook" row
    (`rebook_adjustment_id` = that row's `id`). Unless that change is STILL this consultation's
    `old_slot_lost` one (tenant- and consultation-scoped `open_suspension`), the intent is stale -
    the patient rebooked, the visit was cancelled or the change moved on - and nothing may run:
    409 `appointment_changed`, before the agenda, the money or the patient are touched. The
    locked step each route already has re-checks the same change (`finish_rebook` on it; the
    cancel's `_recheck_rebook_due_cancel`). None = no rebook intent: today's behaviour."""
    if wanted is None:
        return
    change = await adjustment_queries.open_suspension(
        session, tenant_id=tenant.id, appointment_id=appt.id
    )
    if (
        appt.status in LIVE_APPOINTMENT_STATUSES
        and change is not None
        and change.id == wanted
        and change.status == STATUS_OLD_SLOT_LOST
    ):
        return
    logger.info(
        "hub_rebook_intent_stale", appointment_id=str(appt.id), adjustment_id=str(wanted)
    )
    raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_REBOOK_CHANGED))


def _refuse_rebook_moved_on(
    appt: Appointment, wanted: UUID | None, rebook_due: DepositAdjustment | None
) -> None:
    """TASK-085 R U7 (UF re-review N1): `_refuse_stale_rebook` and `_refuse_if_suspended` are two
    reads. If the patient's "Outro horário" commits between them, the second finds no suspension
    and a request that carried `rebook_adjustment_id` would fall into the ORDINARY move/cancel
    path - moving or cancelling the patient's new slot. With a rebook intent, the second read
    must find that SAME `old_slot_lost` change, else 409 `appointment_changed` (nothing ran)."""
    if wanted is None:
        return
    if rebook_due is not None and rebook_due.id == wanted:
        return
    logger.info(
        "hub_rebook_intent_moved_on", appointment_id=str(appt.id), adjustment_id=str(wanted)
    )
    raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_REBOOK_CHANGED))


def _appointment_read(
    appt: Appointment,
    *,
    deposit_status: str | None = None,
    deposit_outcome: str | None = None,
) -> AppointmentRead:
    # TASK-101: `open_until` only while the consultation is "em aberto".
    return AppointmentRead(
        id=str(appt.id),
        tenant_id=str(appt.tenant_id),
        patient_id=str(appt.patient_id) if appt.patient_id else None,
        conversation_id=str(appt.conversation_id) if appt.conversation_id else None,
        google_event_id=appt.google_event_id,
        google_event_link=appt.google_event_link,
        appointment_type=appt.appointment_type,
        start_at=appt.start_at,
        end_at=appt.end_at,
        phone=appt.phone,
        status=appt.status,
        confirmation_count=appt.confirmation_count,
        created_at=appt.created_at,
        updated_at=appt.updated_at,
        deposit_status=deposit_status,
        deposit_outcome=deposit_outcome,
        open_until=open_slot_state.open_until_of(appt),
    )


async def _deposit_status_value(session: AsyncSession, appointment_id: UUID) -> str | None:
    """The PixDeposit status VALUE for one appointment, or None when there is
    no deposit at all. A single indexed lookup — every hub-calendar endpoint
    acts on exactly ONE appointment, so this is trivially free of the N+1
    concern a real list endpoint would have to guard against."""
    deposit = await deposit_lifecycle.get_deposit_for_appointment(session, appointment_id)
    return deposit.status.value if deposit is not None else None


async def _clinic_config(session: AsyncSession, tenant: Tenant) -> TenantRuntimeConfig:
    """The clinic's runtime config, for the clinic's agenda and every doctor's alike.

    It used to be the hub's "Google not connected" gate (422). Since the native agenda a
    clinic without Google simply gets the secretarIA's own agenda from the same factory
    (`CalendarService.from_tenant_config`); a doctor's agenda still resolves its
    credential through this config (the clinic's token, or the doctor's own).
    """
    return await load_tenant_config(session, tenant)


async def _get_calendar(session: AsyncSession, tenant: Tenant) -> CalendarService:
    """The clinic's own agenda: Google when connected, the secretarIA's otherwise."""
    return CalendarService.from_tenant_config(await _clinic_config(session, tenant))


def _notice_link(code: str | None, patient: Patient | None, appt: Appointment) -> str | None:
    """The free `wa.me` link, only when the 24 h window is why the patient was not told."""
    if code != staff_patient_message.NOTICE_WHATSAPP_OUTSIDE_WINDOW:
        return None
    number = (patient.wa_id if patient is not None else None) or appt.phone
    return cancellation_notice.whatsapp_deep_link(number)


async def _patient_of(session: AsyncSession, tenant: Tenant, appt: Appointment) -> Patient | None:
    """The appointment's patient, tenant-scoped (a foreign id resolves to nobody)."""
    if appt.patient_id is None:
        return None
    return await session.scalar(
        select(Patient).where(Patient.id == appt.patient_id, Patient.tenant_id == tenant.id)
    )


async def _get_appointment(
    session: AsyncSession, tenant: Tenant, appointment_id: str, viewer: AgendaViewer
) -> Appointment:
    """Load an appointment by id, scoped to the tenant AND to what `viewer` may see.

    404 for a malformed id, another clinic's appointment and - TASK-044 R7 (spec
    2026-10-09 §5.A) - an appointment a viewer restricted to his own agenda does not
    see (another doctor's, or one without a doctor): the SAME body in every case, so a
    restricted doctor cannot even learn that the id exists. Every route that takes an
    appointment id goes through here BEFORE touching Google, the queue or the patient.
    """
    try:
        appt_uuid = UUID(appointment_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found") from None
    appt = await session.scalar(
        select(Appointment).where(
            Appointment.id == appt_uuid,
            Appointment.tenant_id == tenant.id,
        )
    )
    if appt is None or not viewer.sees(appt.professional_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found")
    return appt


async def _professional_name(
    session: AsyncSession, tenant: Tenant, appt: Appointment
) -> str | None:
    """Display name of the professional who owns `appt`, scoped to `tenant`.

    `None` when the appointment has no owner (a clinic with zero or 2+ active
    professionals and no explicit pick) or when the id does not belong to this
    clinic — the patient-facing notice then falls back to "responsável" rather
    than naming somebody else's doctor.
    """
    if appt.professional_id is None:
        return None
    return await session.scalar(
        select(Professional.name).where(
            Professional.id == appt.professional_id,
            Professional.tenant_id == tenant.id,
        )
    )


def _detail(code: str, message: str, **extra) -> dict:
    """A machine-readable error body: the front switches on `code`, shows `message`."""
    return {"code": code, "message": message, **extra}


# TASK-044 R7 (spec 2026-10-09 §5.A + owner's decision 2026-10-09): a viewer
# restricted to his own agenda creates and keeps appointments only on it.
_PROFESSIONAL_NOT_ALLOWED = (
    "professional_not_allowed",
    "Você só pode manter a consulta na sua própria agenda. Peça à recepção para trocar o médico.",
)
_CREATE_ON_OTHER_AGENDA = (
    "professional_not_allowed",
    "Você só pode marcar consultas e bloqueios na sua própria agenda.",
)
_NO_OWN_AGENDA = ("no_own_agenda", "Seu usuário não está ligado a um profissional da clínica.")
_UNKNOWN_PROFESSIONAL = ("unknown_professional", "Este profissional não pertence a esta clínica.")


async def _creation_professional(
    session: AsyncSession, tenant: Tenant, viewer: AgendaViewer, requested: UUID | None
) -> UUID | None:
    """The doctor a hub-created consultation/block belongs to. Runs BEFORE Google.

    Restricted viewer: nothing sent or his own id -> his own (the row is in his own
    view at once); another id -> 403 professional_not_allowed; no professional of
    his own -> 422 no_own_agenda (he has no agenda to write on). Clinic-wide viewer:
    None stays None (today's doctor-less booking); an id must be an ACTIVE
    professional of THIS clinic, else 422 unknown_professional.
    """
    if viewer.restricted:
        if viewer.professional_id is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, _detail(*_NO_OWN_AGENDA))
        if requested is not None and requested != viewer.professional_id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, _detail(*_CREATE_ON_OTHER_AGENDA))
        return viewer.professional_id
    if requested is None:
        return None
    professional = await session.scalar(
        select(Professional).where(
            Professional.id == requested,
            Professional.tenant_id == tenant.id,
        )
    )
    if professional is None or not professional.is_active:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, _detail(*_UNKNOWN_PROFESSIONAL))
    return professional.id


async def _creation_unit(
    session: AsyncSession, tenant: Tenant, professional_id: UUID | None, requested: UUID | None
) -> Unit | None:
    """The unit a hub-created consultation happens at (TASK-083), or None. Runs BEFORE Google.

    None sent -> None, always (a staff "encaixe" stays permissive, even for a doctor who
    attends at several units). Sent: a unit of THIS clinic (else 404), active and - when the
    doctor attends at units - one of theirs (else 422), each with a plain message.
    """
    if requested is None:
        return None
    professional = (
        await session.scalar(
            select(Professional).where(
                Professional.id == professional_id, Professional.tenant_id == tenant.id
            )
        )
        if professional_id is not None
        else None
    )
    try:
        return await check_unit(session, tenant.id, professional, requested)
    except UnitRefused as refused:
        raise HTTPException(refused.status_code, _detail(refused.code, refused.message)) from None


async def _calendar_for_professional(
    session: AsyncSession, tenant: Tenant, professional_id: UUID | None
):
    """The Google calendar of `professional_id` (the clinic's own when None).

    A booking made with a professional lives on THAT professional's calendar;
    `cancel_event` treats a 404 as "already gone" (success), so writing to the wrong
    calendar would silently no-op while the slot stays occupied. When the professional
    cannot be resolved this refuses (409) instead of guessing the tenant calendar -
    same "don't guess, degrade" rule as workers/shared/actions.py::_calendar_for_appointment.
    """
    if professional_id is None:
        return await _get_calendar(session, tenant)
    professional = await session.scalar(
        select(Professional).where(
            Professional.id == professional_id, Professional.tenant_id == tenant.id
        )
    )
    unresolved = HTTPException(
        status.HTTP_409_CONFLICT,
        _detail(
            "calendar_unresolved",
            "Não foi possível identificar a agenda do profissional desta consulta.",
        ),
    )
    if professional is None:
        raise unresolved
    config = await _clinic_config(session, tenant)
    try:
        return await resolve_professional_calendar(
            session, tenant, professional, tenant_config=config
        )
    except Exception as exc:
        logger.warning(
            "hub_professional_calendar_failed",
            professional_id=str(professional_id),
            error_type=type(exc).__name__,
        )
        raise unresolved from exc


async def _owning_calendar(session: AsyncSession, tenant: Tenant, appt: Appointment):
    """The Google calendar that owns `appt`'s event (see `_calendar_for_professional`)."""
    try:
        owner_id = calendar_professional_id(appt)
    except CalendarOriginUnresolved:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            _detail("calendar_unresolved",
                    "Não foi possível identificar a agenda do profissional desta consulta."),
        ) from None
    return await _calendar_for_professional(session, tenant, owner_id)


def _creation_origin(professional_id: UUID | None) -> str:
    """`google_calendar_source` of a hub-created row: the doctor's agenda when it has one."""
    return CALENDAR_SOURCE_PROFESSIONAL if professional_id is not None else CALENDAR_SOURCE_CLINIC


async def _legacy_clinic_calendar(
    session: AsyncSession, tenant: Tenant, appt: Appointment, owner
) -> CalendarService | None:
    """The clinic's agenda as a second place to look for `appt`'s event, or None.

    Only for a LEGACY row - origin never recorded (`google_calendar_source` NULL) with a
    doctor: the Portal bookings that the code-gate promotion wrote on the clinic's agenda
    before 75b4a63 look exactly like a correct booking on the doctor's. A recorded origin
    is proof (services/appointment_calendar_origin.py) and is never second-guessed, and
    an owner that IS the clinic's agenda is never asked twice.
    """
    if appt.google_calendar_source is not None or appt.professional_id is None:
        return None
    clinic = await _get_calendar(session, tenant)
    if clinic is owner or owner.references_same_calendar(clinic):
        return None
    return clinic


def _log_event_not_on_owner(appt: Appointment, action: str, *, on_clinic: bool) -> None:
    """Id-only trail when the owner's agenda did not hold the event.

    `hub_calendar_event_on_clinic_agenda` counts the misplaced legacy events still in
    use - its rate says when `_legacy_clinic_calendar` can be retired.
    """
    logger.warning(
        "hub_calendar_event_on_clinic_agenda" if on_clinic else "hub_calendar_event_not_found",
        appointment_id=str(appt.id),
        professional_id=str(appt.professional_id) if appt.professional_id else None,
        action=action,
    )


async def _delete_owned_event(
    session: AsyncSession, tenant: Tenant, appt: Appointment, action: str
) -> None:
    """Delete `appt`'s Google event where it really is (cancel and release).

    The owner's agenda first, then - legacy rows only - the clinic's. `cancel_event`
    answers False for "not on THIS agenda" (404/410), which no longer ends the search:
    it used to report success while the event kept the slot booked. Found nowhere
    (deleted straight in Google) is still success - the end state "no event" holds.
    Any other refusal propagates and the caller fails closed; an HTTPException
    (calendar unresolved, not connected) propagates as is.
    """
    event_id = appt.google_event_id
    owner = await _owning_calendar(session, tenant, appt)
    # `is not False`: only an explicit "not here" moves on to the next agenda.
    if await owner.cancel_event(event_id) is not False:
        return
    fallback = await _legacy_clinic_calendar(session, tenant, appt, owner)
    on_clinic = fallback is not None and await fallback.cancel_event(event_id) is not False
    _log_event_not_on_owner(appt, action, on_clinic=on_clinic)


async def _update_if_held(calendar, event_id: str, start: datetime, end: datetime) -> bool:
    """Move `event_id` on `calendar`; False when that agenda does not hold it (404/410)."""
    try:
        await calendar.update_event(event_id, start, end)
    except Exception as exc:
        if is_event_not_found(exc):
            return False
        raise
    return True


async def _move_owned_event(
    session: AsyncSession,
    tenant: Tenant,
    appt: Appointment,
    start: datetime,
    end: datetime,
    *,
    owner=None,
) -> bool:
    """Move `appt`'s Google event to [start, end) where it really is (reschedule).

    Same order as `_delete_owned_event`. False when no agenda holds it: unlike a delete
    there is nothing to move, and booking a new event would be another operation than
    the one asked for (a Google 404 here used to escape as a raw 500). `owner`: the
    owning agenda when the caller already resolved it (`_owning_calendar`).
    """
    event_id = appt.google_event_id
    if not event_id:
        return False
    if owner is None:
        owner = await _owning_calendar(session, tenant, appt)
    if await _update_if_held(owner, event_id, start, end):
        return True
    fallback = await _legacy_clinic_calendar(session, tenant, appt, owner)
    on_clinic = fallback is not None and await _update_if_held(fallback, event_id, start, end)
    _log_event_not_on_owner(appt, "reschedule", on_clinic=on_clinic)
    return on_clinic


def _calendar_unavailable(message: str) -> HTTPException:
    """Google refused or is unreachable and nothing changed (same code as /release, /edit)."""
    return HTTPException(status.HTTP_502_BAD_GATEWAY, _detail("calendar_unavailable", message))


def _reconnect_required(action: str) -> HTTPException:
    """Google refused the stored grant itself (`GoogleTokenRevokedError`): 409, nothing changed.

    Not an outage (`_calendar_unavailable`'s "tente de novo em instantes" would be a lie):
    expired or revoked, it stays so until someone reconnects the Google account, so the
    console shows a reconnect state instead of a retry. Same code as api/hub/professionals.py
    (`google_reconnect_required`), and the same 409 it answers; what used to come out of
    here was a raw 500 (GET /events, create, block) or that 502.
    """
    logger.warning("hub_calendar_reconnect_required", action=action)
    return HTTPException(
        status.HTTP_409_CONFLICT,
        _detail(GOOGLE_RECONNECT_CODE, GOOGLE_RECONNECT_AGENDA_MESSAGE),
    )


# ---------------------------------------------------------------------------
# GET /events — agenda read model
# ---------------------------------------------------------------------------


def _insurance_label(value: str | None) -> str | None:
    """The patient's own convênio answer, trimmed; blank means "no answer"."""
    return (value or "").strip() or None


def _insurance_plan_read(plan: AppointmentPlan | None) -> CalendarInsurancePlanRead | None:
    if plan is None:
        return None
    return CalendarInsurancePlanRead(id=str(plan.id), name=plan.name)


def _deposit_read(
    view: deposit_lifecycle.AppointmentDepositView | None,
) -> CalendarDepositRead | None:
    """The state of the money for the agenda (status VALUE + amount), or None."""
    if view is None:
        return None
    return CalendarDepositRead(
        status=view.status.value,
        amount_cents=view.amount_cents,
        needs_attention=view.needs_attention,
        held_cents=view.held_cents,
        pending_difference_cents=view.pending_difference_cents,
        pending_difference_mode=_difference_mode(view),
    )


def _difference_mode(view: deposit_lifecycle.AppointmentDepositView | None) -> str | None:
    """TASK-085 R: the open change's `mode` as the wire knows it ("suspend" / "applied")."""
    mode = getattr(view, "pending_difference_mode", None) if view is not None else None
    return mode if mode in ("suspend", "applied") else None


def _reminder_read(reminder: AppointmentReminder) -> CalendarReminderRead:
    def _opt(value: datetime | None) -> datetime | None:
        return as_utc(value) if value is not None else None

    return CalendarReminderRead(
        kind=reminder.kind,
        status=reminder.status,
        due_at=as_utc(reminder.due_at),
        sent_at=_opt(reminder.sent_at),
        answered_at=_opt(reminder.answered_at),
        answer=reminder.answer,
        warned_at=_opt(reminder.warned_at),
        warn_kind=reminder.warn_kind,
    )


def _current_reminders(row: Row, reminders: list[AppointmentReminder]) -> list[AppointmentReminder]:
    """Only the rows of the appointment's current start, oldest due first."""
    reminders = [r for r in reminders if r.invalidated_at is None]
    if row.start_at is not None:
        current_start = as_utc(row.start_at)
        reminders = [r for r in reminders if as_utc(r.appointment_start_at) == current_start]
    return sorted(reminders, key=lambda r: as_utc(r.due_at))


@dataclass(frozen=True)
class _AgendaSource:
    """One agenda GET /events reads: the clinic's (`required`) or a doctor's."""

    calendar: CalendarService
    professional_id: UUID | None = None
    required: bool = False


async def _agenda_sources(
    session: AsyncSession,
    tenant: Tenant,
    config: TenantRuntimeConfig,
    *,
    own_only: bool,
    focus: UUID | None,
) -> list[_AgendaSource]:
    """The clinic's agenda plus the doctors' that can hold this page's events, each ONCE.

    Clinic-wide: every ACTIVE professional. Own view (`own_only`): only `focus`, active
    or not - his existing appointments still sit on his agenda - next to the clinic's,
    which keeps his hub rows created before 2026-10-19 (explicit "clinic" origin) and the
    misplaced legacy Portal bookings. A doctor resolving to an agenda already listed - no
    calendar of his own in a shared/fallback setup, or the one doctor of a clinic whose
    agenda `load_tenant_config` already resolves through him - is dropped. One doctor's
    resolution failing is logged and skipped. `config` is the clinic's (`_clinic_config`).
    """
    sources = [_AgendaSource(CalendarService.from_tenant_config(config), required=True)]
    if not own_only:
        professionals = await list_active_professionals(session, tenant.id)
    elif focus is None:
        professionals = []
    else:
        professionals = list(
            await session.scalars(
                select(Professional).where(
                    Professional.id == focus, Professional.tenant_id == tenant.id
                )
            )
        )
    for professional in professionals:
        try:
            calendar = await resolve_professional_calendar(
                session, tenant, professional, tenant_config=config
            )
        except Exception as exc:
            logger.warning(
                "hub_calendar_professional_resolution_failed",
                professional_id=str(professional.id),
                error_type=type(exc).__name__,
            )
            continue
        if any(
            calendar is source.calendar or calendar.references_same_calendar(source.calendar)
            for source in sources
        ):
            continue
        sources.append(_AgendaSource(calendar, professional.id))
    return sources


def _agenda_owners(
    config: TenantRuntimeConfig,
    sources: list[_AgendaSource],
    *,
    own_only: bool,
    focus: UUID | None,
) -> set[UUID | None]:
    """Owners whose secretarIA-agenda events this page shows although no source reads them.

    In view: the clinic's own agenda (None, and - one active doctor - that doctor, whose
    agenda the clinic's resolves to), every doctor `_agenda_sources` kept (only `focus`
    in an own view). Minus the owners a LOCAL source already reads whole. What is left
    are agendas served by Google now: their pre-connection local events (past ones are
    never pushed, services/calendar_sync.py) and any future one not pushed yet.
    """
    owners: set[UUID | None] = {None, config.professional_id}
    if own_only:
        if focus is not None:
            owners.add(focus)
    else:
        owners.update(source.professional_id for source in sources)
    read_locally = {
        source.calendar.professional_id
        for source in sources
        if isinstance(source.calendar, LocalCalendarService)
    }
    return owners - read_locally


def _event_start(event: dict) -> datetime:
    """Chronological key across agendas (each one already comes ordered by Google)."""
    try:
        return as_utc(datetime.fromisoformat(event["start"]))
    except (KeyError, TypeError, ValueError):
        return datetime.max.replace(tzinfo=UTC)


async def _read_agendas(sources: list[_AgendaSource], start: datetime, end: datetime) -> list[dict]:
    """Every source's events in [start, end), read in parallel, each event id ONCE.

    An id seen on two agendas (one Google event visible from both) is listed from the
    first source, the clinic's. The clinic's agenda failing fails the page exactly as it
    did when it was the only one read (the same exception); a doctor's failing is logged
    and skipped - one broken credential must not blank the whole clinic's agenda. Each
    agenda is read whole (`CalendarService.list_events` pages), not its first 50 events.
    """
    results = await asyncio.gather(
        *(source.calendar.list_events(start, end) for source in sources),
        return_exceptions=True,
    )
    events: list[dict] = []
    seen: set[str] = set()
    for source, result in zip(sources, results, strict=True):
        backend = getattr(source.calendar, "backend", None)
        if isinstance(result, BaseException):
            if source.required or not isinstance(result, Exception):
                raise result
            logger.warning(
                "hub_calendar_professional_events_failed",
                professional_id=str(source.professional_id),
                error_type=type(result).__name__,
            )
            continue
        for event in result:
            event_id = event.get("id")
            if event_id in seen:
                continue
            if event_id:
                seen.add(event_id)
            events.append({
                **event,
                "calendar_backend": backend,
                "source_professional_id": source.professional_id,
            })
    if len(sources) > 1:
        events.sort(key=_event_start)
    return events


async def _with_unpushed_local_events(
    session: AsyncSession,
    tenant: Tenant,
    owners: set[UUID | None],
    events: list[dict],
    start: datetime,
    end: datetime,
) -> list[dict]:
    """`events` plus the secretarIA-agenda events of `owners` (`_agenda_owners`), each ONCE."""
    leftovers = await list_unpushed_events(
        session, tenant.id, owners, start, end, ZoneInfo(tenant.timezone or "America/Sao_Paulo")
    )
    seen = {event.get("id") for event in events}
    extra = [
        {**event, "calendar_backend": LocalCalendarService.backend}
        for event in leftovers
        if event["id"] not in seen
    ]
    if not extra:
        return events
    return sorted([*events, *extra], key=_event_start)


# ---------------------------------------------------------------------------
# GET /viewer — who is looking (TASK-044 R7)
# ---------------------------------------------------------------------------


@router.get("/viewer", response_model=AgendaViewerRead)
async def agenda_viewer(
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AgendaViewerRead:
    """Whose appointments this session sees, and whether to offer "Só os meus"."""
    name = None
    if viewer.professional_id is not None:
        name = await session.scalar(
            select(Professional.name).where(
                Professional.id == viewer.professional_id,
                Professional.tenant_id == tenant.id,
            )
        )
    return AgendaViewerRead(
        agenda_scope=viewer.scope,
        professional_id=str(viewer.professional_id) if viewer.professional_id else None,
        professional_name=name,
        can_filter_own=viewer.can_filter_own,
    )


@router.get("/events", response_model=list[CalendarEventRead])
async def list_events(
    start: datetime,
    end: datetime,
    mine: bool = False,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> list[CalendarEventRead]:
    """The agenda. TASK-044 R7 (spec 2026-10-09 §5.A/§5.C):

    * a viewer restricted to his own agenda gets ONLY events whose local appointment is
      his - never a Google-only event (its title can carry another patient's name), an
      appointment without a doctor or another doctor's; `mine` cannot widen that;
    * a clinic-wide viewer who is also a professional narrows with `mine=true`
      ("Só os meus"); a clinic-wide viewer without one asking for it is 422;
    * every event with a local appointment carries the Editar/Remarcar pre-fill.

    The Google read (owner's decision 2026-10-19): the clinic's agenda together with every
    active doctor's - patient bookings live on their doctor's, so reading only the
    clinic's hid them. An own view reads just the clinic's and his own (see
    `_agenda_sources` / `_read_agendas`); the filtering below is unchanged.
    """
    if mine and not viewer.restricted and viewer.professional_id is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            _detail("no_own_agenda", "Seu usuário não está ligado a um profissional da clínica."),
        )
    own_only = viewer.restricted or mine
    config = await _clinic_config(session, tenant)
    sources = await _agenda_sources(
        session, tenant, config, own_only=own_only, focus=viewer.professional_id
    )
    try:
        events = await _read_agendas(sources, start, end)
    except GoogleTokenRevokedError as exc:
        # Only the clinic's agenda re-raises (`_read_agendas`): a doctor's revoked grant
        # is skipped like any other failure of a doctor's agenda.
        raise _reconnect_required("list_events") from exc
    # A clinic that booked on the secretarIA agenda before connecting Google still sees
    # those bookings (and can act on them: services/calendar.py routes `loc_` ids).
    owners = _agenda_owners(config, sources, own_only=own_only, focus=viewer.professional_id)
    events = await _with_unpushed_local_events(session, tenant, owners, events, start, end)

    # Attach the LOCAL Appointment.id to every event that has one, so the
    # agenda can call cancel/reschedule (which key on it) instead of only
    # being able to display. See CalendarEventRead's docstring.
    #
    # ONE query for the whole page, joined in memory — not one lookup per
    # event. A month of a busy clinic is hundreds of events, and the N+1
    # version would put that many round trips behind a screen the doctor
    # opens constantly.
    #
    # The `tenant_id` filter is the isolation invariant, not decoration: it is
    # what stops a google_event_id from another clinic's calendar (a shared or
    # mis-configured Google account) resolving to that clinic's appointment
    # and handing this doctor a working cancel button for someone else's
    # patient. The patient join is tenant-scoped for the same reason.
    google_ids = [e["id"] for e in events if e.get("id")]
    booked: dict[str, Row] = {}
    if google_ids:
        # The convênio columns and the TASK-044 pre-fill ride along on the SAME
        # single query: the plan ids are only needed to resolve names, never sent.
        rows = await session.execute(
            select(
                Appointment.google_event_id,
                Appointment.id,
                Appointment.insurance,
                Appointment.insurance_plan_id,
                Appointment.insurance_professional_plan_id,
                Appointment.status,
                Appointment.confirmation_count,
                Appointment.start_at,
                Appointment.professional_id,
                Appointment.appointment_type,
                Appointment.attendee_name,
                Appointment.phone,
                Appointment.deposit_waived_reason,
                Appointment.unit_id,
                # TASK-101: "em aberto" (the event is listed; only the read says it is open).
                Appointment.open_until,
                Appointment.contact_name,
                Appointment.contact_email,
                Patient.channel.label("patient_channel"),
                Patient.name.label("patient_name"),
            )
            .outerjoin(
                Patient,
                and_(Patient.id == Appointment.patient_id, Patient.tenant_id == tenant.id),
            )
            .where(
                Appointment.tenant_id == tenant.id,
                Appointment.google_event_id.in_(google_ids),
            )
        )
        booked = {row.google_event_id: row for row in rows.all()}

    if own_only:
        # TASK-044 R7: before anything else is loaded - nothing of another doctor's
        # appointment (plan, deposit, reminders, patient) is even read for this page.
        focus = viewer.professional_id
        booked = {
            gid: row
            for gid, row in booked.items()
            if focus is not None and row.professional_id == focus
        }
        events = [e for e in events if e.get("id") in booked]

    # At most ONE tenant-scoped query for the page's doctor names; a professional id
    # of another clinic on a row never resolves (shown as no doctor).
    owner_ids = {row.professional_id for row in booked.values() if row.professional_id}
    owner_ids.update(
        event["source_professional_id"]
        for event in events
        if event.get("source_professional_id") is not None
    )
    professional_names: dict[UUID, str] = {}
    if owner_ids:
        named = await session.execute(
            select(Professional.id, Professional.name).where(
                Professional.tenant_id == tenant.id,
                Professional.id.in_(owner_ids),
            )
        )
        professional_names = {pid: name for pid, name in named.all()}

    # At most ONE query per plan table for the whole page, both tenant-scoped
    # (services/insurance_catalog.py::load_appointment_plans) - a plan id from
    # another clinic never resolves, whatever the appointment row says.
    plans = await load_appointment_plans(
        session,
        tenant.id,
        tenant_plan_ids=[row.insurance_plan_id for row in booked.values()],
        professional_plan_ids=[row.insurance_professional_plan_id for row in booked.values()],
    )
    # ONE query for the whole page's deposit state, also tenant-scoped: a
    # pix_deposits row of another clinic never resolves. Read-only - nothing in
    # the deposit lifecycle is touched by listing the agenda.
    deposits = await deposit_lifecycle.load_deposit_views(
        session, tenant.id, [row.id for row in booked.values()]
    )

    # ONE tenant-scoped query for the whole page's reminder rows (never one per
    # event); rows of another clinic never resolve.
    reminders_by_appointment: dict[UUID, list[AppointmentReminder]] = {}
    if booked:
        reminder_rows = await session.scalars(
            select(AppointmentReminder).where(
                AppointmentReminder.tenant_id == tenant.id,
                AppointmentReminder.invalidated_at.is_(None),
                # TASK-085 R D-R14: the price-change notice is a reminders row that is never a
                # reminder (mapa-u §2.1/§6 risk 9) - the agenda never shows it.
                AppointmentReminder.kind != REMINDER_KIND_PRICE_CHANGE,
                AppointmentReminder.appointment_id.in_([row.id for row in booked.values()]),
            )
        )
        for reminder in reminder_rows:
            reminders_by_appointment.setdefault(reminder.appointment_id, []).append(reminder)

    # TASK-083: at most ONE tenant-scoped query for the page's units - the appointment's unit,
    # else the one a secretarIA event recorded. A unit id of another clinic never resolves.
    unit_ids = {row.unit_id for row in booked.values() if row.unit_id} | {
        UUID(str(e["unit_id"])) for e in events if e.get("unit_id")
    }
    units: dict[UUID, tuple[str, str | None]] = {}
    if unit_ids:
        unit_rows = await session.execute(
            select(Unit.id, Unit.name, Unit.address).where(
                Unit.tenant_id == tenant.id, Unit.id.in_(unit_ids)
            )
        )
        units = {uid: (name, address) for uid, name, address in unit_rows.all()}

    # TASK-085 R (S7a): what each open change on a sinal would change - names of THIS clinic
    # only, at most two more tenant-scoped queries for the whole page.
    summaries = await service_change.pending_change_summaries(
        session,
        tenant,
        {
            appointment_id: view.pending_edit
            for appointment_id, view in deposits.items()
            if _difference_mode(view) is not None and view.pending_edit
        },
    )

    reads: list[CalendarEventRead] = []
    for e in events:
        row = booked.get(e["id"])
        unit_id = (row.unit_id if row is not None else None) or (
            UUID(str(e["unit_id"])) if e.get("unit_id") else None
        )
        unit = units.get(unit_id) if unit_id is not None else None
        plan = (
            plans.resolve(row.insurance_plan_id, row.insurance_professional_plan_id)
            if row is not None
            else None
        )
        current = (
            _current_reminders(row, reminders_by_appointment.get(row.id, []))
            if row is not None
            else None
        )
        state = reminder_schedule.display_state(row, current) if row is not None else None
        owner_id = row.professional_id if row is not None else e.get("source_professional_id")
        owner_name = professional_names.get(owner_id)
        waived = failure_reason.coerce(row.deposit_waived_reason) if row is not None else None
        reads.append(
            CalendarEventRead(
                id=e["id"],
                summary=e.get("summary"),
                start=e["start"],
                end=e["end"],
                appointment_id=str(row.id) if row is not None else None,
                insurance=_insurance_label(row.insurance) if row is not None else None,
                insurance_plan=_insurance_plan_read(plan),
                deposit=_deposit_read(deposits.get(row.id)) if row is not None else None,
                deposit_waived_reason=waived.value if waived is not None else None,
                deposit_waived_text=failure_reason.text_for(waived),
                status=row.status if row is not None else None,
                confirmation_count=row.confirmation_count if row is not None else None,
                display_state=state,
                attention=(state == reminder_schedule.DISPLAY_ATTENTION)
                if state is not None
                else None,
                reminders=[_reminder_read(r) for r in current] if current is not None else None,
                professional_id=str(owner_id) if owner_name is not None else None,
                professional_name=owner_name,
                service=row.appointment_type if row is not None else None,
                attendee_name=row.attendee_name if row is not None else None,
                patient_name=row.patient_name if row is not None else None,
                phone=row.phone if row is not None else None,
                patient_channel=row.patient_channel if row is not None else None,
                contact_name=row.contact_name if row is not None else None,
                contact_email=row.contact_email if row is not None else None,
                calendar_backend=e.get("calendar_backend"),
                unit_id=str(unit_id) if unit is not None else None,
                unit_name=unit[0] if unit is not None else None,
                unit_address=(unit[1] or None) if unit is not None else None,
                suspended=(_difference_mode(deposits.get(row.id)) == "suspend")
                if row is not None
                else None,
                pending_change_summary=summaries.get(row.id) if row is not None else None,
                open_until=open_slot_state.open_until_of(row) if row is not None else None,
                notes=e.get("notes"),
            )
        )
    return reads


# ---------------------------------------------------------------------------
# GET /awaiting-payment — slots held for a Pix that is still payable
# ---------------------------------------------------------------------------


@router.get("/awaiting-payment", response_model=list[AwaitingPaymentRead])
async def list_awaiting_payment(
    start: datetime,
    end: datetime,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> list[AwaitingPaymentRead]:
    """The `before`-timing reservations in [start, end): a slot a patient is paying for, with
    no appointment and no Google event yet. A SIBLING of `GET /events` (whose body is a plain
    array the agenda already consumes), so the doctor does not book on top of it.

    Only live payment-phase holds whose charge is still awaiting payment; the answer carries the
    window, the service and the deadline - never the amount or the provider, and the patient
    only on a "rebook" row (below).

    TASK-085 R, 3rd round (mapa-u §1.6) - this is now THE place of a suspended change, whose
    consultation left the agenda (D-R10):
    * `kind="difference"` (the NEW window held for the change's Pix) carries `change_summary`,
      what the change would do (`service_change.pending_change_summaries`);
    * `kind="rebook"` (D-R11): a change in `old_slot_lost` - the old slot was taken while the
      patient did not pay, so the clinic must reschedule or cancel with the patient. Not a hold:
      the window is the OLD one, `appointment_id` the consultation, `expires_at` its start, `id`
      the change's. Rows of a doctor the viewer may not see are left out. Held windows
      ("booking"/"difference") never name the patient; a "rebook" row does (`patient_name`,
      `attendee_name`, `patient_channel` - UH2), and only to a viewer who sees its doctor.
    """
    holds = await booking_hold.live_payment_holds(session, tenant.id, start, end)
    charge_ids = [hold.charge_id for hold in holds if hold.charge_id is not None]
    live: set[UUID] = set()
    if charge_ids:
        live = set(
            await session.scalars(
                select(PixDeposit.id).where(
                    PixDeposit.tenant_id == tenant.id,
                    PixDeposit.id.in_(charge_ids),
                    PixDeposit.status == PixDepositStatus.AWAITING,
                )
            )
        )
    # TASK-085 R (contrato §3.9): the NEW window of a change waiting for the Pix of its
    # difference (D-R4) - held while its change is open (awaiting the Pix, or the patient
    # choosing after it expired). ONE tenant-scoped query for the page.
    adjustment_ids = [hold.adjustment_id for hold in holds if hold.adjustment_id is not None]
    differences: dict[UUID, tuple[UUID | None, dict | None]] = {}
    if adjustment_ids:
        rows = await session.execute(
            select(
                DepositAdjustment.id,
                DepositAdjustment.appointment_id,
                DepositAdjustment.pending_edit,
                Appointment.professional_id,
            )
            .outerjoin(
                Appointment,
                and_(
                    Appointment.id == DepositAdjustment.appointment_id,
                    Appointment.tenant_id == tenant.id,
                ),
            )
            .where(
                DepositAdjustment.tenant_id == tenant.id,
                DepositAdjustment.id.in_(adjustment_ids),
                DepositAdjustment.mode == MODE_SUSPEND,
                DepositAdjustment.status.in_(SUSPENDED_STATUSES),
            )
        )
        # Review M2: what the change would do is said only to a viewer who sees the
        # consultation's doctor (the same rule as the "rebook" rows and GET /events); the held
        # window itself stays listed for everyone, as before.
        differences = {
            adjustment_id: (appointment_id, pending_edit if viewer.sees(owner_id) else None)
            for adjustment_id, appointment_id, pending_edit, owner_id in rows
        }
    # D-R11: ONE more tenant-scoped query - the consultations whose old slot was taken, in the
    # window, still live, of a doctor the viewer sees.
    lost_rows = (
        await session.execute(
            select(
                DepositAdjustment.id,
                DepositAdjustment.pending_edit,
                Appointment,
                # UH2 (UF review I3): the same patient facts as GET /events, tenant-scoped join.
                Patient.channel.label("patient_channel"),
                Patient.name.label("patient_name"),
            )
            .join(
                Appointment,
                and_(
                    Appointment.id == DepositAdjustment.appointment_id,
                    Appointment.tenant_id == tenant.id,
                ),
            )
            .outerjoin(
                Patient,
                and_(Patient.id == Appointment.patient_id, Patient.tenant_id == tenant.id),
            )
            .where(
                DepositAdjustment.tenant_id == tenant.id,
                DepositAdjustment.mode == MODE_SUSPEND,
                DepositAdjustment.status == STATUS_OLD_SLOT_LOST,
                Appointment.status.in_(LIVE_APPOINTMENT_STATUSES),
                Appointment.start_at < end,
                func.coalesce(Appointment.end_at, Appointment.start_at) > start,
            )
            .order_by(Appointment.start_at)
        )
    ).all()
    lost_rows = [row for row in lost_rows if viewer.sees(row.Appointment.professional_id)]
    # What each change would do - names of THIS clinic only, at most two more queries.
    edits = {key: edit for key, (_, edit) in differences.items() if edit}
    edits.update({row.id: row.pending_edit for row in lost_rows if row.pending_edit})
    summaries = await service_change.pending_change_summaries(session, tenant, edits)

    reads: list[AwaitingPaymentRead] = []
    for hold in holds:
        summary = None
        if hold.charge_id is not None and hold.charge_id in live:
            kind, appointment_id = "booking", None
        elif hold.adjustment_id is not None and hold.adjustment_id in differences:
            kind, appointment_id = "difference", differences[hold.adjustment_id][0]
            summary = summaries.get(hold.adjustment_id)
        else:
            continue
        reads.append(
            AwaitingPaymentRead(
                id=str(hold.id),
                start=hold.start_at,
                end=hold.end_at,
                service=hold.appointment_type,
                expires_at=hold.expires_at,
                professional_id=str(hold.professional_id) if hold.professional_id else None,
                kind=kind,
                appointment_id=str(appointment_id) if appointment_id is not None else None,
                change_summary=summary,
            )
        )
    for row in lost_rows:
        visit = row.Appointment
        reads.append(
            AwaitingPaymentRead(
                id=str(row.id),
                start=visit.start_at,
                end=visit.end_at or visit.start_at,
                service=visit.appointment_type,
                expires_at=visit.start_at,
                professional_id=str(visit.professional_id) if visit.professional_id else None,
                kind="rebook",
                appointment_id=str(visit.id),
                change_summary=summaries.get(row.id),
                patient_name=row.patient_name,
                attendee_name=visit.attendee_name,
                patient_channel=row.patient_channel,
            )
        )
    return reads


# ---------------------------------------------------------------------------
# POST /appointments — create consultation with patient linking
# ---------------------------------------------------------------------------


@router.post(
    "/appointments", response_model=AppointmentWriteRead, status_code=status.HTTP_201_CREATED
)
async def create_appointment(
    body: AppointmentCreate,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AppointmentWriteRead:
    # Spec §5.A / owner 2026-10-09: decided before Google is touched.
    professional_id = await _creation_professional(session, tenant, viewer, body.professional_id)
    unit = await _creation_unit(session, tenant, professional_id, body.unit_id)
    # TASK-083 spec §9.3: the staff's encaixe is never blocked for a service not done at the
    # unit - the answer only flags it (the patient / AI paths refuse through `check_unit`).
    unit_service_not_offered = (
        unit is not None
        and professional_id is not None
        and body.service_id is not None
        and not await service_offered_at_unit(session, professional_id, body.service_id, unit.id)
    )
    await _refuse_if_slot_is_held(session, tenant, body.start, body.end)
    # Owner's decision 2026-10-19: on the doctor's own agenda, the one his patients'
    # availability reads - on the clinic's, the slot stayed free for them (double
    # booking). No doctor: the clinic's agenda, as before. TASK-083: through the unit's
    # agenda when one was chosen (its id on a secretarIA event, its location on Google).
    cal = scoped_calendar(
        await _calendar_for_professional(session, tenant, professional_id),
        unit,
        with_hours=False,
    )
    # TASK-083 spec §7.4: a plain (permissive) write as always; the doctor's time at another
    # clinic only flags the answer. Read before Google is touched.
    conflicts_other_agenda = await overlaps_other_agenda(cal, body.start, body.end)
    try:
        event = await cal.create_event(
            start=body.start,
            end=body.end,
            summary=body.summary,
            description=body.description,
        )
    except GoogleTokenRevokedError as exc:
        raise _reconnect_required("create_appointment") from exc
    google_event_id = event.get("id", "")

    patient_uuid: UUID | None = None
    phone = body.phone
    if body.patient_id:
        try:
            patient_uuid = UUID(body.patient_id)
            patient = await session.scalar(
                select(Patient).where(
                    Patient.id == patient_uuid,
                    Patient.tenant_id == tenant.id,
                )
            )
            # TASK-112: another clinic's patient (or nobody) is never linked to this booking.
            if patient is None:
                patient_uuid = None
            elif not phone:
                phone = patient.wa_id
        except ValueError:
            pass

    appt = Appointment(
        tenant_id=tenant.id,
        professional_id=professional_id,
        google_calendar_source=_creation_origin(professional_id),
        patient_id=patient_uuid,
        google_event_id=google_event_id,
        google_event_link=event.get("htmlLink"),
        start_at=body.start,
        end_at=body.end,
        phone=phone,
        status=AppointmentStatus.SCHEDULED,
        unit_id=unit.id if unit is not None else None,
    )
    session.add(appt)
    # TASK-101: a consultation the clinic left "em aberto" on this window is cancelled with this
    # booking (one transaction) and its patient told by the follow-up (services/open_slot.py).
    await open_slot.take_slot(
        session, appt, calendar_owner=getattr(cal, "_owner_professional_id", None)
    )
    await session.commit()
    await session.refresh(appt)
    # TASK-032 R2: plan the reminders of a consultation booked for a known
    # patient (a phone-only booking has nobody the engine can resolve).
    if appt.patient_id is not None and reminder_hooks.enabled_for(tenant):
        await reminder_hooks.after_appointment_booked(appt.id)
    logger.info(
        "calendar_appointment_created",
        appointment_id=str(appt.id),
        google_event_id=google_event_id,
    )
    return AppointmentWriteRead(
        **_appointment_read(appt).model_dump(),
        conflicts_other_agenda=conflicts_other_agenda,
        unit_service_not_offered=unit_service_not_offered,
    )


# ---------------------------------------------------------------------------
# POST /blocks — block a time slot without patient notification
# ---------------------------------------------------------------------------


@router.post("/blocks", response_model=AppointmentRead, status_code=status.HTTP_201_CREATED)
async def create_block(
    body: BlockCreate,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AppointmentRead:
    # Spec §5.A / owner 2026-10-09: decided before Google is touched.
    professional_id = await _creation_professional(session, tenant, viewer, body.professional_id)
    # Owner's decision 2026-10-19: a doctor's block sits on HIS agenda, so his patients
    # are never offered the blocked slot (same rule as create_appointment).
    cal = await _calendar_for_professional(session, tenant, professional_id)
    try:
        event = await cal.create_event(
            start=body.start,
            end=body.end,
            summary=body.summary,
            description=body.description,
        )
    except GoogleTokenRevokedError as exc:
        raise _reconnect_required("create_block") from exc
    appt = block_row(tenant.id, professional_id, event, body.start, body.end)
    session.add(appt)
    await session.commit()
    await session.refresh(appt)
    logger.info("calendar_block_created", appointment_id=str(appt.id))
    return _appointment_read(appt)


async def _block_targets(
    session: AsyncSession, tenant: Tenant, viewer: AgendaViewer, body: BlockBatchCreate
) -> list[BlockTarget]:
    """Whose agendas a batch goes on. Every one is resolved before the first is written on."""
    if not body.everyone:
        pro_id = await _creation_professional(session, tenant, viewer, body.professional_id)
        name = None
        if pro_id is not None:
            name = await session.scalar(
                select(Professional.name).where(
                    Professional.id == pro_id, Professional.tenant_id == tenant.id
                )
            )
        return [
            BlockTarget(pro_id, name, await _calendar_for_professional(session, tenant, pro_id))
        ]
    if viewer.restricted:
        raise HTTPException(status.HTTP_403_FORBIDDEN, _detail(*_CREATE_ON_OTHER_AGENDA))
    roster = await list_active_professionals(session, tenant.id)
    if not roster:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            _detail("no_professionals", "A clínica não tem profissionais ativos para bloquear."),
        )
    return [
        BlockTarget(p.id, p.name, await _calendar_for_professional(session, tenant, p.id))
        for p in roster
    ]


@router.post(
    "/blocks/batch",
    response_model=list[AppointmentRead],
    status_code=status.HTTP_201_CREATED,
)
async def create_block_batch(
    body: BlockBatchCreate,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> list[AppointmentRead]:
    """Several days and/or every professional, all or nothing (services/clinic_blocks.py).

    Its own route, not fields on /blocks: a server without it must refuse, never ignore them and
    block one day, or the clinic's agenda alone, which leaves every doctor's open.
    """
    targets = await _block_targets(session, tenant, viewer, body)
    try:
        rows = await block_all(
            session,
            tenant.id,
            targets,
            [(w.start, w.end) for w in body.windows],
            summary=body.summary,
            description=body.description,
        )
    except BlockAllFailed as exc:
        if exc.taken_back and isinstance(exc.__cause__, GoogleTokenRevokedError):
            raise _reconnect_required("create_block_batch") from exc
        whose = f"de {exc.name}" if exc.name else "da clínica"
        outcome = (
            "Nada foi bloqueado; tente de novo em instantes."
            if exc.taken_back
            else "Confira a agenda: algum bloqueio pode ter ficado."
        )
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            _detail("block_all_failed", f"Não foi possível bloquear a agenda {whose}. {outcome}"),
        ) from exc
    logger.info("calendar_block_batch_created", agendas=len(targets), days=len(body.windows))
    return [_appointment_read(row) for row in rows]


@router.post("/blocks/remove", response_model=list[AppointmentRead])
async def remove_block(
    body: BlockRemove,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> list[AppointmentRead]:
    """Remove a block from every agenda it is on; the time is offered to patients again.

    Not /cancel: that one writes to a patient. Everything is checked before the first agenda is
    touched, so one id that is not a block (or not visible to the viewer) removes nothing.
    """
    rows = [
        await _get_appointment(session, tenant, str(appt_id), viewer)
        for appt_id in dict.fromkeys(body.appointment_ids)
    ]
    if not all(is_block(row) for row in rows):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            _detail("not_a_block", "Este horário é de uma consulta, não é um bloqueio."),
        )

    async def _delete(row: Appointment) -> None:
        await _delete_owned_event(session, tenant, row, "remove_block")

    failed = await remove_blocks(session, rows, _delete)
    if failed:
        some_removed = len(failed) < len(rows)
        if not some_removed and all(isinstance(e, GoogleTokenRevokedError) for _, e in failed):
            raise _reconnect_required("remove_block")
        names = ", ".join(
            [await _professional_name(session, tenant, row) or "agenda da clínica"
             for row, _ in failed]
        )
        outcome = "Nas outras agendas ele já foi removido. " if some_removed else ""
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            _detail(
                "block_remove_failed",
                f"Não foi possível remover o bloqueio de: {names}. "
                f"{outcome}Tente de novo em instantes.",
            ),
        )
    logger.info("calendar_block_removed", agendas=len(rows))
    return [_appointment_read(row) for row in rows]


# ---------------------------------------------------------------------------
# POST /appointments/{id}/cancel — cancel + optionally notify patient
# ---------------------------------------------------------------------------


@router.get(
    "/appointments/{appointment_id}/cancel-preview",
    response_model=CancelPreviewRead,
)
async def cancel_preview(
    appointment_id: str,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> CancelPreviewRead:
    """What cancelling this appointment would cost, before anything happens.

    Read-only. Exists because the honest answer to "will the patient be told?"
    depends on something the hub cannot see: whether the patient wrote within
    Meta's last 24h. Outside that window WhatsApp accepts no free-form message
    at all and a notification means a BILLED template — so the doctor is shown
    the price and the free alternative (writing from their own phone) instead
    of being charged silently, or worse, being told "avisado" when nothing
    could be sent.
    """
    appt = await _get_appointment(session, tenant, appointment_id, viewer)
    settings = get_settings()

    last_inbound = None
    if appt.patient_id is not None:
        last_inbound = await cancellation_notice.last_inbound_at(
            session, tenant.id, appt.patient_id
        )

    return CancelPreviewRead(
        inside_window=cancellation_notice.is_inside_window(last_inbound),
        professional_name=await _professional_name(session, tenant, appt),
        template_cost_brl=settings.CANCEL_TEMPLATE_COST_BRL,
        cost_is_estimate=settings.CANCEL_TEMPLATE_COST_IS_ESTIMATE,
        whatsapp_link=cancellation_notice.whatsapp_deep_link(appt.phone),
    )


async def _recheck_rebook_due_cancel(
    session: AsyncSession,
    tenant: Tenant,
    appointment_id: UUID,
    adjustment_id: UUID,
    deleted_event_id: str | None,
) -> None:
    """Lock the row (consultation first, like every writer of a change) and confirm the cancel
    of an `old_slot_lost` visit still applies: the row is live, still points at the event the
    route deleted, and that change is still the one suspending it. 409 `appointment_changed`
    otherwise (the session is rolled back; nothing was written)."""
    locked = await session.scalar(
        select(Appointment)
        .where(Appointment.id == appointment_id, Appointment.tenant_id == tenant.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    change = (
        await adjustment_queries.open_suspension(
            session, tenant_id=tenant.id, appointment_id=appointment_id
        )
        if locked is not None
        else None
    )
    if (
        locked is not None
        and locked.status in LIVE_APPOINTMENT_STATUSES
        and (locked.google_event_id or "") == (deleted_event_id or "")
        and change is not None
        and change.id == adjustment_id
        and change.status == STATUS_OLD_SLOT_LOST
    ):
        return
    await session.rollback()
    logger.info(
        "hub_cancel_rebook_due_changed",
        appointment_id=str(appointment_id),
        adjustment_id=str(adjustment_id),
    )
    raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_REBOOK_CHANGED))


@router.post("/appointments/{appointment_id}/cancel", response_model=AppointmentCancelRead)
async def cancel_appointment(
    appointment_id: str,
    body: AppointmentCancel,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AppointmentCancelRead:
    if not body.confirm:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "confirm must be true")

    appt = await _get_appointment(session, tenant, appointment_id, viewer)
    await _refuse_stale_rebook(session, tenant, appt, body.rebook_adjustment_id)  # UH2
    if appt.status == AppointmentStatus.CANCELLED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Appointment already cancelled")
    # TASK-085 R D-R11: a consultation whose old slot was taken while the patient did not pay
    # (`old_slot_lost`) may be cancelled by the clinic - the paid sinal's cancellation rules of
    # today (`on_appointment_cancelled` settles the change and its item). Any other suspension: 409.
    rebook_due = await _refuse_if_suspended(session, tenant, appt, rebook=True)
    _refuse_rebook_moved_on(appt, body.rebook_adjustment_id, rebook_due)  # U7, N1
    rebook_due_id = rebook_due.id if rebook_due is not None else None

    # The agenda that OWNS the event (it was always the clinic's, so a doctor's
    # consultation "cancelled" while its event kept the slot booked), legacy fallback
    # included - see `_delete_owned_event`. Fails closed like /release.
    if appt.google_event_id:
        try:
            await _delete_owned_event(session, tenant, appt, "cancel")
        except HTTPException:
            raise
        except GoogleTokenRevokedError as exc:
            raise _reconnect_required("cancel") from exc
        except Exception as exc:
            logger.error(
                "calendar_cancel_delete_failed",
                appointment_id=str(appt.id),
                error_type=type(exc).__name__,
            )
            raise _calendar_unavailable(
                "Não foi possível apagar o evento na agenda. "
                "A consulta não foi cancelada; tente de novo em instantes."
            ) from exc

    if rebook_due_id is not None:
        # Review M1: the patient's "Outro horário" may have moved this row to a NEW event while
        # the old one was being deleted. Under the row lock, the row must still point at the
        # event just deleted and still wait for this `old_slot_lost` change - else 409, nothing
        # cancelled (what was deleted is the old event, already off the agenda).
        await _recheck_rebook_due_cancel(
            session, tenant, appt.id, rebook_due_id, appt.google_event_id
        )
    previous_status = appt.status
    appt.status = AppointmentStatus.CANCELLED
    appt.updated_at = datetime.now(UTC)
    log_status_transition(
        appointment_id=appt.id,
        tenant_id=tenant.id,
        old_status=previous_status,
        new_status=AppointmentStatus.CANCELLED,
        source=SOURCE_HUB,
        idempotency_key=f"cancel:{appt.id}",
    )

    # Who the patient is told cancelled. Tenant-scoped like every other read
    # here: a professional_id pointing outside this clinic resolves to None and
    # the notice says "responsável" rather than naming another clinic's doctor.
    professional_name = await _professional_name(session, tenant, appt)

    # Money hook (PROMPT S3 section 4): resolve the deposit's outcome for
    # this cancellation in the SAME transaction. waba_token=None — the
    # lifecycle sends no message itself (see its docstring); this endpoint
    # decides whether/how to notify via the existing custom_message path.
    deposit_outcome = await deposit_lifecycle.on_appointment_cancelled(
        session,
        tenant=tenant,
        appointment=appt,
        waba_token=None,
        cancelled_by=deposit_lifecycle.CANCELLED_BY_CLINIC,
    )
    notice: str | None = None
    voided_difference_cents: int | None = None
    if deposit_outcome is not None:
        deposit = await deposit_lifecycle.get_deposit_for_appointment(session, appt.id)
        if deposit is not None:
            notice = deposit_lifecycle.cancellation_notice(deposit_outcome, tenant, deposit)
            # Plan 2026-10-26: an unpaid difference Pix this cancellation cancelled.
            voided_difference_cents = (
                adjustment_queries.voided_difference_hint(deposit) or None
            )

    await session.commit()
    await session.refresh(appt)
    # UA1 M3 (a restore event kept by a failed "Manter a antiga" never outlives the change): no
    # call here. `on_appointment_cancelled` -> `settle_open_adjustments` closed the
    # `old_slot_lost` change and scheduled `old_slot.discard_restore_event` for after THIS commit
    # (`adjustment_queries.discard_restore_after_commit`), the one mechanism every cancel path
    # shares; the payments sweep (`service_change._discard_left_restore_events`) is its backstop.
    # U7 removed the route's own second call (it ran the same idempotent discard twice).
    if reminder_hooks.enabled_for(tenant):
        await reminder_hooks.after_appointment_closed(appt.id, reason="cancelled")

    # Notify the patient (unconditional since the cancellation-notice round; R7 adds
    # the Portal). The WhatsApp side is today's job, byte for byte; the deposit notice
    # rides along; the doctor's justification is quoted, not the whole message.
    patient = await _patient_of(session, tenant, appt)
    patient_notice = await appointment_release.notify_cancelled_patient(
        session,
        tenant,
        appt,
        patient,
        professional_name=professional_name,
        justification=body.justification,
        deposit_notice=notice,
        allow_paid=staff_patient_message.paid_notice_authorised(
            tenant, body.notify_outside_window
        ),
        arq_pool=getattr(request.app.state, "arq_pool", None),
    )
    await session.refresh(appt)

    logger.info(
        "calendar_appointment_cancelled",
        appointment_id=str(appt.id),
        deposit_outcome=deposit_outcome,
        patient_notice=patient_notice,
    )
    deposit_status = await _deposit_status_value(session, appt.id)
    read = _appointment_read(appt, deposit_status=deposit_status, deposit_outcome=deposit_outcome)
    return AppointmentCancelRead(
        **read.model_dump(),
        patient_notice=patient_notice,
        whatsapp_link=_notice_link(patient_notice, patient, appt),
        voided_difference_cents=voided_difference_cents,
    )

# ---------------------------------------------------------------------------
# POST /appointments/{id}/release — leave the consultation "em aberto" (TASK-101)
# ---------------------------------------------------------------------------

_NOT_LIVE = ("not_live", "Esta consulta já foi cancelada ou encerrada.")
_ALREADY_OPEN = ("already_open", "Este horário já está em aberto.")
_NOT_OPEN = ("not_open", "Este horário não está em aberto.")
_ALREADY_STARTED = (
    "already_started",
    "O horário desta consulta já começou; não há como deixá-lo em aberto.",
)


@router.post("/appointments/{appointment_id}/release", response_model=AppointmentReleaseRead)
async def release_appointment(
    appointment_id: str,
    body: AppointmentRelease,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AppointmentReleaseRead:
    """The clinic leaves a consultation "em aberto" (TASK-101, owner decisions 2026-11-28).

    The consultation stays on the agenda (its event is untouched), its slot is offered to other
    patients (services/open_slot_state.py), and NOTHING is sent: no notice, no deposit change, no
    reminder change (they keep going to the patient). If another booking overlaps it, that
    booking cancels it and the patient is told (services/open_slot.py). A confirmation, a
    reschedule or "Desfazer liberação" (`/release/undo`) return it to normal.

    Guards, unchanged from TASK-032 R4: 404 foreign/malformed, 422 block, 409 `not_live`, 409
    suspended (TASK-085 R D-R10), 409 `already_confirmed` (unless `release_confirmed`), 409
    `retention_ack_required` for a PAID sinal (unless `acknowledge_retention`). New: 409
    `already_open`, and 409 `already_started` for a consultation whose start has passed (an open
    state would end before it began). `notify_outside_window` and `justification` are ignored.
    One guarded UPDATE: two clicks / two staff - one wins, the other is 409 `already_open`.
    """
    appt = await _get_appointment(session, tenant, appointment_id, viewer)
    if appt.patient_id is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            _detail("not_a_patient_appointment", "Este horário não pertence a um paciente."),
        )
    if appt.status not in LIVE_APPOINTMENT_STATUSES:
        raise HTTPException(
            status.HTTP_409_CONFLICT, _detail(*_NOT_LIVE, status=appt.status.value)
        )
    await _refuse_if_suspended(session, tenant, appt)
    if appt.confirmation_count >= 1 and not body.release_confirmed:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            _detail(
                "already_confirmed",
                "O paciente já confirmou esta consulta.",
                confirmation_count=appt.confirmation_count,
            ),
        )
    deposit = await deposit_lifecycle.get_deposit_for_appointment(session, appt.id)
    if (
        deposit is not None
        and deposit.status is PixDepositStatus.PAID
        and not body.acknowledge_retention
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            _detail(
                "retention_ack_required",
                release_offer.open_slot_warning_text(deposit),
                deposit_outcome=release_offer.DEPOSIT_OUTCOME_OFFERED,
                amount_cents=deposit.amount_cents,
                held_cents=adjustment_queries.held_cents_hint(deposit),
            ),
        )
    now = datetime.now(UTC)
    if open_slot_state.is_open(appt, now):
        raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_ALREADY_OPEN))
    if appt.start_at is None or as_utc(appt.start_at) <= now:
        raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_ALREADY_STARTED))

    appt_id, tenant_id = appt.id, tenant.id
    deposit_status = deposit.status.value if deposit is not None else None
    claimed = await session.execute(
        update(Appointment)
        .where(
            Appointment.id == appt_id,
            Appointment.tenant_id == tenant_id,
            Appointment.status.in_(LIVE_APPOINTMENT_STATUSES),
            open_slot_state.not_open_clause(now),
        )
        .values(open_until=as_utc(appt.start_at), updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        await session.rollback()  # expires the ORM rows: ids were read first
        current = await session.scalar(
            select(Appointment).where(
                Appointment.id == appt_id, Appointment.tenant_id == tenant_id
            )
        )
        if current is None or current.status not in LIVE_APPOINTMENT_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                _detail(*_NOT_LIVE, status=current.status.value if current else None),
            )
        raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_ALREADY_OPEN))
    await session.commit()
    await session.refresh(appt)
    logger.info("calendar_appointment_released_open", appointment_id=str(appt_id))
    read = _appointment_read(appt, deposit_status=deposit_status)
    return AppointmentReleaseRead(**read.model_dump(), patient_notice="not_attempted")


@router.post("/appointments/{appointment_id}/release/undo", response_model=AppointmentRead)
async def undo_release(
    appointment_id: str,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AppointmentRead:
    """ "Desfazer liberação" (TASK-101): the open consultation is back to normal - its slot is no
    longer offered. 409 `not_open` when it is not open (never was, already undone, confirmed,
    moved, taken by another booking, or its start passed). One guarded UPDATE."""
    appt = await _get_appointment(session, tenant, appointment_id, viewer)
    appt_id = appt.id
    now = datetime.now(UTC)
    claimed = await session.execute(
        update(Appointment)
        .where(
            Appointment.id == appt_id,
            Appointment.tenant_id == tenant.id,
            open_slot_state.open_clause(now),
        )
        .values(open_until=None, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_NOT_OPEN))
    await session.commit()
    await session.refresh(appt)
    logger.info("calendar_appointment_release_undone", appointment_id=str(appt_id))
    return _appointment_read(appt, deposit_status=await _deposit_status_value(session, appt_id))


# ---------------------------------------------------------------------------
# POST /appointments/{id}/message — write to the patient on THEIR channel
# ---------------------------------------------------------------------------


@router.post("/appointments/{appointment_id}/message", response_model=StaffMessageRead)
async def message_patient(
    appointment_id: str,
    body: StaffMessageRequest,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> StaffMessageRead:
    """Free text from the clinic to the appointment's patient (spec 4.4).

    WhatsApp patient: free text inside Meta's 24 h window; outside it only the
    billed template and only with `notify_outside_window` (else 409 with the free
    `wa.me` alternative). Portal patient: a chat message plus a generic e-mail
    nudge when the patient has an address. All the channel logic lives in
    services/staff_patient_message.py; this route only maps its errors to HTTP.
    """
    appt = await _get_appointment(session, tenant, appointment_id, viewer)
    patient = None
    if appt.patient_id is not None:
        patient = await session.scalar(
            select(Patient).where(Patient.id == appt.patient_id, Patient.tenant_id == tenant.id)
        )
    try:
        result = await staff_patient_message.send_staff_message(
            session,
            tenant,
            appt,
            patient,
            body.text,
            allow_paid=staff_patient_message.paid_notice_authorised(
                tenant, body.notify_outside_window
            ),
        )
    except staff_patient_message.OutsideWindowError as exc:
        settings = get_settings()
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            _detail(
                exc.code,
                "O paciente não escreveu nas últimas 24 horas: só é possível enviar um "
                "modelo aprovado (cobrado) ou escrever pelo seu próprio WhatsApp.",
                template_cost_brl=settings.CANCEL_TEMPLATE_COST_BRL,
                cost_is_estimate=settings.CANCEL_TEMPLATE_COST_IS_ESTIMATE,
                whatsapp_link=exc.whatsapp_link,
            ),
        ) from None
    except staff_patient_message.NoChannelError as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            _detail(exc.code, "Não há como falar com este paciente por aqui."),
        ) from None
    except staff_patient_message.DeliveryFailedError as exc:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            _detail(exc.code, "Não foi possível entregar a mensagem. Tente de novo."),
        ) from None
    return StaffMessageRead(
        delivery=result.delivery,
        email_nudge=result.email_nudge,
        message_id=str(result.message_id) if result.message_id else None,
    )


# ---------------------------------------------------------------------------
# POST /appointments/{id}/reschedule — move event + optionally notify
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# POST /appointments/{id}/edit — Editar/Remarcar (TASK-032 R7)
# ---------------------------------------------------------------------------


@router.post("/appointments/{appointment_id}/edit", response_model=AppointmentEditRead)
async def edit_appointment(
    appointment_id: str,
    body: AppointmentEdit,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AppointmentEditRead:
    """The clinic changes date/time, service, doctor, convênio, who it is for or the
    contact phone in one action, and the patient is told (spec 2026-10-09 §1/§2/§3).

    The edit itself (validation, Google fail-closed, the row, the doctor e-mail outbox)
    is services/staff_appointment_edit.py; here: the reminders follow a new time (R2,
    same rule as /reschedule), the doctor e-mail is enqueued (the outbox cron recovers
    a lost enqueue) and the patient gets "A clínica alterou ..." with the three buttons.

    A change of a money field (service, unit, doctor, convênio) on a PAID sinal (plan
    2026-10-26 Task 7; TASK-085 R) also answers `service_change` and sends the patient ONE
    money message: the Pix of the difference of a change that waits for it (`suspended`,
    nothing in "A clínica alterou"), of a change that already stands
    (`applied_awaiting_payment`), or the refund question with its two fixed buttons; a
    refused change is 409/422/502 `service_change_blocked`. An UNPAID sinal whose amount the
    edit changed was voided before the commit and the new one goes after the patient notice
    (`recharge_after_edit`; also the sinal an edit made due, OQ-10); a Pix being paid or that
    cannot be voided refuses the edit (409/502 `sinal_requote_blocked`). A SUSPENDED visit is
    409 `appointment_suspended`. TASK-085 R D-R10: right after a `suspended` change commits, the
    old event leaves the agenda (`old_slot.vacate_old_slot`) - the old slot is free for others
    while the patient pays.
    """
    appt = await _get_appointment(session, tenant, appointment_id, viewer)
    if (
        viewer.restricted
        and "professional_id" in body.model_fields_set
        and body.professional_id != viewer.professional_id
    ):
        # Spec §5.A: a doctor who sees only his own agenda never writes on a colleague's.
        raise HTTPException(status.HTTP_403_FORBIDDEN, _detail(*_PROFESSIONAL_NOT_ALLOWED))
    staff_request = staff_appointment_edit.StaffEditRequest(
        fields=frozenset(body.model_fields_set.intersection(staff_appointment_edit.EDITABLE_FIELDS)),
        start_at=body.start_at,
        service=body.service,
        professional_id=body.professional_id,
        insurance=body.insurance,
        attendee_name=body.attendee_name,
        phone=body.phone,
        allow_overlap=body.allow_overlap,
    )

    async def _calendar(professional_id):
        return await _calendar_for_professional(session, tenant, professional_id)

    async def _slot_guard(start, end, professional_id):
        # D4: the same gate as create and /reschedule (tests/test_before_bypass_paths.py).
        await _refuse_if_slot_is_held(
            session, tenant, start, end, professional_id=professional_id or "any"
        )

    try:
        outcome = await staff_appointment_edit.apply_staff_edit(
            session, tenant, appt, staff_request, calendar_for=_calendar, slot_guard=_slot_guard
        )
    except staff_appointment_edit.StaffEditError as exc:
        raise HTTPException(exc.status_code, _detail(exc.code, exc.message, **exc.extra)) from None

    suspension = outcome.service_change
    if (
        suspension is not None
        and suspension.status == "suspended"
        and suspension.adjustment_id is not None
    ):
        # TASK-085 R D-R10 (mapa-u §1.4): the change committed - the OLD event leaves the agenda
        # now, its slot free for other patients while the patient pays. Own session; never
        # raises; a failure stays `releasing` and the payments sweep retries it.
        await old_slot.vacate_old_slot(appt.tenant_id, suspension.adjustment_id)

    notice = None
    service_change_read = None
    # Plain ids: the `finally` below must not touch an ORM row a failed step left expired.
    edited_tenant_id, edited_appointment_id = tenant.id, appt.id
    try:
        await session.refresh(appt)
        if outcome.time_changed and (
            reminder_hooks.enabled_for(tenant) or (appt.confirmation_count or 0) > 0
        ):
            await reminder_hooks.after_appointment_rescheduled(appt.id)
            await session.refresh(appt)
        if outcome.notice_id is not None:
            await enqueue_professional_edit_notification(
                getattr(request.app.state, "arq_pool", None),
                tenant.id,
                AppliedEdit(
                    appointment_id=appt.id,
                    moved=outcome.time_changed,
                    old_event_id=None,
                    old_professional_id=None,
                    notice_id=outcome.notice_id,
                    notice_version=outcome.notice_version,
                    changed_fields=outcome.changed_fields,
                ),
            )
        patient = await _patient_of(session, tenant, appt)
        allow_paid = staff_patient_message.paid_notice_authorised(
            tenant, body.notify_outside_window
        )
        if outcome.changes:  # empty only when the one change waits for the difference Pix
            notice = await clinic_action_notice.notify_staff_edit(
                session,
                tenant,
                appt,
                patient,
                changes=outcome.changes,
                allow_paid=allow_paid,
                now=datetime.now(UTC),
            )
        if outcome.service_change is not None:
            # Plan 2026-10-26 Task 7: the Pix of the difference, or "quer a diferença de volta?".
            money_notice = await clinic_action_notice.notify_service_change(
                session, tenant, appt, patient, outcome.service_change,
                allow_paid=allow_paid, now=datetime.now(UTC),
            )
            change = outcome.service_change
            service_change_read = AppointmentServiceChangeRead(
                status=change.status,
                diff_cents=change.diff_cents,
                old_service=change.old_service,
                new_service=change.new_service,
                adjustment_id=str(change.adjustment_id) if change.adjustment_id else None,
                expires_at=change.expires_at,
                patient_notice=money_notice.code if money_notice is not None else None,
            )
            if notice is None:
                notice = money_notice
    finally:
        if outcome.sinal_recharge is not None:
            # TASK-085 R (contrato §3.7): after the commit and after "A clínica alterou", the
            # new sinal (D-R6: the open Pix was voided; OQ-10: the edit made one due). In a
            # `finally`: a notice or hook that fails above must never leave the patient with the
            # old Pix voided and no new one. Own session, never raises; amount 0 = only the "Pix
            # anterior cancelado" notice.
            await deposit_lifecycle.recharge_after_edit(
                tenant_id=edited_tenant_id,
                appointment_id=edited_appointment_id,
                old_amount_cents=outcome.sinal_recharge.old_amount_cents,
            )
    await session.refresh(appt)
    logger.info(
        "calendar_appointment_edited",
        appointment_id=str(appt.id),
        changed=len(outcome.changes),
        patient_notice=notice.code if notice is not None else None,
        service_change=service_change_read.status if service_change_read else None,
    )
    deposit_status = await _deposit_status_value(session, appt.id)
    return AppointmentEditRead(
        **_appointment_read(appt, deposit_status=deposit_status).model_dump(),
        patient_notice=notice.code if notice is not None else None,
        whatsapp_link=notice.whatsapp_link if notice is not None else None,
        service_change=service_change_read,
        conflicts_other_agenda=outcome.conflicts_other_agenda,
        insurance_not_accepted=outcome.insurance_not_accepted,
    )


# ---------------------------------------------------------------------------
# TASK-085 R D-R11: the clinic books, on a new slot, a consultation whose old slot was taken
# ---------------------------------------------------------------------------

_REBOOK_CHANGED = (
    "appointment_changed",
    "A consulta foi alterada por outra pessoa. Recarregue e tente de novo.",
)
_REBOOK_OLD_EVENT_STUCK = (
    "calendar_unavailable",
    "Não foi possível tirar da agenda o horário antigo desta consulta agora. Nada foi alterado; "
    "tente de novo em instantes.",
)
_REBOOK_FAILED = (
    "rebook_failed",
    "Não foi possível remarcar a consulta agora. Nada foi alterado; tente de novo em instantes.",
)


def _clinic_window(tenant: Tenant, start: datetime, end: datetime) -> tuple[datetime, datetime]:
    """[start, end) as aware UTC. A value without an offset is read on the clinic's clock - as the
    agendas themselves read it (`CalendarService._ensure_tz`, the own agenda) - so the event, the
    row and the rebook id all see the same instant (review M3)."""
    tz = ZoneInfo(tenant.timezone or "America/Sao_Paulo")

    def _one(value: datetime) -> datetime:
        aware = value if value.tzinfo is not None else value.replace(tzinfo=tz)
        return aware.astimezone(UTC)

    return _one(start), _one(end)


def _hub_rebook_event_id(
    adjustment_id: UUID, *, calendar, start: datetime, end: datetime
) -> str:
    """The id of the event the clinic's rebook of `adjustment_id` creates at [start, end) (UTC).

    UA1's `old_slot.rebook_event_id(source="hub")` (`difhub<hex>`, `loc_` on the own agenda) plus
    16 hex digits of the window (review I1): a double click on the SAME window is the same id
    (idempotent: the agenda hands the event back), while another window - or a retry after an
    attempt whose event was created and then deleted (an agenda never re-uses an id) - is a fresh
    one. Only 0-9a-f are added, so the id stays in Google's base32hex (a-v, 0-9); at most
    `loc_` + 6 + 32 + 16 = 58 characters (Google: 5-1024; `calendar_events.id`: 64)."""
    window = f"{start.astimezone(UTC).isoformat()}|{end.astimezone(UTC).isoformat()}"
    digest = hashlib.sha256(f"{adjustment_id}|{window}".encode()).hexdigest()[:16]
    return old_slot.rebook_event_id(adjustment_id, calendar=calendar, source="hub") + digest


async def _event_id_spent(calendar, event_id: str) -> bool:
    """Whether `event_id` is an event somebody already DELETED on this agenda (the agenda answers
    it `cancelled`, and Google refuses to create it again: "event id is taken"). False when the
    agenda cannot say."""
    try:
        existing = await calendar.get_event(event_id)
    except Exception as exc:  # noqa: BLE001 - cannot tell: the caller reports its own failure
        logger.warning("hub_rebook_event_unreadable", error_type=type(exc).__name__)
        return False
    return bool(existing) and str(existing.get("status") or "") == "cancelled"


async def _discard_unless_kept(
    session: AsyncSession, calendar, tenant_id: UUID, appointment_id: UUID, event_id: str
) -> None:
    """Compensation of a rebook that did not stand: delete the `difhub` event created for it -
    unless the consultation points at it now (a twin request - same window, so the same id -
    won). Never raises (`old_slot.discard_event`)."""
    try:
        current = await session.scalar(
            select(Appointment.google_event_id).where(
                Appointment.id == appointment_id, Appointment.tenant_id == tenant_id
            )
        )
        await session.rollback()  # end the read before the agenda call
    except Exception as exc:  # noqa: BLE001 - cannot tell: deleting may hurt a twin; keep it
        logger.error(
            "hub_rebook_compensation_unreadable",
            appointment_id=str(appointment_id),
            error_type=type(exc).__name__,
        )
        return
    if (current or "").strip() == event_id:
        return
    await old_slot.discard_event(calendar, event_id)


async def _rebook_lost_slot(
    session: AsyncSession,
    request: Request,
    tenant: Tenant,
    appt: Appointment,
    change: DepositAdjustment,
    body: AppointmentReschedule,
) -> AppointmentWriteRead:
    """POST /reschedule of a consultation in `old_slot_lost` (mapa-u §1.6; UA1 contract deltas).

    Its event left the agenda while the patient paid nothing and the old slot was taken; the same
    row (and its paid sinal, `pix_deposits.appointment_id`) moves to the new slot. In order:

    1. `old_slot.ensure_old_event_gone` with a clean session, before anything is written: the old
       event must be off the agenda (`old_slot='released'`). False -> 503 "tente de novo" (the
       agenda failed) or 409 (the change was decided elsewhere meanwhile); nothing created.
    2. The new window with the hub's own rules (a slot somebody is paying for is 409, the
       doctor's other clinic only warns - an encaixe stays allowed), then the `difhub` event
       (`_hub_rebook_event_id`: one id per window, idempotent for a double click) on the agenda
       that owns the consultation, OUTSIDE any transaction, with a PLAIN `create_event` like
       every hub write (an exclusive write would refuse an encaixe). A refusal there is 502 with
       nothing changed. A window without an offset is read on the clinic's clock.
    3. ONE transaction: the row locked, start/end/RESCHEDULED written, then
       `old_slot.finish_rebook(source="hub")` (event id/link on the row, `rebooked`, hold
       released, the clinic's item closed). True -> commit; False (decided meanwhile) -> rollback
       and the created event is deleted (`discard_event`), unless a twin request won with it.

    Like every hub move it never consumes the patient's reschedule allowance
    (`register_reschedule` is not called) and the reminders follow the new time."""
    tenant_id, appointment_id, adjustment_id = tenant.id, appt.id, change.id
    log = {"appointment_id": str(appointment_id), "adjustment_id": str(adjustment_id)}
    new_start, new_end = _clinic_window(tenant, body.new_start, body.new_end)

    # 1. The old event off the agenda (commits the session it gets: nothing is pending here).
    if not await old_slot.ensure_old_event_gone(
        session, tenant_id=tenant_id, adjustment_id=adjustment_id
    ):
        still = await old_slot.rebookable(
            session, tenant_id=tenant_id, appointment_id=appointment_id
        )
        decided = (
            still is None or still.id != adjustment_id or still.status != STATUS_OLD_SLOT_LOST
        )
        await session.rollback()
        logger.warning("hub_rebook_old_event_not_gone", decided=decided, **log)
        if decided:
            raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_REBOOK_CHANGED))
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, _detail(*_REBOOK_OLD_EVENT_STUCK)
        )
    # It committed - and may have rolled back, which expires every loaded row: read the clinic and
    # the consultation again before using them.
    await session.refresh(tenant)
    appt = await session.scalar(
        select(Appointment)
        .where(Appointment.id == appointment_id, Appointment.tenant_id == tenant_id)
        .execution_options(populate_existing=True)
    )
    if appt is None:
        raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_REBOOK_CHANGED))

    # 2. The new window (the hub's rules), then the event - no transaction open meanwhile.
    await _refuse_if_slot_is_held(
        session,
        tenant,
        new_start,
        new_end,
        professional_id=appt.professional_id if appt.professional_id else "any",
    )
    calendar = None
    try:
        owner = await _owning_calendar(session, tenant, appt)
        calendar = await calendar_at_unit(session, owner, tenant_id, appt.unit_id)
        conflicts_other_agenda = await overlaps_other_agenda(calendar, new_start, new_end)
        patient = await _patient_of(session, tenant, appt)
        summary = service_change.agenda_summary(appt, patient.name if patient else None)
        description = build_event_description(
            service=appt.appointment_type,
            insurance=appt.insurance,
            attendee_name=appt.attendee_name,
            **await booking_unit_fields(session, tenant_id, appt.unit_id, appt.professional_id),
        )
        old_event_id = appt.google_event_id
        await session.commit()  # end the reads: nothing open while the agenda answers
        description = with_notes(description, await carried_notes(calendar, old_event_id))
        wanted = _hub_rebook_event_id(
            adjustment_id, calendar=calendar, start=new_start, end=new_end
        )
        try:
            event = await calendar.create_event(
                start=new_start,
                end=new_end,
                summary=summary,
                description=description,
                event_id=wanted,
            )
        except GoogleTokenRevokedError:
            raise
        except Exception:
            # Google refuses an id it already deleted ("event id is taken"); anything else is a
            # real failure.
            if not await _event_id_spent(calendar, wanted):
                raise
            event = {"id": wanted, "status": "cancelled"}
        if str(event.get("status") or "") == "cancelled":
            # An earlier attempt at THIS window created the event and deleted it (it did not
            # stand): the id is spent for good, so a plain create, as every hub booking does.
            logger.warning("hub_rebook_event_id_spent", **log)
            event = await calendar.create_event(
                start=new_start, end=new_end, summary=summary, description=description
            )
    except HTTPException:
        raise
    except GoogleTokenRevokedError as exc:
        raise _reconnect_required("rebook") from exc
    except Exception as exc:
        logger.error("hub_rebook_create_failed", error_type=type(exc).__name__, **log)
        raise _calendar_unavailable(
            "Não foi possível criar o evento na agenda. "
            "Nada foi alterado; tente de novo em instantes."
        ) from exc
    event_id = str(event.get("id") or "").strip()
    if not event_id:
        logger.error("hub_rebook_event_without_id", **log)
        raise _calendar_unavailable(
            "Não foi possível criar o evento na agenda. "
            "Nada foi alterado; tente de novo em instantes."
        )

    # 3. The row and the change, in ONE transaction.
    now = datetime.now(UTC)
    try:
        locked = await session.scalar(
            select(Appointment)
            .where(Appointment.id == appointment_id, Appointment.tenant_id == tenant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        won = False
        previous_status = None
        if locked is not None and locked.status in LIVE_APPOINTMENT_STATUSES:
            previous_status = locked.status
            locked.start_at = new_start
            locked.end_at = new_end
            locked.status = AppointmentStatus.RESCHEDULED
            locked.updated_at = now
            won = await old_slot.finish_rebook(
                session,
                tenant_id=tenant_id,
                adjustment_id=adjustment_id,
                appointment=locked,
                event_id=event_id,
                event_link=event.get("htmlLink"),
                now=now,
                source="hub",
            )
            if won:
                # TASK-101: the new window takes an open consultation's slot (same transaction).
                await open_slot.take_slot(session, locked, now=now)
        if not won:
            await session.rollback()
            await _discard_unless_kept(session, calendar, tenant_id, appointment_id, event_id)
            logger.info("hub_rebook_already_decided", **log)
            raise HTTPException(status.HTTP_409_CONFLICT, _detail(*_REBOOK_CHANGED))
        log_status_transition(
            appointment_id=appointment_id,
            tenant_id=tenant_id,
            old_status=previous_status,
            new_status=AppointmentStatus.RESCHEDULED,
            source=SOURCE_HUB,
            idempotency_key=f"rebook:{adjustment_id}:{new_start.isoformat()}",
        )
        await session.commit()
    except HTTPException:
        raise
    except Exception as exc:
        await session.rollback()
        await _discard_unless_kept(session, calendar, tenant_id, appointment_id, event_id)
        logger.error("hub_rebook_write_failed", error_type=type(exc).__name__, **log)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, _detail(*_REBOOK_FAILED)
        ) from exc

    appt = locked
    await session.refresh(appt)
    if reminder_hooks.enabled_for(tenant) or (appt.confirmation_count or 0) > 0:
        await reminder_hooks.after_appointment_rescheduled(appt.id)
    if appt.phone and body.custom_message:
        arq_pool = getattr(request.app.state, "arq_pool", None)
        if arq_pool:
            await arq_pool.enqueue_job(
                "send_patient_notification", str(tenant_id), appt.phone, body.custom_message
            )
    logger.info("calendar_appointment_rebooked", **log)
    deposit_status = await _deposit_status_value(session, appt.id)
    return AppointmentWriteRead(
        **_appointment_read(appt, deposit_status=deposit_status).model_dump(),
        conflicts_other_agenda=conflicts_other_agenda,
    )


@router.post("/appointments/{appointment_id}/reschedule", response_model=AppointmentWriteRead)
async def reschedule_appointment(
    appointment_id: str,
    body: AppointmentReschedule,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AppointmentWriteRead:
    appt = await _get_appointment(session, tenant, appointment_id, viewer)
    await _refuse_stale_rebook(session, tenant, appt, body.rebook_adjustment_id)  # UH2
    if appt.status == AppointmentStatus.CANCELLED:
        raise HTTPException(status.HTTP_409_CONFLICT, "Cannot reschedule a cancelled appointment")
    # TASK-085 R D-R11: the old slot of a suspended consultation was taken (`old_slot_lost`) - the
    # clinic books it on a NEW slot (its event left the agenda, nothing to move). Any other
    # suspension: 409.
    rebook_due = await _refuse_if_suspended(session, tenant, appt, rebook=True)
    _refuse_rebook_moved_on(appt, body.rebook_adjustment_id, rebook_due)  # U7, N1
    if rebook_due is not None:
        return await _rebook_lost_slot(session, request, tenant, appt, rebook_due, body)

    await _refuse_if_slot_is_held(
        session,
        tenant,
        body.new_start,
        body.new_end,
        professional_id=appt.professional_id if appt.professional_id else "any",
    )
    # The agenda that OWNS the event, legacy fallback included (`_move_owned_event`);
    # nothing in the row changes unless Google moved it.
    try:
        owner = await _owning_calendar(session, tenant, appt)
        # TASK-083 spec §7.4: warn about the doctor's other clinic, never block (read first).
        conflicts_other_agenda = await overlaps_other_agenda(
            owner, body.new_start, body.new_end
        )
        moved = await _move_owned_event(
            session, tenant, appt, body.new_start, body.new_end, owner=owner
        )
    except HTTPException:
        raise
    except GoogleTokenRevokedError as exc:
        raise _reconnect_required("reschedule") from exc
    except Exception as exc:
        logger.error(
            "calendar_reschedule_update_failed",
            appointment_id=str(appt.id),
            error_type=type(exc).__name__,
        )
        raise _calendar_unavailable(
            "Não foi possível mover o evento na agenda. "
            "Nada foi alterado; tente de novo em instantes."
        ) from exc
    if not moved:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            _detail(
                "calendar_event_not_found",
                "O evento desta consulta não está mais na agenda. Nada foi alterado.",
            ),
        )

    # BUGFIX (PROMPT S3): this endpoint moved the Calendar event but never
    # mirrored the new window onto the platform row — start_at/end_at stayed
    # stale forever after a doctor-initiated reschedule. Mirrors the
    # deterministic flow's own reschedule persist (workers/tasks.py
    # ::_apply_flow_result).
    appt.start_at = body.new_start
    appt.end_at = body.new_end
    # The SAME booking, moved - RESCHEDULED is a LIVE status, not a tombstone
    # (PROMPT_FIX_16, taxonomy on models/appointment.py). The row keeps its id,
    # its google_event_id and its deposit, so it stays upcoming, manageable and
    # remindable at the NEW window.
    previous_status = appt.status
    appt.status = AppointmentStatus.RESCHEDULED
    appt.updated_at = datetime.now(UTC)
    log_status_transition(
        appointment_id=appt.id,
        tenant_id=tenant.id,
        old_status=previous_status,
        new_status=AppointmentStatus.RESCHEDULED,
        source=SOURCE_HUB,
        idempotency_key=f"resched:{appt.google_event_id}:{body.new_start.isoformat()}",
    )
    # Deliberately NOT calling deposit_lifecycle.register_reschedule here:
    # this is a DOCTOR-initiated move (the hub), not a patient-initiated one
    # — it must never consume the patient's own pix_reschedule_limit
    # allowance. The existing deposit (if any) simply carries over untouched,
    # exactly like every other reschedule (see models/pix_deposit.py's
    # module docstring on why a reschedule never re-points the deposit's FK).
    # TASK-101: the moved consultation is no longer "em aberto", and an open one on the new
    # window is cancelled in this same transaction.
    await open_slot.take_slot(session, appt)
    await session.commit()
    await session.refresh(appt)
    # TASK-032 R2: retire the old reminders and plan the new ones; with the
    # switch OFF only when there is a confirmation count to zero.
    if reminder_hooks.enabled_for(tenant) or (appt.confirmation_count or 0) > 0:
        await reminder_hooks.after_appointment_rescheduled(appt.id)

    if appt.phone and body.custom_message:
        arq_pool = getattr(request.app.state, "arq_pool", None)
        if arq_pool:
            await arq_pool.enqueue_job(
                "send_patient_notification",
                str(tenant.id),
                appt.phone,
                body.custom_message,
            )

    logger.info("calendar_appointment_rescheduled", appointment_id=str(appt.id))
    deposit_status = await _deposit_status_value(session, appt.id)
    return AppointmentWriteRead(
        **_appointment_read(appt, deposit_status=deposit_status).model_dump(),
        conflicts_other_agenda=conflicts_other_agenda,
    )


# ---------------------------------------------------------------------------
# PATCH /appointments/{id}/status — mark confirmed / attended / no-show
# ---------------------------------------------------------------------------


@router.patch("/appointments/{appointment_id}/status", response_model=AppointmentActionRead)
async def update_appointment_status(
    appointment_id: str,
    body: AppointmentStatusUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    viewer: AgendaViewer = Depends(get_agenda_viewer),
    session: AsyncSession = Depends(get_session),
) -> AppointmentActionRead:
    """Mark scheduled / confirmed / attended / no-show / cancelled (TASK-032 R1 + R7).

    R7 guards (spec 2026-10-09 §1/§3, rule in services/appointment_status.py::
    staff_transition): `no_show` before the start is 409 `no_show_before_start`; a
    live target, `attended` or `no_show` on a cancelled booking is 409 `not_live` (it
    used to resurrect); closed outcomes cannot change; repeating attended or
    no_show changes nothing. `cancelled` keeps its old, unguarded behaviour.
    """
    appt = await _get_appointment(session, tenant, appointment_id, viewer)
    # Reload and hold the authoritative row before checking or assigning status.
    # no_autoflush prevents a stale pending ORM assignment preceding the lock.
    with session.no_autoflush:
        appt = await session.scalar(
            select(Appointment)
            .where(Appointment.id == appt.id, Appointment.tenant_id == tenant.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    if appt is None or not viewer.sees(appt.professional_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Appointment not found")
    # D-R10: checked under the row lock (no falta / compareceu / cancelar / confirmar on it -
    # not even in `old_slot_lost`: only /reschedule and /cancel act on that one).
    await _refuse_if_suspended(session, tenant, appt)
    now = datetime.now(UTC)
    try:
        applies = staff_transition(appt.status, body.status, start_at=appt.start_at, now=now)
    except StaffTransitionRefused as exc:
        extra: dict = {"status": appt.status.value}
        if exc.code == "no_show_before_start" and appt.start_at is not None:
            extra["start_at"] = as_utc(appt.start_at).isoformat()
        raise HTTPException(
            status.HTTP_409_CONFLICT, _detail(exc.code, exc.message, **extra)
        ) from None
    if not applies:
        deposit_status = await _deposit_status_value(session, appt.id)
        return AppointmentActionRead(
            **_appointment_read(appt, deposit_status=deposit_status).model_dump()
        )

    deposit_outcome: str | None = None
    if body.status == AppointmentStatus.CONFIRMED:
        # One staff confirmation (counts only from 0, R1) and the CONFIRMED status,
        # logged with source `hub` by register_confirmation itself.
        await reminder_schedule.register_confirmation(
            session,
            appointment=appt,
            reminder_id=None,
            source=reminder_schedule.CONFIRMATION_SOURCE_STAFF,
            now=now,
        )
        if appt.status not in LIVE_APPOINTMENT_STATUSES:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                _detail("not_live", "Esta consulta já foi cancelada ou encerrada.",
                        status=appt.status.value),
            )
    else:
        previous_status = appt.status
        appt.status = body.status
        appt.updated_at = now
        log_status_transition(
            appointment_id=appt.id,
            tenant_id=tenant.id,
            old_status=previous_status,
            new_status=body.status,
            source=SOURCE_HUB,
            idempotency_key=f"status:{appt.id}:{body.status.value}",
        )
        # Money hooks (PROMPT S3 section 4): a CANCELLED/NO_SHOW transition is a real
        # money event for a Pix deposit, exactly like POST /cancel.
        if body.status == AppointmentStatus.CANCELLED:
            deposit_outcome = await deposit_lifecycle.on_appointment_cancelled(
                session,
                tenant=tenant,
                appointment=appt,
                waba_token=None,
                cancelled_by=deposit_lifecycle.CANCELLED_BY_CLINIC,
            )
        elif body.status == AppointmentStatus.NO_SHOW:
            deposit_outcome = await deposit_lifecycle.on_no_show(
                session, tenant=tenant, appointment=appt
            )
        # TASK-032: the reminder schedule follows the status.
        if body.status == AppointmentStatus.SCHEDULED:
            reminder_schedule.reset_confirmation(appt)
        elif body.status in TERMINAL_APPOINTMENT_STATUSES:
            await reminder_schedule.cancel_reminders(
                session, appt.id, reason=f"status_{body.status.value}"
            )

    await session.commit()
    await session.refresh(appt)
    notice: staff_patient_message.NoticeResult | None = None
    allow_paid = staff_patient_message.paid_notice_authorised(tenant, body.notify_outside_window)
    if body.status == AppointmentStatus.CONFIRMED:
        # Spec §2: "Seu médico confirmou ..." + Confirmar / Cancelar / Alterar Dados.
        notice = await clinic_action_notice.notify_staff_confirmation(
            session,
            tenant,
            appt,
            await _patient_of(session, tenant, appt),
            allow_paid=allow_paid,
            now=now,
        )
        await session.refresh(appt)
    elif body.status == AppointmentStatus.ATTENDED:
        # Spec §2: the post-consult message now, once per appointment.
        notice = await clinic_action_notice.notify_attended(
            session,
            tenant,
            appt,
            await _patient_of(session, tenant, appt),
            allow_paid=allow_paid,
            now=now,
        )
        await session.refresh(appt)

    logger.info(
        "calendar_appointment_status_updated",
        appointment_id=str(appt.id),
        status=body.status.value,
        deposit_outcome=deposit_outcome,
        patient_notice=notice.code if notice is not None else None,
    )
    deposit_status = await _deposit_status_value(session, appt.id)
    read = _appointment_read(appt, deposit_status=deposit_status, deposit_outcome=deposit_outcome)
    return AppointmentActionRead(
        **read.model_dump(),
        patient_notice=notice.code if notice is not None else None,
        whatsapp_link=notice.whatsapp_link if notice is not None else None,
    )
