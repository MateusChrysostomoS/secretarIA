"""Request/response schemas for the internal provisioning endpoints (contract v1 §4).

Mirrors schemas/internal.py's style: lean, purpose-built shapes (never
`model_validate(orm)`) so only the fields the contract lists ever cross the
service boundary.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class ProvisionTenantIn(BaseModel):
    """POST /internal/tenants body."""

    tenant_id: UUID
    clinic_name: str = Field(min_length=1, max_length=255)
    contact_email: str | None = None
    timezone: str | None = None


class ProvisionTenantOut(BaseModel):
    tenant_id: UUID
    created: bool


class WhatsappConnectionIn(BaseModel):
    """POST /internal/tenants/{tenant_id}/whatsapp-connection body."""

    phone_number_id: str = Field(min_length=1, max_length=64)
    waba_id: str | None = None
    access_token: str | None = None


class WhatsappConnectionOut(BaseModel):
    connected: bool


class AsaasConnectionIn(BaseModel):
    """POST /internal/tenants/{tenant_id}/asaas-connection body.

    Deliberately NO length constraints: a Pydantic validation error echoes the offending input,
    and this field is a credential. The key is validated by the connection service (format,
    then permission probes); `webhook_token` (32-255 chars) is optional - when absent the
    platform generates the webhook `authToken` itself.
    """

    api_key: str
    webhook_token: str | None = None


class AsaasConnectionOut(BaseModel):
    status: str
    asaas_connected: bool


class ProfessionalStatusOut(BaseModel):
    """One professional entry in `GET .../config-status`'s `professionals` list."""

    id: UUID
    name: str
    is_active: bool
    has_calendar: bool
    has_hours: bool
    has_services: bool
    complete: bool


class ConfigStatusOut(BaseModel):
    """GET /internal/tenants/{tenant_id}/config-status response."""

    connected: bool
    connected_at: datetime | None
    mode_resolved: bool
    mode_resolved_at: datetime | None
    history_sync_status: str
    config_complete: bool
    reasons: list[str]
    complete_count: int
    total_active: int
    professionals: list[ProfessionalStatusOut]


class ProfessionalAttachIn(BaseModel):
    """POST /internal/tenants/{tenant_id}/professionals body."""

    name: str = Field(min_length=1, max_length=255)
    specialty: str | None = Field(default=None, max_length=255)
    about: str | None = None
    interactive: bool = False
    # TASK-125: answer as soon as the registration is committed; the best-effort follow-ups (the
    # shared-account Google calendar, the link to the person's agenda) run after the answer.
    defer_followups: bool = False


class ProfessionalAttachOut(BaseModel):
    professional_id: UUID
    created: bool


class ProfessionalActiveIn(BaseModel):
    """PUT /internal/tenants/{tenant_id}/professionals/{professional_id}/active body (TASK-124).

    `only_if_unconfigured_invitee` only means something when `active` is false: the row is then
    switched off ONLY if it is an invitee shell that never finished setting itself up (flagged
    `requires_self_setup` and not ready to be booked); any other row is left exactly as it is.
    """

    active: bool
    only_if_unconfigured_invitee: bool = False


class ProfessionalActiveOut(BaseModel):
    professional_id: UUID
    is_active: bool
    was_active: bool
    changed: bool


class ActivateOut(BaseModel):
    """POST /internal/tenants/{tenant_id}/activate response."""

    activated: bool
    reasons: list[str]


class NotificationEmailIn(BaseModel):
    """POST /internal/notifications/email body."""

    to: str = Field(min_length=1, max_length=254)
    template: str = Field(min_length=1, max_length=80)
    variables: dict = Field(default_factory=dict)


class NotificationEmailOut(BaseModel):
    queued: bool
