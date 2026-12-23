"""Request/response schemas for the calendar platform endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from secretaria.models.appointment import AppointmentStatus


class CalendarInsurancePlanRead(BaseModel):
    """The convênio plan an appointment resolved to, as the agenda shows it.

    `id` is the ROW the booking pointed at: a `tenant_insurance_plans.id` (shared /
    clinic_with_exceptions modes) or, in `independent` mode, a
    `professional_insurance_plans.id`. No sinal flag (TASK-085 R D-R12/U1b: a convênio never
    exempts the sinal). The clinic's payment note and the catalog metadata stay out.
    """

    id: str
    name: str


class AwaitingPaymentRead(BaseModel):
    """A slot held for a Pix that is still payable (`GET /calendar/awaiting-payment`).

    No amount, no provider: the agenda only needs to show that the window is taken and until
    when. No patient on held windows ("booking"/"difference"); a "rebook" row names the patient
    (`patient_name`/`attendee_name`/`patient_channel`, viewer-filtered like the agenda).
    """

    model_config = ConfigDict(extra="ignore")

    id: str  # the hold's id (the change's for "rebook"): opaque, only good for a list key
    start: datetime
    end: datetime
    service: str | None = None
    expires_at: datetime
    professional_id: str | None = None
    # TASK-085 R (contrato §3.9; mapa-u §1.6/§4.5), additive: "booking" - a new booking a patient
    # is paying the sinal for (no appointment yet); "difference" - the NEW window of a change
    # waiting for the Pix of its difference, held for `appointment_id`, the consultation it would
    # replace (D-R10: that one left the agenda meanwhile - this row is where the clinic sees it);
    # "rebook" (D-R11) - not a hold: the OLD window of `appointment_id`, whose slot was taken
    # while the patient did not pay; the clinic reschedules or cancels it with the patient
    # (`expires_at` = its start). A consumer that does not know a kind drops the row.
    kind: Literal["booking", "difference", "rebook"] = "booking"
    appointment_id: str | None = None
    # What the change would do, in plain Portuguese ("Consulta → Avaliação; 10:00 → 11:30"), for
    # "difference" and "rebook"; None when nothing can be said (and always for "booking").
    change_summary: str | None = None
    # TASK-085 R UH2 (UF review I3), "rebook" only - None on every other kind: who the
    # consultation is for and on which channel, the SAME fields and source as GET /events
    # (`Patient.name`, `Appointment.attendee_name`, `Patient.channel` - "whatsapp" |
    # "brain_message"), so the clinic's cancel card says honestly how the patient is told.
    patient_name: str | None = None
    attendee_name: str | None = None
    patient_channel: str | None = None


class CalendarDepositRead(BaseModel):
    """The Pix deposit (sinal) of an appointment, as the agenda shows it.

    Deliberately two fields, both read straight from `pix_deposits`:
    `status` is the VALUE of `models/pix_deposit.py::PixDepositStatus`
    ("aguardando_sinal", "confirmado_pago", "expirado", ...) and `amount_cents`
    the charge. It is the STATE OF THE MONEY, not of the appointment: today a
    paid deposit does not change `Appointment.status`, so nothing here may be
    read as "the consultation is confirmed". The Pix copy-paste payload, the
    Asaas payment id, the patient and the dates stay out. `status` is a plain
    string, not an enum, so a status added later never breaks this wire.
    """

    status: str
    amount_cents: int
    # TASK-017 (spec 10A.5): true when an open attention item hangs on this deposit (money
    # received that the clinic still has to decide about). Additive: a consumer that does not
    # know the key ignores it.
    needs_attention: bool = False
    # Plan 2026-10-26 (troca de serviço com sinal pago), additive. `held_cents`: what the clinic
    # holds for a PAID sinal once service differences changed it (sinal + paid differences -
    # differences asked back); null = `amount_cents`. `pending_difference_cents`: a difference
    # Pix waiting for the patient's payment (the service changes only when it is paid); null =
    # none. Amounts only - never the Pix code or the charge id.
    held_cents: int | None = None
    pending_difference_cents: int | None = None
    # TASK-085 R (contrato §3.9), additive: how the open change of this sinal waits - "suspend"
    # (D-R4: the consultation is SUSPENDED until the Pix of the difference is paid or the patient
    # chooses; the clinic may only free the slot), "applied" (D-R5: the change already stands and
    # the Pix of the difference is open); null = none open (or a legacy one). A consumer must
    # treat an unknown value as "suspend" (fail closed).
    pending_difference_mode: Literal["suspend", "applied"] | None = None


class CalendarReminderRead(BaseModel):
    """One reminder of the appointment's CURRENT start, as the agenda shows it.

    Datetimes are always aware UTC on the wire (skill naive-timestamp-
    serialization). `kind`/`status`/`answer`/`warn_kind` are plain strings (the
    constants of models/appointment_reminder.py) so a value added later never
    breaks an older client. No message text, no phone, no error text: the only
    failure detail is a code kept server-side.
    """

    kind: str
    status: str
    due_at: datetime
    sent_at: datetime | None = None
    answered_at: datetime | None = None
    answer: str | None = None
    warned_at: datetime | None = None
    warn_kind: str | None = None


class AgendaViewerRead(BaseModel):
    """GET /calendar/viewer - who is looking at the agenda (TASK-044 R7, spec §5.A).

    `agenda_scope` "clinic" sees every doctor; "own" only `professional_id`'s
    appointments (none when it is null). `can_filter_own` = clinic-wide AND a
    professional: the front shows "Todos / Só os meus" only then.
    """

    agenda_scope: Literal["clinic", "own"]
    professional_id: str | None = None
    professional_name: str | None = None
    can_filter_own: bool = False


class CalendarEventRead(BaseModel):
    """A Google Calendar event as returned by the agenda view.

    `id` is GOOGLE's event id. It is NOT accepted by the write endpoints
    (cancel / reschedule), which key on the local `Appointment.id` — that
    mismatch is exactly why the agenda's cancel button sat disabled: the read
    model handed the UI an id no write endpoint would take.

    `appointment_id` closes it. `None` means "this event has no local
    Appointment row" — a block, or something the doctor typed straight into
    Google Calendar. The UI must keep the write actions disabled for those
    rather than guessing, because a wrong id here would cancel the wrong
    consultation and the Google deletion is irreversible.

    Typed `str` rather than `UUID` to match `AppointmentRead.id`, which is what
    the frontend sends straight back in the cancel/reschedule URL path. Both
    serialise identically over JSON; the difference would only ever be a trap.
    """

    id: str
    summary: str | None
    start: str
    end: str
    appointment_id: str | None = None
    # Convênio the patient chose ("Unimed", "Particular", or free text), trimmed;
    # None when the appointment has none or the event has no local Appointment.
    insurance: str | None = None
    # The plan row that label resolved to at booking time; None for "Particular",
    # a typed "Outro convênio", rows older than the catalog, a plan since removed,
    # and any id that does not belong to THIS clinic. Additive: every existing
    # consumer of this wire keeps working with the two new keys ignored.
    insurance_plan: CalendarInsurancePlanRead | None = None
    # The deposit row of this appointment (models/pix_deposit.py); None when it has
    # none: no local Appointment, a manual booking (the hub create route never
    # asks for a deposit), a clinic/plan without deposit, or a charge that could
    # not be created. The backend does not tell those apart and neither does the UI.
    deposit: CalendarDepositRead | None = None
    # TASK-071 Plan 3 (task 6): the booking was confirmed WITHOUT the deposit because the Pix
    # failed for a technical reason. `deposit_waived_reason` is a closed `FailureReason` value,
    # `deposit_waived_text` its plain sentence for the clinic (`failure_reason.user_text`).
    # Both None for ordinary and paid bookings and for events with no local Appointment.
    deposit_waived_reason: str | None = None
    deposit_waived_text: str | None = None
    # TASK-032 (spec 4.4). Additive; all None for an event with no local
    # Appointment (a block, or something typed into Google). `status` is the
    # appointment status VALUE; `display_state` is one of "unconfirmed",
    # "confirmed", "confirmed_twice", "attention" (terminal appointments are
    # always "unconfirmed" - colour them by `status`); `attention` is
    # `display_state == "attention"`; `reminders` lists only the rows of the
    # appointment's current start, ordered by due time. A consumer must ignore
    # any key it does not know.
    status: AppointmentStatus | None = None
    confirmation_count: int | None = None
    display_state: str | None = None
    attention: bool | None = None
    reminders: list[CalendarReminderRead] | None = None
    # TASK-044 R7 (spec 2026-10-09 §5.C): what the "Editar/Remarcar" form pre-fills, so
    # the front stops guessing. All None for an event with no local Appointment.
    # `professional_id`/`professional_name` only when the owner is a professional of
    # THIS clinic; `service` is the stored service name; `phone` is the appointment's
    # CONTACT phone (never the patient's identity); `patient_channel` is the patient's
    # own channel - "whatsapp" | "brain_message" - or None without a patient record (a
    # block or a phone-only booking). A viewer restricted to his own agenda never
    # receives another doctor's event at all (api/hub/calendar.py::list_events).
    # `patient_name` is the booking account's name (`Patient.name`, tenant-scoped join):
    # with `attendee_name` NULL - "é pra mim" - it is who the consultation is for, so the
    # agenda never has to recover a name from the Google title.
    professional_id: str | None = None
    professional_name: str | None = None
    service: str | None = None
    attendee_name: str | None = None
    patient_name: str | None = None
    phone: str | None = None
    patient_channel: str | None = None
    # TASK-133: a consultation booked without linking a registered patient - the name the clinic
    # typed and the e-mail it thinks is theirs. `contact_name` set = still unlinked. Additive.
    contact_name: str | None = None
    contact_email: str | None = None
    # Native agenda (2026-10-20): which agenda holds the event - "google" (a connected
    # Google Calendar) or "local" (the secretarIA's own, services/local_calendar.py).
    # Every write route acts on both the same way; the console may label it. None only
    # from an agenda that does not say (never in production).
    calendar_backend: Literal["google", "local"] | None = None
    # TASK-083 spec §8 (frozen contract): where the consultation happens - the appointment's
    # unit (a unit of THIS clinic), else the unit a secretarIA event recorded. All three None
    # without a unit; `unit_address` is only ever the unit's own address. Additive.
    unit_id: str | None = None
    unit_name: str | None = None
    unit_address: str | None = None
    # TASK-085 R D-R9 (contrato §3.9), additive: the consultation waits for the Pix of the
    # difference of a change - the patient's or the clinic's (`deposit.pending_difference_mode`
    # "suspend").
    # Editar/Remarcar, Cancelar, falta, compareceu and every other change answer 409
    # `appointment_suspended`; only "Liberar horário" works. None for an event with no local
    # Appointment (like the other appointment keys).
    suspended: bool | None = None
    # TASK-085 R (S7a, contrato §3.9), additive: what the open change on this sinal would change,
    # in plain Portuguese for the clinic - only the fields that change, in this order, separated
    # by "; ": "Consulta → Retorno; Dra. Ana → Dr. Bruno; Unidade Centro → Unidade Leste;
    # Particular → Unimed; 10:00 → 11:30" (the dates too, "26/11 10:00 → 27/11 11:30", when the
    # day changes; clinic's timezone). Set while the visit is suspended (`suspended`, D-R4 - also
    # while the patient chooses after its Pix expired) or the change already stands and waits for
    # its Pix (`deposit.pending_difference_mode == "applied"`, D-R5); null otherwise. Display text
    # only - never parse it.
    pending_change_summary: str | None = None
    # TASK-101 ("horário em aberto"): while the clinic has released this consultation and its
    # start is in the future, the instant the open state ends (= the start, ISO); None otherwise.
    # The consultation keeps its status; the Portal draws it dashed orange with "Em aberto".
    open_until: datetime | None = None
    # TASK-112: the clinic's own note on the consultation ("Observação" of "Nova consulta"), read
    # back from the event's description. Staff screen only: no patient surface and no AI read
    # carries it. None without one. Additive.
    notes: str | None = None


class AppointmentCreate(BaseModel):
    """POST /appointments — create a consultation with patient linking."""

    start: datetime
    end: datetime
    summary: str = Field(min_length=1, max_length=500)
    description: str = ""
    # Patient phone (E.164 or local) — stored to notify on cancel/reschedule.
    phone: str | None = Field(default=None, max_length=32)
    # Patient DB id (optional — the hub may not know it).
    patient_id: str | None = None
    # TASK-044 R7 (owner 2026-10-09): whose agenda the new row belongs to. A viewer
    # restricted to his own agenda may omit it (= his own) or send his own; a
    # clinic-wide viewer may name any active professional of the clinic or none.
    professional_id: UUID | None = None
    # TASK-083 spec §8 (frozen contract): the unit it happens at. Validated: a unit of THIS
    # clinic, active, and - when the professional attends at units - one of theirs. Absent is
    # always accepted (an "encaixe" by the staff stays permissive): no unit is recorded.
    unit_id: UUID | None = None
    # TASK-083 follow-up (spec §9.3): the doctor's catalog service this booking is for. Only
    # used to FLAG (`AppointmentWriteRead.unit_service_not_offered`) a unit where the doctor
    # does not do it - the staff is never blocked. Absent = no flag.
    service_id: UUID | None = None


class BlockWindow(BaseModel):
    start: datetime
    end: datetime


class _BlockFields(BaseModel):
    summary: str = Field(default="Bloqueado", min_length=1, max_length=500)
    description: str = ""
    # TASK-044 R7 (owner 2026-10-09): whose agenda the new row belongs to. A viewer
    # restricted to his own agenda may omit it (= his own) or send his own; a
    # clinic-wide viewer may name any active professional of the clinic or none.
    professional_id: UUID | None = None


class BlockCreate(_BlockFields, BlockWindow):
    """POST /blocks — block a time slot without patient notification."""


class BlockBatchCreate(_BlockFields):
    """POST /blocks/batch — the same block on several days, for one professional or for everyone."""

    # A month at a time: each one is an event written on each agenda while the request waits.
    windows: list[BlockWindow] = Field(min_length=1, max_length=31)
    # Every active professional, instead of `professional_id`.
    everyone: bool = False


class BlockRemove(BaseModel):
    """POST /blocks/remove — every row of one block: the console draws a block that several
    professionals share as a single one."""

    appointment_ids: list[UUID] = Field(min_length=1, max_length=200)


class AppointmentCancel(BaseModel):
    """POST /appointments/{id}/cancel.

    `custom_message` is GONE, replaced by `justification` — deliberately a
    replacement and not a second field beside it, because the two would have
    read as synonyms while meaning opposite things: the old one WAS the whole
    body the patient received, the new one is a fragment quoted inside a
    standard sentence the server composes. Two fields, one of which silently
    suppresses the other's wording, is the kind of ambiguity that ships a
    cancellation saying the wrong thing.

    Safe to drop outright rather than deprecate: the only client is the hub
    agenda, whose "Cancelar consulta" button had never been enabled (its modal
    was never mounted), so nothing in production ever sent this field.
    """

    # Explicit confirmation guard — the frontend must send true.
    confirm: bool
    # The doctor's REASON, quoted into the standard notice. None/blank simply
    # omits the justification line; the patient is notified either way.
    justification: str | None = Field(default=None, max_length=4000)
    # Authorises the PAID template send when the patient is outside Meta's 24h
    # window. Defaults False so the expensive path is never taken by accident:
    # a client that does not know about the cost cannot incur it. Ignored
    # inside the window, where the notice is free.
    notify_outside_window: bool = False
    # TASK-085 R UH2 (UF review I2): the `id` of the GET /awaiting-payment "rebook" row this
    # cancel was asked from. Present -> 409 `appointment_changed` unless that change is still
    # this consultation's `old_slot_lost`. Absent -> today's behaviour.
    rebook_adjustment_id: UUID | None = None


class CancelPreviewRead(BaseModel):
    """GET /appointments/{id}/cancel-preview — what cancelling would cost.

    Read BEFORE the doctor confirms, so the modal can offer the §3.1 choice
    with real numbers instead of asking them to guess. Purely informational:
    it mutates nothing and sends nothing.
    """

    # False = Meta will not accept free-form text; notifying costs a template.
    inside_window: bool
    # Name rendered into "O médico {name} desmarcou a sua consulta!".
    professional_name: str | None
    # Empty string when unconfigured — the UI must then avoid quoting a price.
    template_cost_brl: str
    cost_is_estimate: bool
    # `https://wa.me/...` so the doctor can write from their own phone for free.
    whatsapp_link: str | None


class AppointmentReschedule(BaseModel):
    """POST /appointments/{id}/reschedule."""

    new_start: datetime
    new_end: datetime
    custom_message: str | None = Field(default=None, max_length=4000)
    # TASK-085 R UH2 (UF review I2): as on AppointmentCancel - the "rebook" row's change.
    rebook_adjustment_id: UUID | None = None


_EDITABLE = ("start_at", "service", "professional_id", "insurance", "attendee_name", "phone")
_NOT_CLEARABLE = ("start_at", "service", "professional_id")


class AppointmentEdit(BaseModel):
    """POST /appointments/{id}/edit - "Editar/Remarcar" (TASK-032 R7, spec 2026-10-09 §1/§3).

    Every field is optional; at least one of the six editable ones must be SENT. A sent
    null / "" clears `insurance`, `attendee_name` and `phone`; the other three cannot be
    cleared. `phone` is the appointment's contact phone, never the patient's identity.
    """

    model_config = ConfigDict(extra="forbid")

    start_at: AwareDatetime | None = None
    service: str | None = Field(default=None, min_length=1, max_length=120)
    professional_id: UUID | None = None
    insurance: str | None = Field(default=None, max_length=120)
    attendee_name: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=32)
    # Same meaning as AppointmentCancel.notify_outside_window (OR-ed with the clinic's
    # `paid_notices_auto_approved`).
    notify_outside_window: bool = False
    # True = book over a busy slot or outside the hours (an "encaixe").
    allow_overlap: bool = False

    @model_validator(mode="after")
    def _something_to_change(self) -> AppointmentEdit:
        sent = self.model_fields_set
        if not sent.intersection(_EDITABLE):
            raise ValueError("send at least one field to change")
        for name in _NOT_CLEARABLE:
            if name in sent and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class AppointmentStatusUpdate(BaseModel):
    """PATCH /appointments/{id}/status."""

    status: AppointmentStatus
    # TASK-032 R7: authorises the BILLED template for the notice that `confirmed` and
    # `attended` send to a WhatsApp patient outside the 24 h window (OR-ed with the
    # clinic's `paid_notices_auto_approved`). Ignored for every other status.
    notify_outside_window: bool = False

class AppointmentRead(BaseModel):
    """Appointment response."""

    id: str
    tenant_id: str
    patient_id: str | None
    conversation_id: str | None = None
    google_event_id: str
    google_event_link: str | None = None
    appointment_type: str | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None
    phone: str | None
    status: AppointmentStatus
    # TASK-032: how many distinct confirmations (0..2) the booking has. Additive;
    # 0 for every row from before the counter existed.
    confirmation_count: int = 0
    created_at: datetime
    updated_at: datetime
    # The PixDeposit status VALUE for this appointment (e.g. "confirmado_pago"),
    # or None when there is no deposit at all — see models/pix_deposit.py's
    # PixDepositStatus. Read-only: never set via a request body.
    deposit_status: str | None = None
    # The one-time deposit_lifecycle outcome ("voided"/"payment_in_flight"/"refund_due"/
    # "partial_refund_due"/"retained") of THIS request - the platform never refunds, so
    # "refund_due" means the CLINIC owes the patient a return (an attention item was opened);
    # it replaced "refunded"/"partial_refund"/"refund_failed". Populated
    # only by POST /cancel and PATCH /status (CANCELLED/NO_SHOW) — every other
    # endpoint (including a plain GET-shaped re-read) leaves it None. Not a
    # persistent appointment attribute like `deposit_status` above; it exists
    # purely so the hub can show what just happened to the money.
    deposit_outcome: str | None = None
    # TASK-101: the instant the "em aberto" state ends (= the start) while the clinic has
    # released this consultation; None otherwise. Same meaning as CalendarEventRead.open_until.
    open_until: datetime | None = None


class AppointmentWriteRead(AppointmentRead):
    """POST /appointments and POST /appointments/{id}/reschedule (TASK-083 spec §7.4).

    `conflicts_other_agenda` is true when the new window overlaps the doctor's busy time at
    ANOTHER clinic that shares his agenda (one person, one place at a time). The hub warns, it
    never refuses: the consultation was written. Only this yes/no crosses clinics - never the
    other clinic, patient or service. False without a shared agenda. Additive.
    """

    conflicts_other_agenda: bool = False
    # TASK-083 follow-up (spec §9.3): true only when the POST named a `service_id` and a `unit_id`
    # and the doctor does that service at OTHER units only. The staff's write still happened.
    unit_service_not_offered: bool = False


# The four answers of services/tenant_config.py::calendar_credential_health.
CalendarCredentialStatusWire = Literal["disconnected", "ok", "reconnect_required", "unavailable"]


class ProfessionalCalendarHealthRead(BaseModel):
    """One professional's OWN Google credential, checked live.

    Never "disconnected": only a professional that HAS an own token is checked.
    """

    professional_id: str
    status: Literal["ok", "reconnect_required", "unavailable"]


class CalendarHealthRead(BaseModel):
    """GET /tenants/me/calendar/health — do the stored Google credentials still work?

    `calendar_connected` (GET /tenants/me/config), `has_calendar` and
    `calendar_source` (GET /tenants/me/professionals) are PRESENCE flags: a token
    Google has expired or revoked is still stored, so they stay true while every
    booking fails. This is the live answer:

      - `ok` — Google accepted the credential and the calendar answered.
      - `reconnect_required` — Google rejected the refresh token itself
        (`invalid_grant`); only reconnecting the account fixes it.
      - `unavailable` — could not confirm right now (Google outage, network,
        timeout). NOT evidence of a broken connection.
      - `disconnected` — no token stored (clinic only).

    `professionals` lists only the ones checked (see calendar_credential_health
    for who that is). Categories only: no token, calendar id or Google message
    is ever serialised here.
    """

    clinic: CalendarCredentialStatusWire
    professionals: list[ProfessionalCalendarHealthRead]


class AppointmentRelease(BaseModel):
    """POST /appointments/{id}/release (TASK-032 R4, spec 4.4; TASK-101).

    Since TASK-101 the release leaves the consultation "em aberto" (it stays on the agenda, its
    slot is offered to other patients, nothing is sent); the body is unchanged. Every flag
    defaults to the cautious side, so a client that does not know a flag can never trigger the
    risky behavior by accident.
    """

    # The clinic has read the retention text for a PAID Pix deposit and agrees.
    acknowledge_retention: bool = False
    # The patient confirmed in the meantime; release anyway (the clinic's call).
    release_confirmed: bool = False
    # TASK-101: IGNORED - nothing is sent when the slot is released (kept for the old client).
    notify_outside_window: bool = False
    # TASK-101: accepted and not sent (the patient is not told at the release).
    justification: str | None = Field(default=None, max_length=1000)


class AppointmentServiceChangeRead(BaseModel):
    """A change of a money field (service, unit, doctor, convênio) on an appointment whose Pix
    sinal is PAID (plan 2026-10-26 Task 7; TASK-085 R).

    `status`:
    * `suspended` (TASK-085 R D-R4, a clinic that books only after the sinal) - the patient was
      sent a Pix of only the difference (`diff_cents`, valid until `expires_at`); NOTHING of the
      change was written: the appointment keeps its current terms and slot, is suspended (only
      "Liberar horário" works) and the new window is held until the Pix is paid or the patient
      chooses;
    * `applied_awaiting_payment` (TASK-085 R D-R5) - the change was written NOW and the patient
      was sent the Pix of only the difference; unpaid, the clinic gets an item to collect it;
    * `awaiting_payment` - the legacy deferred mode: the patient was sent a Pix of only the
      difference; the appointment keeps `old_service` (and its agenda slot) until that Pix is
      paid, without suspension;
    * `asked` - the service changed now and the patient was asked whether they want the
      difference (`diff_cents`) back; a "yes" opens a payment-attention item for the clinic;
    * `applied_now` - the service changed now; nothing to pay or ask (or, 2026-10-27, the Pix
      of the difference could not be created: the patient is told the difference is settled
      with the clinic and a `service_diff_collect_due` attention item is opened).
    `new_service` is how the new consultation is named (the service, plus " com {médico}" /
    " pelo {convênio}" / " na Unidade X" when those change). `patient_notice` is the delivery
    code of THAT message (same vocabulary as the appointment's `patient_notice`; null for
    `applied_now` unless the difference is to be collected). Never carries the Pix code. A
    consumer must treat an unknown `status` as "nothing changed yet" (fail closed).
    """

    status: Literal[
        "awaiting_payment", "applied_awaiting_payment", "suspended", "asked", "applied_now"
    ]
    diff_cents: int
    old_service: str
    new_service: str
    adjustment_id: str | None = None
    expires_at: datetime | None = None
    patient_notice: str | None = None


class AppointmentActionRead(AppointmentRead):
    """An appointment after a clinic action that may tell the patient (TASK-032 R7).

    `patient_notice` is null when no notice was due, else one of: whatsapp_queued,
    whatsapp_sent, whatsapp_outside_window, portal_chat, portal_chat_email,
    no_channel, queue_unavailable, notice_failed. `whatsapp_link` is the free
    `wa.me` link, only with whatsapp_outside_window.
    """

    patient_notice: str | None = None
    whatsapp_link: str | None = None


class AppointmentEditRead(AppointmentActionRead):
    """POST /appointments/{id}/edit: the action read plus `service_change`, set (non-null)
    only when a change of a money field met a PAID sinal and the sinal moved (plan 2026-10-26
    Task 7; TASK-085 R). Additive: the other clinic actions keep `AppointmentActionRead`'s
    keys."""

    service_change: AppointmentServiceChangeRead | None = None
    # TASK-083 spec §7.4: see AppointmentWriteRead.conflicts_other_agenda.
    conflicts_other_agenda: bool = False
    # TASK-086 E7: the convênio, service or doctor changed and the final (service, unit,
    # convênio) is one the clinic marked as not accepted. A warning: the edit was saved.
    insurance_not_accepted: bool = False


class AppointmentCancelRead(AppointmentActionRead):
    """POST /appointments/{id}/cancel: the action read plus `voided_difference_cents` - the
    unpaid difference Pix (service change on a paid sinal, plan 2026-10-26) this cancellation
    cancelled, in cents; null when there was none. Additive; never a refund statement."""

    voided_difference_cents: int | None = None


class AppointmentReleaseRead(AppointmentRead):
    """The released appointment (TASK-101: still live, `open_until` set), plus what happened to
    the patient notice - since TASK-101 always "not_attempted" (nothing is sent at the release).
    """

    patient_notice: str = "not_attempted"
    whatsapp_link: str | None = None


class StaffMessageRequest(BaseModel):
    """POST /appointments/{id}/message (TASK-032 R4, spec 4.4)."""

    text: str = Field(min_length=1, max_length=1000)
    # Authorises the BILLED template when a WhatsApp patient is outside Meta's
    # 24 h window (same meaning as AppointmentCancel.notify_outside_window).
    notify_outside_window: bool = False

    @field_validator("text")
    @classmethod
    def _trimmed_and_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("text must not be blank")
        return value


class StaffMessageRead(BaseModel):
    """What happened to the staff message.

    `delivery`: whatsapp_text | whatsapp_template | portal_chat.
    `email_nudge`: only for portal_chat - sent | no_email | not_sent.
    """

    delivery: str
    email_nudge: str | None = None
    message_id: str | None = None
