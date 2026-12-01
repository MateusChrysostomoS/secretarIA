"""Is a Portal visit busy right now, and has it been merged into an account? (TASK-104)

When the e-mail code could only be proven at the END, the turn that verifies it is still
booking, asking for the Pix and writing the confirmation when the Portal notices "verified"
and brain-api enqueues the merge. Two Redis marks keep that work from being thrown away:

  * BUSY - a sorted set per (clinic, visit) with one member per piece of work (an inbound
    turn, a post-booking hooks job, an open/enter job) and a deadline by Redis's own clock,
    the same discipline as the "digitando…" automation flag (`services/typing_indicator.py`):
    a dead worker's member simply lapses, it never holds a visit forever.
  * MERGED - "this visit is being / has been merged into that account" (a plain string,
    kept for days: a message still queued when the merge ran must find it).

The handshake has no gap because each side WRITES its own mark before it READS the other's:
the merge records MERGED and only then reads BUSY; a visit job adds itself to BUSY and only
then reads MERGED. Redis orders those operations, so either the work started first and the
merge sees it and waits, or the merge started first and the work sees it and goes to the
account (an inbound message) or does nothing (an open/enter of the visit).

EVERYTHING here fails OPEN and quiet: no Redis, an error or a slow answer reads as "not
busy" / "not merged", which is exactly the behaviour before this module (TASK-103's lock
then makes a racing writer fail explicitly). Only the exception TYPE is logged. Keys carry
a hash of the Portal handle, never the handle itself (as the Portal rate limiter does).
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
# Long enough for any message that was still queued when the merge ran.
MERGED_TTL_SECONDS = 3 * 24 * 3600

# The merge job: re-checks every few seconds; past the ceiling (counted from when brain-api
# enqueued it) a visit still busy is merged anyway, as before this module, and logged. The
# waits spend arq tries, so the job is registered with enough of them; the last few are kept
# for real failures and the merge never waits into them.
MERGE_WAIT_DEFER_SECONDS = 3
MERGE_WAIT_CEILING_SECONDS = BUSY_TTL_SECONDS + 30
MERGE_MAX_TRIES = 150
MERGE_TRIES_KEPT_FOR_FAILURES = 10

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


async def is_busy(redis, tenant_id, external_id: str) -> bool:
    if redis is None:
        return False
    try:
        async with asyncio.timeout(REDIS_BUDGET_SECONDS):
            return bool(await redis.eval(_READ, 1, busy_key(tenant_id, external_id)))
    except Exception as exc:
        _failed("read", exc)
        return False


async def mark_merging(redis, tenant_id, visit_external_id: str, into_external_id: str) -> None:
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
        _failed("mark_merging", exc)


async def merged_into(redis, tenant_id, external_id: str) -> str | None:
    """The account this visit is being / was merged into, or None (also when unknown)."""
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
            if work.merged_into is not None: ...   # read AFTER the mark - see the module doc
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

    async def __aenter__(self) -> VisitWork:
        await mark_busy(self._redis, self._tenant_id, self._external_id, self._member)
        self._held = True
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
