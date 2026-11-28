"""TASK-101 "horário em aberto": release without cancelling, and taking the slot of an open one.

Owner decisions (2026-11-28, tasks/TASK-101/TASK.md) - not to be reopened here:

* "Liberar horário" (`release`) keeps the consultation on the agenda and offers its slot to other
  patients (services/open_slot_state.py is the one predicate). Nothing is sent to the patient,
  no event is touched, no reminder or deposit changes. `undo` ("Desfazer liberação"), a patient
  confirmation (services/reminder_schedule.py::register_confirmation) or a reschedule
  (`reset_confirmation`, `take_slot`) end it; the consultation's start ends it too.
* ANY overlap of a new or moved booking with an open consultation cancels the open one, in the
  booking's OWN transaction (`take_slot` / `take_window`, called by every write site that creates
  or moves a consultation). So two live consultations never share a slot: the booking and the
  cancel commit or roll back together.
* The cancelled open consultation: its reminders are cancelled, its deposit is handled like a
  release (PAID: today's offer WITHOUT "Manter horário" - only Remarcar or the sinal back,
  `ORIGIN_OPEN_SLOT`; anything else: today's cancellation money hook), and `open_taken_at` marks
  the follow-up as pending.
* The follow-up (`finish_takeover`, run every minute by workers/open_slot_followup.py - durable:
  nothing depends on a post-commit task surviving) removes the event from the agenda and tells
  the patient - Portal: a chat message + an e-mail with the clinic's conversation link ("sua
  consulta de <dia> às <hora> foi cancelada; quer remarcar?"); WhatsApp: today's cancellation
  notice with the rebooking buttons (no e-mail, owner 2026-10-12). Short text, no doctor's
  justification. Then it clears `open_taken_at`.

Event removal order: the row is cancelled FIRST (with the booking), the event is removed AFTER.
While the event lingers, `open_slot_state.hides_event_clause` keeps it out of every busy read
(the row's `open_taken_at` is set), and the clinic's agenda shows the row as cancelled. A failing
removal is retried every minute; after `EVENT_REMOVAL_GIVE_UP` it is logged
(`open_slot_event_removal_given_up`) and the follow-up is closed - a dead event of a cancelled
row, never a second live consultation. The patient notice is claimed once
(`opentaken:<id>` in the processed-events ledger), whatever the event does.

Same agenda = the repo's existing rule (services/release_keep.py::_consultation_overlaps,
services/agenda.py::consultation_windows): the same clinic and the same professional (none = the
clinic's own rows), plus the same person's rows at the clinics sharing his agenda (siblings).

Never logs a name, phone, e-mail or text.
"""

from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import (
    Appointment,
    AppointmentStatus,
    MessageSender,
    Patient,
    PixDepositStatus,
    Tenant,
)
from secretaria.models.deposit_release_offer import ORIGIN_OPEN_SLOT
from secretaria.models.processed_event import ProcessedEvent
from secretaria.services.appointment_status import (
    CANCEL_REASON_OPEN_SLOT_TAKEN,
    SOURCE_SYSTEM,
    log_status_transition,
)
from secretaria.services.open_slot_state import open_clause

logger = get_logger(__name__)

# A taken slot's event that still cannot be removed after this long is given up (logged).
EVENT_REMOVAL_GIVE_UP = timedelta(hours=24)
FOLLOWUP_BATCH = 20

# `finish_takeover` outcomes (logs and tests).
FOLLOWUP_DONE = "done"
FOLLOWUP_RETRY = "retry"
FOLLOWUP_NOTHING = "nothing"

# --- patient copy (pt-BR; owner 2026-11-28: only "cancelled" + "quer remarcar?") ----------------
TAKEN_TEXT = "Sua consulta de {when} foi cancelada."
PORTAL_REBOOK_LINE = "Quer remarcar? É só me escrever por aqui."
_PORTAL_LINK_FALLBACK = "Abra a conversa com a clínica no Portal Brain."


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


# --- release / undo -------------------------------------------------------------------------------


def release(appointment: Appointment, *, now: datetime | None = None) -> None:
    """Leave `appointment` open until its start. The caller checked it may be released (live,
    a patient's, not suspended, not open, in the future) and commits."""
    appointment.open_until = _as_utc(appointment.start_at)
    appointment.updated_at = _now(now)
    logger.info("open_slot_released", appointment_id=str(appointment.id))


