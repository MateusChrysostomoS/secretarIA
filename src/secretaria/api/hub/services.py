"""Doctor hub — the clinic's CANONICAL service catalog.

GET   /tenants/me/services        - the whole catalog (active and retired).
POST  /tenants/me/services        - create one canonical service; with `offer`,
                                    also offered by that professional, in the
                                    same transaction.
PATCH /tenants/me/services/{id}   - rename / edit copy / retire.
PUT   /tenants/me/services/order  - the clinic's order for the patient's list (TASK-081).
DELETE /tenants/me/services/{id}  - delete a service for the whole clinic (TASK-090); managers only.

This is the ONE place a service's name and descriptive copy are edited. A
professional never types a service name again: they pick an id from here and
say only what is genuinely theirs (price, duration, whether they offer it) —
see schemas/professional.py's `appointment_types`.

Two consequences worth stating out loud:

  - RENAMING here renames everywhere. Every professional references the id, so
    a rename needs no fan-out write and cannot half-apply.
  - CREATING a near-duplicate is refused by default. An exact duplicate (same
    normalized name) can never exist — the DB constraint forbids it. A merely
    SIMILAR name ("Limpeza" when "Limpeza Dental" exists) is refused with 409
    and the suggestions attached, and the client may repeat the request with
    `?force=true` to say "no, these really are different services". That
    deliberate action is the point; guessing on the clinic's behalf is exactly
    how "Limpeza" and "Limpeza dental" were born as separate things.

Never entitlement-gated: a catalog is core platform wiring, not an addon, and
the same "a config save is always allowed" principle the tenant-level PUT and
the professionals router follow applies here (api/hub/config.py).
"""

from collections.abc import Sequence
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from secretaria.api.hub.deps import (
    config_editor_only,
    get_current_tenant,
    require_clinic_config_editor,
)
from secretaria.core.catalog_limits import (
    SERVICES_PER_CLINIC,
    SERVICES_PER_PROFESSIONAL,
    CatalogLimitExceeded,
    check_growth,
    entry_count,
)
from secretaria.core.database import get_session
from secretaria.core.logging import get_logger
from secretaria.models import Professional, Tenant
from secretaria.models.service import Service
from secretaria.schemas.service import (
    ServiceCreate,
    ServiceCreated,
    ServiceOrderUpdate,
    ServiceRead,
    ServiceUpdate,
)
from secretaria.services import (
    hub_configuration as hubcfg,
    hub_unit_terms as unit_terms_service,
)
from secretaria.services.service_catalog import (
    ServiceAlreadyDeleted,
    delete_service_everywhere,
    find_near_duplicates,
    load_service_catalog,
    normalize,
    offer_to_professional,
    offering_map,
)

logger = get_logger(__name__)
router = APIRouter(prefix="/tenants/me/services", tags=["hub-services"])


def _read_model(service: Service, offering: dict[str, list[str]] | None = None) -> ServiceRead:
    """One catalog row on the wire.

    `offering` is the whole-catalog `{service id -> professional ids}` map when
    the caller computed one. Omitting it yields `[]` — used by the 409 bodies,
    where the payload exists to identify the clashing service, not to report
    its roster.
    """
    return ServiceRead(
        id=str(service.id),
        name=service.name,
        description=service.description,
        long_description=service.long_description,
        requirements=list(service.requirements or []),
        is_active=service.is_active,
        sort_order=service.sort_order,
        created_at=service.created_at,
        professional_ids=(offering or {}).get(str(service.id), []),
    )


async def _offering(
    session: AsyncSession, tenant: Tenant, catalog: Sequence[Service]
) -> dict[str, list[str]]:
    """Who offers what, across this clinic's whole catalog.

    Active professionals only: an inactive one is nobody a patient can be sent
    to, so listing them under "também oferecido por" would overstate the
    coverage a rename is about to disturb. Roster order is the clinic's own
    (`Professional.created_at`), so the hub renders names in a stable order.
    """
    professionals = list(
        await session.scalars(
            select(Professional)
            .where(Professional.tenant_id == tenant.id, Professional.is_active.is_(True))
            .order_by(Professional.created_at)
        )
    )
    return offering_map(catalog, professionals, tenant)


async def _resolve(session: AsyncSession, tenant: Tenant, service_id: str) -> Service:
    """Fetch one catalog row, scoped to this tenant.

    The tenant comes from the hub token, never the body, and ownership is
    checked on `tenant_id` — so a caller cannot reach another clinic's service
    by guessing an id. A malformed id is indistinguishable from an unknown
    one, on purpose (same rule as hub_configuration.resolve_professional).
    """
    try:
        parsed = UUID(service_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="service_not_found") from None
    service = await session.get(Service, parsed)
    if service is None or service.tenant_id != tenant.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="service_not_found")
    return service


def _duplicate_error(existing: Service) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        detail={
            "code": "service_already_exists",
            "message": f"A clínica já tem o serviço '{existing.name}'.",
            "service": _read_model(existing).model_dump(mode="json"),
        },
    )


