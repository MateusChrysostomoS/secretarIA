"""Join a Portal visit into the clinic's existing account - the queue's worker (TASK-107 S1, S3).

brain-api asks for the join (`POST /internal/brain-message/visits/merge`, `.../merge-state`);
the request is a ROW (`portal_visit_merges`) and this module is what runs it. Everything about
the rules (adoption, quiet, forced) lives in `services/visit_merge_queue.py`; this is the
orchestration around it:

  1. read/upsert the row; a `merged` row is done (except its post-commit step, see 5);
  2. cheap pre-check without locks: what would the join do and does anything block it?
     Blocked -> record the reason on the row and END. Only the short, worker-side wait
     (`busy`/`busy_unknown`: the turn that just ended) uses arq's `Retry`, a few times; every
     longer wait belongs to the sweep (`sweep_portal_visit_merges`, every 15 s) and to the state
     route's nudge. No rapid-fire retry loop;
  3. the HANDSHAKE with the visit's own jobs: write the short "merge starting" mark of the visit
     (this job's OWN member - it removes only its own, S3 M1), re-read its "busy" mark;
     busy/unreadable -> wait;
  4. ONE transaction, in a session of its OWN opened after the pre-check (S3 H1: nothing the
     pre-check loaded is ever trusted again): lock the row (`FOR UPDATE SKIP LOCKED` - the only
     thing that serialises two runs), re-read the row, the visit's and the account's records, and
     decide EVERYTHING (is it still waiting? what is it? what blocks it? what step is carried?) from
     those fresh reads; adopt / carry / discard AND write the `merged` row. Only AFTER the commit is
     the Redis `visit_merged` cache written and the starting mark removed - nothing of the visit
     is diverted before the commit;
  5. a failure ANYWHERE in the job (the pre-check and the handshake included, S3 M2) is a real
     failure: `failed_attempts`, a back-off (`next_attempt_at`); the row stays `waiting`, nothing is
     diverted. A deadlock / serialization failure of the database is a SHORT retry that does not
     count (S3 M4);
  6. after a join that threw the visit away (not an adoption), the account is greeted / shown the
     menu exactly as before. That step is a state of its own on the row (`after_state`), CLAIMED by
     whoever runs it (S3 M3): only the claimant that sent it marks it `done`; a failure lets the
     claim go and the step is done again.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from arq import Retry
from sqlalchemy import or_, select

from secretaria.config import get_settings
from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import (
    Conversation,
    HandoverState,
    Message,
    MessageDirection,
    Patient,
    PortalVisitMerge,
    Tenant,
)
from secretaria.models.portal_visit_merge import AFTER_PENDING, STATE_MERGED, STATE_WAITING
from secretaria.services import visit_activity, visit_merge_queue as queue
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.services.entitlements_client import get_entitlements
from secretaria.services.patient_context import as_utc
from secretaria.services.payments.payer_data import ConversationKeyMove
from secretaria.workers.portal.open import (
    _BEGUN,
    _enter_ledger_key,
    _latest_message,
    _open_ledger_key,
    _portal_conversation_has,
    process_brain_message_open,
)
from secretaria.workers.shared.context import _ReplyContext
from secretaria.workers.shared.jobs import _claim_event, _release_event
from secretaria.workers.shared.opening import _send_context_opening
from secretaria.workers.shared.unit_gate import reply_blocked_no_usable_unit

logger = get_logger(__name__)

# The sweep: a small batch per tick, the least recently evaluated first.
SWEEP_BATCH = 20
# A `merged` row whose post-commit step keeps failing is given up after this many failures.
AFTER_MAX_FAILURES = 8
# The sweep leaves a `merged` row's follow-up alone for this long (the job that merged it is
# probably still running it).
AFTER_SWEEP_GRACE = timedelta(seconds=30)


async def merge_brain_message_visit(
    ctx: dict,
    tenant_id: str,
    visit_external_id: str,
    into_external_id: str,
) -> None:
    """arq job: run the queue row of one visit (see the module docstring).

    Idempotent and safe to enqueue as often as wanted: the row decides, and its lock admits one
    run at a time. The arguments only NAME the row (the row's own `into_external_id` rules, so a
    request that changed its account is followed).
    """
    if visit_external_id == into_external_id:
        logger.warning("brain_message_merge_self_refused", tenant_id=tenant_id)
        return
    tenant_uuid = UUID(tenant_id)
    redis = ctx.get("redis")
    token = uuid4().hex  # this run's own member of the "merge starting" mark
    account_marked: list[str] = []  # the account handles this run wrote the mark under (adoption)
    try:
        await _run(
            ctx, redis, tenant_uuid, visit_external_id, into_external_id, token, account_marked
        )
    except Retry:
        raise
    except Exception as exc:
        if _is_transient(exc) and (ctx.get("job_try") or 1) <= queue.TRANSIENT_RETRIES:
            # A deadlock with a payment writer, a serialization failure: try again in a moment;
            # not a failure of the join, so it earns no back-off (S3, M4).
            logger.info(
                "brain_message_merge_transient_retry",
                tenant_id=tenant_id,
                error=type(exc).__name__,
            )
            raise Retry(defer=visit_activity.MERGE_WAIT_DEFER_SECONDS) from exc
        await _record_failure(tenant_uuid, visit_external_id, exc, datetime.now(UTC))
    finally:
        # Only this run's own member: the loser of the row lock never takes the winner's.
        await visit_activity.clear_merge_starting(redis, tenant_uuid, visit_external_id, token)
        for handle in account_marked:
            await visit_activity.clear_merge_starting(redis, tenant_uuid, handle, token)


async def _run(
    ctx: dict,
    redis,
    tenant_uuid: UUID,
    visit_external_id: str,
    into_external_id: str,
    token: str,
    account_marked: list[str],
) -> None:
    now = datetime.now(UTC)
    async with async_session_factory() as session:
        row = await queue.ensure_request(
            session, tenant_uuid, visit_external_id, into_external_id, now=now
        )
        await session.commit()
        row_id = row.id
        if row.state == STATE_MERGED:
            if row.after_state == AFTER_PENDING:
                await _run_after(ctx, tenant_uuid, row_id, row.into_external_id)
            return
        if not queue.due(row, now):
            logger.info("brain_message_merge_backing_off", tenant_id=str(tenant_uuid))
            return

        # 2. the cheap look, no locks.
        plan = await queue.classify(session, tenant_uuid, row, lock=False)
        blockers = await _blockers(session, redis, row, plan, now)
        if blockers:
            await _park(session, row, blockers, now)
            _maybe_retry(ctx, blockers)
            return

        # 3. the handshake with the visit's own jobs.
        account_started = True
        coordinated_account = None  # the account's record that took part in it (adoption only)
        started = await visit_activity.mark_merge_starting(
            redis, tenant_uuid, visit_external_id, token
        )
        if plan.kind == queue.KIND_ADOPT and plan.account is not None:
            # S4 (L-03): the adoption deletes the account's empty record, so the ACCOUNT's own jobs
            # get the same handshake: they step back while this mark stands, and a job already
            # writing (read below, after the mark) holds the adoption.
            account_marked.append(row.into_external_id)
            account_started = await visit_activity.mark_merge_starting(
                redis, tenant_uuid, row.into_external_id, token
            )
            # S6 (M-20): only a CONFIRMED write of the account's mark counts as coordination - never
            # the visit's unreadable-mark ceiling.
            coordinated_account = plan.account.id if account_started else None
        blocker = await queue.handshake_blocker(redis, row, now)
        if blocker is not None:
            await _park(session, row, [blocker], now)
            _maybe_retry(ctx, [blocker])
            return
        account_blocker = await queue.account_busy_blocker(redis, row, plan)
        if account_blocker is not None:
            await _park(session, row, [account_blocker], now)
            _maybe_retry(ctx, [account_blocker])
            return
        if not (started and account_started) and redis is not None and row.unreadable_since is None:
            # S4 (M-10): Redis answers READS (the busy mark was readable) but refused the
            # "starting" mark: no handshake, so no join. (A Redis that answers nothing at all is
            # the `busy_unknown` wait above, which its own ceiling ends.) A real failure of the
            # attempt - counted, backed off - and after `FAILURES_BEFORE_WAITING_ANSWER` of them
            # the state route answers `waiting`.
            raise queue.HandshakeNotWritten
        if plan.kind == queue.KIND_ADOPT and plan.account is not None and not account_started:
            # The account's record is about to be DELETED and its jobs could not be told (Redis
            # answers nothing, even past the ceiling the visit's own wait has): never delete it
            # blind. The attempt is dropped and made again later, when the mark can be written.
            await _park(session, row, [queue.WAIT_BUSY_UNKNOWN], now)
            return
        await session.commit()  # unreadable_since, wait_reason

    # 4. the transaction - a session of its own: nothing loaded above is trusted again (H1).
    async with async_session_factory() as tx:
        executed = await _transaction(
            tx, redis, tenant_uuid, row_id, now, coordinated_account=coordinated_account
        )
    await visit_activity.clear_merge_starting(redis, tenant_uuid, visit_external_id, token)
    for handle in account_marked:
        await visit_activity.clear_merge_starting(redis, tenant_uuid, handle, token)
    if executed is None:
        return

    # Committed: only now is "V was merged into A" cached for the visit's jobs.
    await visit_activity.mark_merged(redis, tenant_uuid, visit_external_id, executed.into)
    logger.info("brain_message_merge_done", tenant_id=str(tenant_uuid), outcome=executed.outcome)
    if executed.needs_after:
        await _run_after(ctx, tenant_uuid, row_id, executed.into)


def _is_transient(exc: BaseException) -> bool:
    """A deadlock (40P01) or a serialization failure (40001) of Postgres, however wrapped."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        code = getattr(current, "sqlstate", None) or getattr(current, "pgcode", None)
        if code in ("40P01", "40001"):
            return True
        current = getattr(current, "orig", None) or current.__cause__ or current.__context__
    return False


