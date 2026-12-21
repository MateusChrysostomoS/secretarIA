"""Request/response schemas for the doctor-hub config endpoints.

All domain *shape* validation lives here (window end > start, no overlaps,
duration > 0, valid timezone, known weekday keys). The cross-cutting activation
rule (cannot go live without a connected Calendar) needs the DB and lives in
services/tenant_config.py instead.
"""

from datetime import time
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator, model_validator

from secretaria.core.extra_reminder import EXTRA_DAYS_MAX, EXTRA_DAYS_MIN, is_valid_send_time
from secretaria.core.whatsapp_limits import (
    MAX_BUTTON_LABEL_CHARS,
    MAX_BUTTONS_PER_MESSAGE as MAX_GREETING_BUTTONS,
    MAX_INTERACTIVE_BODY_CHARS,
)
from secretaria.schemas.clinic_facts import ClinicFacts
from secretaria.schemas.operating_channel import OperatingChannel

# Convention: lowercase English weekday names, Monday-first.
WEEKDAYS: tuple[str, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

_HHMM = r"^\d{2}:\d{2}$"

# Re-exported under this module's historical names so hub validation and its
# tests keep importing from here, while core/whatsapp_limits.py stays the ONE
# place the numbers are written down (and the one the send path reads).
MAX_GREETING_WITH_BUTTONS_CHARS = MAX_INTERACTIVE_BODY_CHARS

__all__ = [
    "MAX_BUTTON_LABEL_CHARS",
    "MAX_GREETING_BUTTONS",
    "MAX_GREETING_WITH_BUTTONS_CHARS",
]


def _parse_hhmm(value: str) -> time:
    """Parse an "HH:MM" string into a time, raising ValueError if out of range."""
    hour_str, minute_str = value.split(":")
    return time(int(hour_str), int(minute_str))


def clean_requirements(value: list[str]) -> list[str]:
    """Trim items, drop blanks, and cap count/length.

    ONE rule, shared by every surface that accepts pre-consult orientations:
    the per-professional/tenant `AppointmentType` below and the canonical
    catalog's `ServiceCreate`/`ServiceUpdate` (schemas/service.py). They
    describe the same field and must not drift apart — same reasoning as
    `schemas/professional.py` importing `AppointmentType` rather than
    redeclaring it.
    """
    cleaned = [v.strip() for v in value if v and v.strip()]
    for item in cleaned:
        if len(item) > 300:
            raise ValueError(f"requirement {item!r} exceeds 300 characters")
    if len(cleaned) > 20:
        raise ValueError("at most 20 requirements allowed")
    return cleaned


class TimeWindow(BaseModel):
    """A single availability window within a day (local clinic time)."""

    start: str = Field(pattern=_HHMM, description='"HH:MM", e.g. "08:00"')
    end: str = Field(pattern=_HHMM, description='"HH:MM", e.g. "12:00"')

    @model_validator(mode="after")
    def _end_after_start(self) -> "TimeWindow":
        if _parse_hhmm(self.end) <= _parse_hhmm(self.start):
            raise ValueError(f"window end {self.end!r} must be after start {self.start!r}")
        return self


class AppointmentType(BaseModel):
    """A bookable reason for a consult, with its own duration.

    `service_id` is what makes two professionals' "Limpeza" provably the SAME
    service (models/service.py, services/service_catalog.py). Optional, because
    every entry written before the catalog existed lacks one and still resolves
    by normalized name — but a client that sends it is the only way the link is
    ever written, so it must survive validation. Without this field Pydantic
    would drop it silently (`extra="ignore"` is the default) and the catalog
    could never be reached from the hub at all.

    Kept as `str`, not `UUID`: the value round-trips through a JSON column, and
    `service_catalog.entry_service_id` already parses it tolerantly so a
    malformed one reads as "not linked" rather than exploding a booking.
    """

    name: str = Field(min_length=1, max_length=120)
    service_id: str | None = Field(default=None, max_length=64)
    description: str | None = None
    duration_min: int = Field(gt=0, le=600)
    is_active: bool = True
    sort_order: int = 0
    # Display price shown in the service catalog, e.g. "R$ 250,00". Free text so
    # the clinic controls formatting/currency.
    price: str | None = Field(default=None, max_length=40)
    # Longer copy shown on the service detail step of the deterministic flow.
    long_description: str | None = Field(default=None, max_length=2000)
    # Short pre-consult orientations shown to the patient, e.g. "Jejum de 8 horas".
    requirements: list[str] = Field(default_factory=list)

    @field_validator("requirements")
    @classmethod
    def _check_requirements(cls, value: list[str]) -> list[str]:
        return clean_requirements(value)


def _validate_business_hours(value: dict[str, list[TimeWindow]]) -> dict[str, list[TimeWindow]]:
    """Reject unknown weekday keys and overlapping windows within a day.

    A weekday sent with NO window (`"monday": []`) is dropped, not stored. Every
    reader already treats it exactly like an absent key (closed that day:
    tenant_config._filter_active_hours, the flow's hours text, the human-backup
    plugin), so dropping it loses nothing — and storing it was how a console
    that showed a day "aberto" with no time range persisted a schedule that
    looked configured and offered nothing (production, 2026-10-20). Normalized
    rather than refused: the server cannot tell "opened without a range" from
    "closed", only the screen can, so the screen validates (the console blocks
    the save and names the day) and the server keeps one canonical shape.
    """
    for day, windows in value.items():
        if day not in WEEKDAYS:
            raise ValueError(f"unknown weekday {day!r}; expected one of {WEEKDAYS}")
        ranges = sorted((_parse_hhmm(w.start), _parse_hhmm(w.end)) for w in windows)
        for (_, prev_end), (next_start, _) in zip(ranges, ranges[1:], strict=False):
            if next_start < prev_end:
                raise ValueError(f"overlapping availability windows on {day!r}")
    return {day: windows for day, windows in value.items() if windows}


class TenantAddress(BaseModel):
    """Clinic's physical address (contract v1 §10). Every field optional —
    a clinic may fill in only what it has (e.g. no `complement`)."""

    line: str | None = Field(default=None, max_length=255)
    complement: str | None = Field(default=None, max_length=255)
    neighborhood: str | None = Field(default=None, max_length=120)
    city: str | None = Field(default=None, max_length=120)
    state: str | None = Field(default=None, max_length=60)
    postal_code: str | None = Field(default=None, max_length=20)


class TenantConfigUpdate(BaseModel):
    """PUT body. Every field is optional — only provided fields are updated.

    `business_hours` and `appointment_types` are replaced wholesale (the JSON
    model edits the whole collection at once). CRITICAL invariant (contract
    v1 §10): the can_activate gate below only fires when `is_active` is
    EXPLICITLY `true` in the request body — a plain config save (this whole
    class's purpose) that omits `is_active`, including one that only sets
    `address`/`insurances`/`collect_insurance`, is ALWAYS allowed regardless
    of whether the WhatsApp number is connected yet. See api/hub/config.py's
    `update_config`.
    """

    # The ONE clinic-authored slot in the first-contact greeting frame (see
    # services/greeting_template.py). `greeting_message` is INTENTIONALLY gone
    # from this payload, exactly as `greeting_buttons` went before it: the
    # first-contact greeting is now product copy, not clinic free text. A PUT
    # that still sends it is ignored silently rather than rejected, so an older
    # frontend build cannot 422 on save mid-deploy.
    #
    # The 4000 here is only the coarse Pydantic floor. The REAL cap is
    # per-clinic — it shrinks as `clinic_name` grows — so it cannot be
    # expressed on the field: it is enforced in services/tenant_config.py,
    # the layer that actually has the tenant row.
    clinic_description: str | None = Field(default=None, max_length=4000)
    # TASK-126: the whole presentation line; null/blank = the default. Coarse cap only, the real
    # one is per clinic (services/hub_configuration.py).
    greeting_intro: str | None = Field(default=None, max_length=4000)
    returning_greeting_message: str | None = Field(default=None, max_length=4000)
    persona_notes: str | None = Field(default=None, max_length=4000)
    post_consult_message: str | None = Field(default=None, max_length=4000)
    post_consult_knowledge: str | None = Field(default=None, max_length=4000)
    language: str | None = Field(default=None, max_length=8)
    timezone: str | None = None
    google_calendar_id: str | None = Field(default=None, max_length=255)
    # "per_professional" (default) | "shared_account" — see
    # services/tenant_config.py's routing rule. Switching modes is
    # non-destructive: never touches tokens or professional.google_calendar_id.
    google_calendar_mode: Literal["per_professional", "shared_account"] | None = None
    appointment_duration_min: int | None = Field(default=None, gt=0, le=600)
    business_hours: dict[str, list[TimeWindow]] | None = None
    appointment_types: list[AppointmentType] | None = None
    initial_flows: dict | None = None
    # Clinic physical address. NULL/omitted = leave untouched (or "not
    # collected yet" on first save).
    address: TenantAddress | None = None
    clinic_facts: ClinicFacts | None = None
    # TASK-008: `insurances` (free-text convênio names) is GONE from this
    # payload on purpose - it used to pass through `sync_legacy_insurances`,
    # which could silently re-derive the clinic's `tenant_insurance_plans` set
    # from stale strings on any save (docs/CHECKPOINT_convenio_catalogo.md,
    # Reviewer finding M3, TASK-006). This model has no `extra="forbid"` (see
    # its class docstring), so a frontend still sending the old field is
    # silently IGNORED, not rejected - the same "retired field" treatment
    # `greeting_buttons` already gets here. Convênio has its own dedicated
    # endpoints now: api/hub/insurance.py.
    #
    # TASK-090: ACCEPTED but IGNORED (an old front may still send it). The convênio
    # question during booking is immutable: asked whenever the clinic has convênios.
    # See services/hub_configuration.py::TENANT_SCALAR_FIELDS (not listed there).
    collect_insurance: bool | None = None
    # --- Pix deposit (sinal) policy — services/payments/deposit_lifecycle.py ---
    pix_deposit_enabled: bool | None = None
    pix_deposit_percent: int | None = Field(default=None, ge=1, le=100)
    pix_refund_window_hours: int | None = Field(default=None, ge=0)
    pix_difference_refund_min_days: int | None = Field(default=None, ge=0, le=60)
    pix_retention_policy: Literal["total", "partial"] | None = None
    pix_partial_refund_percent: int | None = Field(default=None, ge=1, le=100)
    pix_reschedule_limit: int | None = Field(default=None, ge=0)
    # --- How the deposit is charged (TASK-017; rules in services/payments/settings.py) ---
    # Which PSP; `deposit_timing` "before" = the consultation is confirmed only after the Pix is
    # paid, "after" = confirm first (today); the Pix / slot window in minutes, 30-120.
    payment_provider: Literal["asaas", "mercadopago"] | None = None
    deposit_timing: Literal["before", "after"] | None = None
    deposit_hold_ttl_minutes: int | None = Field(default=None, ge=30, le=120)
    # TASK-032 R7 (spec 2026-10-09 §2/§3): "não perguntar novamente" - the clinic's
    # standing yes to BILLED WhatsApp notices outside the 24 h window. Absent = left
    # untouched; an explicit null is refused below (the column is NOT NULL).
    paid_notices_auto_approved: bool | None = None
    # TASK-048 R9 (spec 2026-10-09 §6.2): the clinic's extra ("custom") reminder as
    # "N dias antes, às HH:MM" in its time zone. The two keys travel TOGETHER: both null =
    # no extra reminder, both set = on (validated below). Absent = untouched. A change
    # (or a `timezone` change) replans the still-pending extra reminders
    # (services/reminder_schedule.py::replan_custom_reminders). `reminders_v2_enabled`
    # is deliberately NOT accepted here: the owner turns reminders on per clinic
    # (spec 4.5) - a PUT that sends it is ignored like any unknown key.
    reminder_extra_days_before: int | None = Field(
        default=None, ge=EXTRA_DAYS_MIN, le=EXTRA_DAYS_MAX
    )
    reminder_extra_send_time: str | None = None
    # LEGACY (TASK-044 R7): minutes before, still accepted from a screen older than R9
    # and translated by services/hub_configuration.py (core/extra_reminder.py::
    # from_legacy_lead). Ignored when the pair above is in the same body.
    reminder_extra_lead_minutes: int | None = Field(default=None, ge=1500, le=20160)
    is_active: bool | None = None

    @field_validator("initial_flows")
    @classmethod
    def _check_initial_flows(cls, value: dict | None) -> dict | None:
        """Light shape check for the deterministic-flow config blob."""
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("initial_flows must be an object")
        buttons = value.get("buttons")
        if buttons is not None:
            if not isinstance(buttons, list) or len(buttons) > MAX_GREETING_BUTTONS:
                raise ValueError(
                    f"initial_flows.buttons must be a list of at most {MAX_GREETING_BUTTONS} labels"
                )
            for label in buttons:
                if not isinstance(label, str) or not label.strip():
                    raise ValueError("initial_flows.buttons labels must be non-empty strings")
                if len(label.strip()) > MAX_BUTTON_LABEL_CHARS:
                    raise ValueError(
                        f"initial_flows.buttons label {label!r} exceeds "
                        f"{MAX_BUTTON_LABEL_CHARS} characters (WhatsApp button limit)"
                    )
        return value

    @field_validator("business_hours")
    @classmethod
    def _check_business_hours(
        cls, value: dict[str, list[TimeWindow]] | None
    ) -> dict[str, list[TimeWindow]] | None:
        return None if value is None else _validate_business_hours(value)

    @model_validator(mode="after")
    def _check_greeting_within_button_cap(self) -> "TenantConfigUpdate":
        """The greeting always ships with fixed action buttons attached.

        Since the fixed-greeting-buttons round (see
        docs/CHECKPOINT_fixed_greeting_buttons.md), the greeting is ALWAYS
        sent with the product-defined action buttons
        (workers/tasks.py::_greeting_buttons_for) - there is no more "buttons
        vs plain text" choice for the hub to make. So it must unconditionally
        fit WhatsApp's smaller interactive-body cap (1024 chars), not the
        plain 4096-char text cap the Field on its own allows.

        Only `returning_greeting_message` is checked here now. The
        first-contact greeting is no longer a field on this payload at all
        (it is the rendered frame), and its clinic-authored slot,
        `clinic_description`, needs the tenant's own `clinic_name` to know
        its budget - a value this schema does not have. That check therefore
        lives in services/tenant_config.py::apply_tenant_config.
        """
        for value in (self.returning_greeting_message,):
            if value is not None and len(value) > MAX_GREETING_WITH_BUTTONS_CHARS:
                raise ValueError(
                    f"greeting must be at most {MAX_GREETING_WITH_BUTTONS_CHARS} "
                    f"characters (it is always sent with action buttons attached)"
                )
        return self

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return value
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"unknown IANA timezone {value!r}") from exc
        return value

    @model_validator(mode="before")
    @classmethod
    def _new_extra_pair_supersedes_legacy(cls, value: Any) -> Any:
        # The new pair wins before validation of an obsolete, ignored legacy key.
        if isinstance(value, dict) and "reminder_extra_days_before" in value:
            return {k: v for k, v in value.items() if k != "reminder_extra_lead_minutes"}
        return value

    @field_validator("reminder_extra_send_time")
    @classmethod
    def _send_time_on_the_grid(cls, value: str | None) -> str | None:
        if value is not None and not is_valid_send_time(value):
            raise ValueError(
                "reminder_extra_send_time must be HH:MM between 06:00 and 22:00, in 15-minute steps"
            )
        return value

    @model_validator(mode="after")
    def _extra_reminder_pair_travels_together(self) -> "TenantConfigUpdate":
        sent = {"reminder_extra_days_before", "reminder_extra_send_time"} & self.model_fields_set
        if not sent:
            return self
        if len(sent) == 1:
            raise ValueError(
                "reminder_extra_days_before and reminder_extra_send_time travel together"
            )
        if (self.reminder_extra_days_before is None) != (self.reminder_extra_send_time is None):
            raise ValueError(
                "reminder_extra_days_before and reminder_extra_send_time are both null (off) "
                "or both set"
            )
        return self

    @field_validator("paid_notices_auto_approved")
    @classmethod
    def _paid_flag_is_true_or_false(cls, value: bool | None) -> bool:
        if value is None:
            raise ValueError("paid_notices_auto_approved must be true or false")
        return value


