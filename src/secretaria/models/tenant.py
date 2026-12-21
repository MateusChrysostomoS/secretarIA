"""Tenant model - one clinic, with its own WhatsApp Business credentials."""

import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from secretaria.core.database import Base
from secretaria.models.insurance import INSURANCE_MODES

# Where the secretarIA serves this clinic's patients (TASK-084, owner 2026-11-14): the
# Portal Brain chat or WhatsApp. Same strings as `Patient.channel`
# (services/channel_sender.py::CHANNEL_*). Being a VALUE here does not make a channel
# selectable: services/operating_channel.py::RELEASED_OPERATING_CHANNELS decides that.
OPERATING_CHANNEL_PORTAL = "brain_message"
OPERATING_CHANNEL_WHATSAPP = "whatsapp"
OPERATING_CHANNELS: tuple[str, ...] = (OPERATING_CHANNEL_PORTAL, OPERATING_CHANNEL_WHATSAPP)


class Tenant(Base):
    """A clinic using SecretarIA.

    The system is multi-tenant in the data model. For the MVP a single tenant
    is configured via environment variables.
    """

    __tablename__ = "tenants"
    __table_args__ = (
        # Onboarding (brain-api-mediated) creates a tenant row BEFORE its
        # WhatsApp number is connected, so phone_number_id is nullable and
        # many tenants may simultaneously be NULL (not yet connected).
        # Uniqueness therefore only applies to CONNECTED tenants - a plain
        # UniqueConstraint would reject a second NULL. Both postgresql_where
        # (prod/dev Postgres) and sqlite_where (the in-memory test engine,
        # Base.metadata.create_all) are set so the partial index is honored
        # on whichever dialect actually creates the table.
        Index(
            "uq_tenants_phone_number_id_not_null",
            "phone_number_id",
            unique=True,
            postgresql_where=text("phone_number_id IS NOT NULL"),
            sqlite_where=text("phone_number_id IS NOT NULL"),
        ),
        CheckConstraint(
            "insurance_mode IS NULL OR insurance_mode IN ("
            + ", ".join(f"'{mode}'" for mode in INSURANCE_MODES)
            + ")",
            name="ck_tenants_insurance_mode",
        ),
        CheckConstraint(
            "operating_channel IN ("
            + ", ".join(f"'{channel}'" for channel in OPERATING_CHANNELS)
            + ")",
            name="ck_tenants_operating_channel",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    clinic_name: Mapped[str] = mapped_column(String(255))
    # The WhatsApp phone_number_id (NOT the phone number). NULL until the
    # tenant completes the embedded-signup/Coexistence connection step - see
    # workers/tasks.py:_resolve_tenant, which never matches a NULL row.
    phone_number_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    waba_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The WhatsApp access token does NOT live here: it is Fernet-encrypted at rest as
    # `tenant_credentials.waba_token_encrypted` (tenant-secrets-encryption skill) and
    # decrypted ONLY via services/tenant_config.get_waba_token.
    # Feature flag: only call the Precheck service when enabled for this tenant.
    precheck_enabled: Mapped[bool] = mapped_column(default=False)

    # --- Tenant config (edited via the doctor hub; all non-sensitive) ---
    # The ONE clinic-authored slot in the first-contact greeting: what this
    # clinic offers, its values, a differentiator. Rendered INTO the fixed
    # product frame (services/greeting_template.py::GREETING_FRAME), which
    # supplies everything around it - the automated-assistant disclosure, the
    # "no medical advice here" line, the button guidance, the emergency
    # escape. Deliberately short: the greeting always ships with action
    # buttons, so the WHOLE rendered message must fit WhatsApp's 1024-char
    # interactive body, leaving ~180 chars here. The per-clinic budget is
    # computed by greeting_template.clinic_description_budget (it shrinks as
    # clinic_name grows) and enforced in services/tenant_config.py, which is
    # where the tenant row - and therefore the name - is actually available.
    clinic_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    # The clinic's own presentation line, replacing the whole "Sou a SecretarIA, assistente
    # virtual ..." sentence of the greeting (TASK-126). NULL = the default line, which keeps
    # following the doctor's name, specialty and city. The frame around it (automated-assistant
    # disclosure, emergency escape) is never editable.
    greeting_intro: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Greeting sent to a patient who has contacted the clinic before (a known
    # patient starting a fresh conversation). Supports a `{{name}}` placeholder
    # substituted with the patient's stored name (or "" when unknown). NULL =
    # returning patients fall through to the normal first-contact path.
    returning_greeting_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # ORPHANED as of the fixed-greeting-buttons round (see
    # docs/CHECKPOINT_fixed_greeting_buttons.md) - no code reads or writes
    # this column anymore. The greeting's buttons are now a FIXED,
    # product-defined set (workers/tasks.py::_greeting_buttons_for), not the
    # clinic's own free text; the hub PUT no longer accepts this field. Kept
    # (not dropped) for a future cleanup migration only - do not reintroduce
    # a read/write path onto it without re-reading that checkpoint doc.
    greeting_buttons: Mapped[list] = mapped_column(JSON, server_default=text("'[]'"), default=list)
    # Tone/persona instructions injected into the system prompt (LLM interprets).
    persona_notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Copy the secretary will send after a consult. Sending itself is wired by
    # a later feature - this column is only persisted + surfaced (doctor hub)
    # for now, no runtime use.
    post_consult_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Free-text reference knowledge the LLM MAY consult to answer post-consult
    # questions (recovery care, return-visit norms, how exam results are
    # delivered). Injected into the system prompt only on qualifying turns -
    # see ai/prompts.py::_format_post_consult_knowledge.
    post_consult_knowledge: Mapped[str | None] = mapped_column(Text, nullable=True)
    language: Mapped[str] = mapped_column(String(8), server_default="pt-BR", default="pt-BR")
    timezone: Mapped[str] = mapped_column(
        String(64), server_default="America/Sao_Paulo", default="America/Sao_Paulo"
    )
    # Fallback consult duration used when no appointment type applies.
    appointment_duration_min: Mapped[int] = mapped_column(Integer, server_default="30", default=30)
    # Per-weekday availability windows, e.g.
    #   {"monday": [{"start": "08:00", "end": "12:00"}, ...], "tuesday": [...], ...}
    business_hours: Mapped[dict] = mapped_column(JSON, server_default=text("'{}'"), default=dict)
    # Bookable reasons, e.g.
    #   [{"name": "Primeira consulta", "description": "...",
    #     "duration_min": 40, "is_active": true, "sort_order": 0,
    #     "requirements": ["Jejum de 8 horas"]}, ...]
    appointment_types: Mapped[list] = mapped_column(JSON, server_default=text("'[]'"), default=list)
    google_calendar_id: Mapped[str] = mapped_column(
        String(255), server_default="primary", default="primary"
    )
    # Google Calendar integration mode (doctor hub `/tenants/me/config`):
    #   "per_professional" (default) — existing behaviour, unchanged. Each
    #     professional may connect their own Google account
    #     (professional_credentials); falls back to the clinic's own token.
    #   "shared_account" — the clinic connects ONE Google account and
    #     secretarIA creates a secondary Google Calendar per professional
    #     inside it (services/tenant_config.py::ensure_professional_secondary_calendar).
    # Switching modes is NON-DESTRUCTIVE: it never touches tokens or
    # professional.google_calendar_id, only which hub flow is offered — see
    # docs/CHECKPOINT_google_calendar_modes.md for the full routing rule.
    google_calendar_mode: Mapped[str] = mapped_column(
        String(32), server_default="per_professional", default="per_professional"
    )
    # Gates whether the bot answers for this tenant. Cannot be true without a
    # connected Calendar + at least one active appointment type and window.
    is_active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"), default=False)
    # Deterministic (zero-LLM) entry flows configuration. Shape, e.g.:
    #   {"enabled": true, "menu_label": "Como posso te ajudar?",
    #    "buttons": ["Serviços e Custo", "Horários", "Outro"]}
    # Empty dict / "enabled" false = the legacy full-LLM path is used.
    initial_flows: Mapped[dict] = mapped_column(JSON, server_default=text("'{}'"), default=dict)

    # Optional email address for operational alerts (e.g. calendar access lost).
    contact_email: Mapped[str | None] = mapped_column(String(254), nullable=True)

    # Which EHR provider (plugins/ehr.py's PROVIDERS registry key, e.g.
    # "iclinic") this tenant pushes booked appointments to. NULL = the `ehr`
    # addon's post_booking hook no-ops (no provider selected yet).
    ehr_provider: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # LEGACY STUB FIELD — retained, not read by any live code path. Used to be
    # the clinic's own Pix key (email/phone/random key/CPF-CNPJ), embedded
    # verbatim in the old message-only `pix_whatsapp` plugin's deposit-ask text
    # (services/payments/pix.py, deleted). The real Pix deposit lifecycle
    # (plugins/pix_deposit.py, services/payments/deposit_lifecycle.py) charges
    # via Asaas instead and never reads this column. A PUBLIC payment address,
    # not a secret credential — unlike the encrypted tenant_credentials
    # columns, it lives here in plaintext (still never logged in full, out of
    # caution, on the rare admin surface that might still display it).
    pix_key: Mapped[str | None] = mapped_column(String(140), nullable=True)

    # --- Pix deposit (sinal) lifecycle config (services/payments/deposit_lifecycle.py) ---
    # Master switch: whether maybe_create_deposit ever creates a real Asaas
    # charge for this tenant. False = the whole feature no-ops.
    pix_deposit_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    # Percent of the matched appointment_type's price charged as the deposit.
    pix_deposit_percent: Mapped[int] = mapped_column(Integer, server_default="30", default=30)
    # Hours before the appointment start within which a cancellation still
    # gets a FULL refund (see deposit_lifecycle.on_appointment_cancelled).
    pix_refund_window_hours: Mapped[int] = mapped_column(Integer, server_default="24", default=24)
    # Days before the appointment from which a service change to a CHEAPER service asks the
    # patient whether they want the sinal difference back (0 = always ask; the R$ 10 floor still
    # applies - services/payments/service_change_policy.py). Closer than this, the clinic keeps it.
    pix_difference_refund_min_days: Mapped[int] = mapped_column(
        Integer, server_default="2", default=2
    )
    # "total" (clinic keeps the whole deposit) | "partial" (see
    # pix_partial_refund_percent) — applied when a cancellation lands OUTSIDE
    # the refund window (i.e. too close to the appointment).
    pix_retention_policy: Mapped[str] = mapped_column(
        String(16), server_default="total", default="total"
    )
    # Percent of the deposit refunded when pix_retention_policy == "partial".
    pix_partial_refund_percent: Mapped[int] = mapped_column(
        Integer, server_default="50", default=50
    )
    # How many times an appointment WITH a live deposit may be rescheduled
    # before register_reschedule starts refusing (0 = no reschedule allowed
    # at all once a deposit exists).
    pix_reschedule_limit: Mapped[int] = mapped_column(Integer, server_default="2", default=2)
    # Which payment provider this clinic charges the deposit through ("asaas" |
    # "mercadopago"). The default keeps every existing clinic on Asaas.
    payment_provider: Mapped[str] = mapped_column(
        String(16), server_default="asaas", default="asaas"
    )
    # "before": the consultation is only created/confirmed after the deposit is paid.
    # "after": confirm first, ask for the deposit next (today's behaviour, the default).
    deposit_timing: Mapped[str] = mapped_column(
        String(16), server_default="after", default="after"
    )
    # How long the slot is held while waiting for the Pix, in minutes (`before` only).
    deposit_hold_ttl_minutes: Mapped[int] = mapped_column(
        Integer, server_default="30", default=30
    )

    # --- Onboarding / multi-professional (cross-service contract v1) ---
    # When the WhatsApp number was connected (phone_number_id/waba_id set).
    # NULL until then. Set by the brain-api-mediated onboarding bridge, not by
    # this service directly.
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When Coexistence mode was confirmed resolved (webhook `history` /
    # `smb_app_state_sync` / `smb_message_echoes` field observed - see
    # api/webhook.py's process_webhook_event). NULL until then.
    mode_resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # "none" | "in_progress" | "done" - progress of the WhatsApp `history` sync
    # sent once on Coexistence connect. Plain string (no native enum), same
    # convention as the rest of this service's status-ish columns.
    history_sync_status: Mapped[str] = mapped_column(
        String(20), server_default="none", default="none"
    )
    history_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Clinic's physical address, e.g.
    #   {"line": "...", "complement": "...", "neighborhood": "...",
    #    "city": "...", "state": "...", "postal_code": "..."}
    # NULL = not collected yet.
    address: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Accepted health-insurance plan names, e.g. ["Unimed", "Amil"]. NULL/empty
    # = the clinic does not take insurance, or hasn't configured the list yet.
    insurances: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Bounded facts the LLM may quote (parking, how to arrive, payment methods, cancellation
    # policy, documents, FAQ). Shape: schemas/clinic_facts.py::ClinicFacts. NULL = never
    # filled in. The ADDRESS is not duplicated here: it stays in `address`. (TASK-025)
    clinic_facts: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # LEGACY / UNUSED (TASK-090): nothing reads or writes this any more. The convênio question
    # during booking depends only on the clinic having convênios. Column kept (no migration).
    collect_insurance: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    # TASK-008 §3.1: which of the three convênio-acceptance topologies this
    # clinic uses - "shared" (every doctor accepts every clinic plan),
    # "clinic_with_exceptions" (doctors may opt out of clinic plans, default
    # is to accept all of them), "independent" (each doctor keeps their own
    # list, drawn from the WHOLE global catalog, not a clinic subset).
    # NULL = not chosen yet, DELIBERATELY with no default: the owner's
    # explicit decision (2026-09-26) is that no tenant - new or already
    # migrated by TASK-006 - gets a mode assigned for it. While NULL, the
    # booking flow skips the convênio question entirely
    # (services/flow_router.py::_insurance_step_skip_reason), the same path an
    # empty catalog already took. See
    # services/tenant_config.py::insurance_mode_configured.
    insurance_mode: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # TASK-032 (spec 4.5): master switch of the reminder schedule / confirmation
    # state. Default OFF for every clinic; turn it on per clinic after the test
    # clinic proves it. While False nothing is scheduled and nothing is sent by
    # the new engine.
    reminders_v2_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    # TASK-032 (spec 4.5): lead time, in minutes before the appointment, of the
    # clinic-configured ("custom") reminder. NULL = the clinic has no extra one.
    reminder_extra_lead_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # TASK-048 R9 (spec 2026-10-09 §6.2): the extra reminder as "N days before, at HH:MM"
    # in `timezone` (core/extra_reminder.py). Both NULL = no extra reminder. The column
    # above (`reminder_extra_lead_minutes`) is the LEGACY form: R9 no longer reads it and
    # mirrors days x 1440 into it on every save, so a code rollback plans the same day.
    # Drop it in a later migration once API and worker both run R9 ("narrow after").
    reminder_extra_days_before: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reminder_extra_send_time: Mapped[str | None] = mapped_column(String(5), nullable=True)

    # TASK-032 R7 (spec 2026-10-09 §2): the clinic's standing yes ("não perguntar
    # novamente") to BILLED WhatsApp notices outside Meta's 24 h window. With it, every
    # clinic action that notifies the patient sends the paid template without asking;
    # without it, each action asks (`notify_outside_window`). Editable in the hub
    # configuration (schemas/config.py).
    paid_notices_auto_approved: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False
    )
    # TASK-084: where the secretarIA serves this clinic's patients - OPERATING_CHANNEL_PORTAL
    # (every clinic today) or OPERATING_CHANNEL_WHATSAPP. The ONLY writer is
    # PATCH /tenants/me/operating-channel (config PUTs ignore it), and nothing on the
    # message path reads it yet: conversations still go back through the channel they
    # came in on. The /contexto screen reads it to decide which WhatsApp-only rules apply.
    operating_channel: Mapped[str] = mapped_column(
        String(16), server_default=OPERATING_CHANNEL_PORTAL, default=OPERATING_CHANNEL_PORTAL
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
