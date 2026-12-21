"""Shared apply/validate/read helpers for the doctor hub's configuration saves.

WHY THIS MODULE EXISTS
----------------------
Saving the Configuração screen used to mean two independent HTTP calls, each
with its own commit: PUT /tenants/me/config then PUT
/tenants/me/professionals/{id}/config. When the second one failed, the first
had already been committed — the clinic's greeting, Pix policy and address were
live, the professional's hours and services were not, and the UI could only say
"não foi possível salvar". Retrying then re-sent a snapshot that no longer
matched the database.

The fix is a single endpoint that validates everything, mutates everything, and
commits ONCE (see api/hub/config.py::update_configuration). For that to be
trustworthy it must apply byte-for-byte the same rules as the two endpoints it
supersedes — otherwise the "atomic" path would quietly drift into a second,
subtly different contract. So the rules live here, once, and all three
endpoints call them.

THE CONTRACT EVERY HELPER IN THIS MODULE KEEPS
----------------------------------------------
Nothing here commits or rolls back. Each `apply_*` function mutates the ORM
objects on the session it was handed and returns; the CALLER owns the
transaction boundary. That is the whole point — a helper that committed on its
own would make the aggregate endpoint non-atomic again, and the bug would come
back wearing a different shape.

Validation likewise happens before any mutation, and raises domain errors
(never HTTPException) so this module stays free of the HTTP layer, per the
layering rule in CLAUDE.md. The routers map those errors to status codes.
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core import extra_reminder
from secretaria.core.catalog_limits import (
    SERVICES_PER_PROFESSIONAL,
    check_growth,
    entry_count,
)
from secretaria.models import Tenant
from secretaria.models.professional import Professional
from secretaria.schemas.config import TenantConfigRead
from secretaria.schemas.professional import ProfessionalListItem
from secretaria.services import (
    hub_unit_terms as unit_terms_service,
    reminder_schedule,
    tenant_config as cfg,
)
from secretaria.services.booking_scope import sole_active_professional
from secretaria.services.clinic_region import load_clinic_region
from secretaria.services.greeting_template import (
    clinic_description_budget,
    default_intro,
    greeting_intro_budget,
    greeting_intro_template,
    greeting_preview_template,
)
from secretaria.services.operating_channel import available_operating_channels
from secretaria.services.payments import settings as payment_settings
from secretaria.services.professional_readiness import professional_readiness
from secretaria.services.service_catalog import entry_service_id, load_service_catalog

# ---------------------------------------------------------------------------
# Domain errors — routers translate these to HTTP, this module never imports
# fastapi (services/ must stay framework-agnostic; see CLAUDE.md layering).
# ---------------------------------------------------------------------------


class ProfessionalNotFound(Exception):
    """No professional with that id belongs to this tenant.

    Deliberately the same error for "does not exist" and "belongs to another
    tenant": distinguishing them would leak the existence of another clinic's
    rows to whoever is probing.
    """


class ActivationBlocked(Exception):
    """`is_active: true` was requested while the activation prerequisites fail.

    Carries the human-readable reason produced by
    services/tenant_config.py::can_activate, which the routers surface verbatim
    as the 422 detail — exactly as the pre-existing PUT /config always has.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ClinicDescriptionTooLong(ActivationBlocked):
    """`clinic_description` does not fit this clinic's slot in the greeting.

    A SUBCLASS of ActivationBlocked purely so both PUT handlers
    (api/hub/config.py) catch it through their existing `except` and produce
    the same 422-plus-rollback they already produce — the rollback is what
    keeps an over-budget description out of the database, since
    `apply_tenant_config` assigns before it validates. The only cost is that
    `hub_configuration_rolled_back` logs `reason="activation_blocked"` for
    this case too; the 422 the clinic actually sees is precise.

    It cannot be a plain Pydantic `max_length` on the field: the budget is
    per-clinic (it shrinks as `clinic_name` grows), so only this layer, which
    holds the tenant row, can compute it.
    """


class PaymentSettingsInvalid(payment_settings.PaymentSettingsInvalid):
    """Re-exported so both PUT handlers catch it through this module, like every other rule."""


# Re-exported so both PUT handlers reach the per-unit rules through this module, like every other
# rule (TASK-085; the logic lives in services/hub_unit_terms.py).
UnitTermsInvalid = unit_terms_service.UnitTermsInvalid
check_unit_terms = unit_terms_service.check_unit_terms
apply_unit_terms = unit_terms_service.apply_unit_terms


