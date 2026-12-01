"""The durable queue of Portal "visit -> account" merges, and the rules that run it (TASK-107 S1).

Why this exists. TASK-103/104 joined a visit into the account by MOVING everything the visit had
(consultation, payments, step, messages) in the middle of payments and questions still in
flight, guarded by Redis marks that failed open; the review rejected it three times. The owner
(2026-12-01) redesigned it: the Portal does NOT switch to the account until the join is done,
and the join is a queue with a state, not a fire-and-forget job:

  * `portal_visit_merges` (models/portal_visit_merge.py) is the single source of truth. brain-api
    asks (`POST /internal/brain-message/visits/merge`, at the code check and again at
    `/pending/complete` with `browser_completed: true`) and polls
    (`POST /internal/brain-message/visits/merge-state`) until the answer is `merged` or `none`.
  * RULE A - adoption. When the account has no record at this clinic - or only an EMPTY one - the
    visit's record BECOMES the account's: only `patients.external_id` changes (V -> A). Nothing
    moves: the consultation, the Pix, the reservation, the messages, the step and every Redis
    key of the payer hang on UUIDs that do not change. A payment or a question in flight keeps
    working; the patient continues exactly where they were.
  * RULE B - the account has a record WITH content. The visit is joined only when it is QUIET
    (`visit_merge_blockers`): no worker still writing to it and no payment/question waiting for
    the patient. Until then the answer is `waiting` and the Portal stays on the visit. The join
    itself is the TASK-103 carry (`visit_merge.discard_visit`), unchanged.
  * FORCED mode (completed by S2). When the browser already switched
    (`browser_completed_at`) or the request is older than 24 h, waiting for the patient is
    pointless: the patient blockers are ignored; the worker blockers still hold for a few
    minutes, counted from that instant. The carry then takes the patient's flow IN PROGRESS
    with it (`visit_merge._carry_into_account`: the question, the kept choice, the
    reservations, the payer's Redis keys - `payer_data.ConversationKeyMove`).
  * NOTHING is diverted before the commit. The merge job writes a short STARTING mark, re-reads
    BUSY, runs the transaction that ALSO writes the `merged` row, and only then caches
    `visit_merged` (services/visit_activity.py). A visit job that finds the STARTING mark steps
    back; one that finds the visit gone consults the ROW.

Everything here is scoped by `tenant_id`; nothing logs a handle, e-mail, name or phone.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.logging import get_logger
from secretaria.models import (
    Appointment,
    AppointmentReminder,
    BookingHold,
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
    PortalVisitMerge,
    Tenant,
)
from secretaria.models.deposit_adjustment import (
    STATUS_RESTORING,
)
from secretaria.models.pix_deposit import (
    FULFILLMENT_CONFIRMED,
    FULFILLMENT_NONE,
    FULFILLMENT_PROMOTING,
)
from secretaria.models.portal_visit_merge import (
    AFTER_DONE,
    AFTER_PENDING,
    OUTCOME_ABSENT,
    OUTCOME_ADOPTED,
    OUTCOME_CARRIED,
    OUTCOME_DISCARDED,
    STATE_MERGED,
    STATE_WAITING,
)
from secretaria.services import visit_activity
from secretaria.services.flow_router import reactivation_gap_minutes
from secretaria.services.greeting_template import CONSENT_EVENT_KIND
from secretaria.services.patient_context import as_utc
from secretaria.services.payments.payer_data import (
    DATA_TTL_SECONDS,
    ConversationKeyMove,
    pending_key,
)
from secretaria.services.visit_merge import (
    IDENTITY_STATES,
    WAIT_ADJUSTMENT_PENDING,
    WAIT_DEPOSIT_OPEN,
    WAIT_HOLD_PAYMENT,
    adjustment_count as _adjustment_count,
    delete_patient_trail,
    discard_visit,
    lock_visit,
    owned_by as _owned_by_clause,
    payment_blockers,
)

logger = get_logger(__name__)

# --- wait reasons: codes, never personal data (stored in `wait_reason`, logged, answered) ---
# Worker blockers (seconds): something is still WRITING to the visit.
WAIT_BUSY = "busy"
WAIT_BUSY_UNKNOWN = "busy_unknown"
WAIT_PAID_UNCONFIRMED = "paid_unconfirmed"
WAIT_ADJUSTMENT_RESTORING = "adjustment_restoring"
# Patient blockers (minutes/hours): the PATIENT is in the middle of something (Rule B only).
WAIT_FLOW = "flow"
WAIT_HUMAN = "human"
# S4 (A3, H-07): the visit has a live payment AND the account has one of its own - joining would
# leave two open Pix in one conversation, and a card would act on the wrong one. Waits even when
# forced.
WAIT_ACCOUNT_PAYING = "account_paying"
# S4 (A11, L-03): a job of the ACCOUNT (open / enter / inbound) holds its handle busy while the
# adoption would delete the account's empty record under it.
WAIT_ACCOUNT_BUSY = "account_busy"
# `deposit_open`, `hold_payment` and `adjustment_pending` are defined with the criterion itself
# (`visit_merge.payment_blockers`), which the step hand-over also applies to the ACCOUNT.
# Other reasons the job waits.
WAIT_AWAITING_BROWSER = "awaiting_browser"  # a "simple" visit is discarded only after the switch
WAIT_ACCOUNT_CHANGED = "account_changed"  # the account got a record while we decided: re-evaluate
WAIT_FAILING = "failing"  # `failed_attempts` reached the answer threshold

# Waits that belong to the PATIENT (hours): the sweep looks at them once a minute; the state route
# still pushes the job at once when the browser is open and the visit turns quiet.
PATIENT_WAITS = frozenset(
    {
        WAIT_FLOW,
        WAIT_HUMAN,
        WAIT_DEPOSIT_OPEN,
        WAIT_HOLD_PAYMENT,
        WAIT_ADJUSTMENT_PENDING,
        WAIT_ACCOUNT_PAYING,
    }
)

WORKER_BLOCKERS = frozenset(
    {
        WAIT_BUSY,
        WAIT_BUSY_UNKNOWN,
        WAIT_ACCOUNT_BUSY,
        WAIT_PAID_UNCONFIRMED,
        WAIT_ADJUSTMENT_RESTORING,
    }
)
BUSY_BLOCKERS = frozenset({WAIT_BUSY, WAIT_BUSY_UNKNOWN, WAIT_ACCOUNT_BUSY})
# A readable "busy" mark (the visit's or the account's) is never released by the forced ceiling.
HONOURED_BUSY = frozenset({WAIT_BUSY, WAIT_ACCOUNT_BUSY})

# --- time constants, named in ONE place ---
# A request this old no longer waits for the patient (the Portal gave up on the visit long ago).
FORCED_AFTER = timedelta(hours=24)
# In forced mode the WORKER blockers still hold this long, from the instant it became forced.
FORCED_WORKER_CEILING_SECONDS = visit_activity.MERGE_WAIT_CEILING_SECONDS
# Back-off after a real failure (an exception): 15 s, 60 s, 5 min, then every 15 min.
FAILURE_BACKOFF_SECONDS = (15, 60, 300)
FAILURE_BACKOFF_STEADY_SECONDS = 900
# From this many failures on, the state route answers `waiting`, never `merging`: the patient
# cannot be left staring at "carregando".
FAILURES_BEFORE_WAITING_ANSWER = 3
# The sweep's own pace (S3, L6): a visit waiting only for the PATIENT is looked at once a minute; a
# "simple" visit still waiting for the browser (abandoned ones stay forever) once an hour. A
# request that arrives (the route's push, `browser_completed`) is never held back by these.
PATIENT_WAIT_RECHECK = timedelta(seconds=60)
AWAITING_BROWSER_RECHECK = timedelta(hours=1)
# The post-commit step's claim goes stale after this long (the claimant died).
AFTER_CLAIM_TTL = timedelta(seconds=120)
# A deadlock / serialization failure is a short retry, never a "real failure", this many in a row.
TRANSIENT_RETRIES = 5

ADOPTED_CONSENT_KIND = "visit_adopted"
# `ConsentEvent.kind`s of a visit's record (S4, A1): the acceptance the patient gave in the visit's
# own conversation, and the one the code turn mirrors from the account (workers/portal/identity.py).
OWN_CONSENT_KIND = CONSENT_EVENT_KIND
MIRRORED_CONSENT_KIND = "account_terms_verified"

# The conversation steps that are NOT a patient flow in progress (they never block Rule B).
_NOT_A_FLOW = frozenset({FlowState.IDLE, FlowState.MENU, FlowState.LLM}) | IDENTITY_STATES
# The steps a "simple" visit may be in (S4, A1): at rest, or on its own identity (e-mail, code,
# name).
SIMPLE_FLOW_STATES = frozenset({FlowState.IDLE, FlowState.MENU}) | IDENTITY_STATES

KIND_ABSENT = "absent"
KIND_SIMPLE = "simple"
KIND_ADOPT = "adopt"
KIND_CARRY = "carry"


@dataclass
class Plan:
    """What the merge of one row would do right now."""

    kind: str
    visit: Patient | None = None
    conversations: list[Conversation] = field(default_factory=list)
    # The account's EMPTY record that adoption deletes first (None: the account has no record).
    account: Patient | None = None
    account_conversations: list[Conversation] = field(default_factory=list)


@dataclass(frozen=True)
class StateAnswer:
    state: str  # "none" | "waiting" | "merging" | "merged"
    push: bool = False  # the route should nudge the queue (the visit is quiet)


# --- the row -----------------------------------------------------------------------------


async def find_row(session: AsyncSession, tenant_id: UUID, visit_external_id: str):
    return await session.scalar(
        select(PortalVisitMerge).where(
            PortalVisitMerge.tenant_id == tenant_id,
            PortalVisitMerge.visit_external_id == visit_external_id,
        )
    )


async def merged_account_for(
    session: AsyncSession, tenant_id: UUID, visit_external_id: str
) -> str | None:
    """The account a visit was JOINED into, by the durable row (None: not joined / unknown).

    The authority the visit's own jobs consult before they create anything under the visit's
    handle; the Redis `visit_merged` mark is only a shortcut for it.
    """
    return await session.scalar(
        select(PortalVisitMerge.into_external_id).where(
            PortalVisitMerge.tenant_id == tenant_id,
            PortalVisitMerge.visit_external_id == visit_external_id,
            PortalVisitMerge.state == STATE_MERGED,
        )
    )


async def ensure_request(
    session: AsyncSession,
    tenant_id: UUID,
    visit_external_id: str,
    into_external_id: str,
    *,
    browser_completed: bool = False,
    now: datetime | None = None,
) -> PortalVisitMerge:
    """Upsert the row for a merge request. The caller commits.

    New: `waiting`. Existing: never demoted from `merged`; `browser_completed_at` is written
    once; a still-waiting row asked for another account follows the new request. A race on the
    unique key rolls the (still empty) transaction back and reads the winner's row - call this
    FIRST in a transaction.
    """
    now = now or datetime.now(UTC)
    row = await find_row(session, tenant_id, visit_external_id)
    if row is None:
        row = PortalVisitMerge(
            tenant_id=tenant_id,
            visit_external_id=visit_external_id,
            into_external_id=into_external_id,
            state=STATE_WAITING,
            failed_attempts=0,
            requested_at=now,
            updated_at=now,
            browser_completed_at=now if browser_completed else None,
        )
        session.add(row)
        try:
            await session.flush()
            return row
        except IntegrityError:
            await session.rollback()
            row = await find_row(session, tenant_id, visit_external_id)
            if row is None:
                raise
    if row.state == STATE_WAITING and row.into_external_id != into_external_id:
        row.into_external_id = into_external_id
        row.failed_attempts = 0
        row.next_attempt_at = None
    if browser_completed and row.browser_completed_at is None:
        row.browser_completed_at = now
        # The explicit request of the browser is the most important one: it is tried NOW, not
        # after a back-off earned by earlier failures (S3, M4).
        row.next_attempt_at = None
    return row


def due(row: PortalVisitMerge, now: datetime) -> bool:
    """May the JOB try this row now? A back-off (`next_attempt_at`) only holds a row that FAILED:
    `next_attempt_at` is also the sweep's pace for waiting rows (S3, L6), which must never hold
    back a push of the state route or the browser's request."""
    return (
        not row.failed_attempts or row.next_attempt_at is None or as_utc(row.next_attempt_at) <= now
    )


