"""Subscription-token verification — the doctor-hub auth seam.

============================ READ THIS BEFORE EDITING ============================

`verify_subscription_token` turns an opaque bearer token from the doctor hub into
a `SubscriptionClaim` by asking brain-api (the identity + billing authority) to
verify it. brain-api owns the token's signature/expiry AND the tenant's plan
entitlement (active/trialing + `secretaria_enabled`); we never re-derive either
locally.

Contract (brain-api, already implemented, do not change): POST
{BRAIN_API_BASE_URL}/internal/secretaria/hub-token/verify, header
X-Internal-Api-Key: <INTERNAL_API_KEY>, body {"token": "<token>"}. 200 response:
{"active": bool, "tenant_id": "<uuid>" | null, ...}. "active" is the LIVE answer —
token validity AND entitlement, in one call. Since TASK-020 the body may also carry the
acting user's `role` (str), `is_owner` and `is_manager` (bool); they are OPTIONAL — an
older brain-api omits them and the claim then has `role=None` (the role gates in
api/hub/deps.py fail closed on that). Since TASK-044 it may also carry
"professional_id": "<uuid>" | null and "agenda_scope": "clinic" | "own" (older replies
may omit the new keys).

Everything here FAILS CLOSED: any ambiguity (unconfigured settings, network
error, timeout, bad response) returns None, which the caller (api/hub/deps.py)
turns into a 401. A short-lived in-process cache remembers POSITIVE results
only, so a revoked/canceled subscription re-locks within
SUBSCRIPTION_CACHE_TTL_SECONDS without us re-hitting brain-api on every request.

*** THIS FUNCTION IS THE ONLY PLACE THAT NEEDS TO CHANGE. *** Every hub endpoint
depends on api/hub/deps.py:get_current_tenant, which depends on this function.
Nothing else in the codebase reads the token directly.

The token itself is NEVER logged — only its sha256 hash (for the cache key) or
nothing at all.

=================================================================================
"""

import hashlib
import time
from dataclasses import dataclass
from uuid import UUID

import httpx

from secretaria.config import get_settings
from secretaria.core.logging import get_logger

logger = get_logger(__name__)

# In-process cache of POSITIVE verification results: sha256(token).hexdigest()
# -> (monotonic expiry, claim). Never caches negative/refused results — a
# refusal always re-checks brain-api next time. Bounded below to avoid
# unbounded growth if it's never restarted.
_cache: dict[str, tuple[float, "SubscriptionClaim"]] = {}
_CACHE_MAX_SIZE = 512

# TASK-044 R7 (spec 2026-10-09 §5.A): brain-api's answer to "whose appointments may this
# hub session see". Any other value reads as None ("not said") - the fail-closed rule for
# that case lives in services/agenda_visibility.py::viewer_from_claim.
AGENDA_SCOPE_CLINIC = "clinic"
AGENDA_SCOPE_OWN = "own"
_AGENDA_SCOPES = frozenset({AGENDA_SCOPE_CLINIC, AGENDA_SCOPE_OWN})


@dataclass(frozen=True)
class SubscriptionClaim:
    """The result of validating a subscription token against brain-api.

    tenant_id: which tenant the token authorises. A real (non-None) claim
        always carries a concrete tenant_id.
    active:    whether the subscription is currently active/trialing AND
        secretaria_enabled, as reported by brain-api.
    role:      the acting user's role as brain-api reported it (`manager`, `doctor`,
        `secretary`, ...), or None when the body carried no well-formed role (an older
        brain-api, or a malformed value). None NEVER grants anything: the role gates
        (api/hub/deps.py) refuse it with `role_claim_missing`.
    is_owner / is_manager: the acting user's flags; only a real boolean True counts,
        everything else reads as False.
    """

    tenant_id: UUID | None
    active: bool
    role: str | None = None
    is_owner: bool = False
    is_manager: bool = False
    # TASK-044 R7: the acting user's secretarIA professional (brain-api `users.professional_id`)
    # and brain-api's agenda scope ("clinic" | "own" | None = not said). Defaulted so an
    # older brain-api answer still builds a claim.
    professional_id: UUID | None = None
    agenda_scope: str | None = None


_MAX_ROLE_LENGTH = 32