class CalendarIdInUse(Exception):
    """A professional was given a calendar id another professional of the clinic already uses.

    Two professionals on one calendar is one agenda read and written as two (TASK-091 review M1).
    Raised before any mutation, like every other check in this module.
    """

    def detail(self) -> dict:
        return {
            "code": "calendar_in_use",
            "message": "Este calendário já é a agenda de outro profissional da clínica.",
        }


def _calendar_key(value: object) -> str:
    return str(value or "").strip().lower()


async def check_calendar_id_free(
    session: AsyncSession, tenant: Tenant, professional: Professional, data: dict
) -> None:
    """Refuse a `google_calendar_id` already used by ANOTHER professional of this clinic.

    Compared trimmed and case-insensitively. Absent, null or empty = nothing to check, and so is
    the professional's own current calendar. `primary` is not an id of its own: with a doctor's
    own Google account it means HIS main calendar, so two doctors may both hold it.
    """
    if "google_calendar_id" not in data:
        return
    wanted = _calendar_key(data["google_calendar_id"])
    if not wanted or wanted == "primary":
        return
    others = await session.scalars(
        select(Professional.google_calendar_id).where(
            Professional.tenant_id == tenant.id,
            Professional.id != professional.id,
            Professional.google_calendar_id.is_not(None),
        )
    )
    if any(_calendar_key(other) == wanted for other in others):
        raise CalendarIdInUse()


class UnknownServiceIds(Exception):
    """An `appointment_types` patch referenced catalog ids this clinic has none of.

    Carries the offending ids so the router can name them in the 422. Raised
    before any mutation, like every other check in this module.
    """

    def __init__(self, service_ids: list[str]) -> None:
        super().__init__(", ".join(service_ids))
        self.service_ids = service_ids


# ---------------------------------------------------------------------------
# Field sets
# ---------------------------------------------------------------------------

# Tenant config fields a PUT can set directly. `is_active` is NOT here: it is
# gated by the activation rule and handled separately in apply_tenant_config.
TENANT_SCALAR_FIELDS: tuple[str, ...] = (
    # `greeting_message` was REMOVED here by the greeting-frame round, the same
    # way `greeting_buttons` was removed by the fixed-buttons round: the
    # first-contact greeting is product copy now, and the clinic writes only
    # the description slot below. The column still exists but nothing writes it.
    "clinic_description",
    "greeting_intro",
    "returning_greeting_message",
    "persona_notes",
    "post_consult_message",
    "post_consult_knowledge",
    "language",
    "timezone",
    "google_calendar_id",
    "google_calendar_mode",
    "appointment_duration_min",
    "business_hours",
    "appointment_types",
    "initial_flows",
    # `address` is no longer writable (TASK-094 D4, owner 2026-11-26): the legacy clinic-level
    # address reached a patient with a junk CEP and the manager can no longer see it. The
    # address a patient reads is the UNITS'. The config schema still accepts the key (an old
    # Portal must not get a 422) and drops it here - the PUT and the batch alike.
    "clinic_facts",
    # `collect_insurance` is no longer writable (TASK-090): the convênio question
    # depends only on the clinic having convênios. The config schema still accepts
    # the key and drops it here.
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
    # `paid_notices_auto_approved` is NOT here: it is revoke-only (TASK-090), see
    # REVOKE_ONLY_TENANT_FIELDS / tenant_scalar_updates.
)

# Fields a save may switch OFF but never ON. The clinic's standing "approve billed WhatsApp
# notices" is no longer offered anywhere, so the server refuses to turn it back on (a
# stale client sending true gets 200 and the stored value is left alone); a clinic that
# still holds a true can be switched off, and reads keep returning the stored value.
REVOKE_ONLY_TENANT_FIELDS: tuple[str, ...] = ("paid_notices_auto_approved",)

PROFESSIONAL_CONFIG_FIELDS: tuple[str, ...] = (
    "specialty",
    "about",
    "context_doctor_message",
    "google_calendar_id",
    "business_hours",
    "appointment_types",
    "min_booking_notice_hours",
    "buffer_minutes",
)