def wait_recheck(reason: str | None, now: datetime) -> datetime | None:
    """When the sweep should look at a row parked for `reason` again (None: every tick)."""
    if reason == WAIT_AWAITING_BROWSER:
        return now + AWAITING_BROWSER_RECHECK
    if reason in PATIENT_WAITS:
        return now + PATIENT_WAIT_RECHECK
    return None


def backoff_seconds(failed_attempts: int) -> int:
    if failed_attempts <= len(FAILURE_BACKOFF_SECONDS):
        return FAILURE_BACKOFF_SECONDS[max(failed_attempts, 1) - 1]
    return FAILURE_BACKOFF_STEADY_SECONDS


def forced_since(row: PortalVisitMerge, now: datetime) -> datetime | None:
    """The instant the merge stopped waiting for the PATIENT, or None while it still does."""
    moments = []
    if row.browser_completed_at is not None:
        moments.append(as_utc(row.browser_completed_at))
    cap = as_utc(row.requested_at) + FORCED_AFTER
    if cap <= now:
        moments.append(cap)
    return min(moments) if moments else None


# --- "what is this visit and what does the account have?" ---------------------------------


async def is_simple_visit(
    session: AsyncSession,
    tenant_id: UUID,
    visit: Patient,
    conversations: list[Conversation],
    *,
    now: datetime | None = None,
) -> bool:
    """A visit that holds nothing of the patient's - thrown away (never adopted nor carried).

    TASK-107 S4 (A1, M-07). The old test was "never accepted the terms", but the normal path (the
    code at the START, an account that already exists) MIRRORS the account's consent onto the
    visit's record (`account_terms_verified`) and opens the menu / asks the name in the visit's
    conversation: that visit is as empty as before and must not go through the queue as if the
    patient had done something. A visit is simple when ALL three hold:

      1. it gave NO terms acceptance of its own: `lgpd_accepted` is false, or it is true ONLY
         because of the mirror (an `account_terms_verified` event and no `terms_accepted` one for
         its handle; a record accepted by any other, unknown path counts as its own);
      2. nothing of value: no consultation, Pix, live reservation, payment customer, attachment;
      3. the conversation rests or is on its own identity (`SIMPLE_FLOW_STATES`).

    A visit that accepted by itself (the code at the END) follows the adoption / Rule B rules.
    """
    now = now or datetime.now(UTC)
    if any(c.flow_state not in SIMPLE_FLOW_STATES for c in conversations):
        return False
    if (visit.lgpd_accepted or visit.lgpd_accepted_at is not None) and not (
        await _accepted_only_by_mirror(session, tenant_id, visit)
    ):
        return False
    conversation_ids = [c.id for c in conversations]
    for model in (Appointment, PixDeposit, PatientPaymentCustomer):
        if await session.scalar(
            select(func.count())
            .select_from(model)
            .where(model.tenant_id == tenant_id, _owned_by(model, visit, conversation_ids))
        ):
            return False
    if await session.scalar(
        select(func.count())
        .select_from(BookingHold)
        .where(
            BookingHold.tenant_id == tenant_id,
            _owned_by(BookingHold, visit, conversation_ids),
            BookingHold.expires_at > now,
        )
    ):
        return False
    if conversation_ids and await session.scalar(
        select(func.count())
        .select_from(Message)
        .where(Message.conversation_id.in_(conversation_ids), Message.attachment.is_not(None))
    ):
        return False
    return True


