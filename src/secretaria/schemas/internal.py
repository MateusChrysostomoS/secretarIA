"""Response schemas for the internal service-to-service API (`/internal/*`).

These are deliberately LEAN projections of the ORM rows, built field-by-field by the
router (never `model_validate(orm)`), so internal-only columns are not handed to the
calling service. In particular an appointment's Google identifiers (`google_event_id`,
`google_event_link`) and its `conversation_id` are NOT exposed here — the doctor portal
that consumes this (via brain-api) has no use for them, and they are secretaria's
internal bookkeeping. Add a field only when a consumer genuinely needs it.

Every list is wrapped as `{"data": [...]}` (the agreed internal envelope).
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from secretaria.core.whatsapp_limits import MAX_INTERACTIVE_REPLY_ID_CHARS
from secretaria.models.appointment import AppointmentStatus
from secretaria.models.message import MessageDirection, MessageSender, MessageStatus
from secretaria.schemas.conversation import AttachmentRead, InteractiveRead, MessagesReadMark


class InternalAppointment(BaseModel):
    """One appointment, projected for a sibling service (no Google/internal ids)."""

    id: UUID
    patient_id: UUID | None
    appointment_type: str | None
    start_at: datetime | None
    end_at: datetime | None
    status: AppointmentStatus
    phone: str | None


class InternalAppointmentList(BaseModel):
    """`GET /internal/tenants/{tenant_id}/appointments` response envelope."""

    data: list[InternalAppointment]


class InternalPatient(BaseModel):
    """One patient, projected for a sibling service."""

    id: UUID
    name: str | None
    # WhatsApp id (== the patient's phone in E.164-ish digits).
    #
    # OPTIONAL as of the Brain-Message channel, and this is a genuine bug fix,
    # not a widening for tidiness: a patient who reaches the clinic through the
    # web console has no phone number at all, so `wa_id` is NULL for them. While
    # this field was `str`, the FIRST such patient in a tenant would have made
    # `GET /internal/tenants/{id}/patients` raise a ValidationError and return
    # 500 — taking the whole doctor portal's patient list down for that clinic,
    # not just that one row. Flagged as the single hardest non-null assumption
    # in docs/CHECKPOINT_patient_channel_identity.md's inventory; this is where
    # it comes due, because this round is what first writes such a row.
    wa_id: str | None
    # WHICH surface this patient reaches the clinic on, and their id on it. The
    # portal needs both to know whether it can offer "message on WhatsApp".
    channel: str
    external_id: str | None
    created_at: datetime


class InternalPatientList(BaseModel):
    """`GET /internal/tenants/{tenant_id}/patients` response envelope."""

    data: list[InternalPatient]


# --------------------------------------------------------------------------
# Brain-Message channel (`/internal/brain-message/*`)
# --------------------------------------------------------------------------


class BrainMessageInbound(BaseModel):
    """One patient message arriving from the brain-api switchboard.

    `external_id` is the patient's identity ON this channel and the only handle
    secretaria has for them - there is no phone number. Its shape is the
    switchboard's business (a patient session id today); this service only has
    to store it, so it is validated for length against the column
    (`Patient.external_id`, VARCHAR(64)) and nothing else.
    """

    tenant_id: UUID
    external_id: str = Field(min_length=1, max_length=64)
    text: str | None = None
    patient_name: str | None = Field(default=None, max_length=255)
    # The id of the button / list row the patient tapped in the portal, when
    # `text` is that control's title rather than something typed. UNTRUSTED:
    # unlike a WhatsApp tap it was not signed by Meta - it comes from the
    # patient's own browser through the switchboard - so the worker only
    # honours it after finding it among the options its own recent cards
    # offered on this conversation (workers/tasks.py::
    # _validated_brain_message_reply_id); anything else is routed as plain
    # text. Bounded by the longest id a card can carry.
    interactive_reply_id: str | None = Field(
        default=None, min_length=1, max_length=MAX_INTERACTIVE_REPLY_ID_CHARS
    )
    # Optional idempotency key. Off by default: unlike Meta, the switchboard
    # calls once per patient action over an authenticated request. Supplying it
    # turns on the same `processed_events` claim the WhatsApp path uses.
    dedupe_id: str | None = Field(default=None, max_length=128)


class BrainMessageInboundForm(BrainMessageInbound):
    """The text fields of `POST /internal/brain-message/inbound` when it carries a FILE.

    The JSON body's fields, sent as multipart form fields next to the part `file`
    (brain-api/docs/CHECKPOINT_brain_message_anexos.md §4.1); `text` becomes an
    optional caption. Strict, unlike the JSON model: this encoding is new, so refusing
    an unknown field costs no existing caller and turns contract drift into a clear
    422 instead of a silently dropped value (`frozen-contract-migration`).
    """

    model_config = ConfigDict(extra="forbid")

    # No idempotency key on this encoding: brain-api's contract (§4.1) never sends one
    # with a file, and a replayed key would make the worker drop a job whose file is
    # already stored - bytes in the bucket with nothing pointing at them. Sending one
    # is a 422 on `dedupe_id`, never a silent drop.
    dedupe_id: None = None


class ConversationEntryContext(BaseModel):
    """Untrusted presentation intent; never a patient/tenant authorization."""

    model_config = ConfigDict(extra="forbid")
    source: Literal["navigation", "clinic_link", "reminder_link"] = "navigation"
    reminder_id: UUID | None = None


class BrainMessageOpen(BaseModel):
    """`POST /internal/brain-message/open` — start the conversation, unasked.

    The patient has opened a clinic's Portal link and typed NOTHING. brain-api,
    which owns their browser session, tells us who they are so the greeting can
    go out before there is anything to reply to. No message text: there is no
    message — that is the whole point of the route.

    Strict (`extra="forbid"`), for the reason `BrainMessageInboundForm` gives:
    the route is new, so refusing an unknown field costs no existing caller and
    turns contract drift into a clear 422 instead of a silently dropped value
    (`frozen-contract-migration`).
    """

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    # Same bound and same meaning as everywhere else on this channel: the
    # patient's handle, validated against `Patient.external_id`'s VARCHAR(64).
    external_id: str = Field(min_length=1, max_length=64)
    # What brain-api already knows the visitor is called, if anything. Only
    # ever used to fill a patient row that has no name yet — never to overwrite
    # one, and never required.
    patient_name: str | None = Field(default=None, max_length=255)
    entry_context: ConversationEntryContext | None = None


class RegisteredPatientIn(BaseModel):
    """`POST /internal/brain-message/registered-patients` — the clinic registered a patient.

    brain-api, the identity authority, sends it when "Nova consulta" finishes a registration.
    Strict for the reason `BrainMessageOpen` gives.
    """

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    external_id: str = Field(min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=255)
    email: str = Field(min_length=3, max_length=255)


class BrainMessagePatientUpdate(BaseModel):
    """`PATCH /internal/brain-message/patient` — the patient changed their account (TASK-113).

    brain-api, the identity authority, forwards a name or e-mail the patient edited in the
    Portal to every clinic of the account. Unlike `RegisteredPatientIn`, this OVERWRITES what
    is stored: it is the patient's own correction. At least one of `name`/`email` is required.
    """

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    patient_ref: str = Field(min_length=1, max_length=64)
    name: str | None = None
    email: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if not 1 <= len(cleaned) <= 120:
            raise ValueError("name must have 1 to 120 characters")
        return cleaned

    @field_validator("email")
    @classmethod
    def _email(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        local, at, domain = cleaned.partition("@")
        if (
            not at
            or not local
            or not domain
            or len(cleaned) > 255
            or any(ch.isspace() for ch in cleaned)
        ):
            raise ValueError("invalid e-mail")
        return cleaned

    @model_validator(mode="after")
    def _something_to_change(self) -> BrainMessagePatientUpdate:
        if self.name is None and self.email is None:
            raise ValueError("name or email is required")
        return self


class RegisteredPatientReady(BaseModel):
    """The patient is in the clinic's Chat (already was, or is now)."""

    status: Literal["ready"] = "ready"