async def check_appointment_type_service_ids(
    session: AsyncSession, tenant: Tenant, *patches: dict | None
) -> None:
    """Every `service_id` in these patches must name a service THIS clinic owns.

    Rejecting an unknown id matters more than it looks. `resolve_entries`
    matches by id first and falls back to the normalized NAME, so a dangling id
    does not fail loudly — it silently degrades to the pre-catalog behaviour,
    which is precisely the state the catalog exists to end. The professional
    would believe they are offering the clinic's "Limpeza" while actually
    carrying an unlinked string that no doctor-swap can match.

    Accepts several patches so the aggregate endpoint can validate the tenant
    and professional halves together, before it mutates either. Entries with no
    `service_id` are the pre-backfill norm and pass untouched; a malformed one
    reads as absent, exactly as `entry_service_id` treats it everywhere else.

    Raises `UnknownServiceIds`. Reads only — the caller still owns the
    transaction.
    """
    wanted: list[str] = []
    for patch in patches:
        for entry in (patch or {}).get("appointment_types") or []:
            if not isinstance(entry, dict):
                continue
            service_id = entry_service_id(entry)
            if service_id is not None:
                wanted.append(str(service_id))
    if not wanted:
        return

    catalog = await load_service_catalog(session, tenant.id)
    known = {str(row.id) for row in catalog}
    unknown = sorted({sid for sid in wanted if sid not in known})
    if unknown:
        raise UnknownServiceIds(unknown)


def check_service_limits(
    tenant: Tenant,
    tenant_data: dict | None,
    professional: Professional | None = None,
    professional_data: dict | None = None,
) -> None:
    """The 40-services-per-doctor limit on an `appointment_types` save (TASK-082 S4).

    "No growth past the limit" (core/catalog_limits.py): judged against what is
    stored, so a list already above 40 can be edited or shortened, never grown. The
    clinic-level legacy list is what a doctor without their own list offers, so it
    is held to the same number. A doctor going back to inheritance (`null`) is not
    counted - the inherited list is the clinic's, judged on its own save. A doctor
    who inherits is measured against the clinic list they offer today.

    Raises `CatalogLimitExceeded`. Reads only, before any mutation.
    """
    new_tenant_types = (tenant_data or {}).get("appointment_types")
    if new_tenant_types is not None:
        check_growth(
            limit=SERVICES_PER_PROFESSIONAL,
            before=entry_count(tenant.appointment_types),
            after=entry_count(new_tenant_types),
        )
    new_types = (professional_data or {}).get("appointment_types")
    if professional is not None and new_types is not None:
        current = (
            professional.appointment_types
            if professional.appointment_types is not None
            else tenant.appointment_types
        )
        check_growth(
            limit=SERVICES_PER_PROFESSIONAL,
            before=entry_count(current),
            after=entry_count(new_types),
        )


# ---------------------------------------------------------------------------
# Lookup
# ---------------------------------------------------------------------------


async def resolve_professional(
    session: AsyncSession, tenant: Tenant, professional_id: str
) -> Professional:
    """Fetch a professional, scoped to this tenant. Raises ProfessionalNotFound.

    The tenant comes from the hub token, never from the request body, and the
    ownership check compares tenant_id — so a caller cannot reach another
    clinic's professional by guessing an id.
    """
    try:
        prof_uuid = UUID(professional_id)
    except ValueError:
        # A malformed id is indistinguishable from an unknown one, on purpose.
        raise ProfessionalNotFound from None

    professional = await session.get(Professional, prof_uuid)
    if professional is None or professional.tenant_id != tenant.id:
        raise ProfessionalNotFound
    return professional


# ---------------------------------------------------------------------------
# Validation (read-only — safe to run before touching anything)
# ---------------------------------------------------------------------------


async def check_payment_settings(session: AsyncSession, tenant: Tenant, data: dict) -> None:
    """The payment-settings rules (`services/payments/settings.py`), as a READ before any
    mutation: it may ask brain-api whether the add-on is active, and the save transaction must
    not wait on that. Raises `PaymentSettingsInvalid`."""
    if not ({"payment_provider", "deposit_timing"} & data.keys()):
        return
    try:
        await payment_settings.validate_patch(session, tenant, data)
    except payment_settings.PaymentSettingsInvalid as exc:
        raise PaymentSettingsInvalid(exc.code) from None