async def _accepted_only_by_mirror(session: AsyncSession, tenant_id: UUID, visit: Patient) -> bool:
    """The visit's acceptance is the account's, mirrored by the code turn - nothing it clicked."""
    if not visit.external_id:
        return False
    kinds = set(
        await session.scalars(
            select(ConsentEvent.kind).where(
                ConsentEvent.tenant_id == tenant_id,
                ConsentEvent.wa_id == visit.external_id,
                ConsentEvent.kind.in_((MIRRORED_CONSENT_KIND, OWN_CONSENT_KIND)),
            )
        )
    )
    return MIRRORED_CONSENT_KIND in kinds and OWN_CONSENT_KIND not in kinds


async def classify(
    session: AsyncSession, tenant_id: UUID, row: PortalVisitMerge, *, lock: bool
) -> Plan:
    """Decide what merging this row means NOW. With `lock` the visit's and the account's
    records are locked FOR UPDATE (Postgres) in this order - the visit's first."""
    visit, conversations = await lock_visit(session, tenant_id, row.visit_external_id, lock=lock)
    if visit is None:
        return Plan(KIND_ABSENT)
    if await is_simple_visit(session, tenant_id, visit, conversations):
        return Plan(KIND_SIMPLE, visit, conversations)
    account, account_conversations = await lock_visit(
        session, tenant_id, row.into_external_id, lock=lock
    )
    if account is None:
        return Plan(KIND_ADOPT, visit, conversations)
    if await account_is_empty(session, tenant_id, account, account_conversations):
        return Plan(KIND_ADOPT, visit, conversations, account, account_conversations)
    return Plan(KIND_CARRY, visit, conversations, account, account_conversations)