async def _blockers(session, redis, row: PortalVisitMerge, plan: queue.Plan, now: datetime):
    if plan.kind == queue.KIND_SIMPLE and row.browser_completed_at is None:
        # The order of today: the browser switches first, THEN the visit disappears. Without
        # the switch the retention of brain-api takes care of an abandoned visit.
        return [queue.WAIT_AWAITING_BROWSER]
    if plan.kind == queue.KIND_ABSENT:
        return []
    return await queue.visit_merge_blockers(session, redis, row, plan, now=now)


async def _park(session, row: PortalVisitMerge, blockers: list[str], now: datetime) -> None:
    row.wait_reason = blockers[0]
    row.updated_at = now
    # The sweep's pace (S3, L6): a wait that belongs to the patient is looked at once a minute, an
    # abandoned "simple" visit once an hour; a worker's wait every tick.
    row.next_attempt_at = queue.wait_recheck(blockers[0], now)
    await session.commit()
    logger.info("brain_message_merge_waiting", tenant_id=str(row.tenant_id), blockers=blockers)


def _maybe_retry(ctx: dict, blockers: list[str]) -> None:
    """Only the short worker-side wait - the turn that just ended - retries here, a few times."""
    if not set(blockers) & queue.BUSY_BLOCKERS:
        return
    if (ctx.get("job_try") or 1) <= visit_activity.MERGE_BUSY_RETRIES:
        raise Retry(defer=visit_activity.MERGE_WAIT_DEFER_SECONDS)