async def check_tenant_activation(session: AsyncSession, tenant: Tenant, data: dict) -> None:
    """Run the activation gate against the tenant AS PATCHED.

    Only fires when `is_active` is explicitly `true` in the request body. A
    plain config save that omits `is_active` is always allowed, connected
    WhatsApp number or not — that invariant is contract v1 §10 and is what lets
    a clinic prepare its configuration before going live.

    ORDERING, which is load-bearing: this must run AFTER the patch's scalar
    fields have been applied to `tenant`, never before. A clinic legitimately
    sends its business_hours, its appointment_types and `is_active: true` in
    ONE request, and `can_activate` has to see the hours and types that request
    is establishing — judging the pre-patch row would reject a request that is
    in fact valid. (Checking first was tried and broke exactly that case; see
    tests/test_hub_config.py::test_put_activate_succeeds_once_prerequisites_met.)

    Rejecting after mutation costs nothing, because the caller owns the
    transaction and rolls back — the pending scalar changes are discarded
    before anything reaches the database.
    """
    if data.get("is_active") is not True:
        return
    ok, reason = cfg.can_activate(tenant)
    if not ok:
        raise ActivationBlocked(reason)


# ---------------------------------------------------------------------------
# Apply — mutate only, never commit
# ---------------------------------------------------------------------------


def _extra_reminder_state(tenant: Tenant) -> tuple[int | None, str | None, str | None]:
    """What the extra reminders' due times depend on (a change replans them)."""
    return (
        tenant.reminder_extra_days_before,
        tenant.reminder_extra_send_time,
        tenant.timezone,
    )


def _apply_extra_reminder(tenant: Tenant, data: dict) -> None:
    """The clinic's extra reminder (TASK-048 R9, spec §6.2) from a validated patch.

    The pair wins; without it, a legacy `reminder_extra_lead_minutes` from a screen older
    than R9 is translated (whole days rounded up, the stored hour kept). The legacy
    column is mirrored as days x 1440 so a code rollback plans the same day.
    """
    if "reminder_extra_days_before" in data:
        days = data["reminder_extra_days_before"]
        send_time = data.get("reminder_extra_send_time") if days is not None else None
    elif "reminder_extra_lead_minutes" in data:
        days, send_time = extra_reminder.from_legacy_lead(
            data["reminder_extra_lead_minutes"],
            current_send_time=tenant.reminder_extra_send_time,
        )
    else:
        return
    tenant.reminder_extra_days_before = days
    tenant.reminder_extra_send_time = send_time
    tenant.reminder_extra_lead_minutes = extra_reminder.legacy_lead_minutes(days)


def tenant_scalar_updates(data: dict) -> dict:
    """The `{column: value}` assignments `data` is allowed to make on a tenant.

    Plain scalar fields pass through; a revoke-only field passes only when it is False.
    """
    updates = {name: data[name] for name in TENANT_SCALAR_FIELDS if name in data}
    for name in REVOKE_ONLY_TENANT_FIELDS:
        if data.get(name) is False:
            updates[name] = False
    return updates


async def apply_tenant_config(session: AsyncSession, tenant: Tenant, data: dict) -> None:
    """Apply a validated TenantConfigUpdate dump onto `tenant`. No commit.

    `data` must come from `model_dump(exclude_unset=True)` so an absent key
    means "leave untouched" rather than "set to null" — that is what makes a
    partial PUT partial.

    Raises ActivationBlocked when the request asks to go live and the
    prerequisites do not hold. By then the scalar fields have already been
    assigned on the ORM object; the caller MUST roll back (every caller does)
    so nothing reaches the database. See check_tenant_activation for why the
    gate cannot run any earlier.
    """
    previous_extra = _extra_reminder_state(tenant)
    for field_name, value in tenant_scalar_updates(data).items():
        setattr(tenant, field_name, value)
    _apply_extra_reminder(tenant, data)

    # Budget check for the greeting's clinic slot. Runs on the PATCHED tenant
    # so a PUT that changes `clinic_name` and `clinic_description` together is
    # judged against the name it is actually saving, not the stored one.
    if "clinic_description" in data:
        region = await load_clinic_region(session, tenant)
        budget = clinic_description_budget(
            tenant.clinic_name,
            region.name if region else "",
            None,
            region.preposition if region else "em",
        )
        typed = len((tenant.clinic_description or "").strip())
        if typed > budget:
            raise ClinicDescriptionTooLong(
                f"A descrição da clínica precisa ter no máximo {budget} caracteres "
                f"(tem {typed}). A primeira mensagem do WhatsApp já usa o restante "
                "do limite de 1024 caracteres com o texto padrão."
            )

    if "greeting_intro" in data:
        # Blank is "use the default", stored as NULL so the line keeps following the roster.
        tenant.greeting_intro = (tenant.greeting_intro or "").strip() or None
        budget = greeting_intro_budget(tenant.clinic_name)
        typed = len(tenant.greeting_intro or "")
        if typed > budget:
            raise ClinicDescriptionTooLong(
                f"A apresentação da secretarIA precisa ter no máximo {budget} caracteres "
                f"(tem {typed})."
            )

    # Gate reads the patched tenant. Deactivation is never gated.
    await check_tenant_activation(session, tenant, data)

    if data.get("is_active") is True:
        tenant.is_active = True
    elif "is_active" in data:
        tenant.is_active = False

    # TASK-044 R7 (§5.B) / TASK-048 R9 (§6.2): a NEW day, hour or time zone moves the extra
    # reminders already planned, in this same transaction - a rolled-back save rolls the
    # replan back too.
    now = datetime.now(UTC)
    extra_changed = _extra_reminder_state(tenant) != previous_extra
    extra_supplied = "reminder_extra_days_before" in data or "reminder_extra_lead_minutes" in data
    # The migration keeps pending R7 due times. The next explicit reminder save
    # reconciles those rows even if the displayed day/hour pair did not change.
    if extra_changed or (
        extra_supplied
        and await reminder_schedule.pending_custom_reminders_need_replan(session, tenant, now=now)
    ):
        await reminder_schedule.replan_custom_reminders(session, tenant, now=now)


