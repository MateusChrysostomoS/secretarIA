"""Shared FastAPI dependencies for the doctor hub.

`get_current_tenant` is the single authentication gate for every existing hub endpoint.
It turns an `Authorization: Bearer <token>` header into a Tenant row, delegating token
validation to core.subscription (which calls brain-api). It does NOT look at the caller's
role, and it must keep not doing so: old hub tokens (no role claim) stay valid everywhere
that uses it.

TASK-020 adds the ROLE gates, for the few actions only a clinic manager may take (the Pix
key, payment settings) or only clinical staff may take (resolving attention items):

  * `require_clinic_manager`   — `manager`, or a `doctor` flagged `is_owner`/`is_manager`.
  * `require_clinic_clinician` — `manager` or `doctor`; never a `secretary`.
  * `require_clinic_manager_or_own_professional` — a manager (any professional of the clinic),
    or the `doctor` whose own account is linked to the path's `{professional_id}` (only that
    one). Decided from the path id BEFORE the 404 lookup, so a non-manager cannot probe ids.

Both return the `Tenant` exactly like `get_current_tenant`, so a route adopts a gate by
swapping one `Depends`. They FAIL CLOSED with a structured 403 detail:
`{"code": "role_claim_missing"}` when the token carries no well-formed role (an older
brain-api, a malformed value) and `{"code": "forbidden_role"}` when the role is known but
not allowed. Order of refusals: 401 (no/invalid/inactive token) -> 403 (role) -> 404
(tenant). The tenant always comes from the verified claim, never from the request.

For a route whose ONE handler serves callers of several roles and only some FIELDS are
manager-only (payment settings in the config PUT), take `claim: SubscriptionClaim =
Depends(get_hub_claim)` next to `get_current_tenant` and call `ensure_clinic_manager(claim)`
inside the handler when such a field is present. Hub checks bypass the positive cache
so revoked staff access is refused immediately, as on main.

TASK-091 T4 closes the configuration routes by role, on top of `get_current_tenant` (whose
claim `get_staff_claim` reuses - one brain-api call per request):

  * `manager_only`        — writes of the CLINIC (catalog, units, clinic data, messages,
                            reminders, pix, post-consult, clinic insurance, clinic calendar);
  * `professional_writer` — writes of `/professionals/{professional_id}/...`: the manager or
                            the doctor himself (`ensure_clinic_manager_or_own_professional`);
  * `professional_reader` — reads of `/professionals/{professional_id}/...`: everyone as
                            before, except a self-only doctor (`is_self_only_doctor`: `doctor`
                            without `is_owner`/`is_manager`), who reads only himself.

They are route dependencies, so the refusal comes before the body is validated or read.
"""

from collections.abc import Callable
from dataclasses import replace
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.database import get_session
from secretaria.core.hub_roles import (
    ROLE_DOCTOR,
    ROLE_SECRETARY,
    is_clinic_clinician,
    is_clinic_config_editor,
    is_clinic_manager,
)
from secretaria.core.logging import get_logger
from secretaria.core.subscription import SubscriptionClaim, verify_subscription_token
from secretaria.models import Professional, Tenant
from secretaria.services.agenda_visibility import AgendaViewer, viewer_from_claim

logger = get_logger(__name__)

# Machine-readable 403 codes; the console (Brain-Message-Frontend, TASK F4) translates them.
ROLE_CLAIM_MISSING = "role_claim_missing"
FORBIDDEN_ROLE = "forbidden_role"

_MISSING_ROLE_MESSAGE = "Sua sessão não informa o seu papel na clínica. Entre novamente."
_MANAGER_ONLY_MESSAGE = "Somente o gestor da clínica pode fazer isto."
_CLINICIAN_ONLY_MESSAGE = "Somente médicos e gestores da clínica podem fazer isto."
_CONFIG_EDITOR_MESSAGE = "Somente o gestor ou a secretária da clínica podem fazer isto."
_MANAGER_OR_SELF_MESSAGE = "Somente o gestor da clínica ou o próprio profissional pode fazer isto."