async def account_is_empty(
    session: AsyncSession,
    tenant_id: UUID,
    account: Patient,
    conversations: list[Conversation],
) -> bool:
    """An account record that holds nothing of the patient's - safe to replace by the visit's.

    The patient never wrote (no INBOUND message), never accepted the terms, has no consultation,
    Pix, reservation, payment customer, file, reminder, release offer or clinic item, and no
    person of the clinic is handling the conversation. Typically the record the opening
    greeting created.
    """
    if account.lgpd_accepted or account.lgpd_accepted_at is not None:
        return False
    if account.reminder_opt_out:  # a choice the patient made: not an empty record (S3, L3)
        return False
    if any(c.handover_state == HandoverState.HUMAN_ACTIVE for c in conversations):
        return False
    conversation_ids = [c.id for c in conversations]

    def owned(model):
        clause = model.patient_id == account.id
        if conversation_ids and hasattr(model, "conversation_id"):
            clause = or_(clause, model.conversation_id.in_(conversation_ids))
        return clause

    if conversation_ids:
        written = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.conversation_id.in_(conversation_ids),
                or_(
                    Message.direction == MessageDirection.INBOUND,
                    Message.attachment.is_not(None),
                    # something a PERSON of the clinic wrote to this record (S3, L3)
                    Message.sender == MessageSender.HUMAN,
                ),
            )
        )
        if written:
            return False
    for model in (
        Appointment,
        PixDeposit,
        BookingHold,
        DepositReleaseOffer,
        AppointmentReminder,
        PaymentAttentionItem,
        PatientPaymentCustomer,
    ):
        if await session.scalar(
            select(func.count())
            .select_from(model)
            .where(model.tenant_id == tenant_id, owned(model))
        ):
            return False
    return True


# --- the one function that says "is the visit quiet?" -------------------------------------


async def busy_blocker(redis, row: PortalVisitMerge, now: datetime) -> str | None:
    """`busy` / `busy_unknown` / None, keeping `unreadable_since` in step with what Redis said.

    An unreadable mark WAITS (TASK-107 - the opposite of TASK-104), but never for longer than
    `UNREADABLE_CEILING_SECONDS` counted from the first unreadable read.
    """
    busy = await visit_activity.read_busy(redis, row.tenant_id, row.visit_external_id)
    if busy is not None:
        row.unreadable_since = None
        return WAIT_BUSY if busy else None
    if row.unreadable_since is None:
        row.unreadable_since = now
    unreadable_for = (now - as_utc(row.unreadable_since)).total_seconds()
    if unreadable_for > visit_activity.UNREADABLE_CEILING_SECONDS:
        logger.warning(
            "visit_merge_busy_unreadable_ceiling",
            tenant_id=str(row.tenant_id),
            unreadable_seconds=round(unreadable_for),
        )
        return None
    return WAIT_BUSY_UNKNOWN


