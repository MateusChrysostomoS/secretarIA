"""Doctor hub — tenant configuration endpoints (authenticated).

GET  /tenants/me/config        - current config (never includes secrets).
PUT  /tenants/me/config        - update non-sensitive config; enforces the
                                 activation rule (no going live without a
                                 connected Calendar). LEGACY: kept for
                                 compatibility during the rollout of the
                                 aggregate endpoint below.
PUT  /tenants/me/configuration - TRANSACTIONAL save of the tenant config AND
                                 (optionally) one professional's config, in a
                                 single commit.
PATCH /tenants/me/operating-channel - where the secretarIA serves the clinic's
                                 patients (TASK-084); manager only, 409 for a
                                 channel not released yet (WhatsApp today).

Roles (TASK-091 T4): everything here that WRITES the clinic - PUT /config, PATCH
/contact-email, the tenant half of PUT /configuration - is the clinic manager's
(`forbidden_role` for anyone else); the professional half of PUT /configuration is the
manager's or the doctor's own. GET /config stays readable by every staff member (a doctor
sees the sinal percentage, never edits it).

WHY THE AGGREGATE ENDPOINT EXISTS
---------------------------------
The Configuração screen edits two scopes at once, and used to persist them with
two independent requests that each committed. When the second failed, the first
was already live: the clinic's greeting and Pix policy had changed, the
professional's hours and services had not, and the UI could only report a
generic failure. Worse, retrying re-sent a snapshot that no longer matched the
database.

`update_configuration` validates both patches, applies both, and commits once.
Any failure — a bad professional id, a blocked activation, a database error —
leaves BOTH scopes exactly as they were.

Every rule is shared with the two legacy endpoints through
services/hub_configuration.py, so the atomic path cannot drift into a second,
subtly different contract. The legacy endpoints stay green and stay routable
until no deployed frontend depends on them.
"""

import time
from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.hub.deps import (
    config_editor_only,
    ensure_clinic_config_editor,
    ensure_clinic_manager,
    ensure_clinic_manager_or_own_professional,
    ensure_may_set_calendar_id,
    get_current_tenant,
    get_staff_claim,
    require_clinic_config_editor,
)
from secretaria.core.catalog_limits import CatalogLimitExceeded
from secretaria.core.database import get_session
from secretaria.core.logging import get_logger
from secretaria.core.subscription import SubscriptionClaim
from secretaria.models import Tenant
from secretaria.schemas.config import TenantConfigRead, TenantConfigUpdate
from secretaria.schemas.contact_email import ContactEmailRead, ContactEmailUpdate
from secretaria.schemas.hub_configuration import HubConfigurationRead, HubConfigurationUpdate
from secretaria.schemas.operating_channel import OperatingChannelRead, OperatingChannelUpdate
from secretaria.services import contact_email as contact_email_service, hub_configuration as hubcfg
from secretaria.services.operating_channel import (
    OperatingChannelUnavailable,
    available_operating_channels,
    set_operating_channel,
)
from secretaria.services.payments import price_change

logger = get_logger(__name__)
router = APIRouter(prefix="/tenants/me", tags=["hub-config"])


async def _sweep_prices_after_commit(request: Request, tenant: Tenant, *patches: dict) -> None:
    """TASK-085 R (D-R14): AFTER the commit of a save that can change a price - a service list
    (`appointment_types`, the clinic's or a professional's; the per-unit exceptions ride in it) -
    of a clinic with sinal, schedule the price sweep (`price_change.enqueue_sweep`: one job per
    clinic per 5-minute window; it e-mails the patients whose sinal the new price changes). Never
    raises: the save already committed."""
    if not tenant.pix_deposit_enabled:
        return
    if not any("appointment_types" in patch for patch in patches if patch):
        return
    await price_change.enqueue_sweep(
        getattr(request.app.state, "arq_pool", None), tenant.id, changed_at=datetime.now(UTC)
    )


