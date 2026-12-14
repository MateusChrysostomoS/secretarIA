"""Onboarding provisioning — business logic for the internal endpoints (contract v1 §4).

Called by `api/internal_provisioning.py` (thin HTTP layer, per this repo's
layering rule — see CLAUDE.md). Every function here takes an already-open
`AsyncSession` and does NOT commit; the API layer commits once, after
translating any sentinel failure (tenant not found, phone conflict) into the
right HTTP status. "Not found" is signalled by returning `None` rather than
raising — services never raise `HTTPException` (that is an `api/` concern).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.config import get_settings
from secretaria.core.logging import get_logger
from secretaria.models import Professional, Tenant
from secretaria.services.payments.asaas_connection import ConnectionResult, connect_asaas_account
from secretaria.services.professional_capacity import require_professional_capacity
from secretaria.services.professional_readiness import professional_readiness
from secretaria.services.tenant_config import (
    ProfessionalCompletenessItem,
    can_activate_professional_aware,
    professional_completeness,
    set_waba_token,
)

logger = get_logger(__name__)

__all__ = [
    "ConfigStatus",
    "ConnectOutcome",
    "ProfessionalActiveResult",
    "activate_tenant",
    "connect_asaas",
    "connect_whatsapp",
    "create_or_attach_professional",
    "get_config_status",
    "provision_tenant",
    "set_professional_active",
]


async def provision_tenant(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    clinic_name: str,
    contact_email: str | None,
    timezone: str | None,
) -> tuple[Tenant, bool]:
    """Create the tenant row with the CALLER-SUPPLIED id (contract endpoint 1).

    Idempotent: an id that already exists is returned UNMODIFIED
    (`created=False`) — this never overwrites an existing tenant's config,
    even if the caller resends a different clinic_name/timezone on retry.
    """
    existing = await session.get(Tenant, tenant_id)
    if existing is not None:
        return existing, False

    tenant = Tenant(
        id=tenant_id,
        clinic_name=clinic_name,
        phone_number_id=None,
        is_active=False,
        contact_email=contact_email,
    )
    if timezone:
        tenant.timezone = timezone
    session.add(tenant)
    await session.flush()
    logger.info("provisioning_tenant_created", tenant_id=str(tenant_id))
    return tenant, True


class ConnectOutcome(Enum):
    """Result of `connect_whatsapp` — the API layer maps this to a status code."""

    CONNECTED = "connected"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"


async def connect_whatsapp(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    phone_number_id: str,
    waba_id: str | None,
    access_token: str | None,
) -> ConnectOutcome:
    """Wire a tenant's WhatsApp connection (contract endpoint 2). Idempotent.

    `waba_id`/`access_token` are only WRITTEN when truthy — a retry that
    omits them must never wipe a previously-stored value. `connected_at` is
    set only when currently NULL, so a resend preserves the original
    connection timestamp.
    """
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return ConnectOutcome.NOT_FOUND

    conflict = await session.scalar(
        select(Tenant.id).where(
            Tenant.phone_number_id == phone_number_id, Tenant.id != tenant_id
        )
    )
    if conflict is not None:
        return ConnectOutcome.CONFLICT

    tenant.phone_number_id = phone_number_id
    if waba_id:
        tenant.waba_id = waba_id
    if tenant.connected_at is None:
        tenant.connected_at = datetime.now(UTC)
    if access_token:
        await set_waba_token(session, tenant_id, access_token)
    logger.info("provisioning_whatsapp_connected", tenant_id=str(tenant_id))
    return ConnectOutcome.CONNECTED


async def connect_asaas(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    api_key: str,
    webhook_token: str | None = None,
) -> ConnectionResult | None:
    """Connect a tenant's Asaas account for an OPERATOR (adjacent to connect_whatsapp above).

    Returns None when the tenant does not exist (the API layer 404s); otherwise the result of
    the SAME connection service the clinic's own screen uses - the key is format-checked and
    permission-probed before it is stored, a refused key is never saved, and the clinic's
    webhook is created and read back (the operator no longer registers it by hand). A supplied
    `webhook_token` becomes the webhook `authToken`; without one the platform generates it.
    Values are never logged. Caller commits.
    """
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return None
    return await connect_asaas_account(
        session,
        tenant_id=tenant_id,
        api_key=api_key,
        webhook_base_url=get_settings().payments_webhook_base_url or None,
        auth_token=webhook_token,
    )


@dataclass(frozen=True)
class ConfigStatus:
    """Contract endpoint 3's response, pre-projection (api/internal_provisioning.py
    shapes this into `ConfigStatusOut`)."""

    connected: bool
    connected_at: datetime | None
    mode_resolved: bool
    mode_resolved_at: datetime | None
    history_sync_status: str
    config_complete: bool
    reasons: list[str]
    complete_count: int
    total_active: int
    professionals: list[ProfessionalCompletenessItem]


async def get_config_status(session: AsyncSession, tenant: Tenant) -> ConfigStatus:
    """Contract endpoint 3: connection/mode/history-sync facts + completeness."""
    completeness = await professional_completeness(session, tenant)
    return ConfigStatus(
        connected=tenant.phone_number_id is not None,
        connected_at=tenant.connected_at,
        mode_resolved=tenant.mode_resolved_at is not None,
        mode_resolved_at=tenant.mode_resolved_at,
        history_sync_status=tenant.history_sync_status,
        config_complete=completeness.config_complete,
        reasons=completeness.reasons,
        complete_count=completeness.complete_count,
        total_active=completeness.total_active,
        professionals=completeness.professionals,
    )


async def new_professional_fields(
    session: AsyncSession, tenant_id: UUID, *, invited: bool | None = None
) -> dict:
    """The starting configuration of a NEW professional row (the invite and the hub POST share it).

    TASK-089/091: a professional added to a clinic that already has ACTIVE professionals is an
    invitee. They come with NOTHING of their own - `appointment_types=[]` and `business_hours={}`,
    not NULL: NULL means "inherit the clinic's whole catalog/hours" and would offer the newcomer
    to patients before anything is configured - and with `requires_self_setup` set, so the
    patient flow hides them until `professional_readiness` says they can be booked. No unit link
    and no own convênio list is ever created here. The clinic's first professional keeps
    inheriting (a single-doctor clinic's catalog IS the clinic's), and so does one added to a
    clinic whose only professionals are inactive (nobody else to book).

    `invited=None` derives it from the clinic; `True`/`False` is the caller's explicit decision.
    """
    if invited is None:
        invited = bool(
            await session.scalar(
                select(func.count())
                .select_from(Professional)
                .where(Professional.tenant_id == tenant_id, Professional.is_active.is_(True))
            )
        )
    if not invited:
        return {}
    return {"appointment_types": [], "business_hours": {}, "requires_self_setup": True}


async def create_or_attach_professional(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    name: str,
    specialty: str | None,
    about: str | None,
    interactive: bool = False,
    invited: bool | None = None,
) -> tuple[Professional, bool] | None:
    """Case-insensitive attach-by-name, else create (contract endpoint 4).

    `None` means the tenant does not exist (the API layer 404s). Attaching to
    an EXISTING professional is a pure lookup — its specialty/about are never
    overwritten by this call, only set on a freshly created row.
    """
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return None

    existing = await session.scalar(
        select(Professional).where(
            Professional.tenant_id == tenant_id,
            Professional.is_active.is_(True),
            func.lower(Professional.name) == name.strip().lower(),
        )
    )
    if existing is not None:
        return existing, False

    if interactive:
        await require_professional_capacity(session, tenant)
    professional = Professional(
        tenant_id=tenant_id,
        name=name,
        specialty=specialty,
        about=about,
        **await new_professional_fields(session, tenant_id, invited=invited),
    )
    session.add(professional)
    await session.flush()
    logger.info(
        "provisioning_professional_created",
        tenant_id=str(tenant_id),
        professional_id=str(professional.id),
    )
    return professional, True


@dataclass(frozen=True)
class ProfessionalActiveResult:
    """What `set_professional_active` found and did (api/internal_provisioning.py shapes it)."""

    professional: Professional
    was_active: bool
    changed: bool


async def set_professional_active(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    professional_id: UUID,
    active: bool,
    only_if_unconfigured_invitee: bool = False,
) -> ProfessionalActiveResult | None:
    """Switch one professional's registration ON or OFF for the patient flow (TASK-124).

    This is what brain-api calls when a Portal person loses access, gets it back, or is removed
    from the clinic: a doctor without access must never be offered to a patient. `None` means the
    professional is not this tenant's (the API layer 404s) - the tenant id is part of the lookup, so
    one clinic can never touch another clinic's row.

    Nothing is deleted. An inactive professional keeps their services, hours, calendar and
    appointment history; every list that PRESENTS a choice to a patient already filters on
    `is_active`, and a lookup by id (an existing appointment) keeps finding them.

    * OFF never asks the plan anything and is idempotent (`changed=False` the second time).
    * ON takes a seat again, so it asks `require_professional_capacity` - only when the row really
      was inactive - and lets `ProfessionalCapacityError` propagate (the API layer maps it).
    * `only_if_unconfigured_invitee` (OFF only) leaves the row untouched unless it is an invitee
      shell that never finished its own setup: flagged `requires_self_setup` and not ready to be
      booked. That is the person who was invited, never entered, and has nothing of their own to
      lose; every other row (the owner, a long-time doctor, a ready invitee) is not ours to hide
      on the strength of "never entered".

    Does not commit (the API layer does, like every function here).
    """
    professional = await session.scalar(
        select(Professional).where(
            Professional.id == professional_id, Professional.tenant_id == tenant_id
        )
    )
    if professional is None:
        return None
    was_active = bool(professional.is_active)
    if active == was_active:
        return ProfessionalActiveResult(professional, was_active=was_active, changed=False)

    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return None
    if active:
        await require_professional_capacity(session, tenant)
    elif only_if_unconfigured_invitee:
        readiness = await professional_readiness(session, tenant, professional)
        if not (professional.requires_self_setup and not readiness.ready):
            return ProfessionalActiveResult(professional, was_active=was_active, changed=False)

    professional.is_active = active
    await session.flush()
    logger.info(
        "provisioning_professional_active_changed",
        tenant_id=str(tenant_id),
        professional_id=str(professional.id),
        active=active,
    )
    return ProfessionalActiveResult(professional, was_active=was_active, changed=True)


async def activate_tenant(session: AsyncSession, tenant: Tenant) -> tuple[bool, list[str]]:
    """Professional-aware + connected activation gate (contract endpoint 5). Idempotent.

    Already-active tenants short-circuit to `(True, [])` without
    re-validating — this endpoint only ever turns activation ON, never off,
    so a later config regression must never flip an already-live tenant back
    to inactive through this path.
    """
    if tenant.is_active:
        return True, []

    ok, reasons = await can_activate_professional_aware(session, tenant)
    if tenant.phone_number_id is None:
        ok = False
        reasons = [*reasons, "WhatsApp number must be connected before going live."]

    if ok:
        tenant.is_active = True
        logger.info("provisioning_tenant_activated", tenant_id=str(tenant.id))
    return ok, reasons