async def _transaction(
    session,
    redis,
    tenant_uuid: UUID,
    row_id: UUID,
    now: datetime,
    *,
    coordinated_account: UUID | None = None,
) -> queue.Executed | None:
    """The one transaction of the join, on a session opened for it. Returns what happened, or
    None when nothing was done (locked by another run, already merged, still blocked, the account
    changed - all recorded). Anything unexpected is undone and RAISED: the job records it.

    S3 (H1): this session has loaded NOTHING before the lock, so what is read after it - the row,
    the visit's and the account's records, their conversations - is what the database holds now,
    and the whole decision (still waiting? what is it? what blocks it? which step is carried?)
    is made from those reads. A run that comes in after another one committed finds `merged` and
    leaves without touching anything.

    TASK-107 H02: the Redis keys the visit's conversation holds for the payer ("this answer is
    for consultation X", the value already given) are COPIED to the account's conversation before
    the commit, the old ones forgotten after it, the new ones forgotten if the commit did not
    happen. A copy that cannot be made is a failure of this attempt: the join does not go on
    without them.
    """
    moves = ConversationKeyMove(redis, tenant_uuid)
    try:
        row = await session.scalar(
            select(PortalVisitMerge)
            .where(PortalVisitMerge.id == row_id)
            .with_for_update(skip_locked=True)
        )
        if row is None:
            await session.rollback()
            logger.info("brain_message_merge_locked_elsewhere", tenant_id=str(tenant_uuid))
            return None
        if row.state != STATE_WAITING:
            await session.rollback()
            logger.info("brain_message_merge_already_done", tenant_id=str(tenant_uuid))
            return None
        plan = await queue.classify(session, tenant_uuid, row, lock=True)
        if plan.kind == queue.KIND_SIMPLE and row.browser_completed_at is None:
            await _park(session, row, [queue.WAIT_AWAITING_BROWSER], now)
            return None
        if plan.kind != queue.KIND_ABSENT:
            # The busy mark was just read in the handshake; the database half is decided here,
            # under the locks, from what was read after them.
            blockers = await queue.visit_merge_blockers(
                session, redis, row, plan, now=now, check_busy=False
            )
            if blockers:
                await _park(session, row, blockers, now)
                return None
        if (
            plan.kind == queue.KIND_ADOPT
            and plan.account is not None
            and plan.account.id != coordinated_account
        ):
            # S5 (M-17): the empty record about to be DELETED is not the one that took part in the
            # handshake (it did not exist at the pre-check, or its mark could not be written):
            # a job of the account may be writing to it. Nothing is deleted; the next attempt
            # coordinates it - this is not a failure.
            raise queue.AccountChanged
        executed = await queue.execute_plan(session, row, plan, now=now, payer_moves=moves)
        executed = replace(executed, into=row.into_external_id)
        await session.commit()
        await moves.finish()
        return executed
    except queue.AccountChanged:
        # The account got a record with content meanwhile (rolled back): Rule B next time.
        await moves.undo()
        row = await session.get(PortalVisitMerge, row_id, populate_existing=True)
        if row is not None:
            await _park(session, row, [queue.WAIT_ACCOUNT_CHANGED], now)
        return None
    except BaseException:
        await moves.undo()
        await session.rollback()
        raise