PAYMENT_CONFIG_FIELDS: frozenset[str] = frozenset(
    {
        "pix_deposit_enabled",
        "pix_deposit_percent",
        "pix_refund_window_hours",
        "pix_difference_refund_min_days",
        "pix_retention_policy",
        "pix_partial_refund_percent",
        "pix_reschedule_limit",
        "payment_provider",
        "deposit_timing",
        "deposit_hold_ttl_minutes",
        "paid_notices_auto_approved",
    }
)


def _ensure_payment_fields_writer(claim: SubscriptionClaim, data: dict) -> None:
    """The "Pagamento do sinal" stays the manager's (TASK-123, owner 2026-12-13): the secretary
    edits the rest of the configuration but never a payment field."""
    if PAYMENT_CONFIG_FIELDS & data.keys():
        ensure_clinic_manager(claim)


def _require_configuration_roles(
    claim: SubscriptionClaim, tenant_data: dict, professional_id: str | None
) -> None:
    """TASK-091 T4 - who may save what in PUT /tenants/me/configuration. Runs FIRST: before any
    validation, read or mutation, and refuses the WHOLE save (never half of it).

    * any field of the clinic (its data, messages, reminders, post-consult...) -> the clinic manager
      or the secretary (TASK-123);
    * a PAYMENT field of the clinic (`PAYMENT_CONFIG_FIELDS`: pix/sinal rules, provider, timing) ->
      the clinic manager only, even inside a save that also carries other fields;
    * the professional half -> the manager or the secretary, or the doctor himself
      (`claim.professional_id`).
    """
    if tenant_data:
        ensure_clinic_config_editor(claim)
        _ensure_payment_fields_writer(claim, tenant_data)
    if professional_id is not None:
        try:
            target = UUID(str(professional_id))
        except ValueError:
            target = None
        ensure_clinic_manager_or_own_professional(claim, target)


@router.get("/config", response_model=TenantConfigRead)
async def get_config(
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> TenantConfigRead:
    return await hubcfg.tenant_read_model(session, tenant)


@router.patch(
    "/contact-email", response_model=ContactEmailRead, dependencies=[Depends(config_editor_only)]
)
async def update_contact_email(
    body: ContactEmailUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> ContactEmailRead:
    """The clinic's operational e-mail; the ONLY writer of it (config PUTs ignore the field).

    The clinic manager only (TASK-091 T4), like every other write of the clinic's data.
    """
    stored = contact_email_service.set_contact_email(tenant, body.contact_email)
    await session.commit()
    return ContactEmailRead(contact_email=stored)


# The copy the screen shows when a clinic asks for a channel that is not released yet.
OPERATING_CHANNEL_UNAVAILABLE_MESSAGE = "Esta opção ainda não está disponível."


@router.patch("/operating-channel", response_model=OperatingChannelRead)
async def update_operating_channel(
    body: OperatingChannelUpdate,
    tenant: Tenant = Depends(require_clinic_config_editor),
    session: AsyncSession = Depends(get_session),
) -> OperatingChannelRead:
    """Where the secretarIA serves this clinic's patients (TASK-084); the ONLY writer of it.

    Manager only (a `manager`, or a `doctor` flagged owner/manager). A known channel that is
    not released - WhatsApp today - is a 409 and nothing is written; the release switch is
    services/operating_channel.py::RELEASED_OPERATING_CHANNELS. Restating the current channel
    is a 200 that writes and logs nothing.
    """
    previous = tenant.operating_channel
    try:
        changed = set_operating_channel(tenant, body.operating_channel)
    except OperatingChannelUnavailable:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail={
                "code": "operating_channel_unavailable",
                "message": OPERATING_CHANNEL_UNAVAILABLE_MESSAGE,
            },
        ) from None
    if changed:
        await session.commit()
        logger.info(
            "operating_channel_changed",
            tenant_id=str(tenant.id),
            previous=previous,
            channel=tenant.operating_channel,
        )
    return OperatingChannelRead(
        operating_channel=tenant.operating_channel,
        available_operating_channels=available_operating_channels(),
    )


@router.put("/config", response_model=TenantConfigRead, dependencies=[Depends(config_editor_only)])
async def update_config(
    body: TenantConfigUpdate,
    request: Request,
    claim: SubscriptionClaim = Depends(get_staff_claim),
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> TenantConfigRead:
    """LEGACY single-scope save. Superseded by PUT /tenants/me/configuration.

    Behaviour is unchanged and must stay unchanged: it now delegates to the
    same helpers the aggregate endpoint uses, which is precisely what keeps the
    two from drifting apart.
    """
    # `exclude_unset` so absent fields are left untouched (partial update). The
    # dumped values are already plain dicts/lists, ready to store as JSON.
    data = body.model_dump(exclude_unset=True)
    _ensure_payment_fields_writer(claim, data)

    # Before any mutation: a `service_id` this clinic does not own would not
    # fail loudly later, it would silently fall back to name matching — see
    # hub_configuration.check_appointment_type_service_ids.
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
        await hubcfg.check_payment_settings(session, tenant, data)
    except hubcfg.PaymentSettingsInvalid as exc:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code, "message": exc.message},
        ) from None

    try:
        hubcfg.check_service_limits(tenant, data)
    except CatalogLimitExceeded as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail()) from None

    try:
        await hubcfg.apply_tenant_config(session, tenant, data)
    except hubcfg.ActivationBlocked as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, exc.reason) from None

    await session.commit()
    await session.refresh(tenant)
    logger.info("hub_config_updated", tenant_id=str(tenant.id), fields=sorted(data.keys()))
    await _sweep_prices_after_commit(request, tenant, data)
    return await hubcfg.tenant_read_model(session, tenant)