async def account_busy_blocker(redis, row: PortalVisitMerge, plan: Plan) -> bool:
    """Is a job of the ACCOUNT writing to its record while the adoption is about to DELETE that
    (empty) record? Only the adoption of a visit into an existing empty record asks. A mark that
    cannot be read does not hold it (the visit's own unreadable mark already waits)."""
    if plan.kind != KIND_ADOPT or plan.account is None:
        return False
    return bool(await visit_activity.read_busy(redis, row.tenant_id, row.into_external_id))


class HandshakeNotWritten(Exception):
    """The "merge starting" mark could not be WRITTEN although Redis answers reads (S4, A7): with no
    handshake the merge would be blind to a visit job starting right now. A REAL failure of the
    attempt (counted, backed off), never a silent wait that restarts its own age every try."""


async def handshake_blocker(redis, row: PortalVisitMerge, now: datetime) -> str | None:
    """The busy check of the merge job's handshake (AFTER it wrote the "starting" mark): the
    same worker rule as `visit_merge_blockers` - a FORCED merge stops waiting for a worker mark
    that cannot be READ `FORCED_WORKER_CEILING_SECONDS` after it became forced (a readable "busy"
    mark always holds, S4 A4a)."""
    blocker = await busy_blocker(redis, row, now)
    if blocker is not None and blocker != WAIT_BUSY:
        forced = forced_since(row, now)
        if forced is not None and (now - forced).total_seconds() >= FORCED_WORKER_CEILING_SECONDS:
            return None
    return blocker


def _owned_by(model, visit: Patient, conversation_ids: list[UUID]):
    if not hasattr(model, "conversation_id"):  # e.g. the payment customer: by patient only
        return model.patient_id == visit.id
    return _owned_by_clause(model, visit, conversation_ids)


async def _worker_db_blockers(
    session: AsyncSession, tenant_id: UUID, visit: Patient, conversation_ids: list[UUID]
) -> list[str]:
    """The database half of the worker blockers: money still being confirmed (a paid charge
    not yet promoted, or promoted with its "garantida" notice still to go) and a service-change
    difference whose old slot is being restored. Both mean a worker is still going to WRITE to
    the visit's rows."""
    out: list[str] = []
    paid_unconfirmed = await session.scalar(
        select(func.count())
        .select_from(PixDeposit)
        .where(
            PixDeposit.tenant_id == tenant_id,
            _owned_by(PixDeposit, visit, conversation_ids),
            PixDeposit.status == PixDepositStatus.PAID,
            or_(
                PixDeposit.fulfillment_status.in_((FULFILLMENT_NONE, FULFILLMENT_PROMOTING)),
                # A confirmed charge whose "garantida" notice was never sent: the paid-notice
                # recovery job is still going to write to the conversation. A charge the
                # clinic has to look at (needs_attention/resolved) sends none - not a wait.
                (PixDeposit.paid_notice_sent_at.is_(None))
                & (PixDeposit.fulfillment_status == FULFILLMENT_CONFIRMED),
            ),
        )
    )
    if paid_unconfirmed:
        out.append(WAIT_PAID_UNCONFIRMED)
    if await _adjustment_count(session, tenant_id, visit, conversation_ids, (STATUS_RESTORING,)):
        out.append(WAIT_ADJUSTMENT_RESTORING)
    return out


async def _patient_blockers(
    session: AsyncSession,
    tenant_id: UUID,
    visit: Patient,
    conversations: list[Conversation],
    now: datetime,
) -> list[str]:
    """What the PATIENT is in the middle of (Rule B only): minutes, hours."""
    out: list[str] = []
    conversation_ids = [c.id for c in conversations]
    tenant = await session.get(Tenant, tenant_id)
    if conversations and tenant is not None:
        gap = timedelta(minutes=reactivation_gap_minutes(tenant))
        for conversation in conversations:
            if conversation.flow_state in _NOT_A_FLOW:
                continue
            latest = await session.scalar(
                select(func.max(Message.created_at)).where(
                    Message.conversation_id == conversation.id
                )
            )
            # A step older than the clinic's reactivation window is stale: it would not be
            # resumed either (the patient would be offered "quer continuar?").
            if latest is not None and now - as_utc(latest) < gap:
                out.append(WAIT_FLOW)
                break
    if any(c.handover_state == HandoverState.HUMAN_ACTIVE for c in conversations):
        out.append(WAIT_HUMAN)
    out += await payment_blockers(session, tenant_id, visit, conversation_ids, now)
    return out