class BrainMessageAck(BaseModel):
    """`POST /internal/brain-message/inbound` response.

    Deliberately carries no reply: the turn is processed on the arq worker, so
    by the time this is serialised the agent has not run. The caller polls the
    messages endpoint for what the bot said.

    Reused by `POST /internal/brain-message/open`, whose two answers ride the
    same one-field envelope: `queued` (202, a greeting is on its way) and
    `exists` (200, this conversation had already started and NOTHING was sent).
    The status CODE is what a caller should branch on; the string says the same
    thing in a form that survives a proxy. A paused visit's inbound request
    returns `paused` (202) without queueing a reply.
    """

    status: str


class BrainMessageMessage(BaseModel):
    """One message in a Brain-Message conversation, as the console renders it."""

    id: UUID
    direction: MessageDirection
    sender: MessageSender
    body: str | None
    created_at: datetime
    # Same two fields, same shape, as the staff console's `MessageRead`
    # (schemas/conversation.py): the card an outbound row went out as, and on
    # an inbound row the id of the option the patient tapped. Both optional
    # and None by default, so a caller built against the text-only wire keeps
    # working (`frozen-contract-migration`: additive, never required).
    interactive: InteractiveRead | None = None
    interactive_reply_id: str | None = None
    # The file this message carries: what it IS, never where it is stored - no object
    # key and no URL, here or in any other field (brain-api rewrites exactly this key
    # for the patient and passes every other field through). Additive and optional.
    attachment: AttachmentRead | None = None
    # Delivery state, same derivation and meaning as the staff console's `MessageRead`
    # (schemas/conversation.py). On this channel a row is "entregue" from birth; the
    # clinic's rows turn "lido" when the patient's read mark reaches them, the
    # patient's when the staff's does. `updated_at` is what `since` compares against:
    # a row comes back on the next poll when its status changes. Additive, defaulted.
    status: MessageStatus = "enviado"
    delivered_at: datetime | None = None
    read_at: datetime | None = None
    updated_at: datetime | None = None