def _similar_error(name: str, similar: list[str]) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT,
        detail={
            "code": "similar_service_exists",
            "message": (
                f"'{name}' é muito parecido com um serviço que já existe: "
                f"{', '.join(similar)}. Use o serviço existente, ou confirme "
                "que este é mesmo um serviço diferente."
            ),
            "similar": similar,
        },
    )


def _limit_error(exc: CatalogLimitExceeded) -> HTTPException:
    """422 `catalog_limit_exceeded` (TASK-082 S4, core/catalog_limits.py)."""
    return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail())


def _active_count(catalog: Sequence[Service]) -> int:
    """The services a patient can be offered: retired rows do not count."""
    return sum(1 for row in catalog if row.is_active)


def _check_clinic_growth(catalog: Sequence[Service]) -> None:
    """One more ACTIVE service, under the clinic's 120 ("no growth past the limit")."""
    active = _active_count(catalog)
    try:
        check_growth(limit=SERVICES_PER_CLINIC, before=active, after=active + 1)
    except CatalogLimitExceeded as exc:
        raise _limit_error(exc) from None


@router.get("", response_model=list[ServiceRead])
async def list_services(
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[ServiceRead]:
    """The clinic's whole catalog, retired services included.

    Retired rows are returned so the hub can show (and un-retire) them; the
    booking surfaces filter them out on their own
    (services/service_catalog.py::resolve_entries).
    """
    catalog = await load_service_catalog(session, tenant.id)
    offering = await _offering(session, tenant, catalog)
    return [_read_model(row, offering) for row in catalog]


@router.post(
    "",
    response_model=ServiceCreated,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(config_editor_only)],
)
async def create_service(
    payload: ServiceCreate,
    force: bool = Query(
        False,
        description=(
            "Create even when a SIMILAR service already exists. Never bypasses "
            "an exact duplicate, which the database itself forbids."
        ),
    ),
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> ServiceCreated:
    """Create one catalog row — and, with `offer`, offer it in the same commit.

    The offering professional is resolved (tenant-scoped) BEFORE anything is
    written, so an unknown or foreign id creates nothing: either the service
    exists and is offered, or neither happened. That is the whole point of
    doing it here rather than as a second request from the console, where a
    failure in between would leave a clinic with one doctor holding a service
    nobody offers — the exact state that made a new clinic's patients read
    "não há serviços disponíveis".
    """
    normalized = normalize(payload.name)
    if not normalized:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="service_name_required")

    offer_days: list[str] | None = None
    if payload.offer is not None and payload.offer.blocked_weekdays is not None:
        # TASK-087: refused before anything is read or written, in the hub's usual 422 shape.
        try:
            unit_terms_service.check_blocked_weekdays(payload.offer.blocked_weekdays)
        except unit_terms_service.UnitTermsInvalid as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.detail()) from None
        offer_days = unit_terms_service.sorted_weekdays(payload.offer.blocked_weekdays)

    professional = None
    if payload.offer is not None:
        try:
            professional = await hubcfg.resolve_professional(
                session, tenant, payload.offer.professional_id
            )
        except hubcfg.ProfessionalNotFound:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND, detail="professional_not_found"
            ) from None

    catalog = await load_service_catalog(session, tenant.id)
    for existing in catalog:
        if existing.normalized_name == normalized:
            # Same service, different spelling — the case the whole feature
            # exists to prevent. Never creatable, `force` or not.
            raise _duplicate_error(existing)

    if not force:
        similar = find_near_duplicates(payload.name, catalog)
        if similar:
            raise _similar_error(payload.name, similar)

    # TASK-082 S4: the clinic's 120 (before anything is written).
    if payload.is_active:
        _check_clinic_growth(catalog)

    # A new service goes to the END of the clinic's order (TASK-081) unless the caller
    # placed it: with the old default 0 it jumped ahead of everything the clinic had ordered.
    sort_order = (
        payload.sort_order
        if "sort_order" in payload.model_fields_set
        else max((row.sort_order for row in catalog), default=-1) + 1
    )
    service = Service(
        id=uuid4(),
        tenant_id=tenant.id,
        name=payload.name.strip(),
        normalized_name=normalized,
        description=payload.description,
        long_description=payload.long_description,
        requirements=payload.requirements,
        is_active=payload.is_active,
        sort_order=sort_order,
    )
    session.add(service)
    if professional is not None and payload.offer is not None:
        # What the doctor offers now: their own list, or the clinic's they inherit.
        offered_before = entry_count(
            professional.appointment_types
            if professional.appointment_types is not None
            else tenant.appointment_types
        )
        offered = offer_to_professional(
            professional,
            tenant,
            service,
            duration_min=payload.offer.duration_min,
            price=(payload.offer.price or "").strip() or None,
            blocked_weekdays=offer_days,
        )
        if offered:
            try:
                check_growth(
                    limit=SERVICES_PER_PROFESSIONAL,
                    before=offered_before,
                    after=entry_count(professional.appointment_types),
                )
            except CatalogLimitExceeded as exc:
                # Neither the service nor the offer: the transaction is all or nothing.
                await session.rollback()
                raise _limit_error(exc) from None
    await session.commit()
    await session.refresh(service)
    if professional is not None:
        await session.refresh(professional)
    logger.info(
        "service_catalog_created",
        tenant_id=str(tenant.id),
        service_id=str(service.id),
        forced=force,
        offered=professional is not None,
    )
    # Not always empty: a clinic whose professionals still carry the unlinked
    # string "Limpeza" has them resolve to this row by normalized name the
    # instant it exists, so the hub can say "these doctors already offer it"
    # without waiting for a backfill.
    row = _read_model(service, await _offering(session, tenant, [*catalog, service]))
    return ServiceCreated(
        **row.model_dump(),
        professional=(
            await hubcfg.professional_list_item(session, professional, tenant)
            if professional is not None
            else None
        ),
    )