async def visit_merge_blockers(
    session: AsyncSession,
    redis,
    row: PortalVisitMerge,
    plan: Plan,
    *,
    now: datetime | None = None,
    check_busy: bool = True,
) -> list[str]:
    """Why this visit cannot be joined right now (empty = quiet). ONE function, used by the
    state route AND the job.

    Worker blockers always count (`busy`, `busy_unknown`, `paid_unconfirmed`,
    `adjustment_restoring`); patient blockers (`flow`, `human`, `deposit_open`, `hold_payment`,
    `adjustment_pending`) only in Rule B (`carry`) and only while the merge is not FORCED. A
    forced merge still honours the worker blockers - for `FORCED_WORKER_CEILING_SECONDS` counted
    from the instant it became forced. `check_busy=False` skips the Redis read (the job already
    did it in its handshake). Mutates `row.unreadable_since`; the caller commits.
    """
    now = now or datetime.now(UTC)
    if plan.visit is None:
        return []
    codes: list[str] = []
    if check_busy:
        busy = await busy_blocker(redis, row, now)
        if busy is not None:
            codes.append(busy)
    if check_busy and await account_busy_blocker(redis, row, plan):
        codes.append(WAIT_ACCOUNT_BUSY)
    conversation_ids = [c.id for c in plan.conversations]
    codes += await _worker_db_blockers(session, row.tenant_id, plan.visit, conversation_ids)
    forced = forced_since(row, now)
    if plan.kind == KIND_CARRY and forced is None:
        codes += await _patient_blockers(
            session, row.tenant_id, plan.visit, plan.conversations, now
        )
    if forced is not None and codes:
        held_for = (now - forced).total_seconds()
        if held_for >= FORCED_WORKER_CEILING_SECONDS:
            released = [code for code in codes if code not in HONOURED_BUSY]
            if released:
                logger.warning(
                    "visit_merge_forced_worker_ceiling",
                    tenant_id=str(row.tenant_id),
                    held_seconds=round(held_for),
                    blockers=released,
                )
            # A readable "busy" mark is never released by the ceiling (S4, A4a).
            codes = [code for code in codes if code in HONOURED_BUSY]
    if forced is not None and plan.kind == KIND_CARRY:
        # Neither the browser's switch nor the 24 h cap lifts this one (S4, A3): two live payments
        # in one conversation would let a Pix card act on the wrong charge.
        if await _account_paying_blocker(session, redis, row.tenant_id, plan, now):
            codes.append(WAIT_ACCOUNT_PAYING)
    return codes


async def _payer_question_alive(
    session: AsyncSession,
    redis,
    tenant_id: UUID,
    conversations: list[Conversation],
    now: datetime,
) -> bool:
    """Is a payer-data question (the CPF / e-mail the provider asked for) waiting in one of these
    conversations? The `AWAITING_PAYER_DATA` step with the conversation active inside the question's
    own life (`DATA_TTL_SECONDS`, 15 min), or its `payer_pending` pointer still in Redis (S6, H-15).
    A pointer that cannot be read counts as absent (the step decides then)."""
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


async def _account_paying_blocker(
    session: AsyncSession, redis, tenant_id: UUID, plan: Plan, now: datetime
) -> bool:
    """Does the visit hold a live payment while the account has one of its own? Both sides use the
    ONE criterion of `payment_blockers` (a Pix waiting, a payment-phase reservation, a pending
    service-change difference). No exception for an account a person of the clinic is handling (S5,
    H-10): two open Pix must never share a conversation; the older "the lines go, the step does not"
    (H03) stays only for a human WITHOUT a live payment of the account."""
    account = plan.account
    if plan.visit is None or account is None or not plan.account_conversations:
        return False
    visit_ids = [c.id for c in plan.conversations]
    account_ids = [c.id for c in plan.account_conversations]
    if await payment_blockers(
        session, tenant_id, plan.visit, visit_ids, now
    ) and await payment_blockers(session, tenant_id, account, account_ids, now):
        return True
    # S6 (H-15): TWO payer questions at once - even with no Pix issued and no reservation yet -
    # would put the visit's question in front of the pointer of ANOTHER consultation: wait for one.
    return await _payer_question_alive(
        session, redis, tenant_id, plan.conversations, now
    ) and await _payer_question_alive(session, redis, tenant_id, plan.account_conversations, now)


# --- the state route ----------------------------------------------------------------------


def _detached(row: PortalVisitMerge) -> PortalVisitMerge:
    """A plain copy of the row that is NEVER attached to a session. The blockers write their notes
    (`unreadable_since`) on the row they are given; handing them this copy keeps a poll from
    rewriting the real row every 4 s (S3, L1) - the poll writes only what changed, below."""
    return PortalVisitMerge(
        id=row.id,
        tenant_id=row.tenant_id,
        visit_external_id=row.visit_external_id,
        into_external_id=row.into_external_id,
        state=row.state,
        outcome=row.outcome,
        wait_reason=row.wait_reason,
        browser_completed_at=row.browser_completed_at,
        unreadable_since=row.unreadable_since,
        failed_attempts=row.failed_attempts,
        next_attempt_at=row.next_attempt_at,
        requested_at=row.requested_at,
        updated_at=row.updated_at,
    )


def _same_instant(a: datetime | None, b: datetime | None) -> bool:
    if a is None or b is None:
        return a is b
    return as_utc(a) == as_utc(b)