def _parse_role_claims(body: dict) -> tuple[str | None, bool, bool]:
    """Read `(role, is_owner, is_manager)` from the introspection body, defensively.

    A malformed value reads as absent/False — never an exception, never a guess: the role
    must be a non-empty string of at most 32 characters, the flags must be the boolean
    `True` itself (`"true"`, `1` and lists do not count). No case-folding or trimming.
    """
    raw_role = body.get("role")
    role = raw_role if isinstance(raw_role, str) and 0 < len(raw_role) <= _MAX_ROLE_LENGTH else None
    return role, body.get("is_owner") is True, body.get("is_manager") is True


def _cache_key(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _cache_get(key: str) -> "SubscriptionClaim | None":
    entry = _cache.get(key)
    if entry is None:
        return None
    expiry, claim = entry
    if time.monotonic() >= expiry:
        _cache.pop(key, None)
        return None
    return claim


def _cache_put(key: str, claim: "SubscriptionClaim", ttl_seconds: int) -> None:
    if ttl_seconds <= 0:
        return
    if len(_cache) > _CACHE_MAX_SIZE:
        # Simple, correct-enough bound: drop everything rather than evict
        # cleverly. A brief cache-cold spell is cheap; unbounded memory is not.
        _cache.clear()
    _cache[key] = (time.monotonic() + ttl_seconds, claim)


def _optional_uuid(raw: object) -> UUID | None:
    """A UUID from the answer, or None for anything absent or malformed (never raises)."""
    if not raw or not isinstance(raw, str):
        return None
    try:
        return UUID(raw)
    except ValueError:
        return None


async def verify_subscription_token(token: str, *, fresh: bool = False) -> SubscriptionClaim | None:
    """Validate a bearer token against brain-api and return its claim, or None.

    None means "treat as unauthenticated" — covers an empty token, missing
    config, a brain-api refusal (active=false), and any error talking to
    brain-api (fail closed).
    """
    if not token or not token.strip():
        return None

    settings = get_settings()
    if not settings.BRAIN_API_BASE_URL or not settings.INTERNAL_API_KEY:
        # No brain-api to ask -> the hub is effectively locked. Fail closed.
        logger.warning("subscription_verify_unconfigured")
        return None

    key = _cache_key(token)
    cached = None if fresh else _cache_get(key)
    if cached is not None:
        return cached

    try:
        async with httpx.AsyncClient(
            base_url=settings.BRAIN_API_BASE_URL,
            headers={"X-Internal-Api-Key": settings.INTERNAL_API_KEY},
            timeout=settings.BRAIN_API_TIMEOUT_SECONDS,
        ) as client:
            response = await client.post(
                "/internal/secretaria/hub-token/verify",
                json={"token": token},
            )
    except httpx.HTTPError as exc:
        logger.warning("subscription_verify_failed", reason="network_error", error=str(exc))
        return None

    if response.status_code != 200:
        logger.warning(
            "subscription_verify_failed",
            reason="non_200_status",
            status_code=response.status_code,
        )
        return None

    try:
        body = response.json()
    except ValueError as exc:
        logger.warning("subscription_verify_failed", reason="invalid_json", error=str(exc))
        return None

    if not isinstance(body, dict) or not body.get("active"):
        return None

    raw_tenant_id = body.get("tenant_id")
    if not raw_tenant_id:
        logger.warning("subscription_verify_failed", reason="active_without_tenant_id")
        return None

    try:
        tenant_id = UUID(raw_tenant_id)
    except (ValueError, AttributeError, TypeError):
        logger.warning("subscription_verify_failed", reason="bad_tenant_id")
        return None

    role, is_owner, is_manager = _parse_role_claims(body)
    raw_scope = body.get("agenda_scope")
    known_scope = isinstance(raw_scope, str) and raw_scope in _AGENDA_SCOPES
    agenda_scope = raw_scope if known_scope else AGENDA_SCOPE_OWN
    if raw_scope is not None and not known_scope:
        logger.warning("subscription_verify_unknown_agenda_scope")
    claim = SubscriptionClaim(
        tenant_id=tenant_id,
        active=True,
        role=role,
        is_owner=is_owner,
        is_manager=is_manager,
        professional_id=_optional_uuid(body.get("professional_id")),
        agenda_scope=agenda_scope,
    )
    _cache_put(key, claim, settings.SUBSCRIPTION_CACHE_TTL_SECONDS)
    return claim
