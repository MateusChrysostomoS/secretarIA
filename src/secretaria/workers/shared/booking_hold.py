"""booking_hold - split out of workers/tasks.py (TASK-023)."""

from dataclasses import dataclass
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import select

from secretaria.ai.formatter import TextBubble
from secretaria.ai.graph import (
    BOOKING_DRAFT_SENTINEL_PREFIX,
    CALENDAR_UNAVAILABLE_SENTINEL,
    HUMAN_HANDOFF_OFFER_SENTINEL,
    HUMAN_HANDOFF_SENTINEL_PREFIX,
    MANAGE_APPOINTMENT_SENTINEL_PREFIX,
    SELECT_PROFESSIONAL_SENTINEL_PREFIX,
    SHOW_MAIN_MENU_SENTINEL,
    START_GUIDED_BOOKING_SENTINEL_PREFIX,
)
from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import (
    Appointment,
    Conversation,
    FlowState,
    Patient,
    Professional,
    Tenant,
)
from secretaria.models.deposit_release_offer import CARRY_CHECK_REFUNDED, CARRY_CHECK_UNKNOWN
from secretaria.plugins.post_booking import enqueue_post_booking_hooks, portal_ref_for
from secretaria.services import (
    appointment_charges,
    open_slot,
    release_carry_check,
    release_offer,
    reminder_hooks,
)
from secretaria.services.appointment_replacement import (
    ReplacedAppointment,
    cancel_replaced_appointment,
)
from secretaria.services.appointment_status import (
    SOURCE_FLOW,
)
from secretaria.services.attendee import ATTENDEE_SELF
from secretaria.services.availability import (
    booking_buffer_minutes,
    buffer_taken_at_confirm,
    slot_taken_at_confirm,
)
from secretaria.services.booking_hold import (
    HeldSlot,
    held_windows,
    latest_hold_in,
    live_hold_overlaps,
    release_in as release_hold_in,
)
from secretaria.services.booking_promotion import booking_service_id
from secretaria.services.booking_scope import resolve_booking_owner_id
from secretaria.services.calendar import (
    CalendarSlotTakenError,
    CalendarUnavailableError,
    build_event_description,
    build_patient_calendar_link,
    build_patient_link_details,
)
from secretaria.services.flow_router import (
    SLOT_TAKEN_AT_CONFIRM_MESSAGE,
    STEP_AWAITING_INSURANCE,
    WHEN_FORMAT,
    FlowRouterResult,
    booking_gate_scope,
    enter_guided_booking,
    reoffer_taken_booking_slot,
)
from secretaria.services.handoff_notification import notify_human_handoff
from secretaria.services.insurance_acceptance import booking_refused, log_refusal
from secretaria.services.insurance_catalog import (
    resolve_booking_plan_ids,
)
from secretaria.services.local_calendar import create_event_exclusive
from secretaria.services.payments.failure_reason import coerce as coerce_failure_reason
from secretaria.services.pending_identity import (
    CODE_NOTICE_BUTTONS,
    booking_gate_body,
)
from secretaria.services.tenant_config import (
    list_active_professionals,
)
from secretaria.services.unit_booking import (
    confirmation_unit_lines,
    event_unit_fields,
    scoped_calendar,
    tenant_unit,
    unit_fields,
    unit_location,
)
from secretaria.workers.shared.context import (
    _ReplyContext,
)
from secretaria.workers.shared.dispatch import (
    _send_buttons_reply,
)
from secretaria.workers.shared.draft_resolution import (
    _load_draft_context,
    _turn_booking_gate,
)
from secretaria.workers.shared.handover import (
    _set_conversation_human_active,
)
from secretaria.workers.shared.llm_context import (
    _appointment_calendar,
    _appointment_calendar_target,
)
from secretaria.workers.shared.replacement import (
    _finish_replacement,
    _replaced_notice,
)

logger = get_logger(__name__)


def _log_booking_scope(appointment: Appointment, tenant_id: UUID, *, source: str) -> None:
    """Emit the two booking-scope facts for one committed appointment.

    Ids and enums only — never the patient, the phone, the event title or the
    service description. `booking_owner_resolved` answers "did this booking
    get an owner, and does the tenant even have one to give?"; the paired
    event in ai/tools.py::_persist_appointment does the same for the LLM path,
    so both surfaces are countable with one query. `has_owner=False` on a
    single-professional tenant is exactly the regression this round fixed.
    """
    logger.info(
        "booking_owner_resolved",
        tenant_id=str(tenant_id),
        appointment_id=str(appointment.id),
        professional_id=(str(appointment.professional_id) if appointment.professional_id else None),
        has_owner=appointment.professional_id is not None,
        source=source,
    )
    logger.info(
        "booking_service_resolved",
        tenant_id=str(tenant_id),
        appointment_id=str(appointment.id),
        professional_id=(str(appointment.professional_id) if appointment.professional_id else None),
        has_type=bool(appointment.appointment_type),
        source=source,
    )

