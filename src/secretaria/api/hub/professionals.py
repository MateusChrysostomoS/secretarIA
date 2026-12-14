"""Doctor hub — professionals CRUD (multi_professional addon).

Roles (TASK-091 T4): creating a professional, turning one on/off (`is_active`) and the
bulk calendar setup are the clinic manager's; the per-professional writes (PATCH name /
calendar id, PUT config incl. own price/duration per unit, POST calendar) are the
manager's or the doctor's own; a doctor who is not the manager lists only himself.

GET   /tenants/me/professionals        - list (always allowed, even when the
                                          addon is disabled — a tenant that lost
                                          the addon can still see what it had).
                                          Rows include onboarding completeness
                                          (contract v1 §10 item E).
POST  /tenants/me/professionals        - create.
PATCH /tenants/me/professionals/{id}   - update (name, google_calendar_id, is_active).
PUT   /tenants/me/professionals/{id}/config
                                        - per-professional config (business_hours,
                                          appointment_types, specialty, about,
                                          context_doctor_message, google_calendar_id).

NO professional email is written or returned by any route here. That address
belongs to brain-api (`users.email`, written by the invite flow) and is read per
use through services/brain_professionals.py — the alert worker asks for it
rather than holding a copy that would drift. A screen that wants to display it
reads brain-api's `linked_user_email` from `GET /doctor/professionals`.
POST  /tenants/me/professionals/calendars
                                        - shared_account mode: the same thing for
                                          EVERY active professional that has no
                                          calendar yet, in ONE request. What the hub
                                          calls right after a save that switches the
                                          tenant to shared_account, so "Conta unica"
                                          actually produces one internal agenda per
                                          doctor instead of leaving one button per
                                          doctor to find and press. Idempotent;
                                          answers 200 with a per-row report.
POST  /tenants/me/professionals/{id}/calendar
                                        - shared_account mode only (contract in
                                          docs/CHECKPOINT_google_calendar_modes.md):
                                          idempotently create a secondary Google
                                          Calendar for this professional under the
                                          clinic's connected account and persist its
                                          id onto google_calendar_id. Never gated by
                                          entitlements (core platform wiring, not an
                                          addon) — 422 `clinic_calendar_not_connected`
                                          when the clinic has no Calendar connected,
                                          409 `google_reconnect_required` when the
                                          stored clinic token predates the
                                          `calendar.app.created` scope, or Google
                                          has expired or revoked it.

Entitlement + limit enforcement (brain-api is the source of truth, fetched
fresh — `redis=None` — since this path is not hot):
  - Addon disabled -> creating, or activating (is_active: false -> true), a
    professional is rejected with 403 {"detail": "multi_professional_not_entitled"}.
  - Creating/activating an ACTIVE professional beyond `limits["professionals"]`
    is rejected with 409 {"detail": "professional_limit_reached"}.
  - A failed entitlement fetch (None) fails CLOSED: 503, never silently allowed.
  - Renaming, changing the calendar id, DEACTIVATING, or saving the `/config`
    body never touch entitlements/limits at all — those are always allowed
    regardless of addon state, so a downgraded tenant can still tidy up its
    existing rows (same "config save is never gated" principle as the
    tenant-level PUT /tenants/me/config — see api/hub/config.py).
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.hub.deps import (
    config_editor_only,
    ensure_clinic_config_editor,
    ensure_may_set_calendar_id,
    get_current_tenant,
    get_staff_claim,
    is_self_only_doctor,
    professional_writer,
)
from secretaria.core.catalog_limits import CatalogLimitExceeded
from secretaria.core.database import get_session
from secretaria.core.logging import get_logger
from secretaria.core.subscription import SubscriptionClaim
from secretaria.models import Tenant
from secretaria.models.professional import Professional
from secretaria.schemas.professional import (
    ProfessionalCalendarBulkItem,
    ProfessionalCalendarBulkResult,
    ProfessionalCalendarConnect,
    ProfessionalConfigUpdate,
    ProfessionalCreate,
    ProfessionalListItem,
    ProfessionalRead,
    ProfessionalUpdate,
)
from secretaria.services import hub_configuration as hubcfg, provisioning
from secretaria.services.calendar import (
    CalendarUnavailableError,
    GoogleScopeInsufficientError,
    GoogleTokenRevokedError,
)
from secretaria.services.entitlements_client import get_entitlements
from secretaria.services.payments import price_change
from secretaria.services.professional_calendar_setup import prepare_shared_professional_calendar
from secretaria.services.professional_capacity import (
    ProfessionalCapacityError,
    require_professional_capacity,
)
from secretaria.services.tenant_config import (
    ClinicCalendarNotConnectedError,
    ensure_professional_secondary_calendar,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/tenants/me/professionals", tags=["hub-professionals"])

ADDON_KEY = "multi_professional"
LIMIT_KEY = "professionals"

# The two reasons a clinic's Google account can no longer create agendas. Both
# answer with the SAME code, `google_reconnect_required`, because the fix is the
# same — reconnect the clinic's account — and the hub already branches on that
# code; only the pt-BR sentence says which of the two happened.
_RECONNECT_SCOPE_MESSAGE = (
    "A conexão da clínica com o Google Calendar não tem mais a "
    "permissão necessária para criar agendas. Reconecte a conta "
    "Google da clínica para continuar."
)
_RECONNECT_REVOKED_MESSAGE = (
    "O Google não aceita mais a conexão da clínica: o acesso expirou ou foi "
    "revogado. Reconecte a conta Google da clínica para continuar."
)


def _reconnect_required(message: str) -> HTTPException:
    """409 `google_reconnect_required`: the clinic must reconnect its Google account."""
    return HTTPException(
        status.HTTP_409_CONFLICT,
        detail={"code": "google_reconnect_required", "message": message},
    )


def _read_model(professional: Professional) -> ProfessionalRead:
    return ProfessionalRead(
        id=str(professional.id),
        name=professional.name,
        google_calendar_id=professional.google_calendar_id,
        is_active=professional.is_active,
        created_at=professional.created_at,
    )


# Both thin wrappers below delegate to services/hub_configuration.py, which is
# also what PUT /tenants/me/configuration uses. Sharing the implementation is
# the point: the transactional endpoint and these legacy ones must agree on
# what a professional row looks like and on who is allowed to reach it.


async def _list_item(
    session: AsyncSession, professional: Professional, tenant: Tenant
) -> ProfessionalListItem:
    return await hubcfg.professional_list_item(session, professional, tenant)


async def _get_professional(
    session: AsyncSession, tenant: Tenant, professional_id: str
) -> Professional:
    try:
        return await hubcfg.resolve_professional(session, tenant, professional_id)
    except hubcfg.ProfessionalNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Professional not found") from None


async def _check_calendar_id_free(
    session: AsyncSession, tenant: Tenant, professional: Professional, data: dict
) -> None:
    """409 `calendar_in_use` (TASK-091 review M1), before any mutation."""
    try:
        await hubcfg.check_calendar_id_free(session, tenant, professional, data)
    except hubcfg.CalendarIdInUse as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.detail()) from None


async def _count_active(session: AsyncSession, tenant_id: UUID) -> int:
    result = await session.scalar(
        select(func.count())
        .select_from(Professional)
        .where(Professional.tenant_id == tenant_id, Professional.is_active.is_(True))
    )
    return int(result or 0)


async def _require_entitled_within_limit(session: AsyncSession, tenant: Tenant) -> None:
    """Gate an activate/create-active mutation. Raises HTTPException on failure.

    Fetches entitlements fresh (redis=None — this path is not hot). None
    (fetch failure) fails CLOSED: 503, never treated as "allowed".
    """
    try:
        await require_professional_capacity(session, tenant, get_entitlements)
    except ProfessionalCapacityError as exc:
        raise HTTPException(exc.status, exc.code) from None


@router.get("", response_model=list[ProfessionalListItem])
async def list_professionals(
    tenant: Tenant = Depends(get_current_tenant),
    claim: SubscriptionClaim = Depends(get_staff_claim),
    session: AsyncSession = Depends(get_session),
) -> list[ProfessionalListItem]:
    query = select(Professional).where(Professional.tenant_id == tenant.id)
    if is_self_only_doctor(claim):
        # TASK-091 T4: a doctor who is not the manager sees only himself (no linked row = none).
        if claim.professional_id is None:
            return []
        query = query.where(Professional.id == claim.professional_id)
    rows = await session.scalars(query.order_by(Professional.name))
    return [await _list_item(session, p, tenant) for p in rows]


@router.post(
    "",
    response_model=ProfessionalRead,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(config_editor_only)],
)
async def create_professional(
    body: ProfessionalCreate,
    tenant: Tenant = Depends(get_current_tenant),
    claim: SubscriptionClaim = Depends(get_staff_claim),
    session: AsyncSession = Depends(get_session),
) -> ProfessionalRead:
    # TASK-123 review C2: creating opened to the secretary, so the calendar binding gets the same
    # two checks as the updates - only the manager names a calendar by hand, and never one that
    # another professional of the clinic already uses. A blank value binds nothing.
    calendar = (
        {"google_calendar_id": body.google_calendar_id}
        if (body.google_calendar_id or "").strip()
        else {}
    )
    ensure_may_set_calendar_id(claim, calendar)
    professional_id = uuid4()
    await _check_calendar_id_free(
        session, tenant, Professional(id=professional_id, tenant_id=tenant.id), calendar
    )
    if body.is_active:
        await _require_entitled_within_limit(session, tenant)

    professional = Professional(
        id=professional_id,
        tenant_id=tenant.id,
        name=body.name,
        google_calendar_id=body.google_calendar_id,
        is_active=body.is_active,
        # TASK-091: the same starting point as the invite (nothing inherited when the clinic
        # already has professionals).
        **await provisioning.new_professional_fields(session, tenant.id),
    )
    session.add(professional)
    await session.commit()
    await session.refresh(professional)
    logger.info(
        "hub_professional_created", tenant_id=str(tenant.id), professional_id=str(professional.id)
    )

    await prepare_shared_professional_calendar(session, tenant, professional)
    return _read_model(professional)


@router.patch(
    "/{professional_id}",
    response_model=ProfessionalRead,
    dependencies=[Depends(professional_writer)],
)
async def update_professional(
    professional_id: str,
    body: ProfessionalUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    claim: SubscriptionClaim = Depends(get_staff_claim),
    session: AsyncSession = Depends(get_session),
) -> ProfessionalRead:
    data = body.model_dump(exclude_unset=True)
    if "is_active" in data:
        # TASK-091 T4: turning a professional on or off spends/frees a seat of the clinic's plan -
        # the manager's or the secretary's call (TASK-123), never the doctor's.
        ensure_clinic_config_editor(claim)
    ensure_may_set_calendar_id(claim, data)
    professional = await _get_professional(session, tenant, professional_id)
    await _check_calendar_id_free(session, tenant, professional, data)

    activating = data.get("is_active") is True and not professional.is_active
    if activating:
        await _require_entitled_within_limit(session, tenant)

    if "name" in data:
        professional.name = data["name"]
    if "google_calendar_id" in data:
        professional.google_calendar_id = data["google_calendar_id"]
    if "is_active" in data:
        professional.is_active = data["is_active"]

    await session.commit()
    await session.refresh(professional)
    logger.info(
        "hub_professional_updated", tenant_id=str(tenant.id), professional_id=str(professional.id)
    )
    if data.get("is_active") is True:
        await prepare_shared_professional_calendar(session, tenant, professional)
    return _read_model(professional)


@router.put(
    "/{professional_id}/config",
    response_model=ProfessionalListItem,
    dependencies=[Depends(professional_writer)],
)
async def update_professional_config(
    professional_id: str,
    body: ProfessionalConfigUpdate,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    claim: SubscriptionClaim = Depends(get_staff_claim),
    session: AsyncSession = Depends(get_session),
) -> ProfessionalListItem:
    """Per-professional config save — NEVER gated by entitlements/limits/activation
    (contract v1 §10 item E, same "config save is always allowed" principle as
    the tenant-level PUT /tenants/me/config).

    LEGACY single-scope save. A screen that edits the tenant and a professional
    together should use PUT /tenants/me/configuration instead, which commits
    both in one transaction rather than leaving a half-saved state behind when
    the second request fails.

    `business_hours` / `appointment_types` are three-state: absent leaves them
    alone, explicit `null` goes back to inheriting the clinic's legacy column,
    and `{}` / `[]` writes an empty OWN override that inherits nothing (see
    ProfessionalConfigUpdate).
    """
    data = body.model_dump(exclude_unset=True)
    ensure_may_set_calendar_id(claim, data)
    professional = await _get_professional(session, tenant, professional_id)
    await _check_calendar_id_free(session, tenant, professional, data)

    try:
        await hubcfg.check_appointment_type_service_ids(session, tenant, data)
    except hubcfg.UnknownServiceIds as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "unknown_service_ids",
                "message": (
                    "Um ou mais serviços selecionados não existem mais no catálogo "
                    "da clínica. Recarregue a página e escolha de novo."
                ),
                "service_ids": exc.service_ids,
            },
        ) from None

    try:
        hubcfg.check_service_limits(tenant, None, professional, data)
    except CatalogLimitExceeded as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail()) from None

    try:
        await hubcfg.check_unit_terms(session, tenant, professional, data)
    except hubcfg.UnitTermsInvalid as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail()) from None

    hubcfg.apply_professional_config(professional, data)
    await hubcfg.apply_unit_terms(session, tenant, professional, data)

    await session.commit()
    await session.refresh(professional)
    logger.info(
        "hub_professional_config_updated",
        tenant_id=str(tenant.id),
        professional_id=str(professional.id),
        fields=sorted(data.keys()),
        # Categorical: which side each field now resolves from, AFTER the save.
        # Makes "this save turned inheritance into an empty override" legible
        # without logging a single hour or service name.
        **hubcfg.config_source_fields(professional),
    )
    # TASK-085 R (D-R14): a new service list may change a price (the per-unit exceptions ride in
    # it) - after the commit, schedule the price sweep of a clinic with sinal. Never raises.
    if "appointment_types" in data and tenant.pix_deposit_enabled:
        await price_change.enqueue_sweep(
            getattr(request.app.state, "arq_pool", None), tenant.id, changed_at=datetime.now(UTC)
        )
    return await _list_item(session, professional, tenant)


@router.post(
    "/calendars",
    response_model=ProfessionalCalendarBulkResult,
    dependencies=[Depends(config_editor_only)],
)
async def create_professional_calendars(
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> ProfessionalCalendarBulkResult:
    """shared_account mode: give EVERY active professional a dedicated calendar.

    The per-professional POST below is the same operation for one row. This one
    exists because switching a clinic to `shared_account` is a single decision
    about the WHOLE clinic, and until now the only way to act on it was to find
    and press one button per doctor — so a clinic that flipped the mode and
    saved got nothing at all, which reads as the feature being broken rather
    than as it being unfinished.

    Idempotent for the same reason the singular one is: a professional that
    already has a `google_calendar_id` is counted under `already` and never
    sent to Google twice. Re-running after a partial failure retries only what
    failed.

    Two conditions are properties of the CLINIC, not of any one professional,
    so they fail the whole request rather than every row in turn:

      - no clinic Google account connected -> 422 `clinic_calendar_not_connected`,
        and nothing was created (that check runs before the first Google call).
      - the stored clinic token predates the `calendar.app.created` scope, or
        Google has expired/revoked it -> 409 `google_reconnect_required`, but
        only AFTER committing whatever already succeeded: those calendars
        exist inside Google, and dropping their ids here would orphan them.

    Anything else that goes wrong for ONE professional (a Google outage
    mid-run) is reported on that row and the run continues. Hence 200 with a
    per-row report rather than a single status: the successes are already
    committed, and the clinic has to be able to see which doctors still need
    one.

    NOT gated on the tenant actually being in `shared_account` mode. The hub
    calls this right after the save that sets the mode, and refusing based on a
    value the same client just wrote is a race with no upside; a secondary
    calendar is inert in `per_professional` mode anyway, since the routing rule
    is what decides whether `google_calendar_id` is ever paired with the
    clinic's credentials.
    """
    professionals = list(
        await session.scalars(
            select(Professional)
            .where(Professional.tenant_id == tenant.id, Professional.is_active.is_(True))
            .order_by(Professional.created_at)
        )
    )

    items: list[ProfessionalCalendarBulkItem] = []
    created = already = failed = 0

    for professional in professionals:
        try:
            result = await ensure_professional_secondary_calendar(session, tenant, professional)
        except ClinicCalendarNotConnectedError:
            await session.rollback()
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "clinic_calendar_not_connected",
                    "message": (
                        "A clínica ainda não conectou uma conta do Google Calendar. "
                        "Conecte a agenda da clínica antes de criar agendas por profissional."
                    ),
                },
            ) from None
        except GoogleScopeInsufficientError:
            await session.commit()
            raise _reconnect_required(_RECONNECT_SCOPE_MESSAGE) from None
        except GoogleTokenRevokedError:
            # A property of the CLINIC's token, like the scope refusal: every
            # remaining row would fail the same way. Before this branch a dead
            # token fell into the per-row handler below and failed each doctor
            # as "calendar_unavailable" — a transient-sounding code, and a save
            # toast telling a clinic whose retry could never work to try again.
            await session.commit()
            raise _reconnect_required(_RECONNECT_REVOKED_MESSAGE) from None
        except Exception as exc:
            # Per-professional failure: keep going and report the row. `error`
            # is a CODE, never the exception text — a Google error body can
            # carry the clinic's own account details.
            failed += 1
            code = (
                "calendar_unavailable"
                if isinstance(exc, CalendarUnavailableError)
                else "unexpected_error"
            )
            logger.warning(
                "hub_professional_bulk_calendar_failed",
                tenant_id=str(tenant.id),
                professional_id=str(professional.id),
                code=code,
            )
            items.append(
                ProfessionalCalendarBulkItem(
                    professional_id=str(professional.id),
                    name=professional.name,
                    google_calendar_id=professional.google_calendar_id,
                    created=False,
                    error=code,
                )
            )
            continue

        if result.created:
            created += 1
        else:
            already += 1
        items.append(
            ProfessionalCalendarBulkItem(
                professional_id=str(result.professional_id),
                name=professional.name,
                google_calendar_id=result.google_calendar_id,
                created=result.created,
            )
        )

    await session.commit()
    logger.info(
        "hub_professional_calendars_ensured",
        tenant_id=str(tenant.id),
        created=created,
        already=already,
        failed=failed,
    )
    return ProfessionalCalendarBulkResult(
        created=created, already=already, failed=failed, items=items
    )


@router.post(
    "/{professional_id}/calendar",
    response_model=ProfessionalCalendarConnect,
    dependencies=[Depends(professional_writer)],
)
async def create_professional_calendar(
    professional_id: str,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> ProfessionalCalendarConnect:
    """shared_account mode: idempotently create this professional's secondary
    Google Calendar under the clinic's connected account (item 3 of
    docs/CHECKPOINT_google_calendar_modes.md).

    Never gated by entitlements/limits — same "config save is always
    allowed" principle as `update_professional_config` above (this is core
    platform wiring, not an addon). Ownership is enforced by `_get_professional`
    (404 for an unknown id or one belonging to another tenant), exactly like
    every other professional-scoped hub endpoint.
    """
    professional = await _get_professional(session, tenant, professional_id)
    try:
        result = await ensure_professional_secondary_calendar(session, tenant, professional)
    except ClinicCalendarNotConnectedError:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "clinic_calendar_not_connected",
                "message": (
                    "A clínica ainda não conectou uma conta do Google Calendar. "
                    "Conecte a agenda da clínica antes de criar agendas por profissional."
                ),
            },
        ) from None
    except GoogleScopeInsufficientError:
        raise _reconnect_required(_RECONNECT_SCOPE_MESSAGE) from None
    except GoogleTokenRevokedError:
        raise _reconnect_required(_RECONNECT_REVOKED_MESSAGE) from None

    await session.commit()
    logger.info(
        "hub_professional_secondary_calendar_ensured",
        tenant_id=str(tenant.id),
        professional_id=str(professional.id),
        created=result.created,
    )
    return ProfessionalCalendarConnect(
        professional_id=str(result.professional_id),
        google_calendar_id=result.google_calendar_id,
        created=result.created,
    )
