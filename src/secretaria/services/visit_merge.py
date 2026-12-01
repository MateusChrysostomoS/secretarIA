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
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.services.flow_router import reactivation_gap_minutes
from secretaria.services.patient_context import as_utc
from secretaria.services.pending_identity import (
    CODE_GIVE_UP_MESSAGE,
    CODE_GIVE_UP_UNCONFIRMED_MESSAGE,
    CODE_INVALID_MESSAGE,
    IDENTITY_BACK_ACTION,
    IDENTITY_CHANGE_EMAIL_ACTION,
    IDENTITY_RESEND_ACTION,
)

logger = get_logger(__name__)

# A visit caught waiting on its own identity has no step worth continuing in the account.
_IDENTITY_STATES = frozenset(
    {FlowState.AWAITING_EMAIL, FlowState.AWAITING_EMAIL_CODE, FlowState.AWAITING_NAME}
)
# The code card's buttons: a card carrying any of them is the code exchange, never carried.
_IDENTITY_CARD_ACTIONS = frozenset(
    {IDENTITY_BACK_ACTION, IDENTITY_RESEND_ACTION, IDENTITY_CHANGE_EMAIL_ACTION}
)
# The code exchange's plain-text notices (wrong code, dead end): thrown away like the card.
_IDENTITY_NOTICES = frozenset(
    {CODE_INVALID_MESSAGE, CODE_GIVE_UP_MESSAGE, CODE_GIVE_UP_UNCONFIRMED_MESSAGE}
)
# A charge that can still be paid, or was paid: the booking it stands for is the patient's.
_LIVE_DEPOSIT_STATUSES = frozenset({PixDepositStatus.AWAITING, PixDepositStatus.PAID})
CARRIED_CONSENT_KIND = "visit_terms_carried"


@dataclass(frozen=True)
class VisitDiscard:
    status: Literal["discarded", "absent"]
    messages: int = 0
    carried_appointments: int = 0
    carried_messages: int = 0
    carried_deposits: int = 0


@dataclass(frozen=True)
class _Carried:
    appointments: int = 0
    deposits: int = 0
    messages: int = 0


async def discard_visit(
    session: AsyncSession,
    tenant_id: UUID,
    visit_external_id: str,
    *,
    into_external_id: str | None = None,
) -> VisitDiscard:
    patient, conversations = await _lock_visit(session, tenant_id, visit_external_id)
    if patient is None:
        return VisitDiscard(status="absent")
    conversation_ids = [conversation.id for conversation in conversations]
    carried = _Carried()
    if into_external_id is not None and into_external_id != visit_external_id:
        carried = await _carry_into_account(
            session, tenant_id, patient, conversations, into_external_id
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


async def _lock_visit(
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
) -> _Carried:
    """Move what the visit booked onto the account's patient and conversation.

    Every Pix deposit of the visit moves, whatever its status: an expired charge can still be
    paid late. The full carry (reminders, release offers, holds, payment customer, consent,
    step, messages) is triggered by an appointment or a LIVE deposit (awaiting or paid); an
    expired, never-paid charge alone is not a booking and takes only itself and the attention
    items about it. Nothing here deletes the visit: `discard_visit` does that afterwards, and
    what was moved is no longer the visit's.
    """
    conversation_ids = [conversation.id for conversation in conversations]

    def owned_by_visit(model):
        clause = model.patient_id == visit.id
        if conversation_ids:
            clause = or_(clause, model.conversation_id.in_(conversation_ids))
        return clause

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
    if not appointments and not deposits:
        return _Carried()

    account, account_conversation = await _account_rows(session, tenant_id, into_external_id)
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
    if not appointments and not live_deposits:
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
    booked_at = min(as_utc(row.created_at) for row in (*appointments, *live_deposits))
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
        # Only the slot an awaiting deposit is paying for moves into the account's
        # conversation; any other hold of the visit (an abandoned pick) goes with it, as before.
        # Awaiting: the Pix wait. Paid with no consultation yet: the webhook extended the hold so
        # the promotion still finds the slot free.
        paid_for = [
            deposit.hold_id
            for deposit in live_deposits
            if deposit.appointment_id is None and deposit.hold_id is not None
        ]
        if paid_for:
            await session.execute(
                update(BookingHold)
                .where(
                    BookingHold.id.in_(paid_for),
                    BookingHold.conversation_id.in_(conversation_ids),
                    BookingHold.expires_at > datetime.now(UTC),
                )
                .values(conversation_id=account_conversation.id)
            )

    await _carry_payment_customers(session, tenant_id, visit, account)
    _carry_patient_facts(session, visit, account)
    # The account's step is taken over only when it is stale: not while a person of the
    # clinic is handling it, not while the account is talking there right now.
    if conversations and conversations[-1].flow_state not in _IDENTITY_STATES and not account_busy:
        _carry_flow_step(conversations[-1], account_conversation)

    moved_messages = 0
    if conversation_ids:
        rows = await session.execute(
            select(
                Message.id,
                Message.created_at,
                Message.direction,
                Message.sender,
                Message.body,
                Message.attachment,
                Message.interactive,
            ).where(Message.conversation_id.in_(conversation_ids))
        )
        message_ids = [
            row.id for row in rows if as_utc(row.created_at) >= booked_at and _carried_message(row)
        ]
        if message_ids:
            await session.execute(
                update(Message)
                .where(Message.id.in_(message_ids))
                .values(conversation_id=account_conversation.id)
            )
        moved_messages = len(message_ids)
    await session.flush()
    return _Carried(appointments=len(appointments), deposits=len(deposits), messages=moved_messages)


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
    check (`_lock_visit`): a patient message being written right now either landed before the
    count (and refuses the discard) or waits and then finds the visit gone - the check and the
    delete see the same visit.
    """
    patient, _ = await _lock_visit(session, tenant_id, external_id)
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