@router.put("/order", response_model=list[ServiceRead], dependencies=[Depends(config_editor_only)])
async def order_services(
    payload: ServiceOrderUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[ServiceRead]:
    """Set the order the patient sees the clinic's services in (first id = first row).

    Ids must be this clinic's own rows, each once; an unknown, foreign or repeated id
    changes nothing (404/422). Rows left out keep their relative order after the listed
    ones. The catalog owns `sort_order` (services/service_catalog.py::resolve_entries), so
    one write reorders every doctor's list at once.
    """
    catalog = await load_service_catalog(session, tenant.id)
    by_id = {str(row.id): row for row in catalog}
    wanted = payload.service_ids
    if len(set(wanted)) != len(wanted):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, detail="duplicate_service_ids")
    if any(service_id not in by_id for service_id in wanted):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="service_not_found")
    listed_ids = set(wanted)
    listed = [by_id[service_id] for service_id in wanted]
    rest = [row for row in catalog if str(row.id) not in listed_ids]
    for index, row in enumerate([*listed, *rest]):
        row.sort_order = index
    await session.commit()
    logger.info("service_catalog_reordered", tenant_id=str(tenant.id), count=len(listed))
    catalog = await load_service_catalog(session, tenant.id)
    offering = await _offering(session, tenant, catalog)
    return [_read_model(row, offering) for row in catalog]


@router.patch(
    "/{service_id}", response_model=ServiceRead, dependencies=[Depends(config_editor_only)]
)
async def update_service(
    service_id: str,
    payload: ServiceUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> ServiceRead:
    """Partial update. A new `name` re-derives the identity key.

    No fan-out write: every professional entry points at this row's id, so the
    new name is what they all resolve to from the next read onwards.
    """
    service = await _resolve(session, tenant, service_id)
    data = payload.model_dump(exclude_unset=True)

    if data.get("name") is not None:
        normalized = normalize(data["name"])
        if not normalized:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, detail="service_name_required"
            )
        if normalized != service.normalized_name:
            clash = await session.scalar(
                select(Service).where(
                    Service.tenant_id == tenant.id,
                    Service.normalized_name == normalized,
                    Service.id != service.id,
                )
            )
            if clash is not None:
                raise _duplicate_error(clash)
        service.name = data["name"].strip()
        service.normalized_name = normalized

    if data.get("is_active") is True and not service.is_active:
        # Un-retiring adds a service the patient sees: the clinic's 120 (TASK-082 S4).
        _check_clinic_growth(await load_service_catalog(session, tenant.id))

    for field in ("description", "long_description", "requirements", "is_active", "sort_order"):
        if field in data and data[field] is not None:
            setattr(service, field, data[field])

    await session.commit()
    await session.refresh(service)
    logger.info(
        "service_catalog_updated",
        tenant_id=str(tenant.id),
        service_id=str(service.id),
        renamed="name" in data,
    )
    catalog = await load_service_catalog(session, tenant.id)
    return _read_model(service, await _offering(session, tenant, catalog))


@router.delete("/{service_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_service(
    service_id: str,
    tenant: Tenant = Depends(require_clinic_config_editor),
    session: AsyncSession = Depends(get_session),
) -> None:
    """Delete a service for the whole clinic (TASK-090 C2). Clinic managers only (403 otherwise).

    Unlike retiring (`PATCH is_active=false`, reversible), this removes the row and every
    link to it in one transaction (services/service_catalog.py::delete_service_everywhere):
    each professional's price/duration/unit settings for it, and its entry in every
    professional's list. Convenio plans stay; past appointments keep their service label.
    Another clinic's id is a 404, same as an unknown one.
    """
    service = await _resolve(session, tenant, service_id)
    try:
        await delete_service_everywhere(session, tenant, service)
        await session.commit()
    except (ServiceAlreadyDeleted, StaleDataError):
        # Two managers deleted the same service at once: the loser sees it already gone.
        await session.rollback()
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="service_not_found") from None
    logger.info(
        "service_catalog_deleted",
        tenant_id=str(tenant.id),
        service_id=service_id,
    )