def undo(appointment: Appointment, *, now: datetime | None = None) -> None:
    """ "Desfazer liberação": the consultation is back to normal. The caller commits."""
    appointment.open_until = None
    appointment.updated_at = _now(now)
    logger.info("open_slot_release_undone", appointment_id=str(appointment.id))


# --- taking the slot (inside the booking's transaction) -------------------------------------------


async def take_slot(
    session: AsyncSession,
    appointment: Appointment,
    *,
    now: datetime | None = None,
    calendar_owner: UUID | None = None,
    exclude_ids: Iterable[UUID | None] = (),
) -> list[UUID]:
    """`appointment` was just created or moved to its window: it is no longer open itself, and
    every OPEN consultation of the same agenda overlapping its window is cancelled in this same
    transaction. Returns the cancelled ids. Does not commit; flushes.

    `calendar_owner`: the owner of the agenda the booking was WRITTEN on when it may differ from
    the row's professional (the hub writes a doctor-less booking on the clinic's agenda, which in
    a one-doctor clinic is that doctor's) - its open rows are taken too. `exclude_ids`: rows that
    are not "another patient's" (the consultation a "Marcar outra" replaces)."""
    if appointment.open_until is not None:
        appointment.open_until = None
    if appointment.start_at is None:
        return []
    if appointment.id is None:
        await session.flush()
    return await take_window(
        session,
        tenant_id=appointment.tenant_id,
        professional_id=appointment.professional_id,
        start=appointment.start_at,
        end=appointment.end_at or appointment.start_at,
        exclude_ids=[appointment.id, *exclude_ids],
        now=now,
        also_professional_id=calendar_owner,
    )


async def take_window(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    professional_id: UUID | None,
    start: datetime,
    end: datetime,
    exclude_ids: Iterable[UUID | None] = (),
    now: datetime | None = None,
    also_professional_id: UUID | None = None,
) -> list[UUID]:
    """Cancel the OPEN consultations of the agenda (`professional_id` at `tenant_id`, plus the
    same person's rows at sibling clinics) overlapping [start, end). Does not commit."""
    # Imported here: services/agenda.py pulls booking_hold in.
    from secretaria.services.agenda import sibling_professional_ids

    now = _now(now)
    start_utc, end_utc = _as_utc(start), _as_utc(end)
    if end_utc <= start_utc:
        return []
    same_professional = (
        Appointment.professional_id == professional_id
        if professional_id is not None
        else Appointment.professional_id.is_(None)
    )
    if also_professional_id is not None and also_professional_id != professional_id:
        same_professional = or_(
            same_professional, Appointment.professional_id == also_professional_id
        )
    own = (Appointment.tenant_id == tenant_id) & same_professional
    siblings = await sibling_professional_ids(session, professional_id)
    owner = or_(own, Appointment.professional_id.in_(siblings)) if siblings else own
    query = select(Appointment.id).where(
        owner,
        open_clause(now),
        Appointment.start_at.is_not(None),
        Appointment.start_at < end_utc,
        func.coalesce(Appointment.end_at, Appointment.start_at) > start_utc,
    )
    excluded = [value for value in exclude_ids if value is not None]
    if excluded:
        query = query.where(Appointment.id.not_in(excluded))
    candidates = list(await session.scalars(query.order_by(Appointment.start_at)))
    taken = [rid for rid in candidates if await _cancel_taken(session, rid, now)]
    return taken