def _is_agent_sentinel(reply_text: str) -> bool:
    """True when `run_agent` returned a PROTOCOL string, not prose for a patient.

    The sentinels are hand-back instructions this module consumes itself and
    never shows to anybody, so the honesty filter has nothing to say about
    them. Listed in ONE place so a new sentinel cannot be forgotten by the
    filter and silently rewritten into an apology.
    """
    return reply_text in (
        CALENDAR_UNAVAILABLE_SENTINEL,
        SHOW_MAIN_MENU_SENTINEL,
        HUMAN_HANDOFF_OFFER_SENTINEL,
    ) or (
        reply_text.startswith(SELECT_PROFESSIONAL_SENTINEL_PREFIX)
        or reply_text.startswith(MANAGE_APPOINTMENT_SENTINEL_PREFIX)
        or reply_text.startswith(HUMAN_HANDOFF_SENTINEL_PREFIX)
        or reply_text.startswith(BOOKING_DRAFT_SENTINEL_PREFIX)
        or reply_text.startswith(START_GUIDED_BOOKING_SENTINEL_PREFIX)
    )

def _tenant_tzinfo(tenant: Tenant | None):
    """The clinic's timezone, falling back to the product default."""
    name = getattr(tenant, "timezone", None) or "America/Sao_Paulo"
    try:
        return ZoneInfo(str(name))
    except Exception:
        return ZoneInfo("America/Sao_Paulo")

def _hold_when(held: HeldSlot, tenant: Tenant | None) -> str:
    """The held window, spelled in the CLINIC's timezone.

    The row is UTC; the patient is not. Rendering the raw UTC value would tell
    a Sao Paulo patient their 14:00 appointment is at 17:00 - the exact class
    of defect DEF-2 already records on the manage screen, so it is not
    repeated here.
    """
    return held.start_at.astimezone(_tenant_tzinfo(tenant)).strftime(WHEN_FORMAT)

@dataclass(frozen=True)
class SlotTakenAtPromotion:
    """`_promote_booking_hold`'s third answer: the code was good, the slot is gone.

    Not a paragraph like the other two, because the patient's next step is not text: the
    caller says the account is active, then persists and sends `reoffer` (the day picker,
    prefixed with the "just taken" line, the rest of the booking kept - TASK-072) instead
    of leaving the conversation IDLE.
    """

    reoffer: FlowRouterResult


@dataclass(frozen=True)
class InsuranceRefusedAtPromotion(SlotTakenAtPromotion):
    """TASK-086 A19: the code was good, but the clinic stopped accepting the patient's convênio
    for this (service, unit) while it was typed. A `SlotTakenAtPromotion` on purpose: every
    caller already says "account active" and then persists `reoffer` - here the convênio
    question again (service and doctor kept), prefixed with
    `INSURANCE_REFUSED_AT_CONFIRM_MESSAGE` - so no caller had to change."""


# TASK-086 A19: what the patient reads when the convênio stopped being accepted between
# "Confirmar" and the code. Plain words: nothing was booked, and the next step.
INSURANCE_REFUSED_AT_CONFIRM_LEAD = (
    "Não consegui confirmar o horário: a clínica não está atendendo mais esse convênio "
    "nesta consulta."
)
INSURANCE_REFUSED_AT_CONFIRM_MESSAGE = (
    f"{INSURANCE_REFUSED_AT_CONFIRM_LEAD} Vamos escolher o convênio de novo."
)
# TASK-088: the lead WITHOUT "Vamos escolher o convênio de novo." - it would promise a question
# that the next sentence ("Digite *menu*...") says will not come.
_INSURANCE_REFUSED_NO_REOFFER_MESSAGE = (
    f"{INSURANCE_REFUSED_AT_CONFIRM_LEAD}\n\nDigite *menu* para começar outro agendamento."
)

# Said only when the conversation cannot be re-read to rebuild the slot list (it was
# there a moment ago): the same fact, and the one thing the patient can do about it.
_SLOT_TAKEN_NO_REOFFER_MESSAGE = (
    f"{SLOT_TAKEN_AT_CONFIRM_MESSAGE}\n\nDigite *menu* para escolher outro horário."
)

async def _send_booking_gate_notice(
    reply: _ReplyContext,
    hold: dict,
    *,
    tenant: Tenant | None,
    waba_token: str | None,
) -> None:
    """Ask for the code that will CREATE the appointment, as the same card.

    The card is TASK-003's three-button one, reused verbatim - `identity_back`,
    `identity_resend`, `identity_change_email` all keep working, and so does
    the router branch that reads their ids. Only the BODY is new, because the
    old body opens by saying the consultation is confirmed and at this point
    it is not (`services/pending_identity.py` explains the two wordings).
    """
    if tenant is None:
        logger.warning(
            "booking_gate_notice_skipped_no_tenant",
            conversation_id=str(reply.conversation_id),
        )
        return
    await _send_buttons_reply(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=booking_gate_body(hold.get("email_masked"), when=hold.get("when")),
        buttons=list(CODE_NOTICE_BUTTONS),
        event="booking_gate_notice_sent",
    )