async def _record_failure(
    tenant_uuid: UUID, visit_external_id: str, exc: Exception, now: datetime
) -> None:
    """A real failure ANYWHERE in the job: count it and back off. The row stays `waiting`, the
    visit keeps working - nothing is diverted. Logs the exception TYPE only."""
    attempts = None
    try:
        async with async_session_factory() as session:
            row = await queue.find_row(session, tenant_uuid, visit_external_id)
            if row is not None and row.state == STATE_WAITING:
                row.failed_attempts += 1
                row.next_attempt_at = now + timedelta(
                    seconds=queue.backoff_seconds(row.failed_attempts)
                )
                row.updated_at = now
                attempts = row.failed_attempts
                await session.commit()
    except Exception as recording:  # noqa: BLE001 - the database itself may be what failed
        logger.error("brain_message_merge_failure_not_recorded", error=type(recording).__name__)
    logger.error(
        "brain_message_merge_failed",
        tenant_id=str(tenant_uuid),
        error=type(exc).__name__,
        failed_attempts=attempts,
    )


class OpeningInProgress(Exception):
    """The opening ledger is held by the account's entry: not sent, not failed."""


async def _run_after(ctx: dict, tenant_uuid: UUID, row_id: UUID, into_external_id: str) -> None:
    """The post-commit step. CLAIMED first (a conditional UPDATE on the row's own `after_state`):
    a run that did not claim writes nothing and says nothing; the claimant that sent the step -
    or found it already sent - marks it `done`; a failure lets the claim go (the step stays
    `pending`: arq's short Retry below, then the sweep, do it again)."""
    async with async_session_factory() as session:
        claimed = await queue.claim_after(session, row_id, datetime.now(UTC))
    if claimed is None:
        return
    try:
        await _after_merge(ctx, tenant_uuid, str(tenant_uuid), into_external_id)
    except OpeningInProgress:
        # S4 (L-04): the account's own entry holds the shared opening ledger - it may be sending
        # the menu right now, so this is NOT "delivered": let the claim go and leave the step
        # `pending`. The sweep looks again (the attempt counts, so a ledger key left behind by a
        # dead executor ends in `AFTER_MAX_FAILURES`, not in a loop); if the entry delivered, the
        # next look finds the conversation freshly greeted and only THEN marks `done`.
        async with async_session_factory() as session:
            await queue.release_after(session, row_id, claimed, datetime.now(UTC))
        logger.info("brain_message_merge_opening_in_progress", tenant_id=str(tenant_uuid))
        return
    except Exception as exc:
        async with async_session_factory() as session:
            await queue.release_after(session, row_id, claimed, datetime.now(UTC))
        logger.warning(
            "brain_message_merge_after_retry",
            tenant_id=str(tenant_uuid),
            error=type(exc).__name__,
        )
        raise Retry(defer=5) from exc
    async with async_session_factory() as session:
        await queue.finish_after(session, row_id, claimed, datetime.now(UTC))


