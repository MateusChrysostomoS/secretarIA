"""Per-appointment billing cron (TASK-115 Plano 3): report the secretary's bookings to brain-api.

A thin orchestrator; every decision lives in `services/appointment_charges.py`. One tick:

1. `claim_due_charges` - ONE short transaction: decide each due row, void the ones that must
   not be billed, freeze `event_id` / `occurred_at`, lease the rest. The session is closed on
   return.
2. For each claimed row, `deliver_usage_event` - the HTTP call, with NO session open.
3. `finish_delivery` - a second short transaction per row, guarded by the claim token.

Safe with two worker processes or overlapping ticks (the lease), and idempotent on retry (the
frozen `event_id`; brain-api dedupes). A failure on one row is logged by exception TYPE and
never stops the batch: the row's lease runs out and a later tick reclaims it. A claim failure
returns zero counts; the next tick retries.

The tick stops STARTING deliveries after `REPORT_BUDGET`: arq cancels a job at its 300 s
timeout (this worker sets none), and one hung brain-api call can take `BRAIN_API_TIMEOUT_SECONDS`
per phase, so 200 rows could otherwise be cancelled mid-batch. Rows claimed but not started are
left as they are; their lease expires and a later tick reclaims them with the same frozen pair.

Logs carry ids, counts and exception type names only.
"""

import time
from datetime import UTC, datetime, timedelta

from secretaria.config import get_settings
from secretaria.core.logging import get_logger
from secretaria.services.appointment_charges import (
    FEATURE_BOOKED_APPOINTMENTS,
    claim_due_charges,
    finish_delivery,
)
from secretaria.services.usage_events import deliver_usage_event

logger = get_logger(__name__)

# Ten minutes apart, offset from the other crons' minutes (a plain `set`: arq rejects frozenset).
APPOINTMENT_BILLING_MINUTES = {9, 19, 29, 39, 49, 59}
# Stop starting new deliveries after this long (arq's default job timeout is 300 s).
REPORT_BUDGET = timedelta(seconds=240)


async def report_appointment_charges(ctx: dict) -> dict[str, int]:
    """One tick; returns `{"claimed", "sent", "retry", "lost", "deferred"}`."""
    counts = {"claimed": 0, "sent": 0, "retry": 0, "lost": 0, "deferred": 0}
    started = time.monotonic()
    settings = get_settings()
    try:
        claimed = await claim_due_charges(
            now=datetime.now(UTC),
            enabled=settings.APPOINTMENT_BILLING_ENABLED,
            excluded_tenants=settings.appointment_billing_excluded_tenants,
        )
    except Exception as exc:  # noqa: BLE001 - a read failure must not crash the worker
        logger.error("appointment_billing_claim_failed", error_type=type(exc).__name__)
        return counts
    counts["claimed"] = len(claimed)

    budget = REPORT_BUDGET.total_seconds()
    for index, charge in enumerate(claimed):
        if time.monotonic() - started >= budget:
            counts["deferred"] = len(claimed) - index
            break
        try:
            delivery = await deliver_usage_event(
                tenant_id=str(charge.tenant_id),
                feature=FEATURE_BOOKED_APPOINTMENTS,
                amount=1,
                event_id=charge.event_id,
                occurred_at=charge.occurred_at,
            )
            outcome = await finish_delivery(charge, delivery, now=datetime.now(UTC))
        except Exception as exc:  # noqa: BLE001 - one bad row never stops the batch
            logger.error(
                "appointment_billing_row_failed",
                charge_id=charge.charge_id,
                tenant_id=charge.tenant_id,
                error_type=type(exc).__name__,
            )
            continue
        counts[outcome] += 1

    if counts["claimed"]:
        logger.info("appointment_billing_tick", **counts)
    return counts
