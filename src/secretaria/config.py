"""Application configuration loaded from environment variables / .env file."""

import json
from functools import lru_cache
from uuid import UUID

from pydantic import AliasChoices, Field, PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strongly-typed settings. Values come from the environment or `.env`.

    Real environment variables always take precedence over the `.env` file.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Application ---
    APP_ENV: str = "dev"
    LOG_LEVEL: str = "INFO"

    # --- Build identity (core/build_info.py — deploy parity, FIX_01 §5.1) ---
    # Injected by the BUILD, as `ARG`/`ENV` in the Dockerfile — never read from
    # `.git`, which does not exist inside the image. Both are non-secret
    # metadata and are the only settings this process is allowed to echo back
    # over HTTP (`GET /build`) or into a log line.
    # Empty is legitimate: a build that passes neither still proves parity via
    # `source_fingerprint` (a hash of the shipped sources), which needs no
    # pipeline support at all. See core/build_info.py's module docstring.
    BUILD_SHA: str = ""
    BUILT_AT: str = ""

    # --- Infrastructure ---
    DATABASE_URL: str = "postgresql+asyncpg://secretaria:secretaria@localhost:5432/secretaria"
    REDIS_URL: str = "redis://localhost:6379/0"

    # --- Meta WhatsApp Cloud API ---
    # App Secret - used to validate the X-Hub-Signature-256 HMAC header.
    META_APP_SECRET: str = ""
    # Verify token - our own chosen string for the webhook GET handshake.
    META_VERIFY_TOKEN: str = ""
    # Permanent System User access token (MVP: single tenant).
    META_ACCESS_TOKEN: str = ""
    # phone_number_id (NOT the phone number itself).
    META_PHONE_NUMBER_ID: str = ""
    META_GRAPH_API_VERSION: str = "v21.0"

    # --- WhatsApp connection in the secretarIA backend (TASK-093 Plano 3, stage a) ---
    # OFF by default: while False, every /tenants/me/whatsapp/* route answers 404 and the
    # current brain-api path stays the only one. Turning it on is the owner's call (stage b).
    WHATSAPP_CONNECT_BACKEND_ENABLED: bool = False
    # Meta app id + Embedded Signup configuration id: public values the browser SDK needs
    # (GET /tenants/me/whatsapp/embedded-signup-config echoes them). The code exchange also
    # needs META_APP_SECRET above - the SAME Meta app signs the webhooks. NEVER log the secret.
    META_APP_ID: str = ""
    META_ES_CONFIG_ID: str = ""

    # --- Per-appointment billing (TASK-115 Plano 3) ---
    # The worker cron reports each secretary-booked appointment to brain-api
    # (POST /internal/usage-events, feature "booked_appointments"). OFF by default: rows are
    # still written to the ledger while it is off, but appointments whose start passed while it
    # was off are never reported. Turning it on is the owner's call (Plano 5).
    APPOINTMENT_BILLING_ENABLED: bool = False
    # QA / test clinics that must never be billed (secretarIA has no test-clinic marker;
    # brain-api's Tenant.is_test is not visible here). A JSON array of tenant UUIDs or the
    # comma-separated form - see `appointment_billing_excluded_tenants` for parsing.
    APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS: str = ""

    # --- Precheck hand-off (mesh hub-and-spoke, OUTBOUND to brain-api) ---
    # DIRECTION CHANGE: secretaria used to be designed to call precheck
    # directly (PRECHECK_BASE_URL/PRECHECK_API_KEY, now removed — see
    # services/precheck.py's module docstring). The mesh's trust shape is
    # hub-and-spoke: secretaria now asks brain-api (the hub) to have precheck
    # pre-seed the session server-side (POST /internal/precheck-handoff, via
    # BRAIN_API_BASE_URL/INTERNAL_API_KEY above); secretaria never talks to
    # precheck directly. What remains local is purely cosmetic: the shared
    # PreCheck WhatsApp number we build a wa.me deep link to, and the prefill
    # text for that link. Empty PRECHECK_WHATSAPP_NUMBER means the hand-off
    # feature reports itself unavailable (see services/precheck.py).
    PRECHECK_WHATSAPP_NUMBER: str = ""
    PRECHECK_HANDOFF_PREFILL: str = "Olá! Quero fazer minha pré-consulta."

    # --- Internal API (service-to-service, INBOUND) ---
    # Shared secret that callers in the Brain Co mesh (today: brain-api fetching a
    # tenant's appointments/patients for the doctor portal) must present on the
    # X-Internal-Api-Key header to reach /internal/*. MUST equal brain-api's own
    # INTERNAL_API_KEY byte-for-byte. Empty fails CLOSED: /internal/* then rejects
    # every caller (api/internal.py: require_internal_api_key). NEVER logged.
    # Distinct from ADMIN_TOKEN below (a different mechanism / surface).
    # This SAME value is also SENT outbound to brain-api when verifying hub
    # subscription tokens (core/subscription.py) — one shared secret, both
    # directions.
    INTERNAL_API_KEY: str = ""
    # Rotation window: during a key rotation, the OLD value goes here and the NEW
    # value goes into INTERNAL_API_KEY above. require_internal_api_key accepts
    # either for INBOUND verification; we only ever SEND INTERNAL_API_KEY
    # outbound. Leave empty outside of a rotation.
    INTERNAL_API_KEY_PREVIOUS: str = ""

    # --- brain-api (service-to-service, OUTBOUND) ---
    # secretaria -> brain-api, used to verify a doctor-hub subscription token
    # (core/subscription.py). Internal DNS/URL of brain-api, e.g.
    # http://brain-api:8000. Empty fails CLOSED: the hub then rejects every
    # caller (there is nothing to verify against).
    BRAIN_API_BASE_URL: str = ""
    # Timeout for the brain-api verification call. Any timeout/network error
    # fails CLOSED (treated as "not active").
    BRAIN_API_TIMEOUT_SECONDS: float = 5.0

    # --- Subscription verification cache ---
    # In-process cache of POSITIVE (active) verification results, keyed by a
    # hash of the token. Bounds how often we hit brain-api and sets the upper
    # bound on how quickly a revoked/canceled subscription actually locks the
    # hub out (worst case: this many seconds after brain-api starts saying
    # active=false). <= 0 disables caching (every request re-verifies).
    SUBSCRIPTION_CACHE_TTL_SECONDS: int = 60

    # --- Entitlement cache (services/entitlements_client.py) ---
    # TTL of the FRESH per-tenant entitlement cache (`ent:{tenant_id}`), read on
    # every inbound message before the bot replies (workers/tasks.py). This is
    # the revocation-latency ceiling: how long a tenant can keep chatting with
    # the bot after brain-api starts reporting it as disentitled. <= 0 disables
    # fresh caching (every message re-fetches from brain-api). A separate STALE
    # copy is always kept for 24h and used only when a fresh fetch fails, so a
    # brief brain-api outage degrades gracefully instead of locking every
    # tenant out at once.
    ENTITLEMENT_CACHE_TTL_SECONDS: int = 300

    # --- Handover (bot <-> human secretary) ---
    HANDOVER_TIMEOUT_MINUTES: int = 30

    # --- Coexistence test-window allowlist (workers/tasks.py) ---
    # Comma-separated wa_ids allowed to reach the bot / be recorded as a
    # Patient. In Coexistence, the webhook receives EVERY 1:1 message the
    # linked number sends or receives - including the owner's personal
    # contacts, not just clinic patients - plus an echo of everything the
    # owner sends from the WhatsApp Business app. Empty (the default) means
    # NO restriction: production behavior, unchanged. Set this only for a
    # time-boxed Coexistence test with a real number, to stop random personal
    # contacts from getting the clinic greeting and turning into Patient rows.
    BOT_ALLOWLIST_WA_IDS: str = ""

    @property
    def bot_allowlist_wa_ids(self) -> frozenset[str]:
        """Parse BOT_ALLOWLIST_WA_IDS into a set of digits-only wa_ids.

        Meta always sends `wa_id`/`from` as digits only, but whoever configures
        this env var is likely to paste a human-formatted number like
        "+55 (11) 99999-8888" - so each entry is reduced to its digits before
        comparison. Surrounding quotes are stripped first (some deploy panels
        persist the value with the quotes included, same as CORS_ALLOW_ORIGINS
        above), and empty entries are dropped.

        An empty result means "no restriction" - callers must check for that
        explicitly rather than treating an empty set as "allow nothing".
        """
        wa_ids: set[str] = set()
        for raw in self.BOT_ALLOWLIST_WA_IDS.split(","):
            cleaned = raw.strip().strip("'\"")
            digits = "".join(filter(str.isdigit, cleaned))
            if digits:
                wa_ids.add(digits)
        return frozenset(wa_ids)

    # --- `/menu3` test-only reset (workers/shared/debug_reset.py) ---
    # Comma-separated tenant UUIDs where a patient typing `/menu3` wipes their own
    # conversation and is asked for the LGPD consent again, so the founder can replay
    # the patient flow as many times as needed. The DEFAULT names the two test
    # clinics, so the command works in production without any env var; setting this
    # to "" turns it off everywhere. For every other tenant `/menu3` is an ordinary
    # message.
    DEBUG_RESET_TENANT_IDS: str = (
        "9c4fa6a5-ffdb-4adb-9fe1-9036270f1246,a31bf7b7-3727-48bb-b1eb-342847cd6cd6"
    )

    @property
    def debug_reset_tenant_ids(self) -> frozenset[UUID]:
        """Parse DEBUG_RESET_TENANT_IDS into a set of tenant UUIDs.

        Quotes and blanks are stripped like BOT_ALLOWLIST_WA_IDS above. An entry
        that is not a UUID is dropped rather than raising: `Settings()` is built
        once per process and must never fail on a typo in a panel. Unlike the
        wa_id allowlist, an empty result means "nobody": the command is off.
        """
        tenant_ids: set[UUID] = set()
        for raw in self.DEBUG_RESET_TENANT_IDS.split(","):
            cleaned = raw.strip().strip("'\"").strip()
            if not cleaned:
                continue
            try:
                tenant_ids.add(UUID(cleaned))
            except ValueError:
                continue
        return frozenset(tenant_ids)

    # --- Context-aware opening greeting (workers/tasks.py + services/patient_context.py) ---
    # Hours ahead of now within which an upcoming appointment counts as "soon"
    # (opening state HAS_UPCOMING_SOON vs HAS_UPCOMING).
    UPCOMING_SOON_HOURS: int = 48
    # Lookback hours behind now within which a non-cancelled past appointment
    # counts as "just had a consult". Past rows older than this are IGNORED by
    # the opening router: there is no auto-transition to attended/no_show (only
    # the doctor sets status via the hub PATCH), so weeks-old rows stuck in
    # SCHEDULED must never influence the greeting.
    POST_CONSULT_WINDOW_HOURS: int = 48
    # Portal opening (workers/shared/opening.py): how far back a past consult
    # still earns the "como foi a sua consulta?" question on the patient's FIRST
    # appearance after it. Wider than the window above on purpose: that one
    # bounds an LLM hint, this one a single question that is asked once.
    POST_CONSULT_FOLLOWUP_DAYS: int = 30
    # Portal entry into a conversation that already has history: nothing is
    # sent while the last message is younger than this (a refresh mid-chat, or
    # the opening that the login itself just sent).
    PORTAL_ENTRY_QUIET_MINUTES: int = 30

    # --- Onboarding / multi-professional (cross-service contract v1) ---
    # workers/tasks.py:_resolve_tenant's MVP single-tenant scaffold (fall back
    # to META_PHONE_NUMBER_ID / auto-create a Tenant from env when no row
    # matches the inbound phone_number_id). Off by default: production/
    # multi-tenant deployments must never silently adopt or fabricate a
    # tenant for an unrecognized WhatsApp number - an unknown phone_number_id
    # is simply dropped. Only the exact phone_number_id match path (the real
    # routing logic) is unaffected by this flag.
    ALLOW_WEBHOOK_AUTOPROVISION: bool = False
    # Threshold used by services/tenant_config.professional_completeness to
    # decide the partial-activation rule: tenants with `total_active` active
    # professionals at or below this value must have EVERY one of them fully
    # configured (hours + services + calendar) before config_complete is
    # True; above it, one fully-configured professional is enough (a large
    # roster shouldn't block go-live on its slowest-to-configure member).
    PARTIAL_ACTIVATION_THRESHOLD: int = 10

    # --- Onboarding nudge crons (workers/onboarding_cron.py — contract v1 §11/§12) ---
    # Local wall-clock window ("HH:MM-HH:MM") during which retry nudges, the
    # D+60 closing email, and config reminders may actually be SENT. The D+30
    # manual-review flag is NOT gated by this window (it sends no message, see
    # workers/onboarding_cron.py). A tenant due outside this window simply
    # waits for the next hourly tick that lands inside it.
    NUDGE_SEND_WINDOW: str = "09:00-20:00"
    # Fixed day-offsets (from onboarding_anchor_at) for the first retry
    # nudges, e.g. [3, 7, 14, 21, 30]. Overriding via env expects a JSON array
    # (pydantic-settings decodes list-typed settings as JSON), e.g.
    # RETRY_CADENCE_DAYS=[3,7,14,21,30].
    RETRY_CADENCE_DAYS: list[int] = [3, 7, 14, 21, 30]
    # Recurring step (days) once RETRY_CADENCE_DAYS is exhausted (e.g. D+30 ->
    # D+44 -> D+58 for the defaults below).
    RETRY_BIWEEKLY_DAYS: int = 14
    # Total days after onboarding_anchor_at the auto-retry population is
    # nudged. Beyond this, next_retry_time() returns None (no more nudges) and
    # the D+60 closing email fires once.
    RETRY_WINDOW_TOTAL_DAYS: int = 60
    # Fixed day-offsets (from config_reminder_anchor_at) for the first config
    # reminders, e.g. [1, 3, 7]. Same JSON-array override format as above.
    CONFIG_REMINDER_CADENCE_DAYS: list[int] = [1, 3, 7]
    # Recurring step (days) once CONFIG_REMINDER_CADENCE_DAYS is exhausted.
    # Uncapped — config reminders keep recurring until config_status becomes
    # 'completa' (unlike the retry cadence, there is no total-days cutoff).
    CONFIG_REMINDER_WEEKLY_DAYS: int = 7

    # --- Shared-agenda reconcile cron (workers/agenda_cron.py - TASK-083) ---
    # brain-api binds `users.professional_id` AFTER the internal attach, so linking a new
    # professional to their person's agenda at attach time usually finds nothing. This cron
    # catches up: every AGENDA_RECONCILE_INTERVAL_MINUTES (1-60) it re-syncs the tenants that
    # still have an active professional with no agenda (link) and the tenants with a linked one
    # (re-check: unlink a doctor who left), at most AGENDA_RECONCILE_MAX_TENANTS_PER_RUN tenants
    # per tick (one brain-api call each), so a slow brain-api cannot make a tick unbounded.
    AGENDA_RECONCILE_INTERVAL_MINUTES: int = 15
    AGENDA_RECONCILE_MAX_TENANTS_PER_RUN: int = 25

    # --- Inbound rate limiting (per WhatsApp id, Redis-backed) ---
    # Caps how many inbound messages one wa_id may send in a sliding window
    # before the bot goes silent for them, protecting against floods that would
    # otherwise drive unbounded LLM spend. Silence is intentional (no reply).
    RATE_LIMIT_MAX_MESSAGES: int = 10
    RATE_LIMIT_WINDOW_SECONDS: int = 60
    RATE_LIMIT_SILENCE_SECONDS: int = 300

    # --- Portal inbound rate limiting (workers/portal/inbound.py, Redis-backed) ---
    # Sliding-window + silence flood protection for Brain-Message inbound turns,
    # keyed by (tenant_id, external_id) plus a shared per-tenant cap across
    # unverified visitors (brain-api mints a fresh external_id per pending visit).
    # <= 0 on a cap or on the window disables that check (repo convention); <= 0
    # on silence keeps only the sliding window without an extra cooldown key.
    PORTAL_RATE_LIMIT_MAX_MESSAGES: int = 10
    PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES: int = 60
    PORTAL_RATE_LIMIT_WINDOW_SECONDS: int = 60
    PORTAL_RATE_LIMIT_SILENCE_SECONDS: int = 60

    # The Portal identity chat has a separate, per-conversation delivery policy.
    PORTAL_OTP_FAILURES_BEFORE_HELP: int = Field(default=3, ge=1)
    PORTAL_OTP_RESENDS_AFTER_HELP: int = Field(default=3, ge=1)
    PORTAL_OTP_STATE_TTL_SECONDS: int = Field(default=3600, ge=1)
    PORTAL_OTP_RECURRENCE_TTL_SECONDS: int = Field(default=86400, ge=1)
    PORTAL_OTP_PAUSE_SECONDS: tuple[PositiveInt, PositiveInt, PositiveInt] = (900, 3600, 21600)
    PORTAL_OTP_EMAIL_TTL_SECONDS: int = Field(default=900, ge=1)
    PORTAL_OTP_PRESENTATION_KEY: SecretStr | None = None

    # --- Admin endpoint ---
    # Shared secret required on the X-Admin-Token header for POST /admin/reset.
    # Leave empty to keep the endpoint disabled (returns 503).
    ADMIN_TOKEN: str = ""
    # Rotation window for ADMIN_TOKEN: during a rotation, the OLD value goes
    # here and the NEW value goes into ADMIN_TOKEN above. require_admin accepts
    # either. Leave empty outside of a rotation.
    ADMIN_TOKEN_PREVIOUS: str = ""

    # --- OpenAI (conversational AI) ---
    OPENAI_API_KEY: str = ""
    # OPENAI_MODEL is accepted as a legacy env alias (AliasChoices tries the
    # new name first) so existing deployments that only set OPENAI_MODEL
    # don't silently change model on upgrade.
    OPENAI_SECRETARIA_MODEL: str = Field(
        default="gpt-5-mini",
        validation_alias=AliasChoices("OPENAI_SECRETARIA_MODEL", "OPENAI_MODEL"),
    )
    # Hard cap per LLM call. Includes reasoning tokens on o-series / gpt-5
    # models — set too low and the budget is consumed by reasoning, returning
    # content="" (the model "ran out" before producing visible text). 2500 is
    # a safe floor for gpt-5-mini conversational turns with tool calls.
    OPENAI_MAX_TOKENS: int = 2500
    # Context extraction (TASK-026) needs a budget of its own: OPENAI_MAX_TOKENS (2500) also covers
    # reasoning tokens and would truncate a structured extraction to nothing.
    OPENAI_CONTEXT_EXTRACTION_MAX_TOKENS: int = 8000
    # --- Chat vendor (ai/chat_model.py) ---
    # Claude Haiku answers EVERY chat call (the conversation agent, the scoped-help decision and
    # the context-source extraction) whenever ANTHROPIC_API_KEY is set; OpenAI answers only when
    # no Anthropic key is configured (owner rule, 2026-10-27) - there is no other switch. Audio
    # transcription stays on OpenAI/Groq either way, so OPENAI_API_KEY is still needed for it.
    # Set ANTHROPIC_API_KEY on the API AND the worker together: the worker runs the patient
    # turns. Without it (and with OPENAI_API_KEY set) the chat falls back to OpenAI and logs
    # `llm_provider_fallback` at ERROR, so a deploy that forgot the key never goes silent.
    # A leftover LLM_PROVIDER in the environment is ignored.
    ANTHROPIC_API_KEY: str = ""
    ANTHROPIC_SECRETARIA_MODEL: str = "claude-haiku-5-5"
    # Claude's thinking counts against this cap (as gpt-5's reasoning does against
    # OPENAI_MAX_TOKENS), so it is larger; one cap for every Claude call.
    ANTHROPIC_MAX_TOKENS: int = 16000
    # Thinking depth: "low" | "medium" | "high" | "xhigh" | "max"; empty = the model's default
    # (medium on Claude Haiku 5.5). Lower = faster and cheaper turns.
    ANTHROPIC_EFFORT: str = ""
    # "adaptive" (the model's own default) or "disabled". Off answers sooner, but a model without
    # thinking may write a tool call as visible text - decide on the live evaluation
    # (tests/llm_eval), never by default.
    ANTHROPIC_THINKING: str = "adaptive"
    CONTEXT_SOURCES_PER_DAY: int = 10  # <= 0 disables the cap (repo convention)
    CONTEXT_SOURCES_IN_FLIGHT: int = 2
    # Wall-clock budget for ONE whole agent turn (every LLM call + tool call +
    # the transient retry). The per-call HTTP timeout is 60s with 5 SDK
    # retries, so without this a stuck turn could outlive arq's 300s job
    # timeout, which cancels the job and leaves the patient with no answer.
    LLM_TURN_TIMEOUT_SECONDS: int = 120
    # Opt-in: log the exact (pseudonymized) conversation the model received and
    # its reply, plus the rendered system prompt. Off by default - these are
    # patient words. Turn on in production only while debugging, then turn off.
    LLM_TRACE_CONTENT: bool = False
    # Safety net for "the patient never goes unanswered": when a turn ends with
    # no outbound message, ONE fixed apology (no LLM) is sent, at most
    # TURN_FALLBACK_MAX_PER_WINDOW times per conversation per window, so a
    # looping or abusive sender cannot turn the net into an amplifier.
    TURN_FALLBACK_MAX_PER_WINDOW: int = 3
    TURN_FALLBACK_WINDOW_SECONDS: int = 600

    # --- Audio transcription (transcription-core) ---
    # STT model, NEVER the chat model: the transcription endpoint rejects chat
    # models, and TranscriptionConfig fails fast on one.
    OPENAI_TRANSCRIPT_MODEL: str = "gpt-4o-mini-transcribe"
    GROQ_API_KEY: str = ""  # optional fallback STT provider
    AUDIO_TRANSCRIPTION_PRIMARY: str = "openai"  # "openai" | "groq"
    AUDIO_DOMAIN_PROMPT: str = (
        "Mensagem de voz em português do Brasil enviada à secretária de uma "
        "clínica: agendar, remarcar ou cancelar consulta, horários, convênio, "
        "exames, receita."
    )

    # --- Google Calendar ---
    # OAuth Web application client (same client_id/secret for every tenant).
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    # Single-tenant Fase A: refresh token in env. Multi-tenant: encrypted DB col.
    GOOGLE_REFRESH_TOKEN: str = ""
    GOOGLE_CALENDAR_ID: str = "primary"
    # TASK-083: socket timeout (seconds) of the Google calls an EXCLUSIVE write makes for a
    # doctor who shares his agenda with another clinic (services/calendar.py::
    # CalendarService.exclusive_write): the slot is reserved for him meanwhile, so a hung call
    # must not keep it. Every other Google call keeps the library's default.
    GOOGLE_CALENDAR_EXCLUSIVE_TIMEOUT_SECONDS: float = 20.0
    # IANA tz used to interpret naive datetimes coming from the LLM.
    CLINIC_TIMEZONE: str = "America/Sao_Paulo"

    # --- Platform encryption (tenant secrets at rest) ---
    # Fernet key (urlsafe base64, 32 bytes). Generate one with the snippet in
    # .env.example / docs/CHECKPOINT_onboarding_multiprofessional.md. Needed before a
    # Calendar connects.
    ENCRYPTION_KEY: str = ""

    # --- Google Calendar OAuth (platform-level hub onboarding) ---
    # Reuses GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET above (an OAuth *Web
    # application* client). The redirect URI must be registered in the Google
    # Cloud Console exactly as set here.
    GOOGLE_OAUTH_REDIRECT_URI: str = "http://localhost:8000/oauth/google/callback"
    # Secret used to sign the opaque OAuth `state` (anti-CSRF; binds the tenant).
    OAUTH_STATE_SECRET: str = ""
    # Max age (seconds) of a `state` token between /start and /callback.
    OAUTH_STATE_MAX_AGE: int = 600
    # Google connection results return to the unified portal's Context screen.
    @property
    def PORTAL_POST_OAUTH_REDIRECT(self) -> str:
        base = self.BRAIN_MESSAGE_PUBLIC_URL.strip().rstrip("/")
        return f"{base}/contexto" if base else ""

    # --- SMTP (operational alerts to tenants) ---
    # When SMTP_HOST is empty, email alerts are silently skipped (fail-open).
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_FROM_EMAIL: str = ""
    SMTP_FROM_NAME: str = "SecretarIA"
    SMTP_USE_TLS: bool = True
    # How long to silence repeated calendar-unavailable alerts per tenant (seconds).
    CALENDAR_ALERT_SILENCE_SECONDS: int = 14400  # 4 hours
    # Same idea for the per-professional "this doctor cannot be booked at all"
    # alert, but a SEPARATE window and a separate Redis key
    # (`professional_config:alert:{tenant}:{professional}:{gap}`). Sharing the
    # calendar one would let a Google outage silence a config gap for four
    # hours, and vice versa - two unrelated incidents masking each other is
    # exactly the failure this alert exists to end.
    PROFESSIONAL_CONFIG_ALERT_SILENCE_SECONDS: int = 14400  # 4 hours

    # --- Transactional email (onboarding lifecycle - contract v1 §4/§10/§12) ---
    # A SEPARATE kill switch from the SMTP_* alert settings above (calendar-
    # unavailable / human-backup emails, which are always-on whenever
    # SMTP_HOST is set): the ten onboarding templates in services/email.py
    # (professional invites, retry/config-reminder nudges, connection
    # success, closing email) are off by default even when SMTP_HOST is
    # already configured for the legacy alerts, so enabling this feature is
    # a deliberate opt-in. Reuses SMTP_HOST/SMTP_PORT/SMTP_USERNAME/
    # SMTP_PASSWORD above (same mail server) but has its own From identity.
    EMAIL_ENABLED: bool = False
    # The plan's cap on professionals (and the "multi_professional" add-on gate) is NOT enforced
    # while this is False - owner's decision, 2026-10-23: no limit until the secretarIA billing is
    # finished. Turning it on restores the exact previous behaviour (403 not entitled / 409 limit
    # reached) on every path that creates or reactivates a professional.
    PROFESSIONAL_LIMIT_ENFORCED: bool = False
    EMAIL_FROM_ADDRESS: str = ""
    EMAIL_FROM_NAME: str = "SecretarIA"
    # Staff notifications use the unified portal's fixed /agenda route.
    @property
    def DOCTOR_AGENDA_URL(self) -> str:
        base = self.BRAIN_MESSAGE_PUBLIC_URL.strip().rstrip("/")
        return f"{base}/agenda" if base else ""

    # The staff chat console on the same portal, linked from the "conversa
    # aguardando atendimento humano" mail (services/handoff_notification.py)
    # with `?conversationId=<id>` appended, which opens that very thread. The
    # trailing slash is the static export's own route form. Empty base = the
    # plain "abra o console" sentence and no link.
    @property
    def STAFF_CONSOLE_URL(self) -> str:
        base = self.BRAIN_MESSAGE_PUBLIC_URL.strip().rstrip("/")
        return f"{base}/chat/" if base else ""

    # --- Reminders plugin (CORE capability, billed per-send via the reminders
    # Stripe meter outside the 24h window — see plugins/reminders.py) ---
    # Name of the pre-approved Meta utility (HSM) template used for reminders
    # sent OUTSIDE the 24h customer-service window. Must already be approved
    # on the tenant's WABA. "appointment_reminder" is a sandbox/dev-friendly
    # default name only — it is NOT auto-approved; production tenants need
    # their own reviewed-and-approved template (name it honestly per
    # environment, do not assume the sandbox name carries over to prod).
    REMINDER_TEMPLATE_NAME: str = "appointment_reminder"

    # --- Doctor-initiated cancellation notice (api/hub/calendar.py::cancel) ---
    #
    # Approved Meta template used ONLY when the patient is outside the 24h
    # window, where WhatsApp refuses free-form text and bills every template
    # send as a conversation. Inside the window the notice goes as a free
    # interactive message and this name is never read.
    CANCEL_TEMPLATE_NAME: str = "appointment_cancelled"
    # What one such send costs the clinic, shown in the hub before the doctor
    # authorises it. A STRING, and empty by default, deliberately: Meta's
    # per-conversation price varies by country and category and this product
    # does not compute it — an unset value makes the hub say "custo por
    # conversa" instead of inventing a number. Never render it as exact; see
    # CANCEL_TEMPLATE_COST_IS_ESTIMATE.
    CANCEL_TEMPLATE_COST_BRL: str = ""
    CANCEL_TEMPLATE_COST_IS_ESTIMATE: bool = True
    # Lookback (minutes) added behind each lead-time window when the reminder
    # cron scans for due appointments, so a missed/delayed tick still catches
    # appointments that drifted past the exact lead time. Must be >= the cron
    # period (5 minutes) or a tick could skip appointments entirely.
    REMINDER_SCAN_WINDOW_MINUTES: int = 15

    # --- Human backup 24/7 plugin ---
    # Sent once, verbatim, when an inbound message arrives outside the
    # tenant's configured business hours and the human_backup_24_7 addon is
    # entitled (see plugins/human_backup.py).
    HUMAN_BACKUP_ACK_TEXT: str = (
        "Recebi sua mensagem! Nossa equipe humana vai te responder em instantes."
    )

    # --- Asaas / Pix deposit ---
    ASAAS_BASE_URL: str = "https://api.asaas.com/v3"
    ASAAS_TIMEOUT_SECONDS: float = 10.0
    # TASK-071 plano 2: the Pix QR is fetched up to TWICE (the charge exists, the QR can lag behind
    # it); this is the pause between the two attempts. OPTIONAL: the default needs no panel config.
    ASAAS_QR_RETRY_DELAY_SECONDS: float = 1.5
    # Public https base URL of THIS API (e.g. https://secretaria.example.com), used to register
    # each clinic's per-clinic payment webhook (`<base>/webhooks/<provider>/<slug>`) at the
    # provider. Empty = the connection service leaves the account `incomplete`
    # (`webhook_create_failed`): a clinic can never be "connected" without a webhook.
    PAYMENTS_WEBHOOK_BASE_URL: str = ""
    # Asaas webhook source-IP allowlist: "off" | "alert" (log only, the default) | "enforce"
    # (403). Turn "enforce" on only after the sandbox/production IPs were proved.
    ASAAS_WEBHOOK_IP_MODE: str = "alert"
    # Asaas permission-probe qualification (spec 12.3A). OFF (the default) = the connection
    # service refuses EVERY key with `probes_not_qualified` until the sandbox proof is recorded
    # in `asaas_probes.QUALIFIED_EXCESS_GROUPS`. ON = trust the four minimum probes. Set it to
    # true only on purpose, after the merge; a wrong probe can only ever REFUSE a good key.
    ASAAS_PROBES_QUALIFIED: bool = False
    # TASK-053 (spec 2026-10-11 section 7, owner decision): refuse a key that holds MORE permissions
    # than the product needs (decision D14). OFF (the default) = a key that can do what the product
    # needs (Clientes, Cobrancas, Webhooks) is ACCEPTED; the four minimum excess groups are still
    # probed (read-only GETs) and any granted one is returned as INFORMATION (`excess_groups`), and
    # `ASAAS_PROBES_QUALIFIED` plays no part. ON = the D14 refusal, gated by the qualification as
    # before. Turn it on only after the Asaas sandbox proves a key can be limited.
    ASAAS_REFUSE_EXCESS_PERMISSIONS: bool = False
    # TASK-067 session 03 (proved on the REAL Asaas sandbox): POST /webhooks answers 400
    # "O parametro email deve ser informado" without an `email`. It is the address Asaas writes
    # to when it pauses a clinic's webhook queue. Empty = the field is omitted (and the real
    # Asaas will refuse the webhook, leaving the account `incomplete`): set it in production
    # before connecting a clinic.
    ASAAS_WEBHOOK_ALERT_EMAIL: str = ""
    # TASK-071 Plan 3, task 5 (the deposit "breaker"): while a clinic's payment account is known
    # to be failing for an ACCOUNT-level reason, the deposit step is skipped (no CPF question, no
    # charge) for this many minutes after the last REAL charge failure; the next booking after
    # that tries the charge again. Optional: no Easypanel setting is needed.
    DEPOSIT_BREAKER_COOLDOWN_MINUTES: int = 30

    @property
    def payments_webhook_base_url(self) -> str:
        return self.PAYMENTS_WEBHOOK_BASE_URL.strip().rstrip("/")

    # TASK-071: links of the "consulta marcada sem sinal" e-mail. The Asaas panel follows the API
    # host (sandbox API = sandbox panel); the Portal link opens "Pagamento do sinal" in Contexto
    # (same `#anchor` form as `/contexto/#gcal`). Empty base = no Portal link.
    @property
    def ASAAS_PANEL_URL(self) -> str:
        if "sandbox" in self.ASAAS_BASE_URL.lower():
            return "https://sandbox.asaas.com/login"
        return "https://www.asaas.com/login"

    @property
    def PORTAL_DEPOSIT_SETTINGS_URL(self) -> str:
        base = self.BRAIN_MESSAGE_PUBLIC_URL.strip().rstrip("/")
        return f"{base}/contexto/#pix" if base else ""
    # Meta utility (HSM) template name for a deposit reminder with 3
    # quick-reply buttons (wave S3 - not sent yet by this wave). The template
    # itself needs external Meta approval before it can actually be used;
    # this setting only names it ahead of time.
    REMINDER_DEPOSIT_TEMPLATE_NAME: str = "appointment_reminder_deposit"

    # --- Minimum booking notice (services/availability.py::booking_notice_hours) ---
    # Hours applied to a NEW patient booking when the doctor never set
    # `professionals.min_booking_notice_hours` (NULL). The doctor's own value wins,
    # 0 included (= no limit). 0 here = no default rule at all. Owner, 2026-10-27: 12.
    BOOKING_NOTICE_DEFAULT_HOURS: int = 12

    # --- Reminder engine v2 (TASK-032 R2, workers/reminder_engine.py) ---
    # Approved Meta utility template with 6 body parameters and 3 quick-reply
    # buttons (Confirmar / Cancelar / Outro). The exact texts to submit are in
    # docs/LEMBRETES_MODELOS_META.md. Templates are approved per WABA.
    REMINDER_V2_TEMPLATE_NAME: str = "lembrete_consulta_v2"
    # False until Meta has approved REMINDER_V2_TEMPLATE_NAME on the WABAs in
    # use. While False, a reminder that must go OUTSIDE the 24h window is sent
    # with the plain REMINDER_TEMPLATE_NAME (one variable, no buttons) and the
    # patient answers through the chat. When True and Meta still refuses the
    # template on some WABA, the engine falls back to the plain template too.
    REMINDER_V2_TEMPLATE_APPROVED: bool = False
    # Rows claimed per one-minute tick, so one tick never outlives the next.
    REMINDER_V2_BATCH_SIZE: int = 200

    # --- Released PAID slot (TASK-052) ---------------------------------- PENDÊNCIA META ---
    # Utility templates NOT YET APPROVED by Meta. Owner decision 2026-10-12: the code uses them as
    # if approved; once Meta approves them on each WABA, put the approved names here. Texts to
    # submit: docs/LEMBRETES_MODELOS_META.md, section "TASK-052". While unapproved, a send
    # outside the 24 h window fails and is logged; the clinic's notices still go.
    # 1 body parameter + 3 quick replies (Manter horário / Remarcar / Cancelar); reused for every
    # out-of-window message of the offer (owner: "reaproveite o modelo de 3 botões").
    RELEASE_OFFER_TEMPLATE_NAME: str = "liberacao_sinal_pago_v1"
    # 1 body parameter + 2 quick replies (Recebido / Não recebido).
    REFUND_CHECK_TEMPLATE_NAME: str = "devolucao_sinal_conferir_v1"
    # Public origin of the unified portal - the SAME value brain-api has.
    # Portal reminder e-mail links to
    # {BRAIN_MESSAGE_PUBLIC_URL}/clinicas/?convite=<tenant_id>, the invite shape
    # brain-api's core/invite_codes.py::parse_invite accepts. Empty = the
    # e-mail carries no link (it tells the patient to open the portal).
    BRAIN_MESSAGE_PUBLIC_URL: str = ""

    # --- Brain-Message attachments (docs/CHECKPOINT_brain_message_anexos_secretaria.md) ---
    # secretarIA's OWN Cloudflare R2 bucket for the files patients and clinic staff
    # exchange on the Brain-Message channel (services/media_storage.py). Deliberately not
    # PreCheck's `R2_*` names: separate products, separate buckets and credentials, even
    # if one provider account ever backs both. Only `secretaria_api` needs them - uploads
    # and downloads both happen in the API process; the worker never touches the bucket.
    # Any of the four empty => every upload and download answers 503
    # `attachment_storage_unavailable` (fail closed, nothing stored); text is unaffected.
    # The secret is never logged (tenant-secrets-encryption).
    ATTACHMENTS_R2_ACCOUNT_ID: str = ""
    ATTACHMENTS_R2_ACCESS_KEY_ID: str = ""
    ATTACHMENTS_R2_SECRET_ACCESS_KEY: str = ""
    ATTACHMENTS_R2_BUCKET: str = ""
    # Lifetime of the presigned GET the API signs to pull an object it is about to
    # stream. Never handed to anyone: it only has to outlive the start of one fetch.
    ATTACHMENTS_R2_SIGNED_URL_TTL_SECONDS: int = 60
    # Persisted daily quota of bytes PATIENTS upload (rolling 24h, summed from
    # `messages.attachment`), per patient and per clinic; 0 disables one. brain-api only
    # counts uploads per minute, in memory, per process - without this an identity could
    # store ~288 GiB/day (brain-api CHECKPOINT §4.1). The clinic quota is the one that
    # binds: an unverified visitor's identity costs one call. Staff uploads do not count.
    ATTACHMENT_DAILY_BYTES_PER_PATIENT: int = 100 * 1024 * 1024
    ATTACHMENT_DAILY_BYTES_PER_TENANT: int = 1024 * 1024 * 1024

    # --- CORS (the Next.js doctor portal) ---
    # Allowed origins for the hub API. Accepts a JSON array
    # (`["https://a.com","https://b.com"]`) or the legacy comma-separated form
    # (`https://a.com,https://b.com`) — see `cors_origins` below for parsing.
    CORS_ALLOW_ORIGINS: str = "http://localhost:3000"

    @property
    def cors_origins(self) -> list[str]:
        """Parse CORS_ALLOW_ORIGINS into a clean list of origins.

        Accepts a JSON array (`["https://a.com","https://b.com"]`) — the value
        starts with `[` — or falls back to the legacy comma-separated form
        (`https://a.com,https://b.com`); a malformed JSON array degrades to
        empty rather than raising, so a typo in EasyPanel fails closed (CORS
        rejects everyone) instead of crashing every request through this
        service (`Settings()` is built once per process and must never raise
        here).

        The JSON branch is NOT cosmetic. brain-api grew it on 2026-08-21 and
        this service did not, so the two halves of the same mesh disagreed
        about the format of a value operators copy between them. On 2026-09-12
        the production value here was a JSON array, which the comma split tore
        into `["https://…frontend…host` and `https://…host"]` — two entries
        that match no browser's `Origin` header, so the hub answered 400
        "Disallowed CORS origin" to EVERY origin. Every `/tenants/me/*` GET
        from the doctor portal failed preflight, which the portal reports as
        `TypeError: Failed to fetch` with no HTTP status, and
        `/configuracao` (fail-closed by design) showed an empty, read-only
        form: no clinic config, no professional roster, no service catalog.
        See docs/CHECKPOINT_cors_json_array_hub.md.

        Trailing slashes are stripped because Starlette's CORSMiddleware matches
        the request's `Origin` header EXACTLY, and an origin is scheme+host+port
        by definition — a browser never sends the trailing slash. Configuring
        `https://app.example.com/` would therefore reject every real browser
        request with a 400 "Disallowed CORS origin" while looking correct to the
        person who set it. Surrounding quotes are stripped for the same reason:
        some deploy panels persist the value with the quotes included.
        """
        raw_value = self.CORS_ALLOW_ORIGINS.strip()
        if raw_value.startswith("["):
            try:
                parsed = json.loads(raw_value)
            except json.JSONDecodeError:
                parsed = []
            entries = [str(o) for o in parsed] if isinstance(parsed, list) else []
        else:
            entries = raw_value.split(",")
        origins: list[str] = []
        for raw in entries:
            origin = raw.strip().strip("'\"").rstrip("/")
            # "*" must survive verbatim — rstrip("/") leaves it untouched, but an
            # empty entry (trailing comma, blank env var) is dropped.
            if origin:
                origins.append(origin)
        return origins

    @property
    def appointment_billing_excluded_tenants(self) -> frozenset[UUID] | None:
        """Parse APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS into a set of tenant UUIDs.

        Accepts a JSON array (`["<uuid>","<uuid>"]`, the value starts with `[`) or the
        comma-separated form; whitespace and surrounding quotes are ignored. Returns `None`
        when ANY entry is not a UUID (or the JSON is malformed): the billing cron then treats
        billing as disabled for that tick instead of reporting a QA clinic by mistake or
        crashing the worker. Same lesson as `cors_origins` above - a typo in the deploy panel
        must fail closed, never raise from a property read on every tick.
        """
        raw_value = self.APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS.strip()
        if raw_value.startswith("["):
            try:
                parsed = json.loads(raw_value)
            except json.JSONDecodeError:
                return None
            if not isinstance(parsed, list):
                return None
            entries = [str(entry) for entry in parsed]
        else:
            entries = raw_value.split(",")
        tenant_ids: set[UUID] = set()
        for raw in entries:
            cleaned = raw.strip().strip("'\"")
            if not cleaned:
                continue
            try:
                tenant_ids.add(UUID(cleaned))
            except ValueError:
                return None
        return frozenset(tenant_ids)

    @property
    def is_production(self) -> bool:
        return self.APP_ENV.lower() in {"production", "prod"}


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance (read once per process)."""
    return Settings()
