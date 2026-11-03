"""Release gate and decision switches of the Mercado Pago integration (TASK-074, Part 0).

Every NOT VERIFIED behaviour of the Mercado Pago docs (the plan's gate table, G1-G12) is a
switch here, implemented on BOTH sides and tested on both, with the STRICTEST value as the
default. An unknown value falls back to that strict default, never to the permissive one.

* `connect_blocker` keeps the OAuth connection OFF until the owner enables it after the
  sandbox proof was recorded.
* `environment` is the platform-level `test` | `prod` choice stored on each connected account.
* `RECORDED_ON` is set by the last task of the plan, once `mp-sandbox-proof.md` exists.
"""

from typing import Any

RECORDED_ON: str | None = None

STATE_CHANNELS = frozenset({"state", "redirect_query"})
NOTIFICATION_MODES = frozenset({"app", "per_order"})
SIGNATURE_MODES = frozenset({"app_secret", "hint_only"})
ENVIRONMENTS = frozenset({"test", "prod"})


def _choice(value: object, allowed: frozenset[str], default: str) -> str:
    cleaned = str(value or "").strip().lower()
    return cleaned if cleaned in allowed else default


def state_channel(settings: Any) -> str:
    """Where the OAuth binding token travels: the `state` parameter (default) or the
    `redirect_uri` query (`?f=`), for the case the proof shows `state` is not returned."""
    return _choice(settings.MERCADOPAGO_STATE_CHANNEL, STATE_CHANNELS, "state")


def notification_mode(settings: Any) -> str:
    """`app` (default): one webhook of the application, the clinic is found by the charge id.
    `per_order`: each order carries the clinic's own `notification_url`."""
    return _choice(settings.MERCADOPAGO_ORDER_NOTIFICATION_MODE, NOTIFICATION_MODES, "app")


def signature_mode(settings: Any) -> str:
    """`app_secret` (default): a request without a valid `x-signature` is refused.
    `hint_only`: the signature is not required (proof G3 negative); the charge id and the
    `get_charge` authority are the guards."""
    return _choice(settings.MERCADOPAGO_SIGNATURE_MODE, SIGNATURE_MODES, "app_secret")


def environment(settings: Any) -> str:
    """`test` (default) or `prod`: the platform's Mercado Pago environment, stored on the
    account row by the OAuth completion. Anything else falls back to `test`."""
    return _choice(settings.MERCADOPAGO_ENVIRONMENT, ENVIRONMENTS, "test")


def ts_tolerance_seconds(settings: Any) -> int:
    """How far the signed `ts` may be from now. 0 disables the check (proof G10)."""
    try:
        value = int(settings.MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS)
    except (TypeError, ValueError):
        return 300
    return max(0, value)


def test_environment_in_production(settings: Any) -> bool:
    """A production deployment with the connection ON and the platform environment `test`
    (the default, also the fallback of a typo): clinics would connect sandbox accounts and no
    real Pix would ever be confirmed (R1). Checked at API startup."""
    return bool(
        settings.is_production
        and settings.MERCADOPAGO_CONNECT_ENABLED
        and environment(settings) == "test"
    )


def connect_blocker(settings: Any) -> str | None:
    """Why the OAuth connection cannot start, as a stable code (None = it can)."""
    if not settings.MERCADOPAGO_CONNECT_ENABLED:
        return "mercadopago_not_enabled"
    configured = (
        settings.MERCADOPAGO_CLIENT_ID
        and settings.MERCADOPAGO_CLIENT_SECRET
        and settings.MERCADOPAGO_OAUTH_REDIRECT_URI
        and settings.OAUTH_STATE_SECRET
    )
    if not configured:
        return "mercadopago_not_configured"
    # app_secret mode refuses every unsigned webhook: with no application secret no payment
    # could ever be confirmed, so no clinic may connect
    if signature_mode(settings) == "app_secret" and not settings.MERCADOPAGO_WEBHOOK_SECRET:
        return "mercadopago_not_configured"
    return None