async def _after_merge(ctx: dict, tenant_uuid: UUID, tenant_id: str, into_external_id: str) -> None:
    """What the account is told after the visit was thrown away (as before TASK-107).

    The account's own conversation gets the main menu so a patient who returns mid-flow is
    never left staring at a stale step; an account that never had a conversation here gets the
    normal opening instead (that IS its first time). Skipped when messages were carried (the
    patient lands on them) - the caller does not run this then. Raises when something that
    should have been said was not, so the row's retry speaks again.
    """
    async with async_session_factory() as session:
        account = await session.scalar(
            select(Patient).where(
                Patient.tenant_id == tenant_uuid,
                Patient.channel == CHANNEL_BRAIN_MESSAGE,
                Patient.external_id == into_external_id,
            )
        )
        conversation = (
            await session.scalar(
                select(Conversation).where(
                    Conversation.tenant_id == tenant_uuid, Conversation.patient_id == account.id
                )
            )
            if account is not None
            else None
        )
        has_history = False
        if conversation is not None:
            stmt = select(Message.id).where(Message.conversation_id == conversation.id)
            if not account.lgpd_accepted:
                # TASK-112: the clinic's automatic notices alone are not a first time already
                # lived - the greeting and the terms are still owed.
                stmt = stmt.join(Conversation, Conversation.id == Message.conversation_id).where(
                    _BEGUN
                )
            has_history = await session.scalar(stmt.limit(1)) is not None
        tenant = await session.get(Tenant, tenant_uuid)

    if tenant is None:
        return
    if conversation is not None and conversation.handover_state == HandoverState.HUMAN_ACTIVE:
        # A person of the clinic is attending this patient: the bot never speaks over them.
        logger.info("brain_message_merge_human_active", tenant_id=tenant_id)
        return
    summary = await get_entitlements(tenant_uuid, ctx.get("redis"))
    if summary is None or not (summary.active and summary.secretaria_enabled):
        logger.warning(
            "bot_reply_suppressed_unentitled",
            tenant_id=tenant_id,
            entitlement_unknown=summary is None,
            conversation_id=str(conversation.id) if conversation is not None else None,
        )
        return
    if await reply_blocked_no_usable_unit(
        tenant_uuid, conversation_id=conversation.id if conversation is not None else None
    ):
        return
    if not has_history:
        # The account's identity never had a conversation here: this IS the first time.
        try:
            await process_brain_message_open(ctx, tenant_id, into_external_id)
        except Exception:
            await _release_event(
                _open_ledger_key(tenant_uuid, into_external_id),
                event="brain_message_merge_open_release_failed",
            )
            raise
        if not await _portal_conversation_has(
            tenant_uuid, into_external_id, direction=MessageDirection.OUTBOUND
        ):
            raise RuntimeError("merge_open_not_sent")
        return

    reply = _ReplyContext(
        channel=CHANNEL_BRAIN_MESSAGE,
        conversation_id=conversation.id,
        patient_ref=into_external_id,
        inbound_body="",
        tenant_id=tenant_uuid,
    )
    # Same ledger key as the entry trigger: the screen switches to this very
    # conversation right after the code and announces the entry, and whichever
    # of the two runs first is the one that speaks - the patient never gets the
    # opening twice.
    async with async_session_factory() as session:
        latest = await _latest_message(session, conversation.id)
    quiet = timedelta(minutes=get_settings().PORTAL_ENTRY_QUIET_MINUTES)
    if datetime.now(UTC) - as_utc(latest.created_at) < quiet:
        # The entry trigger already spoke here (or the conversation is live):
        # the patient lands on that message, never on a second opening.
        logger.info("brain_message_merge_opening_recent", tenant_id=tenant_id)
        return
    entry_key = _enter_ledger_key(conversation.id, latest.id)
    if not await _claim_event(entry_key):
        # Somebody else holds the ledger key: sent, or sending right now - not told apart here.
        logger.info("brain_message_merge_opening_ledger_busy", tenant_id=tenant_id)
        raise OpeningInProgress
    try:
        rendered = await _send_context_opening(
            reply,
            tenant,
            into_external_id,
            redis=ctx.get("redis"),
            source="merged_visit",
        )
    except Exception:
        # The retry must be able to speak: a key left claimed here would turn
        # every later attempt into "already sent" and the patient into silence.
        await _release_event(entry_key, event="brain_message_merge_opening_release_failed")
        raise
    if not rendered:
        await _release_event(entry_key, event="brain_message_merge_opening_release_failed")
        raise RuntimeError("merge_menu_not_sent")