def apply_professional_config(professional: Professional, data: dict) -> None:
    """Apply a validated ProfessionalConfigUpdate dump. No commit.

    Never gated by entitlements, limits or activation — the same "a config save
    is always allowed" principle the tenant-level save follows, so a tenant
    that lost the multi_professional addon can still tidy up the rows it has.

    `data` must come from `model_dump(exclude_unset=True)`, which is what makes
    the three-state contract on `business_hours` / `appointment_types` work:
    an ABSENT key leaves the column alone, an explicit `null` writes NULL (back
    to inheriting the clinic's legacy column), and `{}` / `[]` writes an empty
    OWN override. `setattr` with `None` is therefore a deliberate,
    contract-visible operation here, not a bug — see ProfessionalConfigUpdate's
    docstring and the NULL-versus-EMPTY note in services/tenant_config.py.
    """
    for field_name in PROFESSIONAL_CONFIG_FIELDS:
        if field_name in data:
            value = data[field_name]
            if field_name == "appointment_types" and isinstance(value, list):
                # `unit_terms` / `apply_to_all` are wire-only (TASK-085): they go to
                # professional_service_unit_terms via `apply_unit_terms`, never into the JSON.
                value = unit_terms_service.strip_unit_fields(value)
                value = unit_terms_service.keep_stored_blocked_weekdays(
                    value, professional.appointment_types
                )
            setattr(professional, field_name, value)


# ---------------------------------------------------------------------------
# Observability — categorical only
# ---------------------------------------------------------------------------


def config_source_fields(professional: Professional) -> dict[str, str]:
    """Where this professional's hours/services resolve FROM, for a log line.

    `"tenant"` means inherited (the column is NULL), `"professional"` means an
    own value — including an own EMPTY one, which is the whole point: a save
    that empties a professional's hours is visible in the logs as
    `professional`, not as a silent return to the clinic's legacy config.

    Two fixed enum values and nothing else. No weekday, no service name, no
    price, no count of anything a patient said — the values themselves are the
    clinic's configuration and never belong in a log.
    """
    return {
        "business_hours_source": (
            "tenant" if cfg.professional_inherits_business_hours(professional) else "professional"
        ),
        "appointment_types_source": (
            "tenant"
            if cfg.professional_inherits_appointment_types(professional)
            else "professional"
        ),
    }


# ---------------------------------------------------------------------------
# Read models — the single source both the GETs and the PUT responses use, so
# "what a save returned" and "what a later GET returns" cannot disagree.
# ---------------------------------------------------------------------------


