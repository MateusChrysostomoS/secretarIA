"""TASK-101: finish the open slots another booking took (every minute).

The booking cancelled the open consultation in its own transaction and set `open_taken_at`; this
cron removes the consultation's event from the agenda and tells its patient
(services/open_slot.py::finish_takeover - idempotent, claims the notice once). A durable outbox:
a process that dies right after the booking loses nothing, the next tick picks the row up.
"""

from secretaria.core.logging import get_logger
from secretaria.services import open_slot

logger = get_logger(__name__)


async def process_open_slot_takeovers(ctx: dict) -> dict[str, int]:
    """arq cron: run the pending follow-ups (a bounded batch per tick)."""
    counts = {
        open_slot.FOLLOWUP_DONE: 0,
        open_slot.FOLLOWUP_RETRY: 0,
        open_slot.FOLLOWUP_NOTHING: 0,
    }
    try:
        pending = await open_slot.pending_takeovers()
    except Exception as exc:  # noqa: BLE001 - the next tick tries again
        logger.error("open_slot_followup_read_failed", error_type=type(exc).__name__)
        return counts
    for appointment_id in pending:
        outcome = await open_slot.finish_takeover(appointment_id, arq_pool=ctx.get("redis"))
        counts[outcome] = counts.get(outcome, 0) + 1
    if pending:
        logger.info("open_slot_followup_tick", **counts)
    return counts