def _waived_value(reason: str | None) -> str | None:
    """The closed `FailureReason` value to store (an unknown string reads as `unknown`)."""
    waived = coerce_failure_reason(reason)
    return waived.value if waived is not None else None


async def _promote_booking_hold(
    reply: _ReplyContext,
    *,
    tenant: Tenant | None,
    waba_token: str | None,
    redis,
    deposit_waived_reason: str | None = None,
    hand_over: bool = True,
) -> str | SlotTakenAtPromotion | None:
    """Turn this conversation's reservation into a real appointment.

    `hand_over=False` (the deposit fallback, owner 2026-10-29): when the booking cannot be
    written, `_PROMOTE_FAILED_MESSAGE` is still returned but the chat is NOT handed to a person -
    the caller offers one instead (Sim / Não). The reservation is then released (nobody is
    rescuing it, so it must not block the slot), and an event already written with no row
    behind it is removed again (`_drop_orphan_event`).

    `deposit_waived_reason` (TASK-071 Plan 3, task 6): set by the worker paths that confirm the
    booking WITHOUT the deposit after a technical failure (`deposit_fallback`); it is stored on
    the appointment (a closed `FailureReason` value) so the agenda can mark it. None otherwise.

    Returns the extra paragraph to append to the code-accepted message, or
    None. None means "this conversation was never gated" - a patient whose
    booking was committed the old way, or one the gate stood down on. That
    path must stay byte-identical to what it was, which is why None is a
    distinct answer and not an empty string.

    The order here is the whole feature: the hold is read, the Google event is
    created, the appointment row is written, and only THEN is the hold
    dropped. An event created with no row behind it is the orphan of the
    previous wave; a hold dropped before the row exists would free a slot the
    patient just paid for with a code.

    The DOUBLE CHECK (TASK-072, owner decision 2026-10-29) comes before the
    create: a code-phase hold reserves nothing, so while the code was being typed
    the window may have been filled on the doctor's agenda (another patient, the
    clinic, Google), taken by another patient's Pix, or simply passed. Each of
    those is "taken": nothing is created, the hold is released and a
    `SlotTakenAtPromotion` carries the day picker back, with service, doctor,
    convenio and attendee kept. A failed calendar read books as before (fail-open).

    The row's `expires_at` is NOT a reason to refuse any more: it only bounds how
    long the choice is remembered (`services/booking_hold.py::HOLD_TTL_MINUTES`),
    never a reservation, so a patient whose code arrived late still books when the
    slot is free.
    """
    if tenant is None:
        return None
    async with async_session_factory() as session:
        held = await latest_hold_in(session, reply.conversation_id)
    if held is None:
        return None
    if held.phase == "payment":
        # The reservation waits for a PIX, not a code: only the payment may create the
        # appointment (`services/payments/fulfillment.py`). Promoting here would confirm a
        # consultation nobody paid for.
        return None

    async with async_session_factory() as session:
        # The owner is resolved against ORM rows read here, never against the
        # flow router's roster snapshot: those are SimpleNamespace copies, and
        # `_appointment_calendar` only recognises a real `Professional`. A
        # snapshot used to fall through to the CLINIC calendar, so every gated
        # Portal booking at a multi-doctor clinic landed off the doctor's own
        # agenda - the slot stayed free there (double booking) and the
        # reschedule, which acts on the doctor's agenda, hit a 404 and looped.
        target = _appointment_calendar_target(
            {"professional_id": held.professional_id},
            await list_active_professionals(session, tenant.id),
        )
        calendar = await _appointment_calendar(session, tenant, target)
        # The doctor the texts name: the owning row only ("tenant" is a tenant-level booking).
        owner = None if isinstance(target, str) else target
        # TASK-083 spec §8: the unit the patient chose rides on the hold - its id lands on a
        # secretarIA event, its location on a Google one, and the row and the text name it.
        unit = await tenant_unit(session, tenant.id, held.unit_id)
        calendar = scoped_calendar(calendar, unit, with_hours=False)
        patient_id = await session.scalar(
            select(Conversation.patient_id).where(Conversation.id == reply.conversation_id)
        )
    if calendar is None:
        # No agenda to book on. The row is KEPT: it costs nothing, reserves
        # nothing, and carries what a human needs to rescue this booking.
        logger.error(
            "booking_hold_promote_no_calendar",
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
        if hand_over:
            await _set_conversation_human_active(reply.conversation_id)
        else:
            await _release_hold(held.id)
        return _PROMOTE_FAILED_MESSAGE

    if await _held_insurance_refused(reply, tenant, held):
        # TASK-086 A19: the clinic stopped taking this convênio here while the code was typed.
        # Released like a taken slot; the patient chooses the convênio again.
        await _release_hold(held.id)
        return await _insurance_refused_reoffer(reply, tenant, held, calendar)

    if await _held_slot_unavailable(reply, tenant, held, calendar):
        # Released, unlike the no-calendar case above: there is nothing left to
        # rescue - the time belongs to somebody else's event now.
        await _release_hold(held.id)
        return await _slot_taken_reoffer(reply, tenant, held, calendar)

    service_type = held.appointment_type or "Consulta"
    # The attendee's name titles the event on a booking for someone else, as
    # on the ungated path (flow_router._handle_confirmation).
    event_name = held.attendee_name or await _patient_display_name(patient_id)
    summary = f"{service_type} - {event_name}" if event_name else service_type
    # NOT the patient_ref: on Brain-Message that is a 36-character UUID and
    # `appointments.phone` is VARCHAR(32). Writing it there is the defect
    # 697c24a fixed; a Portal patient simply has no phone number. A WhatsApp
    # patient promoted here (a Pix that could not be delivered, TASK-071 Plan 3)
    # keeps their number, as on the flow path (`flow_runner`). Read BEFORE the
    # event is written, and a failed read is None: it must never leave an event
    # on the agenda without its appointment.
    try:
        phone = await _patient_phone(patient_id)
    except Exception as exc:  # noqa: BLE001 - the number is optional on the row
        logger.warning(
            "booking_hold_promote_phone_read_failed",
            error_type=type(exc).__name__,
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
        phone = None
    try:
        # Exclusive on the secretarIA agenda (atomic with its own re-check); plain on
        # Google, where the re-check above is the whole protection.
        event = await create_event_exclusive(
            calendar,
            start=held.start_at, end=held.end_at, summary=summary,
            description=build_event_description(
                service=service_type, insurance=held.insurance,
                channel=reply.channel, attendee_name=held.attendee_name,
                # TASK-083 follow-up: at a unit, the event says where and with whom.
                **event_unit_fields(unit, owner),
            ),
        )
    except CalendarSlotTakenError:
        # Taken between the re-check and the write: exactly the taken re-check's answer.
        await _release_hold(held.id)
        return await _slot_taken_reoffer(reply, tenant, held, calendar)
    except CalendarUnavailableError:
        logger.error(
            "booking_hold_promote_calendar_unavailable",
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
        if hand_over:
            await _set_conversation_human_active(reply.conversation_id)
        else:
            await _release_hold(held.id)
        return _PROMOTE_FAILED_MESSAGE

    appointment = Appointment(
        tenant_id=tenant.id,
        patient_id=patient_id,
        conversation_id=reply.conversation_id,
        google_event_id=event.get("id") or "",
        google_event_link=event.get("htmlLink"),
        appointment_type=service_type[:120],
        start_at=held.start_at,
        end_at=held.end_at,
        phone=phone,  # read before the event (see above)
        professional_id=held.professional_id,
        insurance=held.insurance,
        attendee_name=held.attendee_name,
        deposit_waived_reason=_waived_value(deposit_waived_reason),
        unit_id=unit.id if unit is not None else None,
    )
    # TASK-032 R3: the appointment a "Marcar outra" booking replaced, if any.
    replaced: ReplacedAppointment | None = None
    carried = None  # TASK-052: the paid deposit this booking carried over, if any
    # TASK-052: ask the provider BEFORE the transaction (bounded wait; failure = new charge).
    carry_check = await release_carry_check.ensure_checked(reply.conversation_id)
    try:
        async with async_session_factory() as session:
            async with session.begin():
                (
                    appointment.insurance_plan_id,
                    appointment.insurance_professional_plan_id,
                ) = await resolve_booking_plan_ids(
                    session, tenant.id, held.insurance, held.professional_id
                )
                session.add(appointment)
                # Flush first: the appointment needs its id for the ledger row and the carry-over.
                await session.flush()
                # TASK-115: the billing ledger row, in this same transaction. This booking IS
                # billed (the carry-over below only moves the deposit, it does not waive the
                # charge). `_promote_booking_hold` is also reached from
                # workers/shared/deposit_fallback.py (Pix could not be started/delivered), and
                # the `code_gate` source label covers that booking-hold promotion too (no money
                # effect).
                await appointment_charges.record_pending_charge(
                    session, appointment, source=appointment_charges.SOURCE_CODE_GATE
                )
                # TASK-052: a released PAID slot's deposit moves to this booking, in this
                # transaction (the Portal booking is born here, after the code), when REUSABLE.
                carried = await release_offer.claim_carry_over(
                    session,
                    tenant_id=tenant.id,
                    conversation_id=reply.conversation_id,
                    new_appointment=appointment,
                )
                # The Portal booking is confirmed HERE (the code gate), so the
                # original goes in this same transaction (spec §4.3).
                conversation = await session.get(Conversation, reply.conversation_id)
                if (
                    conversation is not None
                    and conversation.flow_replaces_appointment_id is not None
                ):
                    await session.flush()
                    replaced = await cancel_replaced_appointment(
                        session,
                        tenant=tenant,
                        patient_id=conversation.patient_id,
                        replaced_id=conversation.flow_replaces_appointment_id,
                        new_appointment_id=appointment.id,
                        waba_token=waba_token,
                    )
                    conversation.flow_replaces_appointment_id = None
                # TASK-101: an open consultation on this window is cancelled here - after the
                # "Marcar outra" replacement above (the patient's own, never "taken").
                await open_slot.take_slot(session, appointment)
    except Exception as exc:
        # The event EXISTS on Google and the row does not. Same answer the
        # flow path gives in the same situation: never tell the patient it is
        # confirmed, hand it to a human to reconcile. (`hand_over=False`: the patient is
        # offered one instead, so the event is removed again - or the clinic is told.)
        logger.error(
            "booking_hold_promote_persist_failed",
            error_type=type(exc).__name__,
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
        if hand_over:
            await _set_conversation_human_active(reply.conversation_id)
        else:
            await _drop_orphan_event(reply, tenant, held, calendar, event.get("id"))
            await _release_hold(held.id)
        return _PROMOTE_FAILED_MESSAGE

    await _release_hold(held.id)
    _log_booking_scope(appointment, tenant.id, source=SOURCE_FLOW)
    logger.info(
        "booking_hold_promoted",
        conversation_id=str(reply.conversation_id),
        tenant_id=str(tenant.id),
        appointment_id=str(appointment.id),
    )
    # NOW the post_booking hooks fire, from the point where the appointment
    # genuinely starts existing. `plugins/precheck_handoff.py` gets the
    # committed appointment it has always needed; `plugins/pending_identity.py`
    # runs too and skips on its own, because brain-api answers NOT_PENDING for
    # a visitor who just verified - no second card, no parallel mechanism.
    # TASK-104: the hooks job holds the visit (the code at the end: the merge may be waiting).
    await enqueue_post_booking_hooks(
        redis,
        tenant.id,
        appointment.id,
        source="flow",
        portal_ref=portal_ref_for(reply.channel, reply.patient_ref),
    )
    # TASK-032 R2: the Portal booking is born here, so its reminders are planned here.
    if reminder_hooks.enabled_for(tenant):
        await reminder_hooks.after_appointment_booked(appointment.id)

    if replaced is not None:
        await _finish_replacement(tenant, replaced, redis=redis)

    tz = _tenant_tzinfo(tenant)
    local_start = held.start_at.astimezone(tz)
    local_end = held.end_at.astimezone(tz)
    confirmation = (
        "Pronto! Seu agendamento está confirmado. \u2705\n\n"
        f"{service_type}\n"
        + (f"Paciente: {held.attendee_name}\n" if held.attendee_name else "")
        + f"{local_start.strftime(WHEN_FORMAT)}\n"
        + confirmation_unit_lines(unit, owner)
        + "\nAdicionar à sua agenda:\n"
        + build_patient_calendar_link(
            local_start,
            local_end,
            summary,
            # TASK-083 follow-up: the patient's event carries the same details (unit, address).
            build_patient_link_details(
                service=service_type,
                insurance=held.insurance,
                start=local_start,
                tz=tz,
                attendee_name=held.attendee_name,
                professional=getattr(owner, "name", None),
                **unit_fields(unit),
            ),
            tz=tz,
            location=unit_location(unit.name, unit.address) if unit is not None else None,
        )
    )
    if replaced is not None:
        confirmation = f"{confirmation}\n\n{_replaced_notice(tenant, replaced)}"
    if carried is not None:
        confirmation = f"{confirmation}\n\n{release_offer.CARRIED_OVER_NOTE}"
    elif carry_check in (CARRY_CHECK_REFUNDED, CARRY_CHECK_UNKNOWN):
        confirmation = f"{confirmation}\n\n{release_offer.CARRY_REFUSED_NOTE}"
    return confirmation

async def _held_calendar(tenant: Tenant, held: HeldSlot):
    """The calendar a held booking would be written to (the doctor's own), or None.

    Same resolution `_promote_booking_hold` uses, for the payment leg (TASK-072 review M1),
    which must re-check the slot before it charges. Best-effort: a failure answers None and the
    caller skips only the calendar half of the check (the payment's own fulfillment re-checks).
    """
    try:
        async with async_session_factory() as session:
            target = _appointment_calendar_target(
                {"professional_id": held.professional_id},
                await list_active_professionals(session, tenant.id),
            )
            return await _appointment_calendar(session, tenant, target)
    except Exception as exc:
        logger.warning("booking_hold_calendar_lookup_failed", error_type=type(exc).__name__)
        return None


async def _taken_day_picker(
    reply: _ReplyContext, tenant: Tenant, held: HeldSlot, calendar
) -> FlowRouterResult:
    """`_slot_taken_reoffer` as a plain result to apply: the day picker with the booking kept,
    or - with no calendar / no conversation to rebuild from - the "just taken" line and IDLE.
    Never a charge, never a "guardado" wording (TASK-072 review M1)."""
    if calendar is not None:
        taken = await _slot_taken_reoffer(reply, tenant, held, calendar)
        if isinstance(taken, SlotTakenAtPromotion):
            return taken.reoffer
    return FlowRouterResult(
        action="reply",
        bubbles=[TextBubble(body=_SLOT_TAKEN_NO_REOFFER_MESSAGE)],
        flow_state=FlowState.IDLE,
    )


async def _held_slot_unavailable(
    reply: _ReplyContext, tenant: Tenant, held: HeldSlot, calendar
) -> bool:
    """The commit-time double check of a gated booking (TASK-072). True = do not write it.

    Asked before the appointment is written (`_promote_booking_hold`) AND before a Pix is
    started for it (`deposit_turn._payment_after_code`). `calendar=None` skips only the
    calendar read.

    Three ways the chosen window stopped being bookable while the code was typed, since a
    code-phase row reserves nothing:
      * it already started (a code typed very late);
      * another conversation's Pix now holds it (a payment-phase hold - the only kind that
        still blocks; read best-effort, a failed read does not stop the booking);
      * an event now sits on it in the calendar the booking would be written to
        (`slot_taken_at_confirm`, fail-open).
    """
    if held.start_at <= datetime.now(UTC):
        logger.info(
            "booking_slot_taken_at_confirm",
            source="booking_hold_promotion_past",
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
        return True
    try:
        async with async_session_factory() as session:
            pix_holds_it = await live_hold_overlaps(
                session,
                tenant.id,
                held.start_at,
                held.end_at,
                professional_id=held.professional_id,
            )
    except Exception as exc:
        logger.warning("booking_hold_promote_hold_check_failed", error_type=type(exc).__name__)
        pix_holds_it = False
    if pix_holds_it:
        logger.info(
            "booking_slot_taken_at_confirm",
            source="booking_hold_promotion_payment_hold",
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
        return True
    if calendar is None:
        return False
    if await slot_taken_at_confirm(
        calendar,
        held.start_at,
        held.end_at,
        source="booking_hold_promotion",
        conversation_id=reply.conversation_id,
        tenant_id=tenant.id,
    ):
        return True
    # TASK-088 Task 5: and not inside the doctor's buffer of a consultation or of another
    # conversation's Pix hold (the patient's own hold is excluded: it never pads itself).
    minutes, others = await _held_buffer_rule(reply, tenant, held)
    if minutes <= 0:
        return False
    return await buffer_taken_at_confirm(
        calendar,
        held.start_at,
        held.end_at,
        buffer_minutes=minutes,
        source="booking_hold_promotion",
        # "Marcar outra": the appointment being replaced never pads its replacement.
        ignore_event_id=await _replaced_event_id(reply, tenant),
        holds=others,
        conversation_id=reply.conversation_id,
        tenant_id=tenant.id,
    )


async def _replaced_event_id(reply: _ReplyContext, tenant: Tenant) -> str | None:
    """The calendar event id of the appointment this conversation's booking replaces ("Marcar
    outra consulta"), or None. It is cancelled only when the booking is written, so until then
    it sits in the agenda and must not pad its own replacement. Tenant-scoped; fail-open
    (None, logged with the error type only) like every confirm recheck."""
    try:
        async with async_session_factory() as session:
            conversation = await session.get(Conversation, reply.conversation_id)
            replaced_id = (
                conversation.flow_replaces_appointment_id if conversation is not None else None
            )
            if replaced_id is None:
                return None
            appointment = await session.get(Appointment, replaced_id)
            if appointment is None or appointment.tenant_id != tenant.id:
                return None
            return str(appointment.google_event_id or "") or None
    except Exception as exc:  # noqa: BLE001 - fail-open
        logger.warning(
            "booking_hold_replaced_event_lookup_failed",
            error_type=type(exc).__name__,
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
        return None


async def _held_buffer_rule(
    reply: _ReplyContext, tenant: Tenant, held: HeldSlot
) -> tuple[int, list[tuple[datetime, datetime]]]:
    """(the held booking's doctor's buffer in minutes, OTHER conversations' held windows).

    (0, []) without a buffer - and then nothing else is read - or when the doctor cannot be read:
    fail-open, like every confirm recheck (logged with the error type only).
    """
    if held.professional_id is None:
        return 0, []
    try:
        async with async_session_factory() as session:
            professional = await session.get(Professional, held.professional_id)
        if professional is None or professional.tenant_id != tenant.id:
            return 0, []
        minutes = booking_buffer_minutes(professional)
        if minutes <= 0:
            return 0, []
        others = await held_windows(
            tenant.id, held.professional_id, exclude_conversation=reply.conversation_id
        )
        return minutes, others
    except Exception as exc:  # noqa: BLE001 - fail-open, like `slot_taken_at_confirm`
        logger.warning(
            "booking_hold_buffer_lookup_failed",
            error_type=type(exc).__name__,
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
        return 0, []


async def _held_insurance_refused(reply: _ReplyContext, tenant: Tenant, held: HeldSlot) -> bool:
    """TASK-086 A19: is the held (doctor, service, unit, convênio) a refused cell NOW?

    Read fresh from the database (`insurance_acceptance.booking_refused`, the same guard and
    the same name -> plan resolution the appointment row uses), because the hold can outlive a
    matrix change by up to `HOLD_TTL_MINUTES`. Particular, a typed "Outro", no convênio or a
    service outside the catalog are never refused. Fail-open like the slot re-check: a failed
    read books as before (logged with the error type only).
    """
    if not held.insurance:
        return False
    try:
        async with async_session_factory() as session:
            service_id = await booking_service_id(
                session, tenant.id, held.professional_id, held.appointment_type
            )
            refused = await booking_refused(
                session,
                tenant_id=tenant.id,
                professional_id=held.professional_id,
                service_id=service_id,
                unit_id=held.unit_id,
                insurance=held.insurance,
            )
    except Exception as exc:  # noqa: BLE001 - fail-open, like `slot_taken_at_confirm`
        logger.warning(
            "booking_hold_insurance_check_failed",
            error_type=type(exc).__name__,
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
        return False
    if refused:
        log_refusal(
            "booking_hold_insurance_refused",
            tenant_id=tenant.id,
            conversation_id=reply.conversation_id,
            professional_id=held.professional_id,
            service_id=service_id,
            unit_id=held.unit_id,
        )
    return refused


async def _insurance_refused_reoffer(
    reply: _ReplyContext, tenant: Tenant, held: HeldSlot, calendar
) -> InsuranceRefusedAtPromotion | str:
    """The convênio question again, for the doctor, service and attendee the hold carried.

    Built through the flow's public entry for "service already chosen"
    (`flow_router.enter_guided_booking` with no convênio): the unit when the doctor has several,
    then the convênio when the clinic collects it (the list of what is accepted at that unit, or
    Particular with its line), then the day - the order of every booking since TASK-088. The
    unit and the time are NOT kept. The doctor rides along only when the roster would
    not imply it (as `_slot_taken_reoffer`), and a "Marcar outra" marker is kept so the next
    booking still replaces the original. No conversation to rebuild from -> the plain line.
    """
    ctx = await _load_draft_context(reply, tenant)
    if ctx is None:
        return _INSURANCE_REFUSED_NO_REOFFER_MESSAGE
    async with async_session_factory() as session:
        replaces = await session.scalar(
            select(Conversation.flow_replaces_appointment_id).where(
                Conversation.id == reply.conversation_id
            )
        )
    implied = resolve_booking_owner_id(ctx.professionals, None)
    with booking_gate_scope(_turn_booking_gate(reply, tenant)):
        result = await enter_guided_booking(
            ctx.tenant_snapshot,
            calendar,
            held.appointment_type,
            conversation_id=reply.conversation_id,
            professional_id=None if held.professional_id == implied else held.professional_id,
            insurance=None,
            professionals=ctx.professionals,
            attendee_name=held.attendee_name or ATTENDEE_SELF,
        )
    if replaces is not None and result.appointment is None:
        result.flow_replaces_appointment_id = replaces
    # "Vamos escolher o convênio de novo" only in front of the list; with nothing accepted the
    # booking goes on as Particular (the day step's own line says so) and there is no choice.
    notice = (
        INSURANCE_REFUSED_AT_CONFIRM_MESSAGE
        if result.flow_step == STEP_AWAITING_INSURANCE
        else INSURANCE_REFUSED_AT_CONFIRM_LEAD
    )
    result.bubbles = [TextBubble(body=notice), *result.bubbles]
    return InsuranceRefusedAtPromotion(reoffer=result)


async def _release_hold(hold_id) -> None:
    """Drop the reservation, on THIS module's session factory. Best-effort.

    Routed through the worker's own factory rather than the service's so the
    whole promotion leg - read, write, release - runs on one engine, which is
    also the one the worker's tests substitute.
    """
    try:
        async with async_session_factory() as session:
            async with session.begin():
                await release_hold_in(session, hold_id)
    except Exception as exc:
        logger.warning("booking_hold_release_failed", hold_id=str(hold_id), error=str(exc))

async def _slot_taken_reoffer(
    reply: _ReplyContext, tenant: Tenant, held: HeldSlot, calendar
) -> SlotTakenAtPromotion | str:
    """The DAY picker again, for the doctor, service, convênio and attendee the hold carried.

    TASK-072 (owner decision 2026-10-29): the patient goes back to "Para quando você
    gostaria? Escolha um dia:" prefixed with the "just taken" line, and only picks a new
    day and time; their account is verified by now, so the next "Confirmar" commits without
    another code (the gate stands down on NOT_PENDING).

    `_handle_confirmation` cleared the flow fields when it placed the hold (the hold row
    carries them instead), so the booking is rebuilt here from `held` onto a FRESH
    conversation snapshot and handed to `flow_router.reoffer_taken_booking_slot`, on the
    calendar the promotion just read - the owner's. The doctor goes back into
    `flow_selected_professional_id` only when the clinic's roster would not imply it (the
    reverse of `resolve_booking_owner_id`), so a single-doctor clinic keeps reading its
    agenda exactly the way it did before the code. "Pra mim" is the empty marker on the
    conversation (a hold row stores no ""). A "Marcar outra" marker rides along, so the
    booking the patient makes next still replaces the original.
    """
    ctx = await _load_draft_context(reply, tenant)
    if ctx is None:
        return _SLOT_TAKEN_NO_REOFFER_MESSAGE
    async with async_session_factory() as session:
        replaces = await session.scalar(
            select(Conversation.flow_replaces_appointment_id).where(
                Conversation.id == reply.conversation_id
            )
        )
    implied = resolve_booking_owner_id(ctx.professionals, None)
    state = SimpleNamespace(
        **{
            **vars(ctx.conversation),
            "flow_selected_type": held.appointment_type,
            "flow_selected_professional_id": (
                None if held.professional_id == implied else held.professional_id
            ),
            "flow_selected_insurance": held.insurance,
            "flow_insurance_auto": getattr(held, "insurance_auto", None),
            # TASK-083: the same unit, so the day picker that follows lists its hours.
            "flow_selected_unit_id": held.unit_id,
            "flow_attendee_name": held.attendee_name or ATTENDEE_SELF,
            "flow_selected_day": None,
            "flow_selected_slot": None,
            "flow_draft": None,
            "flow_replaces_appointment_id": replaces,
            "flow_edit_draft": None,
        }
    )
    minutes = int((held.end_at - held.start_at).total_seconds() // 60)
    # Pix holds of OTHER conversations stay hidden on the slot list that follows, as on any.
    with booking_gate_scope(_turn_booking_gate(reply, tenant)):
        result = await reoffer_taken_booking_slot(
            state,
            ctx.tenant_snapshot,
            calendar,
            held.start_at,
            duration_minutes=minutes,
            professionals=ctx.professionals,
        )
    return SlotTakenAtPromotion(reoffer=result)

async def _patient_phone(patient_id) -> str | None:
    """The patient's WhatsApp number for `appointments.phone`, or None (a Portal patient)."""
    if patient_id is None:
        return None
    async with async_session_factory() as session:
        return await session.scalar(select(Patient.wa_id).where(Patient.id == patient_id))


async def _patient_display_name(patient_id) -> str | None:
    """The patient's name for the calendar event title, or None."""
    if patient_id is None:
        return None
    async with async_session_factory() as session:
        return await session.scalar(select(Patient.name).where(Patient.id == patient_id))

async def _drop_orphan_event(
    reply: _ReplyContext, tenant: Tenant, held: HeldSlot, calendar, event_id: str | None
) -> None:
    """Best effort: remove the event a failed promotion left on the agenda with no appointment
    behind it (review fix, 2026-10-29). When it cannot be removed, the clinic (and the doctor)
    get the operational hand-off alert WITHOUT the conversation being handed over, so somebody
    deletes it. Never raises; logs ids and error types only."""
    try:
        if event_id:
            await calendar.cancel_event(event_id)
            logger.info(
                "booking_hold_orphan_event_removed",
                conversation_id=str(reply.conversation_id),
                tenant_id=str(tenant.id),
            )
            return
    except Exception as exc:  # noqa: BLE001 - the alert below is the fallback
        logger.error(
            "booking_hold_orphan_event_remove_failed",
            error_type=type(exc).__name__,
            conversation_id=str(reply.conversation_id),
            tenant_id=str(tenant.id),
        )
    try:
        await notify_human_handoff(
            tenant=tenant,
            conversation_id=reply.conversation_id,
            professional_id=held.professional_id,
            reason="could_not_help",
            occurrence_id=uuid5(NAMESPACE_URL, f"orphan-event:{held.id}"),
        )
    except Exception as exc:  # noqa: BLE001
        logger.error("booking_hold_orphan_event_alert_failed", error_type=type(exc).__name__)


# Said when the code was good but the appointment could not be created. Never
# claims a booking, never blames the patient, and is always paired with a
# handover so a human is already looking at it.
_PROMOTE_FAILED_MESSAGE = (
    "Ativei sua conta, mas não consegui fechar o agendamento agora. 😕\n\n"
    "Já avisei a equipe da clínica — alguém fala com você por aqui em instantes."
)
