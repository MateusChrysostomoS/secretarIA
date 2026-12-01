"""Throw away a Portal VISIT that was merged into an existing account - keeping what it booked.

A visit is the conversation a person has BEFORE the clinic knows who they are (greeting,
e-mail, code). When the address turns out to belong to an account that already has its own
conversation at this clinic, brain-api keeps the old identity and the visit's conversation
is left orphaned: nobody can reach it, and every signup used to leave one behind.

What is deleted is the conversation's own data: messages, the pseudonym map, booking holds,
the conversation and the patient row. What is NOT deleted: `consent_events` (keyed by the
visit's string handle, an audit trail on purpose) and `processed_events` (idempotence ledger).

What a visit BOOKED is carried into the account first (owner, 2026-11-30, TASK-103). The
2026-10-01 decision assumed a merging visit never booked, because the code is asked BEFORE
consent and booking. That holds only while the code can be mailed at the start: when it
cannot (mail service down, code limit reached, brain-api briefly unreachable), the visitor
goes on to consent and books as a visitor, and the code proven at the end merges the visit.
Deleting the patient row then left the consultation on the agenda with no patient (ON DELETE
SET NULL), invisible to the patient, its confirmation gone with the conversation. Given
`into_external_id`, `discard_visit` now moves every row that points at the visit's patient or
conversation (appointments, Pix deposits and their booking snapshot, release offers,
reminders, payment attention items, the payment customer, the holds' patient and the hold a
waiting deposit pays for) to the account's - its patient and conversation are created here
when the account never talked to this clinic. The account inherits the visit's consent (with
its own audit row), the visit's step when the account's own is stale, and the bot's messages
from the first booking on (the confirmation, the Pix card). The greeting, e-mail, code
exchange and files are still thrown away, so the opening still shows once. A visit that
booked nothing is discarded exactly as before - except that an expired charge, which is not
a booking but can still be paid late, is moved alone into the account (no consent, step or
message comes with it). Codex review of these rules: BRAIN `tasks/TASK-103/REVIEW.md`.

The function does not commit: the caller owns the transaction. Children are deleted
explicitly because SQLite (tests) does not enforce ON DELETE CASCADE.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID

from sqlalchemy import delete, func, inspect, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.config import get_settings
from secretaria.core.logging import get_logger
from secretaria.models import (
    AppointmentReminder,
    ConsentEvent,
    Conversation,
    DepositReleaseOffer,
    FlowState,
    HandoverState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    PatientPaymentCustomer,
    PaymentAttentionItem,
    PixDeposit,
    PixDepositStatus,
    Tenant,
)
from secretaria.models.appointment import Appointment
from secretaria.models.booking_hold import BookingHold
from secretaria.models.conversation_pii_token_map import ConversationPiiTokenMap
from secretaria.models.deposit_adjustment import (
    STATUS_ASKED,
    STATUS_AWAITING_CHOICE,
    STATUS_AWAITING_PAYMENT,
    STATUS_OLD_SLOT_LOST,
    DepositAdjustment,
)
from secretaria.models.portal_orphaned_media import REASON_VISIT_DELETED
from secretaria.services import orphaned_media
from secretaria.services.booking_hold import BLOCKING_PHASE
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.services.flow_router import reactivation_gap_minutes
from secretaria.services.patient_context import as_utc
from secretaria.services.payments.payer_data import (
    DATA_TTL_SECONDS,
    ConversationKeyMove,
    pending_key,
)
from secretaria.services.pending_identity import (
    CODE_GIVE_UP_MESSAGE,
    CODE_GIVE_UP_UNCONFIRMED_MESSAGE,
    CODE_INVALID_MESSAGE,
    CODE_NOTICE_MESSAGE,
    EMAIL_CLAIM_RETRY_MESSAGE,
    EMAIL_INVALID_MESSAGE,
    EMAIL_PAUSED_MESSAGE,
    EMAIL_REQUEST_MESSAGE,
    IDENTITY_BACK_ACTION,
    IDENTITY_CHANGE_EMAIL_ACTION,
    IDENTITY_RESEND_ACTION,
)

logger = get_logger(__name__)

# A visit caught waiting on its own identity has no step worth continuing in the account.
IDENTITY_STATES = frozenset(
    {FlowState.AWAITING_EMAIL, FlowState.AWAITING_EMAIL_CODE, FlowState.AWAITING_NAME}
)
# The code card's buttons: a card carrying any of them is the code exchange, never carried.
_IDENTITY_CARD_ACTIONS = frozenset(
    {IDENTITY_BACK_ACTION, IDENTITY_RESEND_ACTION, IDENTITY_CHANGE_EMAIL_ACTION}
)
# The identity exchange's plain-text lines (wrong code, dead end, the e-mail question and its
# re-asks - L01: "Mudar e-mail" after a booking sends `EMAIL_REQUEST_MESSAGE` as plain text, and a
# question already answered in the visit must not reappear in the account): thrown away like the
# card. ANY plain-text identity question that is added to `services/pending_identity.py` joins here.
_IDENTITY_NOTICES = frozenset(
    {
        CODE_INVALID_MESSAGE,
        CODE_GIVE_UP_MESSAGE,
        CODE_GIVE_UP_UNCONFIRMED_MESSAGE,
        CODE_NOTICE_MESSAGE,
        EMAIL_REQUEST_MESSAGE,
        EMAIL_INVALID_MESSAGE,
        EMAIL_CLAIM_RETRY_MESSAGE,
        EMAIL_PAUSED_MESSAGE,
    }
)
# A charge that can still be paid, or was paid: the booking it stands for is the patient's.
_LIVE_DEPOSIT_STATUSES = frozenset({PixDepositStatus.AWAITING, PixDepositStatus.PAID})
CARRIED_CONSENT_KIND = "visit_terms_carried"

# --- a booking / payment in progress on a conversation (TASK-107 S2: H01, H03) ----------------
# The steps in which the patient is in the MIDDLE of a booking or of paying for it, with the
# choice (service, day, slot, the Pix, the CPF being asked) kept in the conversation's `flow_*`:
# AWAITING_PAYER_DATA (the provider asked for the CPF/e-mail), AWAITING_DEPOSIT (a Pix waits) and
# SERVICE_CATALOG at ANY step (the confirmation, the "choose another time" after a Pix expired,
# and the day/slot picker opened after "horário tomado"). A step in this set is handed to the
# account even when its chat looks "in use" (`_inherit_step`).
IN_FLIGHT_STATES = frozenset(
    {FlowState.AWAITING_PAYER_DATA, FlowState.AWAITING_DEPOSIT, FlowState.SERVICE_CATALOG}
)
# What makes a visit WORTH carrying although it has no consultation and no live payment yet: the
# question and the kept choice the patient is about to answer (H01). AWAITING_DEPOSIT is not here
# on purpose: a Pix wait is carried because of the live charge behind it, and a wait whose only
# charge is dead (expired, unpaid) is a stale step the expiry would clear, not a booking.
CARRY_TRIGGER_STATES = frozenset({FlowState.AWAITING_PAYER_DATA, FlowState.SERVICE_CATALOG})
# Patient blockers about MONEY (the same codes the merge queue answers): a Pix waiting for the
# patient, a reservation that backs one, a service-change difference waiting for an answer.
WAIT_DEPOSIT_OPEN = "deposit_open"
WAIT_HOLD_PAYMENT = "hold_payment"
WAIT_ADJUSTMENT_PENDING = "adjustment_pending"
PENDING_ADJUSTMENTS = (
    STATUS_AWAITING_PAYMENT,
    STATUS_AWAITING_CHOICE,
    STATUS_OLD_SLOT_LOST,
    STATUS_ASKED,
)
# Why a visit's step was NOT handed to the account (logged, never personal data).
STEP_KEPT_HUMAN = "human_active"
STEP_KEPT_ACCOUNT_PAYING = "account_in_payment_flow"
STEP_KEPT_ACCOUNT_IN_USE = "account_in_use"
# S4 (M-11): the account's conversation already holds its OWN "this answer is for consultation X"
# pointer: the visit's must not take its place, so its step is not handed over either.
STEP_KEPT_ACCOUNT_PAYER_PENDING = "account_payer_pending"


def owned_by(model, visit: Patient, conversation_ids: list[UUID]):
    """Rows that belong to the visit: by its patient, or by its conversation."""
    clause = model.patient_id == visit.id
    if conversation_ids:
        clause = or_(clause, model.conversation_id.in_(conversation_ids))
    return clause


async def adjustment_count(
    session: AsyncSession,
    tenant_id: UUID,
    visit: Patient,
    conversation_ids: list[UUID],
    statuses: tuple[str, ...],
) -> int:
    appointments = select(Appointment.id).where(
        Appointment.tenant_id == tenant_id, owned_by(Appointment, visit, conversation_ids)
    )
    return (
        await session.scalar(
            select(func.count())
            .select_from(DepositAdjustment)
            .where(
                DepositAdjustment.tenant_id == tenant_id,
                DepositAdjustment.appointment_id.in_(appointments),
                DepositAdjustment.status.in_(statuses),
            )
        )
        or 0
    )


async def payment_blockers(
    session: AsyncSession,
    tenant_id: UUID,
    patient: Patient,
    conversation_ids: list[UUID],
    now: datetime,
) -> list[str]:
    """The patient-side MONEY blockers of a record: a Pix waiting, a payment-phase reservation,
    a pending service-change difference. ONE definition, used by the merge queue (the visit) and
    by the step hand-over (the account, H03)."""
    out: list[str] = []
    if await session.scalar(
        select(func.count())
        .select_from(PixDeposit)
        .where(
            PixDeposit.tenant_id == tenant_id,
            owned_by(PixDeposit, patient, conversation_ids),
            PixDeposit.status == PixDepositStatus.AWAITING,
            PixDeposit.expires_at > now,
        )
    ):
        out.append(WAIT_DEPOSIT_OPEN)
    if await session.scalar(
        select(func.count())
        .select_from(BookingHold)
        .where(
            BookingHold.tenant_id == tenant_id,
            owned_by(BookingHold, patient, conversation_ids),
            BookingHold.phase == BLOCKING_PHASE,
            BookingHold.expires_at > now,
        )
    ):
        out.append(WAIT_HOLD_PAYMENT)
    if await adjustment_count(session, tenant_id, patient, conversation_ids, PENDING_ADJUSTMENTS):
        out.append(WAIT_ADJUSTMENT_PENDING)
    return out


def flow_in_flight(conversations: list[Conversation]) -> bool:
    """Is any of these conversations holding a question / kept choice worth carrying (H01)?"""
    return any(conversation.flow_state in CARRY_TRIGGER_STATES for conversation in conversations)


@dataclass(frozen=True)
class VisitDiscard:
    status: Literal["discarded", "absent"]
    messages: int = 0
    carried_appointments: int = 0
    carried_messages: int = 0
    carried_deposits: int = 0
    # A booking/payment in progress went into the account (its step, reservations, question):
    # the patient lands on it, so nothing is said on top (TASK-107 H01).
    carried_in_flight: bool = False


@dataclass(frozen=True)
class _Carried:
    appointments: int = 0
    deposits: int = 0
    messages: int = 0
    in_flight: bool = False


async def discard_visit(
    session: AsyncSession,
    tenant_id: UUID,
    visit_external_id: str,
    *,
    into_external_id: str | None = None,
    payer_moves: ConversationKeyMove | None = None,
) -> VisitDiscard:
    """`payer_moves` (TASK-107 H02): when given, the payer keys of the visit's conversation are
    COPIED to the account's (before the caller commits) if the conversation's step is handed
    over; the caller then `finish()`es after its commit or `undo()`es without one."""
    patient, conversations = await lock_visit(session, tenant_id, visit_external_id)
    if patient is None:
        return VisitDiscard(status="absent")
    conversation_ids = [conversation.id for conversation in conversations]
    carried = _Carried()
    if into_external_id is not None and into_external_id != visit_external_id:
        carried = await _carry_into_account(
            session,
            tenant_id,
            patient,
            conversations,
            into_external_id,
            payer_moves=payer_moves,
        )
    message_count = await delete_patient_trail(session, patient.id, conversation_ids)
    logger.info(
        "visit_discarded",
        tenant_id=str(tenant_id),
        messages=message_count,
        carried_appointments=carried.appointments,
        carried_deposits=carried.deposits,
        carried_messages=carried.messages,
    )
    return VisitDiscard(
        status="discarded",
        messages=message_count,
        carried_appointments=carried.appointments,
        carried_messages=carried.messages,
        carried_deposits=carried.deposits,
        carried_in_flight=carried.in_flight,
    )


async def delete_patient_trail(
    session: AsyncSession, patient_id: UUID, conversation_ids: list[UUID]
) -> int:
    """Delete a Portal patient row and the conversation data under it; return the message count.

    Children are deleted explicitly because SQLite (tests) does not enforce ON DELETE CASCADE.
    Shared by the discard of a visit and by the adoption, which throws away the account's
    EMPTY record (`visit_merge_queue.adopt_visit`).
    """
    message_count = 0
    if conversation_ids:
        # S4 (M-13): a file the deleted messages pointed at stays in the bucket; remember its key
        # (same transaction) so the clinic cleanup, which finds files only through message rows,
        # can still delete it.
        files = list(
            await session.scalars(
                select(Message.attachment).where(
                    Message.conversation_id.in_(conversation_ids), Message.attachment.is_not(None)
                )
            )
        )
        if files:
            tenant_id = await session.scalar(
                select(Patient.tenant_id).where(Patient.id == patient_id)
            )
            if tenant_id is not None:
                await orphaned_media.record(
                    session,
                    tenant_id,
                    [f.get("r2_object_key") for f in files if isinstance(f, dict)],
                    REASON_VISIT_DELETED,
                )
        message_count = (
            await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.conversation_id.in_(conversation_ids))
            )
            or 0
        )
        for child in (Message, ConversationPiiTokenMap, BookingHold):
            await session.execute(delete(child).where(child.conversation_id.in_(conversation_ids)))
        await session.execute(delete(Conversation).where(Conversation.id.in_(conversation_ids)))
    await session.execute(delete(Patient).where(Patient.id == patient_id))
    return message_count


async def lock_visit(
    session: AsyncSession, tenant_id: UUID, external_id: str, *, lock: bool = True
) -> tuple[Patient | None, list[Conversation]]:
    """The visit's patient and conversations, locked FOR UPDATE (Postgres; SQLite ignores it).

    Any concurrent writer that points a NEW row at them - a paid Pix promoting its booking, a
    hook's message, an inbound turn - needs a key-share lock on these rows, so it either
    committed before this read (and is seen by what follows: carried, or counted by the
    retention check) or waits for this transaction and then fails its foreign key and retries
    against the rows already moved to the account. Without it an appointment committed between
    the merge's reads and its delete lost its patient. The lock orders differently from the
    payment writers (deposit row first, then the patient's key): Postgres breaks such a
    deadlock by aborting one side, and both sides retry (the merge job, the payment sweep).

    `lock=False` is the plain read the cheap pre-checks use (the merge-state route, the job's
    first look): no lock, nothing held.
    """
    patient_query = select(Patient).where(
        Patient.tenant_id == tenant_id,
        Patient.channel == CHANNEL_BRAIN_MESSAGE,
        Patient.external_id == external_id,
    )
    if lock:
        patient_query = patient_query.with_for_update()
    patient = await session.scalar(patient_query)
    if patient is None:
        return None, []
    conversation_query = (
        select(Conversation)
        .where(Conversation.patient_id == patient.id)
        .order_by(Conversation.created_at)
    )
    if lock:
        conversation_query = conversation_query.with_for_update()
    conversations = list(await session.scalars(conversation_query))
    return patient, conversations


async def _carry_into_account(
    session: AsyncSession,
    tenant_id: UUID,
    visit: Patient,
    conversations: list[Conversation],
    into_external_id: str,
    *,
    payer_moves: ConversationKeyMove | None = None,
) -> _Carried:
    """Move what the visit booked - and what it is in the MIDDLE of - onto the account's patient
    and conversation.

    Every Pix deposit of the visit moves, whatever its status: an expired charge can still be
    paid late. The full carry (reminders, release offers, holds, payment customer, consent,
    step, messages) is triggered by an appointment, a LIVE deposit (awaiting or paid), a live
    reservation (any phase) or a conversation in the middle of a booking/payment
    (`IN_FLIGHT_STATES`, TASK-107 H01): the last two are a visit that has not booked yet but whose
    question (the CPF, the other time) and kept choice the patient is about to answer. An expired,
    never-paid charge alone is not a booking and takes only itself and the attention items about
    it. Nothing here deletes the visit: `discard_visit` does that afterwards, and what was moved
    is no longer the visit's.
    """
    conversation_ids = [conversation.id for conversation in conversations]
    now = datetime.now(UTC)

    def owned_by_visit(model):
        return owned_by(model, visit, conversation_ids)

    appointments = list(
        await session.scalars(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id, owned_by_visit(Appointment)
            )
        )
    )
    deposits = list(
        await session.scalars(
            select(PixDeposit).where(PixDeposit.tenant_id == tenant_id, owned_by_visit(PixDeposit))
        )
    )
    live_holds = list(
        await session.scalars(
            select(BookingHold)
            .where(
                BookingHold.tenant_id == tenant_id,
                owned_by_visit(BookingHold),
                BookingHold.expires_at > now,
            )
            .order_by(BookingHold.created_at)
        )
    )
    in_flight = flow_in_flight(conversations) or bool(live_holds)
    if not appointments and not deposits and not in_flight:
        return _Carried()

    account, account_conversation = await _account_rows(session, tenant_id, into_external_id)
    # H03: is the ACCOUNT already paying for something of its own? Asked BEFORE the visit's rows
    # move: afterwards the Pix, the reservation and the step the visit brings would answer "yes".
    account_paying = await account_in_payment_flow(
        session,
        tenant_id,
        account,
        account_conversation,
        now,
        payer_moves.redis if payer_moves is not None else None,
    )
    visit_conversations = {str(conversation_id) for conversation_id in conversation_ids}
    # Every charge follows, whatever its status (N3): the provider still accepts a Pix after
    # its due date (`event_processor._claim_paid` takes EXPIRED -> PAID), and the promotion
    # builds the consultation from the deposit's patient and snapshot - both must be alive. A
    # status read here may already be stale (the webhook does not lock the visit); the rows
    # move all the same, and the flush only writes these columns, never the status.
    for row in (*appointments, *deposits):
        if row.patient_id == visit.id:
            row.patient_id = account.id
        if row.conversation_id in conversation_ids:
            row.conversation_id = account_conversation.id
    for deposit in deposits:
        # The paid promotion of a `before` deposit reads the conversation from its snapshot.
        snapshot = deposit.booking_snapshot
        if isinstance(snapshot, dict) and snapshot.get("conversation_id") in visit_conversations:
            deposit.booking_snapshot = {
                **snapshot,
                "conversation_id": str(account_conversation.id),
            }

    live_deposits = [
        deposit
        for deposit in deposits
        if deposit.status in _LIVE_DEPOSIT_STATUSES or deposit.appointment_id is not None
    ]
    if not appointments and not live_deposits and not in_flight:
        # An expired, never-paid charge is not a booking (M4): the account inherits no step,
        # consent or message from it - only the charges and the clinic's items about them.
        await session.execute(
            update(PaymentAttentionItem)
            .where(
                PaymentAttentionItem.tenant_id == tenant_id,
                PaymentAttentionItem.patient_id == visit.id,
                PaymentAttentionItem.deposit_id.in_([deposit.id for deposit in deposits]),
            )
            .values(patient_id=account.id)
        )
        await session.flush()
        return _Carried(deposits=len(deposits))
    # Where the carried messages start (H01): the first booking, else the oldest live
    # reservation, else (a question with nothing booked or held) only the LAST thing the bot said.
    booking_rows = (*appointments, *live_deposits)
    if booking_rows:
        anchor: datetime | None = min(as_utc(row.created_at) for row in booking_rows)
    elif live_holds:
        anchor = min(as_utc(hold.created_at) for hold in live_holds)
    else:
        anchor = None
    account_busy = await _conversation_in_use(session, tenant_id, account_conversation)

    for model in (DepositReleaseOffer, AppointmentReminder, PaymentAttentionItem):
        await session.execute(
            update(model)
            .where(model.tenant_id == tenant_id, model.patient_id == visit.id)
            .values(patient_id=account.id)
        )
    # Every hold keeps its patient - a service change's difference holds the slot with the
    # patient and NO conversation, and must not lose it.
    await session.execute(
        update(BookingHold)
        .where(BookingHold.tenant_id == tenant_id, BookingHold.patient_id == visit.id)
        .values(patient_id=account.id)
    )
    if conversation_ids:
        await session.execute(
            update(DepositReleaseOffer)
            .where(
                DepositReleaseOffer.tenant_id == tenant_id,
                DepositReleaseOffer.conversation_id.in_(conversation_ids),
            )
            .values(conversation_id=account_conversation.id)
        )
        await _carry_holds(
            session,
            tenant_id,
            conversation_ids,
            account_conversation,
            live_holds=live_holds,
            live_deposits=live_deposits,
            now=now,
        )

    await _carry_payment_customers(session, tenant_id, visit, account)
    _carry_patient_facts(session, visit, account)
    # The account's step is taken over only when it is stale: not while a person of the
    # clinic is handling it, not while the account is talking there right now - EXCEPT a
    # booking/payment in progress, which is handed over even to a conversation that looks "in
    # use" (H03: opening the account's chat after the switch is what made it look so), unless a
    # person is handling it or the account is itself in the middle of paying.
    if conversations and conversations[-1].flow_state not in IDENTITY_STATES:
        payer_conflict = payer_moves is not None and await payer_moves.pending_conflict(
            source=conversations[-1].id, target=account_conversation.id
        )
        inherited = _inherit_step(
            tenant_id,
            conversations[-1],
            account_conversation,
            account_busy=account_busy,
            account_paying=account_paying,
            payer_conflict=payer_conflict,
        )
        if inherited and payer_moves is not None:
            # H02: "this answer is for consultation X" and the value already given live in Redis
            # under the visit conversation's UUID: they follow the step to the account's.
            await payer_moves.copy(source=conversations[-1].id, target=account_conversation.id)

    moved_messages = 0
    if conversation_ids:
        rows = list(
            await session.execute(
                select(
                    Message.id,
                    Message.created_at,
                    Message.direction,
                    Message.sender,
                    Message.body,
                    Message.attachment,
                    Message.interactive,
                )
                .where(Message.conversation_id.in_(conversation_ids))
                .order_by(Message.created_at)
            )
        )
        if anchor is not None:
            message_ids = [
                row.id for row in rows if as_utc(row.created_at) >= anchor and _carried_message(row)
            ]
        else:
            spoken = [
                row
                for row in rows
                if row.direction == MessageDirection.OUTBOUND and row.sender == MessageSender.BOT
            ]
            message_ids = [spoken[-1].id] if spoken and _carried_message(spoken[-1]) else []
        if message_ids:
            await session.execute(
                update(Message)
                .where(Message.id.in_(message_ids))
                .values(conversation_id=account_conversation.id)
            )
        moved_messages = len(message_ids)
    await session.flush()
    return _Carried(
        appointments=len(appointments),
        deposits=len(deposits),
        messages=moved_messages,
        in_flight=in_flight,
    )


async def _carry_holds(
    session: AsyncSession,
    tenant_id: UUID,
    conversation_ids: list[UUID],
    account_conversation: Conversation,
    *,
    live_holds: list[BookingHold],
    live_deposits: list[PixDeposit],
    now: datetime,
) -> None:
    """The reservations that follow the visit into the account's conversation.

    The slot an awaiting deposit is paying for (awaiting: the Pix wait; paid with no consultation
    yet: the webhook extended the hold so the promotion still finds the slot free), and - TASK-107
    H01 - every other LIVE reservation of the visit (phase `code` and `payment`): it is the
    patient's choice, kept for the answer they are about to give. Never a second live reservation
    in the account's conversation: if it already has one of its own, the visit's loose one (no Pix
    behind it) is dropped with the visit. Whatever is not moved is deleted with the visit's
    conversation, as before.
    """
    paid_for = {
        deposit.hold_id
        for deposit in live_deposits
        if deposit.appointment_id is None and deposit.hold_id is not None
    }
    account_has_hold = bool(
        await session.scalar(
            select(func.count())
            .select_from(BookingHold)
            .where(
                BookingHold.conversation_id == account_conversation.id,
                BookingHold.expires_at > now,
            )
        )
    )
    movable = set(paid_for)
    dropped = 0
    for hold in live_holds:
        if hold.conversation_id not in conversation_ids or hold.id in movable:
            continue
        if hold.charge_id is not None or not account_has_hold:
            movable.add(hold.id)
        else:
            dropped += 1
    if movable:
        await session.execute(
            update(BookingHold)
            .where(
                BookingHold.id.in_(movable),
                BookingHold.conversation_id.in_(conversation_ids),
                BookingHold.expires_at > now,
            )
            .values(conversation_id=account_conversation.id)
            # The visit's holds were read above (aware/naive datetimes differ per dialect): the
            # statement is what counts, the loaded copies are deleted with the visit anyway.
            .execution_options(synchronize_session=False)
        )
    if dropped:
        logger.info(
            "brain_message_merge_hold_not_moved",
            tenant_id=str(tenant_id),
            holds=dropped,
            reason="account_has_its_own",
        )


async def payer_question_alive(
    session: AsyncSession,
    redis,
    tenant_id: UUID,
    conversations: list[Conversation],
    now: datetime,
) -> bool:
    """THE one rule for "is a payer-data question (the CPF / e-mail the provider asked for) still
    waiting?" - used by the `account_paying` blocker, by `account_in_payment_flow` / `_flow_is_live`
    and so by the step hand-over (TASK-107 S6 H-15, S7 H-18; two windows used to disagree).

    Alive = its `payer_pending` pointer is still in Redis, OR the `AWAITING_PAYER_DATA` step has the
    conversation active inside the question's own life (`DATA_TTL_SECONDS`, 15 min). A question that
    expired on its own leaves the OLD step behind until the next turn clears it (lazy exit): that
    old step is NOT a live flow. A pointer that cannot be read counts as absent (the step rules)."""
    life = timedelta(seconds=DATA_TTL_SECONDS)
    for conversation in conversations:
        if conversation.flow_state == FlowState.AWAITING_PAYER_DATA:
            latest = await session.scalar(
                select(func.max(Message.created_at)).where(
                    Message.conversation_id == conversation.id
                )
            )
            if latest is None or now - as_utc(latest) < life:
                return True
        if redis is not None:
            try:
                if await redis.get(pending_key(tenant_id, conversation.id)) is not None:
                    return True
            except Exception as exc:  # noqa: BLE001 - the step above is what is left
                logger.warning("payer_pointer_read_failed", error_type=type(exc).__name__)
    return False


async def _flow_is_live(
    session: AsyncSession,
    tenant_id: UUID,
    conversation: Conversation,
    now: datetime,
    redis=None,
) -> bool:
    """A booking/payment step that would still be RESUMED: in progress and inside the clinic's
    reactivation window (an older one is offered "quer continuar?" instead, never resumed)."""
    if conversation.flow_state not in IN_FLIGHT_STATES:
        return False
    if conversation.flow_state == FlowState.AWAITING_PAYER_DATA:
        # One rule for the payer question, not the clinic's reactivation window (S7, H-18).
        return await payer_question_alive(session, redis, tenant_id, [conversation], now)
    latest = await session.scalar(
        select(func.max(Message.created_at)).where(Message.conversation_id == conversation.id)
    )
    if latest is None:
        return True
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return True
    return now - as_utc(latest) < timedelta(minutes=reactivation_gap_minutes(tenant))


async def has_live_payment(
    session: AsyncSession,
    redis,
    tenant_id: UUID,
    patient: Patient,
    conversations: list[Conversation],
    now: datetime,
) -> bool:
    """THE definition of "this side (a visit or an account) has a payment alive" (TASK-107 S9,
    H-19), the same for BOTH sides of a join: a Pix waiting, a payment-phase reservation, a pending
    service-change difference (`payment_blockers`), a payer question still standing
    (`payer_question_alive`) or a live booking/payment step (`_flow_is_live`: `AWAITING_DEPOSIT`,
    `SERVICE_CATALOG`, and `AWAITING_PAYER_DATA` by the payer rule)."""
    if await payment_blockers(session, tenant_id, patient, [c.id for c in conversations], now):
        return True
    if await payer_question_alive(session, redis, tenant_id, conversations, now):
        return True
    for conversation in conversations:
        if await _flow_is_live(session, tenant_id, conversation, now, redis):
            return True
    return False


async def account_in_payment_flow(
    session: AsyncSession,
    tenant_id: UUID,
    account: Patient,
    conversation: Conversation,
    now: datetime,
    redis=None,
) -> bool:
    """Is the ACCOUNT already in a booking/payment of its own (H03)? `has_live_payment` for the
    account's conversation."""
    return await has_live_payment(session, redis, tenant_id, account, [conversation], now)


def _inherit_step(
    tenant_id: UUID,
    source: Conversation,
    target: Conversation,
    *,
    account_busy: bool,
    account_paying: bool,
    payer_conflict: bool = False,
) -> bool:
    """Hand the visit's step to the account's conversation when that is right. True = handed.

    A booking/payment in progress (`IN_FLIGHT_STATES`) is handed over even if the account's chat
    looks "in use"; it is NOT when a person of the clinic is handling the account's chat or when
    the account is itself in the middle of paying (the lines were carried, the step was not: the
    log says which). Any other step keeps the old rule: only into a chat that is not in use.
    """
    if source.flow_state in IN_FLIGHT_STATES:
        if target.handover_state == HandoverState.HUMAN_ACTIVE:
            reason = STEP_KEPT_HUMAN
        elif account_paying:
            reason = STEP_KEPT_ACCOUNT_PAYING
        elif payer_conflict:
            reason = STEP_KEPT_ACCOUNT_PAYER_PENDING
        else:
            _carry_flow_step(source, target)
            return True
    elif account_busy:
        reason = STEP_KEPT_ACCOUNT_IN_USE
    elif payer_conflict:
        reason = STEP_KEPT_ACCOUNT_PAYER_PENDING
    else:
        _carry_flow_step(source, target)
        return True
    logger.info("brain_message_merge_step_not_inherited", tenant_id=str(tenant_id), reason=reason)
    return False


async def _account_rows(
    session: AsyncSession, tenant_id: UUID, into_external_id: str
) -> tuple[Patient, Conversation]:
    """The account's Portal patient and conversation at THIS clinic, created when missing.

    An account that never talked to this clinic has no row here yet; the merge job would open
    it next, and `process_brain_message_open` reuses what this creates (same unique keys, so a
    concurrent open fails one transaction and the job retries).
    """
    account = await session.scalar(
        select(Patient).where(
            Patient.tenant_id == tenant_id,
            Patient.channel == CHANNEL_BRAIN_MESSAGE,
            Patient.external_id == into_external_id,
        )
    )
    if account is None:
        account = Patient(
            tenant_id=tenant_id,
            channel=CHANNEL_BRAIN_MESSAGE,
            external_id=into_external_id,
        )
        session.add(account)
        await session.flush()
    conversation = await session.scalar(
        select(Conversation).where(
            Conversation.tenant_id == tenant_id, Conversation.patient_id == account.id
        )
    )
    if conversation is None:
        conversation = Conversation(tenant_id=tenant_id, patient_id=account.id)
        session.add(conversation)
        await session.flush()
    return account, conversation


async def _carry_payment_customers(
    session: AsyncSession, tenant_id: UUID, visit: Patient, account: Patient
) -> None:
    """The visit's provider customer moves unless the account already has its own."""
    customers = list(
        await session.scalars(
            select(PatientPaymentCustomer).where(
                PatientPaymentCustomer.tenant_id == tenant_id,
                PatientPaymentCustomer.patient_id == visit.id,
            )
        )
    )
    for customer in customers:
        taken = await session.scalar(
            select(PatientPaymentCustomer.id).where(
                PatientPaymentCustomer.tenant_id == tenant_id,
                PatientPaymentCustomer.patient_id == account.id,
                PatientPaymentCustomer.provider == customer.provider,
            )
        )
        if taken is None:
            customer.patient_id = account.id
        else:
            await session.delete(customer)


def _carry_patient_facts(session: AsyncSession, visit: Patient, account: Patient) -> None:
    """Fill what the account lacks from the visit - the same person, proven by the code.

    Consent carried over leaves its own audit row under the ACCOUNT's handle, naming the
    visit whose `consent_events` row (kept, keyed by the visit's handle) holds the original.
    """
    if visit.lgpd_accepted and not account.lgpd_accepted:
        account.lgpd_accepted_at = visit.lgpd_accepted_at or datetime.now(UTC)
        account.lgpd_accepted = True
        session.add(
            ConsentEvent(
                tenant_id=account.tenant_id,
                wa_id=account.external_id,
                kind=CARRIED_CONSENT_KIND,
                legal_basis=(
                    "aceite dos Termos de Uso e da Política de Privacidade registrado na "
                    f"visita {visit.external_id}, unida a esta conta pelo código de e-mail"
                ),
            )
        )
    account.name = account.name or visit.name
    account.email = account.email or visit.email
    account.asaas_customer_id = account.asaas_customer_id or visit.asaas_customer_id


async def _conversation_in_use(
    session: AsyncSession, tenant_id: UUID, conversation: Conversation
) -> bool:
    """The same "do not talk over it" rule as the Portal entry (`workers/portal/open.py`): a
    person of the clinic is handling it, it spoke within the quiet window, or a flow is open
    there within the clinic's reactivation gap (6 h by default)."""
    if conversation.handover_state == HandoverState.HUMAN_ACTIVE:
        return True
    latest = await session.scalar(
        select(func.max(Message.created_at)).where(Message.conversation_id == conversation.id)
    )
    if latest is None:
        return False
    age = datetime.now(UTC) - as_utc(latest)
    if age < timedelta(minutes=get_settings().PORTAL_ENTRY_QUIET_MINUTES):
        return True
    if conversation.flow_state in (FlowState.IDLE, FlowState.MENU):
        return False
    tenant = await session.get(Tenant, tenant_id)
    return tenant is not None and age < timedelta(minutes=reactivation_gap_minutes(tenant))


def _carried_message(row) -> bool:
    """What the patient must find in the account: the bot's own words after the booking (the
    confirmation, the Pix card). Never the code exchange (the patient's code, the code card, the
    plain "wrong code" / dead-end notices) and never a file, whose storage key is scoped to the
    visit's patient."""
    if row.direction != MessageDirection.OUTBOUND or row.sender != MessageSender.BOT:
        return False
    if row.attachment is not None:
        return False
    if row.body in _IDENTITY_NOTICES:
        return False
    options = (row.interactive or {}).get("options") if isinstance(row.interactive, dict) else None
    ids = {option.get("id") for option in options or () if isinstance(option, dict)}
    return not (ids & _IDENTITY_CARD_ACTIONS)


def _carry_flow_step(source: Conversation, target: Conversation) -> None:
    """The account's conversation continues at the visit's step (e.g. waiting for the Pix).

    Called only when the account's own step is stale (see `_conversation_in_use`). A pending
    "quer continuar?" of the account would eat the next reply and wipe the step just carried,
    so it goes too.
    """
    for attribute in inspect(Conversation).column_attrs:
        if attribute.key.startswith("flow_"):
            setattr(target, attribute.key, getattr(source, attribute.key))
    target.reactivation_origin = None


@dataclass(frozen=True)
class EmptyVisitDiscard:
    status: Literal["discarded", "absent", "not_empty"]


async def discard_empty_visit(
    session: AsyncSession, tenant_id: UUID, external_id: str
) -> EmptyVisitDiscard:
    """Discard a visit that only opened the link — refusing anything the patient touched.

    TASK-042 retention (owner, 2026-10-09): brain-api deletes a Portal visit that nobody
    typed into after 24 h and asks this service first. brain-api cannot see the
    conversation, so the emptiness rule that matters lives HERE: a single message from the
    patient, any appointment (any status) or a live booking hold makes the visit
    `not_empty`, and nothing is deleted. What an empty visit has is the bot's own opening
    (and maybe its menu), which `discard_visit` removes with the same scope as a merge.

    The caller owns the commit, like `discard_visit`. The visit is locked BEFORE the emptiness
    check (`lock_visit`): a patient message being written right now either landed before the
    count (and refuses the discard) or waits and then finds the visit gone - the check and the
    delete see the same visit.
    """
    patient, _ = await lock_visit(session, tenant_id, external_id)
    if patient is None:
        return EmptyVisitDiscard(status="absent")
    conversation_ids = select(Conversation.id).where(Conversation.patient_id == patient.id)
    patient_spoke = await session.scalar(
        select(func.count())
        .select_from(Message)
        .where(
            Message.conversation_id.in_(conversation_ids),
            Message.direction == MessageDirection.INBOUND,
        )
    )
    # By patient AND by conversation: a booking for someone else (TASK-007) may carry only
    # the conversation that made it.
    booked = await session.scalar(
        select(func.count())
        .select_from(Appointment)
        .where(
            or_(
                Appointment.patient_id == patient.id,
                Appointment.conversation_id.in_(conversation_ids),
            )
        )
    )
    held = await session.scalar(
        select(func.count())
        .select_from(BookingHold)
        .where(
            BookingHold.conversation_id.in_(conversation_ids),
            BookingHold.expires_at > datetime.now(UTC),
        )
    )
    if patient_spoke or booked or held:
        logger.info(
            "visit_retention_refused",
            tenant_id=str(tenant_id),
            patient_spoke=bool(patient_spoke),
            booked=bool(booked),
            held=bool(held),
        )
        return EmptyVisitDiscard(status="not_empty")
    await discard_visit(session, tenant_id, external_id)
    return EmptyVisitDiscard(status="discarded")