class BrainMessageReadMark(MessagesReadMark):
    """`POST /internal/brain-message/messages/read` - the PATIENT has seen their
    conversation up to a cursor, so the clinic's messages up to it become read.

    Same scope keys as every other Brain-Message route (tenant + external_id) plus
    exactly one cursor; strict, like the base (`extra="forbid"`)."""

    tenant_id: UUID
    external_id: str = Field(min_length=1, max_length=64)


class BrainMessageMessageList(BaseModel):
    """`GET /internal/brain-message/conversations/{external_id}/messages` response."""

    data: list[BrainMessageMessage]
    # True when older messages exist beyond this page (only meaningful without `since`).
    # Additive and defaulted: callers that never read it keep working.
    has_more: bool = False
    typing: bool = False
    typing_by: Literal["automation", "staff"] | None = None
    accepts_typing: bool = False
    paused: bool = False


class BrainMessageOtpSilence(BaseModel):
    paused: bool


class BrainMessageOptionsQuery(BaseModel):
    """`POST /internal/brain-message/messages/{message_id}/options` body (TASK-082).

    A BODY, not a query string, on purpose: `q` is what the patient typed, and every
    server and proxy on the way writes URLs to its access log. `tenant_id` and
    `external_id` come from brain-api's session, never from the browser. `q` has no
    length rule here (it is clamped to 60 by `services/list_options.py`, never refused),
    so a validation error can never echo it back.
    """

    tenant_id: UUID
    external_id: str = Field(min_length=1, max_length=64)
    cursor: str | None = None
    page_size: int = Field(default=10, ge=1, le=10)
    q: str | None = None