async def tenant_read_model(session: AsyncSession, tenant: Tenant) -> TenantConfigRead:
    region = await load_clinic_region(session, tenant)
    place = region.name if region else ""
    preposition = region.preposition if region else "em"
    connected = await cfg.has_google_refresh_token(session, tenant.id)
    asaas_connected = await cfg.has_asaas_api_key(session, tenant.id)
    # The same "one active doctor" rule the first contact uses (booking_scope).
    sole = sole_active_professional(await cfg.list_active_professionals(session, tenant.id))
    sole_pair = (sole.name, sole.specialty) if sole and (sole.name or "").strip() else None
    return TenantConfigRead(
        clinic_name=tenant.clinic_name,
        contact_email=tenant.contact_email,
        operating_channel=tenant.operating_channel,
        available_operating_channels=available_operating_channels(),
        clinic_description=tenant.clinic_description,
        # Rendered SERVER-SIDE, by the same function the worker sends, so the
        # preview the clinic approves in the hub and the message the patient
        # receives cannot drift. The alternative — re-typing the frame in the
        # frontend — guarantees they eventually do.
        greeting_preview_template=greeting_preview_template(
            tenant.clinic_name, place, preposition
        ),
        clinic_description_max=clinic_description_budget(
            tenant.clinic_name, place, None, preposition
        ),
        greeting_intro=tenant.greeting_intro,
        greeting_intro_default=default_intro(
            tenant.clinic_name, tenant.clinic_description, place, sole_pair, preposition
        ),
        greeting_intro_max=greeting_intro_budget(tenant.clinic_name),
        greeting_intro_template=greeting_intro_template(tenant.clinic_name),
        returning_greeting_message=tenant.returning_greeting_message,
        persona_notes=tenant.persona_notes,
        post_consult_message=tenant.post_consult_message,
        post_consult_knowledge=tenant.post_consult_knowledge,
        language=tenant.language,
        timezone=tenant.timezone,
        google_calendar_id=tenant.google_calendar_id,
        google_calendar_mode=tenant.google_calendar_mode,
        appointment_duration_min=tenant.appointment_duration_min,
        business_hours=tenant.business_hours or {},
        appointment_types=tenant.appointment_types or [],
        initial_flows=tenant.initial_flows or {},
        address=tenant.address,
        clinic_facts=tenant.clinic_facts,
        # Legacy constant: the question depends only on the clinic having convênios (TASK-090).
        collect_insurance=True,
        is_active=tenant.is_active,
        calendar_connected=connected,
        calendar_backend="google" if connected else "local",
        pix_deposit_enabled=tenant.pix_deposit_enabled,
        pix_deposit_percent=tenant.pix_deposit_percent,
        pix_refund_window_hours=tenant.pix_refund_window_hours,
        pix_difference_refund_min_days=tenant.pix_difference_refund_min_days,
        pix_retention_policy=tenant.pix_retention_policy,
        pix_partial_refund_percent=tenant.pix_partial_refund_percent,
        pix_reschedule_limit=tenant.pix_reschedule_limit,
        payment_provider=tenant.payment_provider,
        deposit_timing=tenant.deposit_timing,
        deposit_hold_ttl_minutes=tenant.deposit_hold_ttl_minutes,
        asaas_connected=asaas_connected,
        paid_notices_auto_approved=bool(tenant.paid_notices_auto_approved),
        reminders_v2_enabled=bool(tenant.reminders_v2_enabled),
        reminder_extra_lead_minutes=tenant.reminder_extra_lead_minutes,
        reminder_extra_days_before=tenant.reminder_extra_days_before,
        reminder_extra_send_time=tenant.reminder_extra_send_time,
    )


async def professional_list_item(
    session: AsyncSession, professional: Professional, tenant: Tenant
) -> ProfessionalListItem:
    completeness = await cfg.professional_completeness_item(session, professional, tenant)
    readiness = await professional_readiness(session, tenant, professional)
    return ProfessionalListItem(
        id=str(professional.id),
        name=professional.name,
        google_calendar_id=professional.google_calendar_id,
        is_active=professional.is_active,
        created_at=professional.created_at,
        specialty=professional.specialty,
        about=professional.about,
        context_doctor_message=professional.context_doctor_message,
        min_booking_notice_hours=professional.min_booking_notice_hours,
        buffer_minutes=professional.buffer_minutes,
        # The stored OWN value, flattened for older clients, PLUS the flag that
        # says whether that flatness is inheritance or an empty override. Both
        # flags come from the same predicates the runtime resolvers use, so the
        # wire can never claim one thing while the bot does another.
        business_hours=professional.business_hours or {},
        business_hours_inherited=cfg.professional_inherits_business_hours(professional),
        appointment_types=await unit_terms_service.entries_with_terms(
            session, professional, professional.appointment_types or []
        ),
        appointment_types_inherited=cfg.professional_inherits_appointment_types(professional),
        has_calendar=completeness.has_calendar,
        calendar_source=await cfg.professional_calendar_source(session, professional, tenant),
        has_hours=completeness.has_hours,
        has_services=completeness.has_services,
        complete=completeness.complete,
        requires_self_setup=bool(professional.requires_self_setup),
        booking_ready=readiness.ready,
        missing=list(readiness.missing),
    )