async def _cancel_taken(session: AsyncSession, appointment_id: UUID, now: datetime) -> bool:
    """Cancel one open consultation whose slot a booking took. ONE guarded UPDATE: only the
    transaction that still finds it open wins (two bookings racing for the slot cancel it once).
    Then, in the same transaction, its reminders and its deposit (see the module docstring)."""
    claimed = await session.execute(
        update(Appointment)
        .where(Appointment.id == appointment_id, open_clause(now))
        .values(status=AppointmentStatus.CANCELLED, open_taken_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        # Review finding 2 (known limit): the row stopped being open between the read and this
        # UPDATE. Another booking took it (it is CANCELLED - fine), or it was confirmed / undone
        # in the race - then this booking lands on a live consultation. Made visible for the
        # clinic to resolve (seconds-wide window; documented in the checkpoint).
        status = await session.scalar(
            select(Appointment.status).where(Appointment.id == appointment_id)
        )
        if status is not None and status != AppointmentStatus.CANCELLED:
            logger.error("open_slot_take_lost_race", appointment_id=str(appointment_id))
        return False
    row = await session.get(Appointment, appointment_id, populate_existing=True)
    if row is None:  # pragma: no cover - just updated in this transaction
        return False
    log_status_transition(
        appointment_id=row.id,
        tenant_id=row.tenant_id,
        old_status=None,
        new_status=AppointmentStatus.CANCELLED,
        source=SOURCE_SYSTEM,
        idempotency_key=f"open_slot_taken:{row.id}",
        reason=CANCEL_REASON_OPEN_SLOT_TAKEN,
    )
    # Imported here: these services import modules that import the write sites (cycles).
    from secretaria.services import release_offer, reminder_schedule
    from secretaria.services.payments import deposit_lifecycle
    from secretaria.services.staff_patient_message import paid_notice_authorised

    await reminder_schedule.cancel_reminders(session, row.id, reason="open_slot_taken")
    tenant = await session.get(Tenant, row.tenant_id)
    deposit = await deposit_lifecycle.get_deposit_for_appointment(session, row.id)
    if tenant is not None and deposit is not None:
        if deposit.status is PixDepositStatus.PAID:
            # Today's offer, without "Manter horário": the slot belongs to the new booking.
            await release_offer.open_offer(
                session,
                tenant=tenant,
                appointment=row,
                deposit=deposit,
                now=now,
                paid_notice_allowed=paid_notice_authorised(tenant, False),
                origin=ORIGIN_OPEN_SLOT,
            )
        elif await deposit_lifecycle.on_appointment_cancelled(
            session, tenant=tenant, appointment=row, waba_token=None
        ):
            # The clinic's "Consultas liberadas" list keeps a record, as a release did.
            await release_offer.open_offer(
                session, tenant=tenant, appointment=row, deposit=deposit, now=now,
                origin=ORIGIN_OPEN_SLOT,
            )
    await session.flush()
    logger.info("open_slot_taken", appointment_id=str(row.id), tenant_id=str(row.tenant_id))
    return True


# --- the follow-up (worker cron) ----------------------------------------------------------------


async def pending_takeovers(limit: int = FOLLOWUP_BATCH) -> list[UUID]:
    """Taken open slots whose follow-up has not finished, oldest first."""
    async with async_session_factory() as session:
        rows = await session.scalars(
            select(Appointment.id)
            .where(Appointment.open_taken_at.is_not(None))
            .order_by(Appointment.open_taken_at)
            .limit(limit)
        )
        return list(rows)


def notice_key(appointment_id: UUID) -> str:
    return f"opentaken:{appointment_id}"


async def _claim(key: str) -> bool:
    """Insert `key` into the processed-events ledger; True iff THIS call claimed it."""
    async with async_session_factory() as session:
        try:
            async with session.begin():
                existing = await session.scalar(
                    select(ProcessedEvent.id).where(ProcessedEvent.event_id == key)
                )
                if existing is not None:
                    return False
                session.add(ProcessedEvent(event_id=key))
        except IntegrityError:
            return False
    return True


async def _release_claim(key: str) -> None:
    """Give back a notice claim whose send did not happen (the next tick sends it)."""
    try:
        async with async_session_factory() as session, session.begin():
            await session.execute(delete(ProcessedEvent).where(ProcessedEvent.event_id == key))
    except Exception as exc:  # noqa: BLE001 - worst case the notice is not retried (logged)
        logger.warning("open_slot_notice_claim_release_failed", error_type=type(exc).__name__)


async def finish_takeover(appointment_id: UUID, *, arq_pool, now: datetime | None = None) -> str:
    """Remove the taken consultation's event and tell its patient; idempotent, never raises.

    FOLLOWUP_DONE: `open_taken_at` cleared. FOLLOWUP_RETRY: the event could not be removed yet
    (the next tick tries again; the notice is not sent twice). FOLLOWUP_NOTHING: nothing pending.
    """
    now = _now(now)
    try:
        async with async_session_factory() as session:
            appointment = await session.get(Appointment, appointment_id)
            if appointment is None or appointment.open_taken_at is None:
                return FOLLOWUP_NOTHING
            tenant = await session.get(Tenant, appointment.tenant_id)
            if tenant is None:
                return FOLLOWUP_NOTHING
            taken_at = _as_utc(appointment.open_taken_at)
            # End the read before the agenda and the deliveries answer (no idle transaction).
            await session.commit()
            removed = await _remove_event(session, tenant, appointment)
            give_up = taken_at <= now - EVENT_REMOVAL_GIVE_UP
            told = True
            key = notice_key(appointment_id)
            if await _claim(key):
                told = await _notify(session, tenant, appointment, arq_pool=arq_pool)
                if not told:
                    # Review finding 4: a failed delivery is retried on the next tick.
                    await _release_claim(key)
            if (not removed or not told) and not give_up:
                return FOLLOWUP_RETRY
            if not removed:
                logger.error(
                    "open_slot_event_removal_given_up", appointment_id=str(appointment_id)
                )
            if not told:
                logger.error("open_slot_notice_given_up", appointment_id=str(appointment_id))
            await session.execute(
                update(Appointment)
                .where(Appointment.id == appointment_id)
                .values(open_taken_at=None)
                .execution_options(synchronize_session=False)
            )
            await session.commit()
            logger.info("open_slot_followup_done", appointment_id=str(appointment_id))
            return FOLLOWUP_DONE
    except Exception as exc:  # noqa: BLE001 - the next tick retries
        logger.error(
            "open_slot_followup_failed",
            appointment_id=str(appointment_id),
            error_type=type(exc).__name__,
        )
        return FOLLOWUP_RETRY


async def _remove_event(session: AsyncSession, tenant: Tenant, appointment: Appointment) -> bool:
    """Delete the consultation's event where it really is (the owner's agenda; a legacy row's
    clinic agenda as a second place, like the hub's cancel). True when no event is left."""
    event_id = appointment.google_event_id
    if not event_id:
        return True
    from secretaria.services.appointment_calendar_origin import (
        CalendarOriginUnresolved,
        calendar_professional_id,
    )
    from secretaria.services.booking_promotion import calendar_for_booking

    appointment_id = appointment.id
    try:
        owner_id = calendar_professional_id(appointment)
    except CalendarOriginUnresolved:
        logger.warning("open_slot_event_owner_unresolved", appointment_id=str(appointment_id))
        return False
    legacy = appointment.google_calendar_source is None and appointment.professional_id is not None
    try:
        owner = await calendar_for_booking(session, tenant, owner_id)
        if owner is None:
            return False
        if await owner.cancel_event(event_id) is not False:
            return True
        if legacy:
            clinic = await calendar_for_booking(session, tenant, None)
            if clinic is not None and not (
                clinic is owner or owner.references_same_calendar(clinic)
            ):
                await clinic.cancel_event(event_id)
        # Found nowhere (deleted straight in Google): the end state "no event" holds.
        return True
    except Exception as exc:  # noqa: BLE001 - retried on the next tick
        logger.warning(
            "open_slot_event_removal_failed",
            appointment_id=str(appointment_id),
            error_type=type(exc).__name__,
        )
        return False


def when_text(start_at: datetime | None, timezone: str | None) -> str:
    """ "08/03 às 10:00" in the clinic's zone."""
    from secretaria.services.release_offer import slot_text

    return slot_text(start_at, timezone) if start_at is not None else ""


async def _notify(
    session: AsyncSession, tenant: Tenant, appointment: Appointment, *, arq_pool
) -> bool:
    """Tell the patient (once: the caller claimed `notice_key`). Never raises. False when the
    delivery failed and should be tried again; True when it went out - or there is no channel
    at all (nothing a retry would change)."""
    from secretaria.services import release_offer
    from secretaria.services.cancellation_notice import join_blocks
    from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE, BrainMessageSender
    from secretaria.services.payments import deposit_lifecycle
    from secretaria.services.staff_patient_message import (
        conversation_id_for,
        paid_notice_authorised,
    )

    # Read up front: the Portal branch commits/rolls back, and nothing below may lazy-load.
    appointment_id, tenant_id, clinic_name = appointment.id, tenant.id, tenant.clinic_name
    timezone, start_at, phone = tenant.timezone, appointment.start_at, appointment.phone
    try:
        patient = (
            await session.get(Patient, appointment.patient_id) if appointment.patient_id else None
        )
        if patient is not None and patient.tenant_id != tenant_id:
            patient = None
        when = when_text(start_at, timezone)
        text = TAKEN_TEXT.format(when=when)
        offer = await release_offer.find_offer(
            session, tenant_id=tenant_id, released_appointment_id=appointment_id
        )
        deposit = await deposit_lifecycle.get_deposit_for_appointment(session, appointment_id)
        offer_text: str | None = None
        buttons: list[tuple[str, str]] | None = None
        if offer is not None and offer.deposit_paid and deposit is not None:
            offer_text = release_offer.open_slot_offer_body(
                deposit=deposit,
                decide_by_at=offer.decide_by_at,
                timezone=timezone,
                slot_start=start_at,
            )
            buttons = release_offer.offer_buttons_for(offer)

        if patient is not None and patient.channel == CHANNEL_BRAIN_MESSAGE:
            conversation_id = await conversation_id_for(session, tenant_id, appointment, patient)
            external_id, email = patient.external_id or "", (patient.email or "").strip()
            if conversation_id is not None:
                sender = BrainMessageSender(
                    conversation_id=conversation_id, session=session, author=MessageSender.BOT
                )
                if offer_text and buttons:
                    # The card IS the way forward (Remarcar / Receber o sinal), like a release.
                    await sender.send_buttons(to=external_id, body=offer_text, buttons=buttons)
                else:
                    await sender.send_text_message(
                        to=external_id, body=join_blocks(text, PORTAL_REBOOK_LINE)
                    )
                await session.commit()
            await _email_portal_patient(
                tenant_id, clinic_name, email, when=when, paid=bool(offer_text)
            )
            logger.info(
                "open_slot_patient_told", appointment_id=str(appointment_id), channel="portal"
            )
            return True
        to = (patient.wa_id if patient is not None else None) or phone
        if not to:
            logger.info("open_slot_patient_not_told", appointment_id=str(appointment_id))
            return True
        if arq_pool is None:
            logger.warning("open_slot_notice_no_queue", appointment_id=str(appointment_id))
            return False
        # Today's job: rebooking buttons inside the 24 h window, the billed template outside it
        # only with the clinic's standing authorisation; a PAID deposit's offer card (no "Manter")
        # read by the job itself. `body_override` replaces "O médico X desmarcou...".
        await arq_pool.enqueue_job(
            "send_cancellation_notice",
            str(tenant_id),
            str(appointment_id),
            None,
            None,
            offer_text,
            paid_notice_authorised(tenant, False),
            body_override=text,
        )
        logger.info(
            "open_slot_patient_told", appointment_id=str(appointment_id), channel="whatsapp"
        )
        return True
    except Exception as exc:  # noqa: BLE001 - the cancellation already stands; retried
        await session.rollback()
        logger.error(
            "open_slot_notice_failed",
            appointment_id=str(appointment_id),
            error_type=type(exc).__name__,
        )
        return False


async def _email_portal_patient(
    tenant_id: UUID, clinic_name: str | None, address: str, *, when: str, paid: bool
) -> bool:
    """The e-mail of the owner's decisions 1 and 3, with the clinic's conversation link."""
    from secretaria.services.email import EmailOutcome, send_transactional_email_result
    from secretaria.services.reminder_text import portal_conversation_link

    if not address:
        return False
    link = portal_conversation_link(tenant_id)
    outcome = await send_transactional_email_result(
        address,
        "open_slot_taken_paid_patient" if paid else "open_slot_taken_patient",
        {
            "clinic_name": clinic_name,
            "when": when,
            "link_line": link or _PORTAL_LINK_FALLBACK,
        },
    )
    return outcome is EmailOutcome.SENT


__all__ = [
    "FOLLOWUP_DONE",
    "FOLLOWUP_NOTHING",
    "FOLLOWUP_RETRY",
    "TAKEN_TEXT",
    "finish_takeover",
    "notice_key",
    "pending_takeovers",
    "release",
    "take_slot",
    "take_window",
    "undo",
]