@router.put("/configuration", response_model=HubConfigurationRead)
async def update_configuration(
    body: HubConfigurationUpdate,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    claim: SubscriptionClaim = Depends(get_staff_claim),
    session: AsyncSession = Depends(get_session),
) -> HubConfigurationRead:
    """Save tenant config and one professional's config in ONE transaction.

    Ordering is the whole contract, so it is spelled out rather than implied:

      1. Resolve the professional (ownership check) — a pure read, so an
         unknown or foreign id is rejected before anything is touched at all.
      2. Mutate the tenant. This is also where the activation gate runs: it
         has to judge the tenant AS PATCHED, because a clinic legitimately
         sends its hours, its services and `is_active: true` in one request
         (see services/hub_configuration.py::check_tenant_activation).
      3. Mutate the professional.
      4. One commit.

    Anything that goes wrong from step 2 onwards — a blocked activation, a
    database error, a bug — rolls the whole transaction back, so the tenant
    half can never survive on its own. That is the failure the two-PUT flow
    could not handle: by the time its second request failed, its first had
    already committed.

    No external call, OAuth handoff or background job runs inside this
    transaction — it touches the database and nothing else, so it cannot be
    left half-applied by a slow third party.
    """
    started = time.perf_counter()

    tenant_data = body.tenant.model_dump(exclude_unset=True) if body.tenant else {}
    _require_configuration_roles(claim, tenant_data, body.professional_id)
    professional_data = (
        body.professional.model_dump(exclude_unset=True) if body.professional else {}
    )
    # TASK-091 review M1: a doctor never points his agenda at another calendar.
    ensure_may_set_calendar_id(claim, professional_data)

    # Ids are captured as strings up front, and every log line below uses these
    # rather than reading the ORM objects. `session.rollback()` expires every
    # instance in the session, so touching `tenant.id` afterwards would trigger
    # a lazy refresh — i.e. database IO from inside an exception handler, which
    # blows up the error path instead of reporting it.
    tenant_id = str(tenant.id)

    # --- 1. Ownership check: a read, before any mutation ------------------
    professional = None
    professional_id: str | None = None
    if body.professional_id is not None:
        try:
            professional = await hubcfg.resolve_professional(session, tenant, body.professional_id)
        except hubcfg.ProfessionalNotFound:
            logger.info(
                "hub_configuration_rejected",
                tenant_id=tenant_id,
                reason="professional_not_found",
                stage="validate",
            )
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Professional not found") from None
        professional_id = str(professional.id)

    # --- 1b. Catalog ownership: still a read, still before any mutation ----
    try:
        await hubcfg.check_appointment_type_service_ids(
            session, tenant, tenant_data, professional_data
        )
    except hubcfg.UnknownServiceIds as exc:
        logger.info(
            "hub_configuration_rejected",
            tenant_id=tenant_id,
            reason="unknown_service_ids",
            stage="validate",
        )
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

    # --- 1b''. Calendar id (TASK-091 review M1): never another professional's calendar ---
    if professional is not None:
        try:
            await hubcfg.check_calendar_id_free(session, tenant, professional, professional_data)
        except hubcfg.CalendarIdInUse as exc:
            logger.info(
                "hub_configuration_rejected",
                tenant_id=tenant_id,
                reason="calendar_in_use",
                stage="validate",
            )
            raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.detail()) from None

    # --- 1b'. Per-unit price/duration (TASK-085): a read, before any mutation ------
    if professional is not None and professional_data:
        try:
            await hubcfg.check_unit_terms(session, tenant, professional, professional_data)
        except hubcfg.UnitTermsInvalid as exc:
            logger.info(
                "hub_configuration_rejected",
                tenant_id=tenant_id,
                reason=exc.code,
                stage="validate",
            )
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail()) from None

    # --- 1c. Payment settings (TASK-017): a read too (it may ask brain-api whether the
    # add-on is active), so it runs before the transaction mutates anything.
    try:
        await hubcfg.check_payment_settings(session, tenant, tenant_data)
    except hubcfg.PaymentSettingsInvalid as exc:
        logger.info(
            "hub_configuration_rejected",
            tenant_id=tenant_id,
            reason=exc.code,
            stage="validate",
        )
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": exc.code, "message": exc.message},
        ) from None

    # --- 1d. Catalogue size (TASK-082 S4): a read, before any mutation ------
    try:
        hubcfg.check_service_limits(tenant, tenant_data, professional, professional_data)
    except CatalogLimitExceeded as exc:
        logger.info(
            "hub_configuration_rejected",
            tenant_id=tenant_id,
            reason=exc.detail()["code"],
            stage="validate",
        )
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail()) from None

    # --- 2. Mutate both scopes, then commit exactly once -------------------
    try:
        if tenant_data:
            await hubcfg.apply_tenant_config(session, tenant, tenant_data)
        if professional is not None and professional_data:
            hubcfg.apply_professional_config(professional, professional_data)
            await hubcfg.apply_unit_terms(session, tenant, professional, professional_data)
        await session.commit()
    except hubcfg.ActivationBlocked as exc:
        # The scalar fields of this patch are already assigned on the ORM
        # object at this point — rolling back is what keeps them out of the
        # database, and keeps the professional patch out with them.
        await session.rollback()
        logger.info(
            "hub_configuration_rolled_back",
            tenant_id=tenant_id,
            professional_id=professional_id,
            reason="activation_blocked",
            stage="apply",
        )
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, exc.reason) from None
    except Exception:
        await session.rollback()
        logger.warning(
            "hub_configuration_rolled_back",
            tenant_id=tenant_id,
            professional_id=professional_id,
            reason="apply_or_commit_failed",
            stage="apply_or_commit",
        )
        raise

    await session.refresh(tenant)
    if professional is not None:
        await session.refresh(professional)
    await _sweep_prices_after_commit(request, tenant, tenant_data, professional_data)

    logger.info(
        "hub_configuration_updated",
        tenant_id=tenant_id,
        professional_id=professional_id,
        # Field NAMES only. The values are the clinic's configuration and never
        # belong in a log line.
        tenant_fields=sorted(tenant_data.keys()),
        professional_fields=sorted(professional_data.keys()),
        # Categorical: which side the professional's hours/services resolve
        # from AFTER the commit, so a save that replaced inheritance with an
        # empty override is legible without logging any config value. Omitted
        # entirely for a tenant-only save; never computed on a rollback path,
        # where the ORM instance is expired.
        **(hubcfg.config_source_fields(professional) if professional is not None else {}),
        outcome="committed",
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
    )

    return HubConfigurationRead(
        tenant=await hubcfg.tenant_read_model(session, tenant),
        professional=(
            await hubcfg.professional_list_item(session, professional, tenant)
            if professional is not None
            else None
        ),
    )