def _bearer_token(authorization: str | None) -> str | None:
    """Extract the token from an Authorization header, tolerating a missing
    'Bearer ' prefix (handy for local curl/testing)."""
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return authorization.strip()


async def _resolve_tenant(session: AsyncSession, tenant_id) -> Tenant | None:
    """Load the claimed tenant, or the only tenant when the claim has no id.

    A real brain-api claim always carries a concrete tenant_id, so the
    single-tenant fallback below is dead in practice today; it stays as a
    defensive fallback rather than a relied-upon code path.
    """
    if tenant_id is not None:
        return await session.get(Tenant, tenant_id)
    rows = (await session.scalars(select(Tenant).limit(2))).all()
    return rows[0] if len(rows) == 1 else None


async def get_hub_claim(authorization: str | None = Header(default=None)) -> SubscriptionClaim:
    """Authenticate the request and return the verified claim (no role judgement).

    401 for a missing/invalid/inactive token — the same refusals `get_current_tenant` gives.
    """
    token = _bearer_token(authorization)
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")

    claim = await verify_subscription_token(token, fresh=True)
    if claim is None or not claim.active:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or inactive subscription token")
    return claim


async def _tenant_for_claim(session: AsyncSession, claim: SubscriptionClaim) -> Tenant:
    tenant = await _resolve_tenant(session, claim.tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No tenant resolved for this subscription")
    return tenant


async def get_current_tenant(
    request: Request,
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Tenant:
    """Authenticate the request and return the caller's Tenant row.

    401 for a missing/invalid/inactive token, 404 when the token is valid but
    no tenant can be resolved. Role-blind by design (see the module docstring).
    """
    claim = await get_hub_claim(authorization)
    tenant = await _tenant_for_claim(session, claim)
    request.state.staff_subscription_claim = claim
    return tenant


def _refuse(code: str, message: str, claim: SubscriptionClaim) -> HTTPException:
    # Only the code, the role string and the tenant id: never the token, never PII.
    logger.warning("hub_role_refused", code=code, role=claim.role, tenant_id=str(claim.tenant_id))
    return HTTPException(status.HTTP_403_FORBIDDEN, detail={"code": code, "message": message})


def _enforce(
    claim: SubscriptionClaim, allowed: Callable[[SubscriptionClaim], bool], message: str
) -> None:
    if claim.role is None:
        raise _refuse(ROLE_CLAIM_MISSING, _MISSING_ROLE_MESSAGE, claim)
    if not allowed(claim):
        raise _refuse(FORBIDDEN_ROLE, message, claim)


def _is_manager(claim: SubscriptionClaim) -> bool:
    return is_clinic_manager(claim.role, claim.is_owner, claim.is_manager)


def _is_clinician(claim: SubscriptionClaim) -> bool:
    return is_clinic_clinician(claim.role)


def _is_config_editor(claim: SubscriptionClaim) -> bool:
    return is_clinic_config_editor(claim.role, claim.is_owner, claim.is_manager)


def ensure_clinic_manager(claim: SubscriptionClaim) -> None:
    """Raise the 403 `require_clinic_manager` would raise; no-op for a manager."""
    _enforce(claim, _is_manager, _MANAGER_ONLY_MESSAGE)


def ensure_clinic_config_editor(claim: SubscriptionClaim) -> None:
    """Raise the 403 `require_clinic_config_editor` would raise; no-op for manager or secretary."""
    _enforce(claim, _is_config_editor, _CONFIG_EDITOR_MESSAGE)


def ensure_clinic_clinician(claim: SubscriptionClaim) -> None:
    """Raise the 403 `require_clinic_clinician` would raise; no-op for a manager or doctor."""
    _enforce(claim, _is_clinician, _CLINICIAN_ONLY_MESSAGE)


def ensure_clinic_manager_or_own_professional(
    claim: SubscriptionClaim, professional_id: UUID | None
) -> None:
    """Raise a 403 unless the caller is a clinic manager or the doctor `professional_id` themself.

    For a route that edits ONE professional's own arrangement (their units): the manager may edit
    any professional of the clinic, a `doctor` only the Professional row their account is linked
    to (`claim.professional_id`, from brain-api). The `secretary` edits any professional of her
    clinic like the manager (TASK-123; the tenant always comes from the claim, so "her clinic" is
    enforced by the route's own lookup). A token without a well-formed role fails closed with
    `role_claim_missing`.
    """
    if claim.role is None:
        raise _refuse(ROLE_CLAIM_MISSING, _MISSING_ROLE_MESSAGE, claim)
    if _is_manager(claim) or claim.role == ROLE_SECRETARY:
        return
    # Fail closed: a doctor with no linked professional (None) matches nothing, not even an
    # unparseable path id the caller turned into None.
    if (
        claim.role == ROLE_DOCTOR
        and claim.professional_id is not None
        and professional_id is not None
        and claim.professional_id == professional_id
    ):
        return
    raise _refuse(FORBIDDEN_ROLE, _MANAGER_OR_SELF_MESSAGE, claim)


def path_professional_uuid(raw: str) -> UUID | None:
    """The path's professional id as a UUID, or None when malformed (never equals a claim)."""
    try:
        return UUID(str(raw))
    except ValueError:
        return None


def is_self_only_doctor(claim: SubscriptionClaim) -> bool:
    """TASK-091 T4: a `doctor` who is not the clinic's manager (no `is_owner`/`is_manager`).

    Such a doctor reads and writes only the Professional row his account is linked to
    (`claim.professional_id`) and reads - never writes - the clinic's own settings.
    """
    return claim.role == ROLE_DOCTOR and not _is_manager(claim)


def ensure_may_set_calendar_id(claim: SubscriptionClaim, data: dict) -> None:
    """403 `forbidden_role` when a non-manager sends `google_calendar_id` (TASK-091 review M1).

    The Portal never sends it: the system writes it (the secondary calendar it creates in
    shared_account mode). Accepting it from a doctor would let him point his agenda at a
    colleague's calendar - which the clinic's token in shared_account mode would then read and
    write. Only the clinic manager may still set it by hand.
    """
    if "google_calendar_id" in data:
        _enforce(claim, _is_manager, _MANAGER_ONLY_MESSAGE)


def _as_uuid(value: object) -> UUID | None:
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except ValueError:
        return None


async def require_clinic_manager_or_own_professional(
    professional_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Tenant:
    """A clinic manager or secretary, or the doctor whose account is linked to the path's
    `{professional_id}`.

    Same refusal order as `require_clinic_manager`: 401 -> 403 (role, decided from the path id,
    no database read) -> 404 (tenant; the route then 404s an unknown/foreign professional). A
    manager with a malformed id passes here and gets the route's 404. Stores the claim on
    `request.state` like `get_current_tenant`.
    """
    claim = await get_hub_claim(authorization)
    target = path_professional_uuid(professional_id)
    if target is None:
        ensure_clinic_config_editor(claim)
    else:
        ensure_clinic_manager_or_own_professional(claim, target)
    request.state.staff_subscription_claim = claim
    return await _tenant_for_claim(session, claim)


def ensure_can_read_professional(claim: SubscriptionClaim, professional_id: object) -> None:
    """403 `forbidden_role` when a self-only doctor reads a professional other than himself.

    Everyone else reads as before (the desk needs every doctor's units to book). A malformed id
    is "not his own" for the self-only doctor, and the route's own 404 for everyone else.
    """
    if is_self_only_doctor(claim) and (
        claim.professional_id is None or _as_uuid(professional_id) != claim.professional_id
    ):
        raise _refuse(FORBIDDEN_ROLE, _MANAGER_OR_SELF_MESSAGE, claim)


async def get_staff_claim(
    request: Request, tenant: Tenant = Depends(get_current_tenant)
) -> SubscriptionClaim:
    """The verified claim of THIS request (the one `get_current_tenant` just checked).

    Reuses the introspection `get_current_tenant` stored, so a gated route costs no second call
    to brain-api. Fails CLOSED: no stored claim is a 401, never "allowed".
    """
    claim = getattr(request.state, "staff_subscription_claim", None)
    if claim is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or inactive subscription token")
    return claim


async def manager_only(claim: SubscriptionClaim = Depends(get_staff_claim)) -> None:
    """Route dependency: a write of the CLINIC (catalog, units, clinic data, messages, reminders,
    pix, post-consult, clinic insurance) - only the clinic manager. Runs before the body is read."""
    ensure_clinic_manager(claim)


async def config_editor_only(claim: SubscriptionClaim = Depends(get_staff_claim)) -> None:
    """Route dependency: a write of the clinic's CONFIGURATION (catalog, units, clinic data,
    messages, reminders, post-consult, clinic insurance, clinic Google, "Ensinar a secretária") -
    the clinic manager or the secretary (TASK-123). Payments are never behind this gate."""
    ensure_clinic_config_editor(claim)


async def professional_reader(
    professional_id: str, claim: SubscriptionClaim = Depends(get_staff_claim)
) -> None:
    """Route dependency for a READ of `/professionals/{professional_id}/...`."""
    ensure_can_read_professional(claim, professional_id)


async def professional_writer(
    professional_id: str, claim: SubscriptionClaim = Depends(get_staff_claim)
) -> None:
    """Route dependency for a WRITE of `/professionals/{professional_id}/...`: the manager or the
    secretary (any professional of the clinic), or the doctor himself. Runs before the body is
    read, so a refused caller learns nothing about it."""
    ensure_clinic_manager_or_own_professional(claim, _as_uuid(professional_id))


async def require_clinic_manager(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Tenant:
    """Only a clinic manager: `manager`, or a `doctor` flagged `is_owner`/`is_manager`."""
    claim = await get_hub_claim(authorization)
    ensure_clinic_manager(claim)
    return await _tenant_for_claim(session, claim)


async def require_clinic_config_editor(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Tenant:
    """The clinic manager or the secretary (TASK-123): writes of the clinic's configuration."""
    claim = await get_hub_claim(authorization)
    ensure_clinic_config_editor(claim)
    return await _tenant_for_claim(session, claim)


async def require_clinic_clinician(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Tenant:
    """Clinical staff or the manager: `manager` or `doctor`; never a `secretary`."""
    claim = await get_hub_claim(authorization)
    ensure_clinic_clinician(claim)
    return await _tenant_for_claim(session, claim)


async def get_agenda_viewer(
    request: Request,
    authorization: str | None = Header(default=None),
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> AgendaViewer:
    """Who is looking at the agenda (TASK-044 R7, spec 2026-10-09 §5.A).

    Uses the fresh introspection from this request, without a second remote call.
    No positive cache from another request can prolong revoked access.
    Fails closed: no live claim for THIS clinic is 401.
    The linked professional must be a Professional row of this clinic - any other id is
    dropped, and an "own" viewer without a professional then reaches no appointment.
    """
    claim = getattr(request.state, "staff_subscription_claim", None)
    if claim is None:
        token = _bearer_token(authorization)
        claim = await verify_subscription_token(token, fresh=True) if token else None
    if claim is None or not claim.active or claim.tenant_id != tenant.id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or inactive subscription token")
    viewer = viewer_from_claim(claim.agenda_scope, claim.professional_id)
    if viewer.professional_id is not None:
        owned = await session.scalar(
            select(Professional.id).where(
                Professional.id == viewer.professional_id,
                Professional.tenant_id == tenant.id,
            )
        )
        if owned is None:
            viewer = replace(viewer, professional_id=None)
    return viewer