class BrainMessageOptionItem(BaseModel):
    """One row of a paged Portal list: what the patient sees and taps (TASK-082)."""

    id: str
    title: str
    description: str | None = None


class BrainMessageOptionsPage(BaseModel):
    """`GET /internal/brain-message/messages/{message_id}/options` response (TASK-082).

    `items` never holds the card's pinned rows; `total` counts the matches for `q`
    (the whole list without it); `next_cursor` is opaque, null on the last page.
    """

    items: list[BrainMessageOptionItem]
    next_cursor: str | None = None
    total: int


class BrainMessageTyping(BaseModel):
    """The PATIENT is typing (a heartbeat). Scope is the session's; nothing else is accepted."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    external_id: str = Field(min_length=1, max_length=64)


class TypingAck(BaseModel):
    applied: bool


class BrainMessageVisitMerge(BaseModel):
    """brain-api asks to join a Portal visit into an existing account (TASK-107 queue row).

    `browser_completed` has THREE meanings (TASK-107 S4, H-08):
      * ABSENT - the legacy body of the old brain-api, which asks only AFTER `/pending/complete`
        revoked the visit: the browser already switched, so it reads as `true`;
      * `false` - an EARLY request (made at the code check): the Portal has not switched yet;
      * `true` - the request of `/pending/complete` of the new brain-api (as before).
    """

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    visit_external_id: str = Field(min_length=1, max_length=64)
    into_external_id: str = Field(min_length=1, max_length=64)
    browser_completed: bool | None = None

    @property
    def browser_switched(self) -> bool:
        """The browser already switched to the account (explicit `true`, or the legacy body)."""
        return self.browser_completed is not False


class BrainMessageVisitMergeState(BaseModel):
    """brain-api polls (every 4 s per waiting visit): has this visit been joined yet?"""

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    visit_external_id: str = Field(min_length=1, max_length=64)
    into_external_id: str = Field(min_length=1, max_length=64)


class BrainMessageVisitMergeStateOut(BaseModel):
    """`none` (nothing to wait for: switch now), `waiting` (stay on the visit), `merging` (show
    "Carregando sua conta..."), `merged` (switch)."""

    state: Literal["none", "waiting", "merging", "merged"]


class BrainMessageVisitDiscard(BaseModel):
    """brain-api's retention job (TASK-042): drop a visit that only opened the link."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    external_id: str = Field(min_length=1, max_length=64)


class BrainMessageVisitDiscardOut(BaseModel):
    """`discarded` (deleted now) or `absent` (nothing here, e.g. a retry). Both mean "done"."""

    status: Literal["discarded", "absent"]


# --- TASK-053 (owner decision 2026-10-12): the patient's view of the clinic's convenios ---


class PatientInsurancePlanOut(BaseModel):
    """One convenio WITH the clinic's own note, as a PATIENT may see it - no id, no doctor, no
    catalog note.

    TASK-085 R D-R12: no per-plan payment text and no per-plan deposit any more - a convenio never
    exempts the sinal, which is the clinic's one rule (`PatientDepositOut`). TASK-085 R U1b: only
    the plans with a note are listed, so `clinic_note` is always a non-empty string.
    TASK-090: the notes no longer exist, so the overview's `plans` is always empty; this shape is
    kept only for deploy-window compatibility (follow-up: remove it with the BMF sheet)."""

    model_config = ConfigDict(extra="forbid")

    name: str
    clinic_note: str


class PatientDepositOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    percent: int | None = None


class PatientInsuranceOverviewOut(BaseModel):
    """`GET /internal/brain-message/insurance-overview` (brain-api relays it to the Portal)."""

    model_config = ConfigDict(extra="forbid")

    deposit: PatientDepositOut
    plans: list[PatientInsurancePlanOut]
