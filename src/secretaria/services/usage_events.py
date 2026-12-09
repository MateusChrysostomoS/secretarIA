"""Usage-event emission — the billing-meter seam to brain-api.

============================ READ THIS BEFORE EDITING ============================

Contract (brain-api, being built in parallel — code against it exactly): POST
{BRAIN_API_BASE_URL}/internal/usage-events, header X-Internal-Api-Key:
<INTERNAL_API_KEY>, JSON {"tenant_id": "<uuid>", "feature": "<str>", "amount":
<int>, "event_id": "<idempotency key>"} -> 200 {"recorded": bool}. Idempotent
server-side on `event_id` — a duplicate POST (our own retry, or two callers
racing on the same key) is safe to send more than once.

This function NEVER raises — every failure mode (unconfigured settings,
network error, non-200, bad JSON) is caught, logged, and turned into a `False`
return. That is deliberate: today's only caller (plugins/reminders.py, the
billable HSM-template send) treats metering as FAIL-OPEN — the WhatsApp send
already happened, and the caller's own idempotency ledger (not this call) is
what actually prevents a resend. A metering miss here is, at worst, an
undercount to reconcile later — never a reason to re-send or crash the sweep.

=================================================================================
"""

from dataclasses import dataclass
from datetime import UTC, datetime

import httpx

from secretaria.config import get_settings
from secretaria.core.logging import get_logger

logger = get_logger(__name__)


async def emit_usage_event(*, tenant_id: str, feature: str, amount: int, event_id: str) -> bool:
    """POST one usage event to brain-api. Returns the `recorded` flag, or False on any failure."""
    settings = get_settings()
    if not settings.BRAIN_API_BASE_URL or not settings.INTERNAL_API_KEY:
        logger.warning("usage_event_unconfigured", feature=feature, event_id=event_id)
        return False

    try:
        async with httpx.AsyncClient(
            base_url=settings.BRAIN_API_BASE_URL,
            headers={"X-Internal-Api-Key": settings.INTERNAL_API_KEY},
            timeout=settings.BRAIN_API_TIMEOUT_SECONDS,
        ) as client:
            response = await client.post(
                "/internal/usage-events",
                json={
                    "tenant_id": tenant_id,
                    "feature": feature,
                    "amount": amount,
                    "event_id": event_id,
                },
            )
    except httpx.HTTPError as exc:
        logger.warning(
            "usage_event_send_failed",
            reason="network_error",
            feature=feature,
            event_id=event_id,
            error=str(exc),
        )
        return False

    if response.status_code != 200:
        logger.warning(
            "usage_event_send_failed",
            reason="non_200_status",
            feature=feature,
            event_id=event_id,
            status_code=response.status_code,
        )
        return False

    try:
        body = response.json()
    except ValueError as exc:
        logger.warning(
            "usage_event_send_failed",
            reason="invalid_json",
            feature=feature,
            event_id=event_id,
            error=str(exc),
        )
        return False

    return bool(body.get("recorded"))


# Per-appointment billing ledger (TASK-115 Plano 3) --------------------------------------------
#
# A second, stricter client for the same endpoint. The ledger cron (services/appointment_charges)
# needs to know WHY a delivery failed - to back off, or to treat 409 ("brain-api already holds
# this event_id") as delivered - so it gets a classified outcome instead of a bool. Contract for
# this caller: the body also carries `occurred_at` (ISO-8601 UTC appointment start), success is
# ANY 2xx, and the response body is never parsed or logged.


@dataclass(frozen=True)
class UsageDelivery:
    """Outcome of one delivery attempt.

    `error_code` is None on success, else `"unconfigured"`, `"network"` (no HTTP status: timeout,
    connection error, anything raised) or `f"http_{status}"` for a non-2xx answer.
    """

    ok: bool
    error_code: str | None


async def deliver_usage_event(
    *, tenant_id: str, feature: str, amount: int, event_id: str, occurred_at: datetime
) -> UsageDelivery:
    """POST one usage event to brain-api and classify the outcome. Never raises.

    Logs carry only the feature, the event id, the status code or the exception TYPE name: never
    the key, the URL, the exception message or the response body.
    """
    settings = get_settings()
    if not settings.BRAIN_API_BASE_URL or not settings.INTERNAL_API_KEY:
        logger.warning("usage_delivery_unconfigured", feature=feature, event_id=event_id)
        return UsageDelivery(ok=False, error_code="unconfigured")

    try:
        async with httpx.AsyncClient(
            base_url=settings.BRAIN_API_BASE_URL,
            headers={"X-Internal-Api-Key": settings.INTERNAL_API_KEY},
            timeout=settings.BRAIN_API_TIMEOUT_SECONDS,
        ) as client:
            response = await client.post(
                "/internal/usage-events",
                json={
                    "tenant_id": tenant_id,
                    "feature": feature,
                    "amount": amount,
                    "event_id": event_id,
                    "occurred_at": occurred_at.astimezone(UTC).isoformat(),
                },
            )
    except Exception as exc:  # noqa: BLE001 - never raise: the cron retries with backoff
        logger.warning(
            "usage_delivery_failed",
            reason="network",
            feature=feature,
            event_id=event_id,
            error_type=type(exc).__name__,
        )
        return UsageDelivery(ok=False, error_code="network")

    status = response.status_code
    if 200 <= status < 300:
        return UsageDelivery(ok=True, error_code=None)
    logger.warning(
        "usage_delivery_failed",
        reason="http_status",
        feature=feature,
        event_id=event_id,
        status_code=status,
    )
    return UsageDelivery(ok=False, error_code=f"http_{status}")