async def sweep_portal_visit_merges(ctx: dict) -> None:
    """arq cron, every 15 s: run the rows that wait (their back-off has passed) and finish the
    follow-up step of merged rows that still owe it. A small batch, the least recently
    evaluated first; a push is never repeated inside a few seconds (a duplicate job is
    harmless - the row's lock serialises it - but wasteful)."""
    pool = ctx.get("redis")
    if pool is None:
        return
    now = datetime.now(UTC)
    async with async_session_factory() as session:
        rows = (
            await session.execute(
                select(
                    PortalVisitMerge.tenant_id,
                    PortalVisitMerge.visit_external_id,
                    PortalVisitMerge.into_external_id,
                )
                .where(
                    or_(
                        PortalVisitMerge.state == STATE_WAITING,
                        (PortalVisitMerge.state == STATE_MERGED)
                        & (PortalVisitMerge.after_state == AFTER_PENDING)
                        & (PortalVisitMerge.failed_attempts < AFTER_MAX_FAILURES)
                        & (PortalVisitMerge.updated_at <= now - AFTER_SWEEP_GRACE)
                        & or_(
                            PortalVisitMerge.after_claimed_at.is_(None),
                            PortalVisitMerge.after_claimed_at < now - queue.AFTER_CLAIM_TTL,
                        ),
                    ),
                    or_(
                        PortalVisitMerge.next_attempt_at.is_(None),
                        PortalVisitMerge.next_attempt_at <= now,
                    ),
                )
                .order_by(PortalVisitMerge.updated_at)
                .limit(SWEEP_BATCH)
            )
        ).all()
    pushed = 0
    for tenant_id, visit, into in rows:
        if not await visit_activity.claim_push(pool, tenant_id, visit):
            continue
        try:
            await pool.enqueue_job("merge_brain_message_visit", str(tenant_id), visit, into)
            pushed += 1
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            logger.warning("brain_message_merge_sweep_enqueue_failed", error=type(exc).__name__)
    if rows:
        logger.info("brain_message_merge_sweep", rows=len(rows), pushed=pushed)