async def _write_if_waiting(session: AsyncSession, row_id: UUID, **values) -> bool:
    """The route's ONLY way to write the row: a conditional UPDATE that touches a row still
    `waiting` and nothing else - never the `outcome` of a row the job just merged, never its
    follow-up step. False when the row is no longer waiting (the job got there first)."""
    result = await session.execute(
        update(PortalVisitMerge)
        .where(PortalVisitMerge.id == row_id, PortalVisitMerge.state == STATE_WAITING)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    return bool(result.rowcount)


async def _note_wait(
    session: AsyncSession,
    row: PortalVisitMerge,
    seen: PortalVisitMerge,
    wait_reason: str | None,
    now: datetime,
) -> None:
    """Record what the poll saw - the wait reason, the unreadable-mark note - ONLY if it changed."""
    values: dict = {}
    if wait_reason != row.wait_reason:
        values["wait_reason"] = wait_reason
    if not _same_instant(seen.unreadable_since, row.unreadable_since):
        values["unreadable_since"] = seen.unreadable_since
    if values:
        await _write_if_waiting(session, row.id, updated_at=now, **values)


async def answer_merge_state(
    session: AsyncSession,
    redis,
    tenant_id: UUID,
    visit_external_id: str,
    into_external_id: str,
    *,
    now: datetime | None = None,
) -> StateAnswer:
    """The answer to brain-api's poll (every 4 s per waiting visit): cheap, no lock.

    Order: upsert the row; already merged; a "simple" visit (`none`: the Portal switches at once, as
    before); blockers (`waiting`); quiet (`merging`, and the caller nudges the queue) - except that
    after `FAILURES_BEFORE_WAITING_ANSWER` real failures it answers `waiting`. A visit with no
    record here is `merging` too (the job writes `absent`; S4 M-09), never `merged` from the route.
    Commits.

    S3 (L1): a poll WRITES only what changed, and only as a conditional UPDATE of a row that is
    still `waiting` - the job may merge it between the read and the write, and its `outcome` and
    follow-up step are never the route's to touch.
    """
    now = now or datetime.now(UTC)
    row = await ensure_request(session, tenant_id, visit_external_id, into_external_id, now=now)
    await session.commit()
    if row.state == STATE_MERGED:
        return StateAnswer("merged")
    seen = _detached(row)
    plan = await classify(session, tenant_id, row, lock=False)
    if plan.kind == KIND_SIMPLE:
        return StateAnswer("none")
    if plan.kind == KIND_ABSENT:
        # S4 (M-09): the route NEVER publishes `merged/absent` - a turn of the visit may be creating
        # the record this very moment. It pushes the job and says `merging` (or `waiting` while a
        # turn of the visit is writing); the JOB decides and writes `absent`, inside the handshake.
        busy = await busy_blocker(redis, seen, now)
        blockers = [busy] if busy is not None else []
    else:
        blockers = await visit_merge_blockers(session, redis, seen, plan, now=now)
    if blockers:
        await _note_wait(session, row, seen, blockers[0], now)
        await session.commit()
        return StateAnswer("waiting")
    if row.failed_attempts >= FAILURES_BEFORE_WAITING_ANSWER:
        await _note_wait(session, row, seen, WAIT_FAILING, now)
        await session.commit()
        return StateAnswer("waiting")
    await _note_wait(session, row, seen, row.wait_reason, now)
    await session.commit()
    return StateAnswer("merging", push=True)


# --- the merge transaction ----------------------------------------------------------------


@dataclass(frozen=True)
class Executed:
    outcome: str
    needs_after: bool  # the account still has to be greeted / shown the menu (post-commit)
    into: str = ""  # the account the visit was joined into (set by the job after the plan ran)


class AccountChanged(Exception):
    """The account got a record with content while Rule A was deciding: not an error - the next
    attempt evaluates it as Rule B."""


async def adopt_visit(
    session: AsyncSession, row: PortalVisitMerge, plan: Plan, *, now: datetime
) -> Executed:
    """Rule A: the visit's record becomes the account's. One transaction, the caller commits.

    Only `patients.external_id` changes. An EMPTY account record (the opening greeting's) is
    deleted first, after its name/e-mail were copied to the visit's record when the visit lacks
    them. An audit row (`visit_adopted`) is left under the account's handle. If the unique key
    (clinic, channel, handle) refuses - the account got a record meanwhile - nothing is kept
    and `AccountChanged` is raised.
    """
    visit = plan.visit
    assert visit is not None
    into = row.into_external_id
    visit_handle = visit.external_id
    if plan.account is not None:
        account = plan.account
        visit.name = visit.name or account.name
        visit.email = visit.email or account.email
        visit.asaas_customer_id = visit.asaas_customer_id or account.asaas_customer_id
        await delete_patient_trail(
            session, account.id, [conversation.id for conversation in plan.account_conversations]
        )
        await session.flush()
    # S3 (M5): a visit parked on its OWN identity (waiting for an e-mail, a code, a name) has no
    # step worth keeping in an account whose address is already proven: the conversation goes back
    # to rest, nothing else of it is touched (the entry trigger stays mute on an identity step).
    for conversation in plan.conversations:
        if conversation.flow_state in IDENTITY_STATES:
            conversation.flow_state = FlowState.IDLE
            conversation.flow_step = None
    visit.external_id = into
    try:
        await session.flush()
    except IntegrityError as exc:
        await session.rollback()
        raise AccountChanged from exc
    already = await session.scalar(
        select(func.count())
        .select_from(ConsentEvent)
        .where(
            ConsentEvent.tenant_id == row.tenant_id,
            ConsentEvent.wa_id == into,
            ConsentEvent.kind == ADOPTED_CONSENT_KIND,
        )
    )
    if not already:
        session.add(
            ConsentEvent(
                tenant_id=row.tenant_id,
                wa_id=into,
                kind=ADOPTED_CONSENT_KIND,
                legal_basis=(
                    "aceite dos Termos de Uso e da Política de Privacidade registrado na "
                    f"visita {visit_handle}, cuja ficha passou a ser desta conta pelo código "
                    "de e-mail"
                ),
            )
        )
    _mark_merged(row, OUTCOME_ADOPTED, now, needs_after=False)
    await session.flush()
    logger.info("visit_merge_adopted", tenant_id=str(row.tenant_id))
    return Executed(OUTCOME_ADOPTED, needs_after=False)


async def carry_or_discard_visit(
    session: AsyncSession,
    row: PortalVisitMerge,
    plan: Plan,
    *,
    now: datetime,
    payer_moves: ConversationKeyMove | None = None,
) -> Executed:
    """Rule B (and the discard of a "simple" visit): the TASK-103 carry, completed by TASK-107 S2
    (the booking/payment in progress goes along), plus the `merged` row in the SAME transaction.
    The caller commits - and finishes (or undoes) `payer_moves` around that commit."""
    result = await discard_visit(
        session,
        row.tenant_id,
        row.visit_external_id,
        into_external_id=row.into_external_id,
        payer_moves=payer_moves,
    )
    carried = bool(
        result.carried_appointments
        or result.carried_deposits
        or result.carried_messages
        or result.carried_in_flight
    )
    outcome = OUTCOME_CARRIED if carried else OUTCOME_DISCARDED
    # Messages carried into the account - or a booking/payment in progress (its step and its
    # question) - ARE what the patient lands on: no opening on top.
    needs_after = not (result.carried_messages or result.carried_in_flight)
    _mark_merged(row, outcome, now, needs_after=needs_after)
    await session.flush()
    return Executed(outcome, needs_after=needs_after)


def _mark_merged(row: PortalVisitMerge, outcome: str, now: datetime, *, needs_after: bool) -> None:
    row.state = STATE_MERGED
    row.outcome = outcome
    row.merged_at = now
    row.updated_at = now
    row.wait_reason = None
    row.after_state = AFTER_PENDING if needs_after else None
    row.after_claimed_at = None
    row.failed_attempts = 0
    row.next_attempt_at = None
    row.unreadable_since = None


async def execute_plan(
    session: AsyncSession,
    row: PortalVisitMerge,
    plan: Plan,
    *,
    now: datetime,
    payer_moves: ConversationKeyMove | None = None,
) -> Executed:
    """Do what `plan` says, writing the `merged` row in the SAME transaction. The caller
    commits; `AccountChanged` means "evaluate again later" (nothing was kept)."""
    if plan.kind == KIND_ABSENT:
        # Nothing to join (retention, an earlier retry): the account's opening still follows,
        # as it always did - the account's own guards decide whether anything is said.
        _mark_merged(row, OUTCOME_ABSENT, now, needs_after=True)
        await session.flush()
        return Executed(OUTCOME_ABSENT, needs_after=True)
    if plan.kind == KIND_ADOPT:
        return await adopt_visit(session, row, plan, now=now)
    return await carry_or_discard_visit(session, row, plan, now=now, payer_moves=payer_moves)


async def claim_after(session: AsyncSession, row_id: UUID, now: datetime) -> datetime | None:
    """Claim the post-commit step of a MERGED row: a conditional UPDATE (`after_state='pending'`
    and no live claim). Returns the claim's instant (the claimant's proof), or None when the step
    is not pending or somebody holds it. Commits. S3 (M3)."""
    stale = now - AFTER_CLAIM_TTL
    result = await session.execute(
        update(PortalVisitMerge)
        .where(
            PortalVisitMerge.id == row_id,
            PortalVisitMerge.state == STATE_MERGED,
            PortalVisitMerge.after_state == AFTER_PENDING,
            or_(
                PortalVisitMerge.after_claimed_at.is_(None),
                PortalVisitMerge.after_claimed_at < stale,
            ),
        )
        .values(after_claimed_at=now, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return now if result.rowcount else None


async def finish_after(
    session: AsyncSession, row_id: UUID, claimed_at: datetime, now: datetime
) -> bool:
    """`done` - written only by the claimant (its `claimed_at` is still the row's) that SENT the
    step or confirmed it had been sent. Commits."""
    result = await session.execute(
        update(PortalVisitMerge)
        .where(
            PortalVisitMerge.id == row_id,
            PortalVisitMerge.after_state == AFTER_PENDING,
            PortalVisitMerge.after_claimed_at == claimed_at,
        )
        .values(after_state=AFTER_DONE, after_claimed_at=None, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return bool(result.rowcount)


async def release_after(
    session: AsyncSession, row_id: UUID, claimed_at: datetime, now: datetime
) -> None:
    """The claimant failed: let the claim go (the step stays `pending`, the sweep or the job's own
    Retry does it again) and count the failure. Commits."""
    await session.execute(
        update(PortalVisitMerge)
        .where(
            PortalVisitMerge.id == row_id,
            PortalVisitMerge.after_state == AFTER_PENDING,
            PortalVisitMerge.after_claimed_at == claimed_at,
        )
        .values(
            after_claimed_at=None,
            failed_attempts=PortalVisitMerge.failed_attempts + 1,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    await session.commit()