class TenantConfigRead(BaseModel):
    """GET/PUT response. Never includes secrets — only a `calendar_connected` flag.

    `greeting_buttons` is INTENTIONALLY absent: the greeting's buttons are a
    fixed, product-defined set (workers/tasks.py::_greeting_buttons_for), not
    hub-editable, so there is nothing left for this response to report - see
    docs/CHECKPOINT_fixed_greeting_buttons.md for the full contract change.
    """

    clinic_name: str
    # Read-only here: the clinic's operational e-mail (payment/booking/handoff alerts). The only
    # writer is PATCH /tenants/me/contact-email, so a config save can never clobber it.
    contact_email: str | None = None
    # TASK-084, read-only here: where the secretarIA serves this clinic's patients, and the
    # channels it may choose right now (released ones only, fixed order). The only writer is
    # PATCH /tenants/me/operating-channel; a config save never touches it.
    operating_channel: OperatingChannel = "brain_message"
    available_operating_channels: list[OperatingChannel] = Field(
        default_factory=lambda: ["brain_message"]
    )
    # The clinic's own slot in the greeting frame, plus everything the hub UI
    # needs to show the clinic exactly what its patients will receive WITHOUT
    # re-typing the frame in TypeScript. `greeting_preview_template` is the
    # real message (same function the worker sends) with the clinic's slot
    # replaced by `greeting_template.PREVIEW_PLACEHOLDER`, so the hub can
    # interpolate what the clinic is TYPING and show a live preview. Serving a
    # fully-rendered string instead would force the frontend to re-type 800+
    # characters of frame copy, which guarantees preview and reality drift
    # apart the first time either is edited. `clinic_description_max` is this
    # clinic's remaining budget, which shrinks as `clinic_name` grows. Both are
    # DERIVED and read-only; a PUT that sends them is ignored.
    clinic_description: str | None
    greeting_preview_template: str
    clinic_description_max: int
    # TASK-126: the clinic's presentation line (null = default), what the default says now, how
    # long the line may be, and the frame with `{{apresentacao}}` where the line goes.
    greeting_intro: str | None = None
    greeting_intro_default: str = ""
    greeting_intro_max: int = 0
    greeting_intro_template: str = ""
    returning_greeting_message: str | None
    persona_notes: str | None
    post_consult_message: str | None
    post_consult_knowledge: str | None
    language: str
    timezone: str
    google_calendar_id: str
    google_calendar_mode: str
    appointment_duration_min: int
    business_hours: dict
    appointment_types: list
    initial_flows: dict
    # Whatever is stored, in any shape: the AI reads these as free text, so a value that is
    # not an object must not turn the whole configuration read into a 500.
    address: Any = None
    clinic_facts: Any = None
    # Legacy, returned only for old fronts; it no longer drives anything (TASK-090).
    collect_insurance: bool
    is_active: bool
    # True when a Google Calendar refresh token is stored for this tenant.
    calendar_connected: bool
    # Native agenda (2026-10-20): where the CLINIC's own agenda lives - "google" while a
    # clinic token is stored (a revoked one included: it fails loudly, it never falls
    # back), else "local", the secretarIA's own agenda (services/local_calendar.py).
    # Read-only/derived, like `calendar_connected`. A per_professional doctor with his
    # own Google account is Google-backed either way (`calendar_source` on his row).
    calendar_backend: Literal["google", "local"] = "local"
    # --- Pix deposit (sinal) policy — services/payments/deposit_lifecycle.py ---
    pix_deposit_enabled: bool
    pix_deposit_percent: int
    pix_refund_window_hours: int
    pix_retention_policy: str
    pix_partial_refund_percent: int
    pix_reschedule_limit: int
    # TASK-017. Defaults keep an older constructor call valid.
    payment_provider: str = "asaas"
    deposit_timing: str = "after"
    deposit_hold_ttl_minutes: int = 30
    pix_difference_refund_min_days: int = 2
    # True when an Asaas API key is stored for this tenant. Read-only/derived
    # (from has_asaas_api_key) — NOT declared on TenantConfigUpdate, so a PUT
    # can never flip it; it only ever changes via
    # POST /internal/tenants/{id}/asaas-connection.
    asaas_connected: bool
    # TASK-032 R7: the clinic's standing authorisation for billed notices (see
    # TenantConfigUpdate). Defaulted so an older reader building this model never 500s.
    paid_notices_auto_approved: bool = False
    # TASK-044 R7: the reminder switch (READ-ONLY here) and the extra reminder's lead
    # (None = no extra reminder). Defaulted so an older reader never 500s.
    reminders_v2_enabled: bool = False
    reminder_extra_lead_minutes: int | None = None
    # TASK-048 R9: the extra reminder as "N days before, at HH:MM" (both None = off).
    # `reminder_extra_lead_minutes` above is now the LEGACY mirror (days x 1440) kept for
    # a screen older than R9; remove it together with the legacy column.
    reminder_extra_days_before: int | None = None
    reminder_extra_send_time: str | None = None
