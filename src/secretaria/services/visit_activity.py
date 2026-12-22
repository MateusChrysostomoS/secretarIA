"""Is a Portal visit busy right now, and has it been merged into an account? (TASK-104, TASK-107)

When the e-mail code could only be proven at the END, the turn that verifies it is still
booking, asking for the Pix and writing the confirmation when the Portal notices "verified"
and brain-api asks for the merge. Redis marks keep that work from being thrown away - they are
COORDINATION, never the source of truth: the durable fact "V was joined into A" is the
`portal_visit_merges` row (TASK-107):

  * BUSY - a sorted set per (clinic, visit) with one member per piece of work (an inbound
    turn, a post-booking hooks job, an open/enter job) and a deadline by Redis's own clock,
    the same discipline as the "digitando..." automation flag (`services/typing_indicator.py`):
    a dead worker's member simply lapses, it never holds a visit forever.
  * STARTING - a short mark ("the merge transaction is about to run", ~60 s), one member per
    merge job (its own token; each job removes only its own), written BEFORE the job re-reads
    BUSY. A visit job that sees it steps back and retries in a couple of seconds, so no message
    is written into a visit while it is being joined.
  * MERGED - "this visit WAS merged into that account" (a plain string, kept for days). It is
    written only AFTER the merge committed - a cache that saves a visit job a database read,
    never an authority (the row decides).

The handshake has no gap because each side WRITES its own mark before it READS the other's:
the merge records STARTING and only then reads BUSY; a visit job adds itself to BUSY and only
then reads STARTING. Redis orders those operations, so either the work started first and the
merge sees it and gives way, or the merge started first and the work sees it and steps back.

Reading BUSY is three-valued (TASK-107): busy, free, or UNREADABLE (no Redis, an error, a slow
answer). The merge treats UNREADABLE as "wait" (`busy_unknown`) - the opposite of TASK-104,
which read it as "free" - with a ceiling so a broken Redis cannot hold a visit forever
(`UNREADABLE_CEILING_SECONDS`, counted from the row's `unreadable_since`). The visit side still
fails OPEN and quiet: an unreadable STARTING/MERGED mark reads as "no". Only the exception TYPE
is logged. Keys carry a hash of the Portal handle, never the handle itself (as the Portal rate
limiter does).
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
from types import TracebackType
from uuid import uuid4

from secretaria.core.logging import get_logger

logger = get_logger(__name__)

REDIS_BUDGET_SECONDS = 0.2

# A piece of work holds the visit at most this long: arq's default job timeout, so a mark
# never outlives the job that took it by more than the moment arq needs to cancel it.
BUSY_TTL_SECONDS = 300
# The hooks job's mark, taken when the job is ENQUEUED: a queue that takes minutes must not let it
# lapse before the job even starts (the job renews it with `BUSY_TTL_SECONDS` when it begins and
# lets go at the end). S3, L4.
QUEUED_BUSY_TTL_SECONDS = 900
# Long enough for any message that was still queued when the merge ran.
MERGED_TTL_SECONDS = 3 * 24 * 3600

# The merge job (TASK-107): a busy visit is re-checked a few times in a few seconds (the turn
# that just ended); anything longer is the sweep's and the state route's job, not an arq Retry
# loop - so the job needs only a handful of tries.
MERGE_WAIT_DEFER_SECONDS = 3
MERGE_MAX_TRIES = 6
MERGE_BUSY_RETRIES = 4
# How long a busy visit may hold a merge that is FORCED (the browser already switched, or the
# 24 h cap passed): the mark's own life plus a margin, as before.
MERGE_WAIT_CEILING_SECONDS = BUSY_TTL_SECONDS + 30
# A busy mark that cannot be READ holds the merge at most this long (from `unreadable_since`).
UNREADABLE_CEILING_SECONDS = MERGE_WAIT_CEILING_SECONDS
# The "merge starting" mark: far longer than the transaction it covers, short enough that a job
# that died holding it blocks nobody for long.
STARTING_TTL_SECONDS = 60
# A visit job that finds the STARTING mark retries this soon (its message is not written yet).
VISIT_JOB_RETRY_SECONDS = 2
# The visit jobs may meet a STARTING mark left by a dead merge for its whole life, or wait for
# another turn of the same conversation (`OtpConversation.turn_lock`), which can run as long as
# the worker's 300 s job timeout: enough tries to outlast both, so a message is never lost.
VISIT_JOB_MAX_TRIES = 160
# A push (merge-state route, sweep) is not repeated inside this window: duplicates are harmless
# (the row's lock serialises the job) but wasteful at one poll every 4 s per waiting visit.
PUSH_LOCK_SECONDS = 5

# Prune lapsed members, add this one with its deadline, and never SHORTEN the key's life
# below a longer member already in it. Lua keeps prune/add/expire atomic.
_MARK = """
local stamp = redis.call('TIME')
local now = tonumber(stamp[1]) + tonumber(stamp[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
redis.call('ZADD', KEYS[1], now + tonumber(ARGV[2]), ARGV[1])
if redis.call('TTL', KEYS[1]) < tonumber(ARGV[2]) then
    redis.call('EXPIRE', KEYS[1], ARGV[2])
end
return 1
"""
_READ = """
local stamp = redis.call('TIME')
local now = tonumber(stamp[1]) + tonumber(stamp[2]) / 1000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
return redis.call('ZCARD', KEYS[1])
"""


def _subject(tenant_id, external_id: str) -> str:
    # Braces colocate a clinic's keys when Redis uses hash slots.
    return f"{{{tenant_id}}}:{sha256(external_id.encode()).hexdigest()}"


def busy_key(tenant_id, external_id: str) -> str:
    return f"brain_message:visit_busy:{_subject(tenant_id, external_id)}"


def merged_key(tenant_id, external_id: str) -> str:
    return f"brain_message:visit_merged:{_subject(tenant_id, external_id)}"


def starting_key(tenant_id, external_id: str) -> str:
    return f"brain_message:visit_merge_starting:{_subject(tenant_id, external_id)}"


def push_key(tenant_id, external_id: str) -> str:
    return f"brain_message:visit_merge_push:{_subject(tenant_id, external_id)}"


def _failed(op: str, exc: Exception) -> None:
    logger.warning("visit_activity_redis_failed", op=op, error_type=type(exc).__name__)


async def mark_busy(
    redis, tenant_id, external_id: str, member: str, *, ttl: int = BUSY_TTL_SECONDS
) -> None:
    if redis is None:
        return
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            await redis.eval(_MARK, 1, busy_key(tenant_id, external_id), member, ttl)
    except Exception as exc:
        _failed("mark", exc)


async def clear_busy(redis, tenant_id, external_id: str, member: str) -> None:
    if redis is None:
        return
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            await redis.zrem(busy_key(tenant_id, external_id), member)
    except Exception as exc:
        _failed("clear", exc)


async def read_busy(redis, tenant_id, external_id: str) -> bool | None:
    """True = held, False = free, None = could not be read (no Redis, an error, too slow)."""
    if redis is None:
        return None
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            return bool(await redis.eval(_READ, 1, busy_key(tenant_id, external_id)))
    except Exception as exc:
        _failed("read", exc)
        return None


async def mark_merge_starting(redis, tenant_id, external_id: str, token: str = "manual") -> bool:
    """Write the short "the merge is about to run" mark, OWNED by `token` (the job's own).

    The mark is a set of owners like the busy mark: two merge jobs of the same visit (the route
    enqueues without a lock, the sweep and the state route push too) each add their own member,
    and each removes ONLY its own - the loser of the row lock leaving never takes the winner's
    mark with it (S3, M1). False when it could not be written.
    """
    if redis is None:
        return False
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            await redis.eval(
                _MARK, 1, starting_key(tenant_id, external_id), token, STARTING_TTL_SECONDS
            )
        return True
    except Exception as exc:
        _failed("mark_starting", exc)
        return False


async def clear_merge_starting(redis, tenant_id, external_id: str, token: str = "manual") -> None:
    """Remove the mark of THIS owner (`token`) - never another job's."""
    if redis is None:
        return
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            await redis.zrem(starting_key(tenant_id, external_id), token)
    except Exception as exc:
        _failed("clear_starting", exc)


async def merge_starting(redis, tenant_id, external_id: str) -> bool:
    """Is a merge of this visit about to run / running (any owner)? Unreadable reads as "no"."""
    if redis is None:
        return False
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            return bool(await redis.eval(_READ, 1, starting_key(tenant_id, external_id)))
    except Exception as exc:
        _failed("read_starting", exc)
        return False


async def claim_push(redis, tenant_id, external_id: str) -> bool:
    """May a push (enqueue of the merge job) go out now? One per `PUSH_LOCK_SECONDS`.

    True when the lock was taken - AND when it cannot be read or written: a duplicated job is
    harmless (the row's lock serialises them), a swallowed push is not.
    """
    if redis is None:
        return True
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            taken = await redis.set(
                push_key(tenant_id, external_id), "1", ex=PUSH_LOCK_SECONDS, nx=True
            )
        return bool(taken)
    except Exception as exc:
        _failed("push_lock", exc)
        return True


async def mark_merged(redis, tenant_id, visit_external_id: str, into_external_id: str) -> None:
    """Cache "V was merged into A". Call ONLY after the merge committed (TASK-107)."""
    if redis is None:
        return
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            await redis.set(
                merged_key(tenant_id, visit_external_id),
                into_external_id,
                ex=MERGED_TTL_SECONDS,
            )
    except Exception as exc:
        _failed("mark_merged", exc)


async def merged_into(redis, tenant_id, external_id: str) -> str | None:
    """The account this visit was merged into (cache), or None (also when unknown)."""
    if redis is None:
        return None
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            value = await redis.get(merged_key(tenant_id, external_id))
    except Exception as exc:
        _failed("read_merged", exc)
        return None
    if isinstance(value, bytes):
        value = value.decode()
    return value or None


class VisitWork:
    """Hold a Portal handle busy for a block of work; tell the block if it was merged.

        async with VisitWork(redis, tenant_id, external_id) as work:
            if work.merge_starting: raise Retry(...)  # a merge is about to run - step back
            if work.merged_into is not None: ...      # read AFTER the mark - see the module doc
            ...
            await work.release()                   # optional: let a waiting merge go early

    Leaving the block always lets go (an exception included).
    """

    def __init__(self, redis, tenant_id, external_id: str) -> None:
        self._redis = redis
        self._tenant_id = tenant_id
        self._external_id = external_id
        self._member = uuid4().hex
        self._held = False
        self.merged_into: str | None = None
        self.merge_starting = False

    async def __aenter__(self) -> VisitWork:
        await mark_busy(self._redis, self._tenant_id, self._external_id, self._member)
        self._held = True
        # Both reads come AFTER the mark above - the handshake of the module doc.
        self.merge_starting = await merge_starting(self._redis, self._tenant_id, self._external_id)
        self.merged_into = await merged_into(self._redis, self._tenant_id, self._external_id)
        return self

    async def release(self) -> None:
        if self._held:
            self._held = False
            await clear_busy(self._redis, self._tenant_id, self._external_id, self._member)

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.release()
