"""context - split out of workers/tasks.py (TASK-023)."""

from dataclasses import dataclass, field
from typing import Literal
from uuid import UUID

from secretaria.services.booking_hold import (
    HeldSlot,
)
from secretaria.services.channel_sender import (
    CHANNEL_WHATSAPP,
)


@dataclass(frozen=True)
class _ReactivationDirective:
    """How to handle a returning patient's answer to the 'continuar?' prompt.

    kind="resume" re-renders where they left off (or, for an LLM-mode origin,
    falls through to the agent with history intact); kind="reset" drops the
    saved flow and shows the menu. `origin` is the FlowState value captured when
    the prompt was offered.
    """

    kind: Literal["resume", "reset"]
    origin: str

@dataclass(frozen=True)
class _ReplyContext:
    """Minimal data needed to send a bot reply once the inbound DB txn commits."""

    conversation_id: UUID | None
    # How to address this patient back: their `wa_id` on WhatsApp, their
    # `external_id` on Brain-Message. Named for the ROLE, not the format, since
    # the day a second channel existed the old name `patient_wa_id` became a
    # lie for half the rows it carried.
    patient_ref: str
    # The ROUTING text of the inbound (see `_route_inbound_turn`): for a tap on
    # a data-carrying list row it still carries the row's payload - "Dra. Ana
    # (<uuid>)" - because the flow router and the agent resolve the tap from
    # it. Never store or display it: the stored `Message.body` is the title.
    inbound_body: str = field(repr=False)
    # Which surface this turn arrived on, and therefore which one the reply
    # leaves by. `_reply_sender` is the only reader; every send site downstream
    # stays channel-blind. Defaults to WhatsApp so every `_ReplyContext` built
    # outside `_route_inbound_turn` (the audio-transcription and human-echo
    # paths, and ~20 tests) keeps its exact pre-refactor meaning.
    channel: str = CHANNEL_WHATSAPP
    # The tenant this turn resolved to. Carried explicitly because the
    # `service_unavailable` degrade below has NO conversation to look it up
    # from, and every outbound send must still go out on this tenant's own
    # WhatsApp number/token — never a global env fallback (PROMPT_FIX_21).
    tenant_id: UUID | None = None
    # When set, this is the tenant's verbatim first-contact (or returning)
    # greeting: it is sent as a single message and the LLM is NOT invoked.
    greeting_override: str | None = None
    # Optional quick-reply labels rendered as buttons on the greeting. The label
    # the patient taps comes back as their next message body.
    greeting_buttons: list[str] = field(default_factory=list)
    # When True, the LGPD terms notice goes out as a SECOND message right after
    # the greeting, carrying the "✅ Concordo" button. Set only on a first
    # contact by a subject whose `Patient.lgpd_accepted_at` is still NULL.
    send_consent_notice: bool = False
    # When True, this turn is nothing BUT the consent re-prompt: the subject
    # was already asked, said something else, and is still owed a legal basis.
    # No greeting, no routing, no LLM - see the consent gate in
    # `_persist_inbound_message`.
    send_consent_reminder: bool = False
    # This turn is a "✅ Concordo" tap (`greeting_override` acknowledges it): on the Portal the
    # account's acceptance is handed to brain-api.
    consent_accepted: bool = False
    # ... and the conversation was doing nothing else, so what the patient's context calls for
    # may take the place of the menu.
    consent_opens_context: bool = False
    # When True, the tenant's bot is not activated: send a single polite
    # fallback and do nothing else (no conversation, no LLM).
    service_unavailable: bool = False
    # A Brain-Message patient sent a FILE: the whole answer is the fixed receipt
    # (`_handle_attachment_received`) - transport, not analysis.
    attachment_received: bool = False
    # TASK-107 (M01): the file arrived for a visit already joined into an account and its
    # storage key could not be re-scoped to the account: the message is kept WITHOUT the
    # file and the patient is asked to send it again (`_handle_attachment_received`).
    attachment_lost: bool = False
    # Set when this inbound is a returning patient's answer to the "quer
    # continuar?" prompt: drives resume-vs-reset in `_send_bot_reply`.
    reactivation: "_ReactivationDirective | None" = None
    # Set when this inbound is a tap on a reminder's deposit-aware action
    # button (schemas/webhook.py::extract_action_button): (action,
    # appointment_id). Captured in `_persist_inbound_message` BEFORE the
    # handover/flow/LLM gates (see that function) and handled by
    # `_handle_action_button`, called first thing in `_send_bot_reply`.
    action_button: tuple[str, str] | None = None
    # Set when this inbound is a tap on one of the greeting's fixed action
    # buttons (schemas/webhook.py::extract_greeting_button) AND this tenant
    # has no deterministic flow to dispatch it to (flows disabled - see
    # flow_router.flows_enabled). Holds the raw suffix ("agendar"/"remarcar"/
    # "cancelar"/a legacy digit/anything else unrecognized). Handled by
    # `_handle_greeting_button_unavailable`, called early in `_send_bot_reply`
    # - see `_persist_inbound_message`'s greeting-button short-circuit for why
    # a flows-ENABLED tenant's tap never sets this (it flows through the
    # normal text-routed path instead, which route() already handles).
    greeting_button_unavailable: str | None = None
    # Set when this inbound is a `/menu`-style command (see `is_menu_command`):
    # a NON-DESTRUCTIVE request to go back to the main menu. Handled by
    # `_handle_show_main_menu` from `_send_bot_reply`, i.e. only AFTER the
    # allowlist, tenant-active, handover, entitlement and plugin gates have
    # all been cleared like any other turn (PROMPT_FIX_18).
    menu_requested: bool = False
    # With `menu_requested`: the command was exactly `voltar`, so the menu card's body is the
    # clinic's recurring-patient message (when configured) instead of the plain menu label.
    menu_back_greeting: bool = False
    # --- `before` timing: the conversation waits for a Pix (FlowState.AWAITING_DEPOSIT) ---
    # Set by `_persist_inbound_message` while the conversation is parked. "paid" / "change" /
    # "cancel" are the card's taps, "other" is any other text (the card is repeated),
    # "paid_pending" means the money already arrived and the consultation is being confirmed,
    # "expired" means the Pix window ended before the expiry job ran (lazy exit). Handled by
    # `_handle_deposit_wait`, before the menu and the flow router see the turn.
    deposit_wait_action: str | None = None
    deposit_wait_id: UUID | None = None
    # --- decision D7: the patient was asked for a payer field the provider needs ---
    # `payer_data_action` is set by the inbound ladder for the ends of that wait ("invalid" asks
    # again, "optout" / "exhausted" hand the chat to a human, "expired" offers the retry card
    # (`before`) or a human (`after`), "captured_after" resumes the Pix of a consultation that
    # already stands) and handled by `_handle_payer_data`. A VALID answer in the `before` timing
    # sets `payer_data_answer` instead: the value, in memory only, until `_send_bot_reply` stores
    # it encrypted. It is `repr=False` so no log line, assertion message or traceback can print it.
    payer_data_action: str | None = None
    payer_data_kind: str = "document"
    payer_data_timing: str = "before"
    payer_data_attempts: int = 0
    payer_data_answer: str | None = field(default=None, repr=False)
    # TASK-071 Plan 3: the `before` answer could not be kept (Redis down), so this turn's
    # "Confirmar" books WITHOUT the deposit (a `FailureReason` value for the clinic's e-mail).
    # Read by `draft_resolution._turn_booking_gate`; never set on any other path.
    deposit_waived_reason: str | None = None
    # --- Brain-Message inline identity (services/pending_identity.py) ----
    # Set on a Brain-Message FIRST contact. The greeting goes out, then
    # `_send_bot_reply` asks brain-api whether this visitor still owes an
    # address; only then does it choose between the e-mail question and the
    # LGPD notice. The probe lives there, not in `_persist_inbound_message`,
    # because that function runs inside the inbound transaction and an HTTP
    # call has no business holding one open.
    probe_pending_identity: bool = False
    # The visitor typed something that is not six digits WHILE a slot is
    # held for them. Before the code became a gate this ended the wait; now
    # leaving would cost them the reservation, so the card is re-sent
    # instead and its Voltar button stays the explicit way out. Carries
    # the live hold so the re-ask can name the window and the minutes left.
    pending_code_reprompt: HeldSlot | None = None
    # TASK-042: the KNOWN-address code wait (before consent, no booking) got a message
    # that is not a code. The two-button card goes out again and the wait stays; the
    # only exit is `pending_identity_ttl_minutes`. Before this, the message dropped the
    # wait and the visitor fell into the new-visitor LGPD notice.
    existing_account_code_reprompt: bool = False
    # A syntactically valid address the visitor just typed, already normalized.
    # `_send_bot_reply` claims it against brain-api and then sends the LGPD
    # notice — in that order, so a patient never consents before we have
    # somewhere to send their confirmations.
    pending_email_claim: str | None = field(default=None, repr=False)
    # The visitor answered the e-mail question with something that is not an
    # address. The re-ask is the WHOLE turn.
    pending_email_invalid: bool = False
    # A 6-digit code the visitor typed while the conversation was waiting for
    # one. `_send_bot_reply` spends it against brain-api.
    pending_code: str | None = field(default=None, repr=False)
    # The visitor TAPPED one of the three buttons on the code-notice card
    # instead of typing a code (`services/pending_identity.py`:
    # identity_back / identity_resend / identity_change_email). Carries the
    # option id, never the label: the id is what
    # `_validated_brain_message_reply_id` already checked against the cards
    # this conversation offered, while the label is display copy that a
    # wording change may move at any time. One field for all three because
    # they are one card and `_handle_identity_card_action` owns the whole
    # turn for every one of them.
    identity_action: str | None = None
    # The click that enters silence must not consume the current card.
    identity_tap_message_id: UUID | None = None
    # --- The name question (services/patient_name.py), BOTH channels ------
    # WhatsApp first contact: the greeting goes out and the name question
    # follows it in the slot the LGPD notice used to take. The state was
    # already moved to AWAITING_NAME inside the inbound transaction.
    send_name_request: bool = False
    # The patient answered the name question with a name (already written to
    # `Patient.name` inside the inbound transaction): the LGPD notice follows.
    # Also set when a second unreadable answer gives up on the name — the
    # notice is the next step either way.
    name_captured: bool = False
    # The answer did not look like a name; the re-ask is the whole turn.
    name_invalid: bool = False
    # The patient tapped "Mudar nome" on the LGPD notice: the name question is
    # asked again (`_persist_inbound_message` -> `_send_bot_reply`), the state
    # is written there, past the entitlement gate.
    name_change_requested: bool = False
    # --- TASK-032 R3: the reminder that opens a returning patient's chat -----
    # The appointment the card is about (services/reminder_opening.py). The
    # card goes out first (`workers/shared/reminder_opening.py`), then the
    # patient's message is answered as usual - minus the generic menu, which
    # the card's "Outro" already covers (`_run_flow`, `show_main_menu`).
    reminder_opening_appointment_id: UUID | None = None
    # An explicit first/context opening keeps management available even after
    # the card was answered; register_confirmation still enforces its counter cap.
    reminder_opening_first_contact: bool = False
    # TASK-112: the first visit whose revisão question opens this turn, the same way as the
    # reminder card above (workers/shared/revision_offer.py).
    revision_opening_appointment_id: UUID | None = None
    # `/menu3` (workers/shared/debug_reset.py, test clinics only): the conversation
    # was wiped inside the inbound transaction. The whole turn is the greeting frame
    # (`greeting_override`) and then the LGPD notice, with NO identity probe, so even
    # a verified Portal account is shown the consent again.
    debug_reset: bool = False

    @property
    def opened_with_card(self) -> bool:
        """A card opened this turn, so the generic menu would only repeat the next step."""
        return (
            self.reminder_opening_appointment_id is not None
            or self.revision_opening_appointment_id is not None
        )
