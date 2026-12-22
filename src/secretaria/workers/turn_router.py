"""turn_router - split out of workers/tasks.py (TASK-023)."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.logging import get_logger
from secretaria.models import (
    Appointment,
    ConsentEvent,
    FlowState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    Tenant,
)
from secretaria.schemas.webhook import (
    decode_action_id,
    inbound_routing_text,
)
from secretaria.services import deposit_wait
from secretaria.services.answer_masks import CODE_MASK, EMAIL_ANSWER_MASK
from secretaria.services.clinic_region import load_clinic_region
from secretaria.services.flow_router import (
    LABEL_CONFIRM,
    STEP_AWAITING_CONFIRMATION,
    classify_yes_no,
    flows_enabled,
    llm_state_ttl_minutes,
    pending_identity_ttl_minutes,
    reactivation_prompt_enabled,
)
from secretaria.services.greeting_template import (
    CONSENT_ACCEPTED_MESSAGE,
    CONSENT_EVENT_KIND,
)
from secretaria.services.handover import HandoverManager
from secretaria.services.patient_context import (
    PatientOpeningState,
    resolve_patient_opening_state,
)
from secretaria.services.patient_name import (
    NAME_REASKED_STEP,
    parse_patient_name,
)
from secretaria.services.payments import payer_data
from secretaria.services.pending_identity import (
    IDENTITY_CHANGE_EMAIL_ACTION,
    identity_action_or_none,
    parse_code,
)
from secretaria.services.portal_otp import scrub_address_text
from secretaria.services.reminder_opening import (
    OPEN,
    SKIP_NO_PATIENT,
    decide_reminder_opening,
    entry_card_retired,
)
from secretaria.services.revision_offer import opening_visit_id, typed_answer_id
from secretaria.workers.portal.identity_gate import NO_DECISION, run_identity_gate
from secretaria.workers.shared.channel_policy import policy_for
from secretaria.workers.shared.context import (
    _ReactivationDirective,
    _ReplyContext,
)
from secretaria.workers.shared.db import (
    _conversation_message_count,
    _get_or_create_conversation,
)
from secretaria.workers.shared.debug_reset import (
    debug_reset_allowed,
    debug_reset_reply,
    is_debug_reset_command,
    reset_conversation_for_debug,
)
from secretaria.workers.shared.dispatch import (
    _GREETING_LLM_ESCAPE_SUFFIX,
)
from secretaria.workers.shared.greeting import (
    _adapt_greeting_to_state,
    _asks_name_at_first_contact,
    _first_contact_reply,
    _greeting_buttons_for,
    _load_sole_professional,
    _load_upcoming_greeting_data,
    _menu_vocabulary,
    _select_greeting,
)
from secretaria.workers.shared.state_expiry import (
    _expire_stale_attendee_step,
    _expire_stale_edit_state,
    _expire_stale_llm_state,
    _expire_stale_pending_identity_state,
    _pending_identity_reactivation_offer,
    _reactivation_offer,
)
from secretaria.workers.shared.text import (
    _is_consent_acceptance,
    _is_name_change_request,
    extract_patient_name,
    is_back_command,
    is_menu_command,
)

logger = get_logger(__name__)


async def _route_inbound_turn(
    session: AsyncSession,
    *,
    tenant: Tenant,
    patient: Patient,
    patient_ref: str,
    channel: str,
    is_returning_patient: bool,
    body: str | None,
    inbound_wam_id: str | None,
    action_button: tuple[str, str] | None = None,
    greeting_button: str | None = None,
    interactive_reply_id: str | None = None,
    attachment: dict | None = None,
    attachment_lost: bool = False,
    inbound_message_id: UUID | None = None,
    tap_rejected: bool = False,
) -> _ReplyContext | None:
    """Decide what the bot should answer, for an ALREADY-RESOLVED turn.

    The channel-neutral heart of an inbound message. Everything WhatsApp-shaped
    happens before this is called - resolving a `phone_number_id` to a tenant, a
    `wa_id` to a patient, a `wam_id` to a dedupe claim, and the wa_id allowlist -
    and by the time control arrives here the turn is just: this tenant, this
    patient, this text, on this channel. `POST /internal/brain-message/inbound`
    resolves the same four things its own way and calls this same function.

    THE ORDER OF THE BRANCHES BELOW IS THE PRODUCT. It was extracted verbatim
    from `_persist_inbound_message`, not rewritten, and every comment explaining
    why a gate sits where it does came with it. In sequence: `/menu3` (test
    clinics only, before anything is recorded) -> inbound recorded ->
    reminder action button (above handover, because honouring an existing
    booking is not a conversational turn) -> human handover -> a FILE (the fixed
    receipt, Brain-Message only) -> LGPD consent gate
    -> `/menu` -> greeting-button degrade -> pending "quer continuar?" answer ->
    greeting selection -> LLM-state expiry (BEFORE the reactivation offer, so a
    patient who never answers it still leaves LLM mode) -> reactivation offer ->
    normal dispatch. Moving any one of them changes which patients get answered
    and how; see the `conversation-flow-state` skill.

    Runs INSIDE the caller's transaction and inside the caller's session: it
    adds the inbound `Message` and mutates `conversation`/`patient`, and the
    caller commits. It never opens a session of its own.

    Args:
        patient_ref: how to address this patient back on `channel` - their
            `wa_id` on WhatsApp, their `external_id` on Brain-Message. Rides
            out on `_ReplyContext.patient_ref` and is what the channel's
            sender is handed as `to`.
        channel: `CHANNEL_WHATSAPP` or `CHANNEL_BRAIN_MESSAGE`; stamped on
            every `_ReplyContext` built here so `_reply_sender` can pick the
            delivery mechanism without re-reading the patient row.
        inbound_wam_id: the Meta message id, stored on the inbound `Message`.
            None on Brain-Message, where no Meta id exists.
        body: the message as the patient saw it - what they typed, or the
            TITLE of the control they tapped. The only text the inbound
            `Message` stores, because it is what the staff console and the
            patient portal render.
        interactive_reply_id: the raw id of the control tapped
            (schemas/webhook.py::extract_inbound_reply_id on WhatsApp; on
            Brain-Message the portal's own tap, already checked against the
            options this conversation offered by
            `_validated_brain_message_reply_id`), stored beside `body`; None
            for anything typed or transcribed.
        attachment: the stored file record (`messages.attachment`,
            core/attachments.py::StoredAttachment) when a Brain-Message patient
            sent a file - already in the bucket, put there by the API. The row
            keeps it; the answer is the fixed receipt (branch after handover).
    """
    # Everything below DECIDES on the routing text, not on what is stored: for
    # a tap on a data-carrying row it is the title with the row's payload
    # re-attached - "Dra. Ana (<uuid>)", "15:00 (<iso>)" - the string every
    # matcher in services/flow_router.py was written against, and identical to
    # `body` for anything that is not such a tap. Rebinding the name keeps the
    # ladder below exactly what it was before the two were split; the ONLY
    # reader of `stored_body` is the inbound `Message` row.
    stored_body = body
    body = inbound_routing_text(stored_body, interactive_reply_id)

    # `/menu3` (TEST clinics only, workers/shared/debug_reset.py): ABOVE every
    # branch below - reminder buttons, human handover, files, identity, consent,
    # /menu, the flow router, the LLM - because its whole job is to throw away the
    # state those branches read. Typed text only (a file's caption is not a command:
    # its bytes are already in the bucket and need their row). The inbound itself is
    # never stored: it is deleted with the rest by never being written.
    if (
        attachment is None
        and is_debug_reset_command(stored_body)
        and debug_reset_allowed(tenant.id)
    ):
        conversation = await _get_or_create_conversation(session, tenant, patient)
        counts = await reset_conversation_for_debug(
            session, conversation=conversation, patient=patient
        )
        logger.warning(
            "debug_conversation_reset",
            tenant_id=str(tenant.id),
            conversation_id=str(conversation.id),
            patient_id=str(patient.id),
            channel=channel,
            **counts,
        )
        return debug_reset_reply(
            tenant=tenant,
            conversation_id=conversation.id,
            patient_ref=patient_ref,
            channel=channel,
            region=await load_clinic_region(session, tenant),
        )

    conversation = await _get_or_create_conversation(session, tenant, patient)
    policy = policy_for(channel)
    redacted_body = scrub_address_text(stored_body) if policy.has_inline_identity else stored_body

    # Retain the actual text only for the deterministic address capture steps.
    payer_answer = payer_data.should_redact_inbound(
        conversation.flow_state, conversation.flow_step, stored_body
    )
    if redacted_body != stored_body and not (
        conversation.flow_state == FlowState.AWAITING_EMAIL or payer_answer
    ):
        body = redacted_body

    # Whatever is TYPED in answer to "qual é o seu e-mail?" is private, accepted or refused
    # (TASK-111): a badly typed address ("joao@gmailcom") is not recognised by any filter, so
    # the STATE decides, never the shape. Read before the identity gate moves it. `body` keeps
    # the real text for this turn's `parse_email`. A tap, and the Sim / Não that answers the
    # "quer continuar?" offer, are not an address.
    email_answer = (
        policy.has_inline_identity
        and interactive_reply_id is None
        and attachment is None
        and bool(stored_body)
        and (
            conversation.flow_state == FlowState.AWAITING_EMAIL
            or (
                conversation.reactivation_origin == FlowState.AWAITING_EMAIL.value
                and classify_yes_no(body, tenant) == "other"
            )
        )
    )

    # Never turn an address into a display name or include it in a prompt.
    if not patient.name and not (email_answer or payer_answer):
        extracted = extract_patient_name(redacted_body if redacted_body != stored_body else body)
        if extracted:
            patient.name = extracted
            logger.info("worker_patient_name_captured", patient_id=str(patient.id))

    # First contact = no prior message on this conversation. Counted
    # BEFORE the inbound below is added so a brand-new conversation
    # reads as 0. Drives the verbatim greeting (see below).
    prior_messages = await _conversation_message_count(session, conversation.id)
    is_first_contact = prior_messages == 0

    # Timestamp of the last activity BEFORE this inbound, used to
    # measure the silence gap for the returning-patient offer.
    last_activity_at = await session.scalar(
        select(func.max(Message.created_at)).where(Message.conversation_id == conversation.id)
    )

    # TASK-112: "sim" / "não" TYPED right after the revisão question is the same answer as its
    # button: recorded with the button's id (that row is what stops the question) and handled as
    # the action. Never while a person is answering, nor for a tap the Portal refused.
    if (
        interactive_reply_id is None
        and action_button is None
        and attachment is None
        and not attachment_lost
        and not tap_rejected
        and HandoverManager(session).is_bot_active(conversation)
    ):
        typed_id = await typed_answer_id(session, tenant, conversation.id, stored_body)
        if typed_id is not None:
            interactive_reply_id = typed_id
            action_button = decode_action_id(typed_id)

    # An OTP is an authentication secret, not conversation content. Keep the
    # real value only in this turn's in-memory routing variable; the staff
    # console, the patient transcript and the AI history receive a fixed mask
    # (services/answer_masks.py). This check is deliberately state- and
    # channel-bound so an ordinary six-digit message elsewhere keeps its
    # original meaning and display.
    persisted_body = redacted_body
    if email_answer:
        persisted_body = EMAIL_ANSWER_MASK
    elif (
        policy.redacts_email_code
        and conversation.flow_state == FlowState.AWAITING_EMAIL_CODE
        and parse_code(body) is not None
    ):
        persisted_body = CODE_MASK
    elif payer_answer:
        # Decision D7: the answer to "qual é o CPF / e-mail?" (typed, a transcribed voice
        # note, a repeat of it) is personal data that must never become a `messages` row, so the
        # staff console, the patient transcript and the LLM history never hold it. The value
        # travels ONLY in this turn's in-memory routing variable (`body`), exactly like the code.
        persisted_body = payer_data.REDACTED_BODY

    session.add(
        Message(
            id=inbound_message_id,
            conversation_id=conversation.id,
            direction=MessageDirection.INBOUND,
            sender=MessageSender.PATIENT,
            wam_id=inbound_wam_id,
            # The title alone, never the payload - see `stored_body` above.
            body=persisted_body,
            interactive_reply_id=interactive_reply_id,
            attachment=attachment,
            # Brain-Message: reaching this row IS delivery to the clinic - same
            # INSERT, same now() as `created_at` (services/message_status.py).
            # WhatsApp inbound keeps NULL: its receipt is the patient's, not ours.
            delivered_at=func.now() if policy.stamps_delivery_on_inbound else None,
        )
    )

    # Reminder action-button tap: short-circuit BEFORE the
    # handover/flow/LLM gates below (see this function's
    # docstring) - `_handle_action_button` does its own
    # tenant-scoped appointment lookup and reply. The
    # allowlist guard above already covers this path too: it
    # returns before `action_button` is ever attached to a
    # `_ReplyContext`, so a non-allowlisted wa_id never reaches
    # `_handle_action_button` (dispatched from `_send_bot_reply`,
    # which only runs when `_persist_inbound_message` returns
    # non-None).
    if action_button is not None:
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            action_button=action_button,
        )

    handover = HandoverManager(session)
    if not handover.is_bot_active(conversation):
        # Human secretary is handling it - record only, stay quiet.
        logger.info(
            "worker_bot_paused_human_active",
            conversation_id=str(conversation.id),
        )
        return None

    # A FILE (Brain-Message only): transport, not analysis. The row above already
    # carries it; the bot's whole answer is a fixed receipt, and nothing below -
    # identity steps, the LGPD gate, /menu, the flow router, the LLM - sees the turn.
    # After the handover check (a human who took over answers the file themselves)
    # and BEFORE the identity gate, whose AWAITING_EMAIL_CODE branch would read the
    # placeholder as a wrong code and drop the state. `flow_state` is left as it was,
    # so the patient's next typed message continues whatever the file interrupted.
    # Consent was checked by the API before the bytes were stored.
    if attachment is not None or attachment_lost:
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            tenant_id=tenant.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            attachment_received=attachment is not None,
            attachment_lost=attachment is None,
        )

    # TASK-107 S7 (H-17): on the Portal, a tap the validation REFUSED (the card is old, out of the
    # window of the last cards) is not a typed message, and with a Pix still open nothing it says
    # may run - not even through the commands below (`/menu` voids the waiting charge, "Voltar" is
    # a menu command). It is answered with the notice and the CURRENT card of the open charge.
    if policy.refuses_stale_pix_taps and tap_rejected:
        open_charges = await deposit_wait.open_deposits(session, conversation)
        if open_charges or conversation.flow_state == FlowState.AWAITING_DEPOSIT:
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                tenant_id=tenant.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                deposit_wait_action="stale_card",
                deposit_wait_id=open_charges[0].id if open_charges else None,
            )

    # `/menu` (and /reset, /recomeçar, /inicio): a NON-DESTRUCTIVE
    # request to go back to the main menu (PROMPT_FIX_18). Nothing
    # is deleted: the patient row, their history, appointments,
    # consent events, Pix deposits and Google Calendar events are
    # all untouched. Only the transient flow fields move, and
    # `_apply_flow_result` (reached via `_handle_show_main_menu`)
    # does that write.
    #
    # Placed HERE deliberately:
    #   * AFTER the handover check, so an active human is NOT
    #     silently pre-empted - while a human owns the
    #     conversation, `/menu` is recorded like any other message
    #     and IGNORED by the bot (the return above already
    #     happened). It is never a way to take the bot back.
    #   * BEFORE the greeting / reactivation branches, so it is
    #     idempotent: two deliveries of `/menu` produce the same
    #     menu, never a greeting on one and a menu on the other.
    # The pending reactivation gate, if any, is consumed here too -
    # an explicit "take me to the menu" answers the "quer
    # continuar?" question by superseding it.
    # --- The name question (BOTH channels) ---------------------
    # ABOVE the Brain-Message identity gate and the LGPD gate: the
    # owner's order is greeting -> [e-mail ->] name -> LGPD, so a
    # patient being asked their name must never be handed the consent
    # re-prompt instead. Below handover and the action buttons for the
    # same reasons the LGPD gate is.
    #
    # Channel-neutral on purpose. The state is only ever ENTERED by a
    # channel-aware decision (`_asks_name_at_first_contact` on WhatsApp,
    # the "e-mail is new" branch of the claim on Brain-Message), and
    # reading the answer is identical on both. Nothing in this block
    # knows about e-mail — WhatsApp never gets an e-mail step.
    #
    # The answer is written to `Patient.name` and ONLY there: that is
    # the field `services/pii_pseudonymization.py::load_pseudonymizer`
    # registers as PACIENTE before any LLM turn (services/patient_name.py).
    if conversation.reactivation_origin == FlowState.AWAITING_NAME.value:
        # The Sim/Não the silence floor below offered. Same shape as the
        # e-mail step's own gate in the Brain-Message block.
        answer = classify_yes_no(body, tenant)
        if answer in ("yes", "no"):
            conversation.reactivation_origin = None
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                tenant_id=tenant.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                reactivation=_ReactivationDirective(
                    kind="resume" if answer == "yes" else "reset",
                    origin=FlowState.AWAITING_NAME.value,
                ),
            )
        # Anything else consumes the offer — never re-arms it. The natural
        # reply to "quer continuar?" after a name question is the NAME, so a
        # parseable one is taken and the opening moves on; anything else falls
        # through to the consent gate below. The name is a courtesy: the offer
        # must not become a loop whose only exit is a button (the invariant in
        # the `conversation-flow-state` skill).
        conversation.reactivation_origin = None
        late_name = parse_patient_name(body, not_names=_menu_vocabulary(tenant))
        if late_name is not None:
            patient.name = late_name
            logger.info(
                "worker_patient_name_answered",
                patient_id=str(patient.id),
                channel=channel,
            )
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                tenant_id=tenant.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                name_captured=True,
            )

    if conversation.flow_state == FlowState.AWAITING_NAME:
        # "📩 Mudar e-mail" on the Portal's name question: the visitor typed the
        # wrong address. Checked before the answer is read as a name; only the
        # id this module offered counts (revalidated upstream), never the label.
        if (
            policy.has_inline_identity
            and identity_action_or_none(interactive_reply_id) == IDENTITY_CHANGE_EMAIL_ACTION
        ):
            conversation.flow_state = FlowState.AWAITING_EMAIL
            conversation.flow_step = None
            logger.info(
                "patient_name_email_change_tapped",
                conversation_id=str(conversation.id),
                tenant_id=str(tenant.id),
            )
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                tenant_id=tenant.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                identity_action=IDENTITY_CHANGE_EMAIL_ACTION,
            )
        # The time-based floor first, as everywhere else: a patient who went
        # silent on the question an hour ago is not answering it now.
        if _expire_stale_pending_identity_state(conversation, tenant, last_activity_at):
            conversation.flow_step = None
            logger.info(
                "conversation_name_request_expired",
                conversation_id=str(conversation.id),
                tenant_id=str(tenant.id),
                channel=channel,
                ttl_minutes=pending_identity_ttl_minutes(tenant),
            )
            return _pending_identity_reactivation_offer(
                conversation,
                tenant,
                patient_ref,
                body,
                FlowState.AWAITING_NAME,
                channel=channel,
                pre_consent=not patient.lgpd_accepted,
            )
        # A direct answer first; a self-introduction inside a longer sentence
        # ("meu nome é Ana, tudo bem?") second, through the same extractor the
        # opportunistic capture above uses.
        name = parse_patient_name(body, not_names=_menu_vocabulary(tenant)) or extract_patient_name(
            body
        )
        if name is None and conversation.flow_step != NAME_REASKED_STEP:
            conversation.flow_step = NAME_REASKED_STEP
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                tenant_id=tenant.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                name_invalid=True,
            )
        # Leaving the state, with or without a name. A SECOND unreadable
        # answer moves on rather than asking a third time: the name is a
        # courtesy, consent is the obligation, and a state whose only exit
        # is the patient producing a string we like is the stuck shape the
        # `conversation-flow-state` skill forbids.
        conversation.flow_state = FlowState.IDLE
        conversation.flow_step = None
        if name is not None:
            # Overwrites on purpose: on WhatsApp this replaces the Meta
            # profile name the row was created with (owner, 2026-09-20: the
            # profile name is not trusted; the typed answer is).
            patient.name = name
            logger.info(
                "worker_patient_name_answered",
                patient_id=str(patient.id),
                channel=channel,
            )
        else:
            logger.info(
                "worker_patient_name_skipped",
                patient_id=str(patient.id),
                channel=channel,
            )
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            tenant_id=tenant.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            name_captured=True,
        )

    # "✏️ Mudar nome" on the LGPD notice (BOTH channels): ask the name again.
    # Before the identity gate and the consent gate, so the tap is never read as
    # a consent reminder. Offered only while consent is owed; a stale tap after
    # consent is honoured only from a resting state, so it never cuts a
    # booking in progress.
    if _is_name_change_request(body, interactive_reply_id) and (
        not patient.lgpd_accepted or conversation.flow_state in (FlowState.IDLE, FlowState.MENU)
    ):
        conversation.flow_step = None
        conversation.reactivation_origin = None
        logger.info(
            "patient_name_change_tapped",
            conversation_id=str(conversation.id),
            tenant_id=str(tenant.id),
            channel=channel,
        )
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            tenant_id=tenant.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            name_change_requested=True,
        )

    # --- Brain-Message inline identity gate --------------------
    # ABOVE the LGPD gate, which is the entire point: the owner
    # fixed the order as greeting -> e-mail -> LGPD, so a visitor
    # who still owes an address must never be handed the consent
    # notice first. Below handover and the action buttons for the
    # same reasons the LGPD gate is (see its comment) — a human who
    # picked up the conversation is never pre-empted by an
    # identity step.
    #
    # WhatsApp CANNOT reach any of this: the whole block sits
    # inside a channel check, and on WhatsApp the phone number is
    # already the identity. That is the non-regression this
    # feature turns on, so it is expressed as ONE guard at the top
    # rather than as a condition repeated on each branch.
    if policy.has_inline_identity:
        gate = await run_identity_gate(
            session=session,
            tenant=tenant,
            patient=patient,
            patient_ref=patient_ref,
            channel=channel,
            conversation=conversation,
            body=body,
            interactive_reply_id=interactive_reply_id,
            last_activity_at=last_activity_at,
        )
        if gate is not NO_DECISION:
            return gate

    # --- LGPD consent gate -------------------------------------
    # Sits ABOVE `/menu`, the greeting and normal dispatch, and
    # BELOW human handover and reminder action buttons. That
    # position is the whole design:
    #
    #   * below handover, so a human secretary who picks up the
    #     conversation is never blocked by a bot-owned gate;
    #   * below action buttons, so a patient can still cancel or
    #     confirm an EXISTING appointment (honouring a booking they
    #     already made is not new processing to consent to);
    #   * above everything else, so nothing serves a patient whose
    #     legal basis has not been established.
    #
    # Mirrors PreCheck, which parks the session in `LGPD_PENDING`
    # and answers anything but an acceptance with "Reenviar LGPD"
    # (see the `wf_condutor_generico_universal` n8n workflow).
    #
    # It is a gate on a FACT about the subject (`lgpd_accepted`, TASK-072),
    # NOT a `FlowState`. That distinction matters: a non-IDLE flow
    # state whose only exit is the patient tapping a button is the
    # shape that permanently parked conversations before (see
    # `_expire_stale_llm_state`). A fact carries no such risk —
    # `flow_state` is untouched here, so whatever the conversation
    # was doing resumes intact the moment consent lands.
    if _is_consent_acceptance(body):
        # Idempotent, like the `/menu` branch below: a second
        # delivery (or a tap on the old button further up the
        # thread) re-sends the same menu and writes nothing new.
        if not patient.lgpd_accepted:
            patient.lgpd_accepted_at = datetime.now(UTC)
            patient.lgpd_accepted = True
            # The Patient column is the operational flag; this row
            # is the immutable audit record. Different lifetimes on
            # purpose - see models/patient.py.
            session.add(
                ConsentEvent(
                    tenant_id=tenant.id,
                    wa_id=patient_ref,
                    kind=CONSENT_EVENT_KIND,
                    legal_basis=(
                        "consentimento (art. 7º, I) — aceite explícito dos "
                        "Termos de Uso e Política de Privacidade " + policy.consent_scope
                    ),
                )
            )
            logger.info(
                "conversation_terms_accepted",
                conversation_id=str(conversation.id),
                tenant_id=str(tenant.id),
            )
        # The reply below IS the service menu, so an idle conversation is now
        # AT the menu - exactly as `/menu` and the opening leave it. Left IDLE,
        # the patient's first free-text request ("quero marcar com o Dr. X")
        # only re-presented the menu instead of reaching the LLM (live,
        # 2026-10-05). A conversation that was doing something else is still
        # left untouched, per the paragraph above.
        idle = conversation.flow_state in (None, FlowState.IDLE)
        if idle:
            conversation.flow_state = FlowState.MENU
        # The FIRST message of the conversation to carry buttons.
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            tenant_id=tenant.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            greeting_override=CONSENT_ACCEPTED_MESSAGE,
            greeting_buttons=_greeting_buttons_for(tenant, CONSENT_ACCEPTED_MESSAGE),
            consent_accepted=True,
            consent_opens_context=idle,
        )

    if not patient.lgpd_accepted:
        if is_first_contact:
            # The state is NOT moved here: `_send_bot_reply` writes
            # AWAITING_NAME only once it is about to ask (past the entitlement
            # gate), exactly as the Portal's e-mail step does. A turn that
            # sends nothing must not leave the next message read as a name.
            ask_name = _asks_name_at_first_contact(channel, patient, is_returning_patient)
            return _first_contact_reply(
                tenant=tenant,
                conversation_id=conversation.id,
                patient_ref=patient_ref,
                channel=channel,
                inbound_body=body or "",
                ask_name=ask_name,
                sole_professional=await _load_sole_professional(session, tenant.id),
                region=await load_clinic_region(session, tenant),
            )
        # Already asked, still not accepted: re-prompt, with the
        # button attached so the way forward is one tap from the
        # newest message rather than a scroll back up the thread.
        logger.info(
            "conversation_consent_pending",
            conversation_id=str(conversation.id),
            tenant_id=str(tenant.id),
        )
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            tenant_id=tenant.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            send_consent_reminder=True,
            # A timed-out e-mail reactivation can leave this local row before
            # consent while brain-api still owns the authoritative visit
            # state. Re-probe on Brain-Message so "Não" pauses the flow without
            # ever becoming a hidden way to skip the required e-mail step.
            probe_pending_identity=policy.has_inline_identity,
        )

    if is_menu_command(body):
        conversation.reactivation_origin = None
        logger.info(
            "conversation_menu_requested",
            conversation_id=str(conversation.id),
            tenant_id=str(tenant.id),
            source="command",
        )
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            tenant_id=tenant.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            menu_requested=True,
            # Typed only: the "Voltar" buttons inside the manage/edit cards arrive as a tap.
            menu_back_greeting=is_back_command(body) and interactive_reply_id is None,
        )

    # A provider needs a payer field (decision D7) and the patient was asked for it: this message
    # is the answer. The whole turn belongs to the question (never the router, never the LLM) and
    # every way out is time-bounded and independent of the patient (skill conversation-flow-state):
    # a valid answer, the opt-out, the third invalid answer, and this lazy exit for a silence past
    # the window (no hold or charge exists here, so no cron).
    if conversation.flow_state == FlowState.AWAITING_PAYER_DATA:
        info = payer_data.parse_step(conversation.flow_step)
        if info is None:
            # A state whose step is unreadable (a row edited by hand): leave it, never guess.
            info = payer_data.StepInfo("before", "document", 0)
            reading = payer_data.Reading("expired")
        else:
            reading = payer_data.read_turn(
                info.kind,
                body,
                attempts_so_far=info.attempts,
                last_activity_at=last_activity_at,
            )
        logger.info(
            "conversation_payer_data_turn",
            conversation_id=str(conversation.id),
            tenant_id=str(tenant.id),
            kind=info.kind,
            timing=info.timing,
            outcome=reading.kind,
            attempts=reading.attempts,
        )
        turn = {
            "channel": channel,
            "conversation_id": conversation.id,
            "patient_ref": patient_ref,
            "payer_data_kind": info.kind,
            "payer_data_timing": info.timing,
            "payer_data_attempts": reading.attempts,
        }
        if reading.kind == "captured" and info.timing == "before":
            # The value was the missing piece of the "Confirmar" the patient already gave: put the
            # conversation back on that step and let the router take the turn as that tap.
            conversation.flow_state = FlowState.SERVICE_CATALOG
            conversation.flow_step = STEP_AWAITING_CONFIRMATION
            return _ReplyContext(
                inbound_body=LABEL_CONFIRM, payer_data_answer=reading.value, **turn
            )
        if reading.kind == "captured":
            # `after`: the consultation already stands; the answer resumes its Pix (the worker
            # stores the value, then `_resume_after_deposit`).
            conversation.flow_state = FlowState.IDLE
            conversation.flow_step = None
            return _ReplyContext(
                inbound_body="",
                payer_data_answer=reading.value,
                payer_data_action="captured_after",
                **turn,
            )
        if reading.kind == "invalid":
            conversation.flow_step = payer_data.step_for(info.timing, info.kind, reading.attempts)
        elif reading.kind == "expired" and info.timing == "before":
            deposit_wait.park_on_retry(conversation)
        else:  # "optout" / "exhausted" / "expired" in `after`: nothing else is asked or charged
            conversation.flow_state = FlowState.IDLE
            conversation.flow_step = None
            conversation.flow_selected_day = None
            conversation.flow_selected_slot = None
            # TASK-083: the unit belongs to the refused booking (the Sim / Não card does not
            # need it), so a later booking is asked for it again.
            conversation.flow_selected_unit_id = None
            if info.timing == "after":
                conversation.flow_selected_type = None
                conversation.flow_selected_professional_id = None
                conversation.flow_selected_insurance = None
                conversation.flow_insurance_auto = None
                conversation.flow_attendee_name = None
            # `before` optout / exhausted: the service, doctor, convênio and attendee stay for the
            # Sim / Não card (`deposit_turn._handle_payer_data`), so an accepted offer alerts the
            # right doctor; the refused time is dropped.
        return _ReplyContext(inbound_body="", payer_data_action=reading.kind, **turn)

    # `before` timing: the slot is HELD and a Pix is open. The whole turn belongs to the wait
    # (never the router, never the LLM: free text must not cost the patient a slot they are
    # paying for). Below `/menu` on purpose - `/menu` voids the charge first
    # (`_void_waiting_deposit`) - and below the identity/consent gates, which a patient who got
    # this far has long passed. Every path OUT of the state is time-bounded and independent of
    # the patient (skill conversation-flow-state): the payment, the expiry job, and this lazy
    # exit for an inbound that arrives after the window but before the cron.
    if conversation.flow_state == FlowState.AWAITING_DEPOSIT:
        current = await deposit_wait.current_deposit(session, conversation)
        verdict = deposit_wait.wait_verdict(current)
        # TASK-107 S5 (H-10): a tap on a Portal card names the charge the card is about. It acts
        # on THAT charge only, and only while it is this conversation's and still open; an old,
        # generic id acts on the open charge only when there is exactly one.
        _, tapped_id = deposit_wait.split_tap_id(interactive_reply_id)
        tap_kind = deposit_wait.classify_tap(interactive_reply_id, None)
        if tapped_id is not None:
            tapped = await deposit_wait.tapped_deposit(session, conversation, tapped_id)
            tapped_verdict = deposit_wait.wait_verdict(tapped) if tapped is not None else "over"
            if tapped_verdict == "waiting":
                current, verdict = tapped, "waiting"
            elif tapped_verdict == "over" and verdict == "waiting":
                # The card is dead but ANOTHER charge of the conversation is open: touch nothing.
                return _ReplyContext(
                    channel=channel,
                    conversation_id=conversation.id,
                    tenant_id=tenant.id,
                    patient_ref=patient_ref,
                    inbound_body=body or "",
                    deposit_wait_action="stale_card",
                    deposit_wait_id=current.id,
                )
            elif tapped_verdict == "paid":
                current, verdict = tapped, "paid"
        elif (
            policy.refuses_stale_pix_taps
            and verdict == "waiting"
            and (tap_rejected or (tap_kind != "other" and interactive_reply_id is not None))
        ):
            # TASK-107 S6 (H-14), Portal only: a tap that does not name its charge - a card sent
            # before the buttons carried one (a valid generic id) or a tap the validation refused
            # (the card is out of the window) - executes NOTHING: its title is never read as a
            # command. The patient is told and gets a new card of the open charge.
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                tenant_id=tenant.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                deposit_wait_action="stale_card",
                deposit_wait_id=current.id,
            )
        if verdict == "waiting":
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                tenant_id=tenant.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                deposit_wait_action=deposit_wait.classify_tap(interactive_reply_id, body),
                deposit_wait_id=current.id if current is not None else None,
            )
        if verdict == "paid":
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                tenant_id=tenant.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                deposit_wait_action="paid_pending",
            )
        deposit_wait.park_on_retry(conversation)
        logger.info(
            "conversation_deposit_wait_expired_lazily",
            conversation_id=str(conversation.id),
            tenant_id=str(tenant.id),
        )
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            tenant_id=tenant.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            deposit_wait_action="expired",
            deposit_wait_id=current.id if current is not None else None,
        )

    # Greeting-button tap this tenant can't fulfil deterministically:
    # flows are disabled for them, so route() would otherwise
    # delegate straight to the LLM (see flow_router.route()'s
    # top-of-function flows_enabled gate). A flows-ENABLED tenant's
    # tap is NOT special-cased here - it falls through to the
    # normal dispatch below, which route() already handles
    # deterministically (LABEL_BOOK/LABEL_MANAGE_APPOINTMENT/
    # LABEL_RESCHEDULE/LABEL_CANCEL_APPT, or a graceful "here's
    # the menu again" for a stale/legacy label route() doesn't
    # recognize). "Outro" is exempt for BOTH cohorts: it IS the
    # deliberate LLM hand-off, and for a flows-disabled tenant the
    # normal path below already goes straight to the LLM - exactly
    # what the button promises - so short-circuiting it to a
    # "contact us" degrade would break the one button that works
    # fine for them.
    if (
        greeting_button is not None
        and greeting_button != _GREETING_LLM_ESCAPE_SUFFIX
        and not flows_enabled(tenant)
    ):
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            greeting_button_unavailable=greeting_button,
        )

    # A pending "quer continuar?" answer takes precedence over any
    # greeting/offer: resume where they were, or reset to the menu.
    if conversation.reactivation_origin is not None:
        origin = conversation.reactivation_origin
        conversation.reactivation_origin = None  # consume the gate
        answer = classify_yes_no(body, tenant)
        if answer == "no":
            conversation.flow_state = FlowState.IDLE
            conversation.flow_step = None
            conversation.flow_selected_type = None
            conversation.flow_selected_day = None
            conversation.flow_selected_slot = None
            conversation.flow_selected_professional_id = None
            conversation.flow_selected_insurance = None
            conversation.flow_insurance_auto = None
            conversation.flow_managing_appointment_id = None
            conversation.flow_attendee_name = None
            conversation.flow_draft = None
            conversation.flow_replaces_appointment_id = None
            conversation.flow_edit_draft = None
            conversation.flow_selected_unit_id = None
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                reactivation=_ReactivationDirective(kind="reset", origin=origin),
            )
        if answer == "yes":
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                reactivation=_ReactivationDirective(kind="resume", origin=origin),
            )
        # "other": gate consumed; fall through to normal dispatch so
        # their message is routed against the preserved flow state.

    # On first contact, reply with a verbatim greeting (one message,
    # no LLM): the returning greeting (with {{name}}) for a known
    # patient, else the first-contact greeting. Tenants without a
    # greeting fall through to the improvised LLM opener.
    greeting_override = _select_greeting(
        tenant,
        patient,
        is_first_contact,
        is_returning_patient,
        await _load_sole_professional(session, tenant.id) if is_first_contact else None,
        await load_clinic_region(session, tenant) if is_first_contact else None,
    )

    # Context-aware opening (indexed reads, worker-side only): adapt
    # the verbatim greeting to the patient's real appointment state.
    # Same gate as the greeting itself — the conversation-opening
    # message only. patient_id is always resolved here today (the
    # Patient row is created/flushed above); the resolver's None
    # guard is the safe degrade for any future call site.
    # `opening_context` also feeds `_greeting_buttons_for` below
    # (HAS_UPCOMING(_SOON) swaps the manage-action trio in for the
    # menu) - it stays None when there is no greeting to adapt.
    opening_context = None
    if greeting_override is not None:
        opening_context = await resolve_patient_opening_state(session, tenant.id, patient.id)
        # HAS_UPCOMING(_SOON) needs a bit more than the resolver's
        # own indexed reads: the referenced professionals' display
        # names and the nearest appointment's catalog entry (for
        # price/description/orientações). Loaded here, in the same
        # open session, so `_adapt_greeting_to_state` itself stays
        # a pure composition function with no DB access of its own.
        upcoming_data = None
        if opening_context is not None and opening_context.state in (
            PatientOpeningState.HAS_UPCOMING_SOON,
            PatientOpeningState.HAS_UPCOMING,
        ):
            upcoming_data = await _load_upcoming_greeting_data(
                session, tenant, opening_context.future_appointments
            )
        greeting_override = _adapt_greeting_to_state(
            greeting_override, opening_context, tenant, upcoming_data
        )

    # Universal floor on how long full LLM mode may last (see
    # `_expire_stale_llm_state`). Runs BEFORE the offer below, and
    # THAT ORDER IS LOAD-BEARING: the state must already be dropped
    # when "quer continuar?" goes out, so a patient who simply never
    # answers it still leaves LLM mode. Ask first and the prompt
    # becomes the only time-based exit again - the exact hole this
    # floor was added to close, just with a question instead of
    # silence. The pre-expiry state is captured first so the offer
    # can still arm the right resume origin, and "Sim" puts it back
    # (see the reactivation directive in `_send_bot_reply`). Still
    # after the pending-answer gate, so a resume in progress is
    # never wiped.
    resumable_origin = conversation.flow_state
    if _expire_stale_llm_state(conversation, tenant, last_activity_at):
        logger.info(
            "conversation_llm_state_expired",
            conversation_id=str(conversation.id),
            tenant_id=str(tenant.id),
            ttl_minutes=llm_state_ttl_minutes(tenant),
        )
    if _expire_stale_attendee_step(conversation, tenant, last_activity_at):
        logger.info(
            "conversation_attendee_step_expired",
            conversation_id=str(conversation.id),
            tenant_id=str(tenant.id),
            ttl_minutes=llm_state_ttl_minutes(tenant),
        )
    if _expire_stale_edit_state(conversation, tenant, last_activity_at):
        logger.info(
            "conversation_edit_state_expired",
            conversation_id=str(conversation.id),
            tenant_id=str(tenant.id),
            ttl_minutes=llm_state_ttl_minutes(tenant),
        )

    # --- TASK-032 R3: the appointment reminder as the chat's first message ----
    # After the consent gate, /menu, the pending "quer continuar?" answer and
    # the two silence floors above (so a stale LLM/attendee state is already
    # dropped), and INSTEAD of the returning-patient offer below: a patient with
    # a live future appointment who writes after the reactivation gap sees that
    # appointment's reminder card first (spec §4.3). The patient's message is
    # still answered right after it (`_send_bot_reply_inner`). Owner 2026-10-27:
    # whatever the clinic's reminder switch, until the patient confirmed on a
    # card (`entry_card_retired`; then the greeting below).
    entry_appointment = None
    if (
        greeting_override is not None
        and opening_context is not None
        and opening_context.future_appointments
        and opening_context.state
        in (
            PatientOpeningState.HAS_UPCOMING_SOON,
            PatientOpeningState.HAS_UPCOMING,
        )
    ):
        entry_appointment = await session.get(
            Appointment, UUID(opening_context.future_appointments[0]["id"])
        )
    if (
        entry_appointment is not None
        and entry_appointment.tenant_id == tenant.id
        and not entry_card_retired(entry_appointment)
    ):
        # The known patient's first greeting uses the same reminder as a later
        # quiet return. Consent/identity/handover gates have already run above.
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            tenant_id=tenant.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            reminder_opening_appointment_id=entry_appointment.id,
            reminder_opening_first_contact=True,
        )
    if greeting_override is None:
        opening = await decide_reminder_opening(
            session,
            tenant=tenant,
            patient_id=patient.id,
            last_activity_at=last_activity_at,
            now=datetime.now(UTC),
        )
        if opening.reason == OPEN and opening.appointment_id is not None:
            logger.info(
                "reminder_opening_chosen",
                conversation_id=str(conversation.id),
                tenant_id=str(tenant.id),
                appointment_id=str(opening.appointment_id),
            )
            return _ReplyContext(
                channel=channel,
                conversation_id=conversation.id,
                tenant_id=tenant.id,
                patient_ref=patient_ref,
                inbound_body=body or "",
                reminder_opening_appointment_id=opening.appointment_id,
            )
        if opening.reason != SKIP_NO_PATIENT:
            logger.info(
                "reminder_opening_skipped",
                reason=opening.reason,
                conversation_id=str(conversation.id),
                tenant_id=str(tenant.id),
            )

    # --- TASK-112: the revisão question as the chat's first message -----------
    # Same two moments as the reminder card above, which comes first: the known patient's first
    # greeting, or a message after the silence gap. The message itself is still answered.
    revision_visit_id = await opening_visit_id(
        session,
        tenant,
        conversation,
        last_activity_at=last_activity_at,
        first_greeting=greeting_override is not None,
    )
    if revision_visit_id is not None:
        logger.info(
            "revision_opening_chosen",
            conversation_id=str(conversation.id),
            tenant_id=str(tenant.id),
            appointment_id=str(revision_visit_id),
        )
        return _ReplyContext(
            channel=channel,
            conversation_id=conversation.id,
            tenant_id=tenant.id,
            patient_ref=patient_ref,
            inbound_body=body or "",
            revision_opening_appointment_id=revision_visit_id,
        )

    # Returning after a silence gap (and not already greeting on
    # first contact): offer to resume the prior workflow, or
    # re-greet. NO LONGER gated on `reactivation_enabled` - the
    # resume prompt has a product default text, so it works for
    # every tenant, while `reactivation_prompt_enabled` still
    # honours an explicit `initial_flows.reactivation.enabled`
    # of false.
    if greeting_override is None and is_returning_patient and reactivation_prompt_enabled(tenant):
        offer = _reactivation_offer(
            conversation,
            tenant,
            patient,
            patient_ref,
            body,
            last_activity_at,
            resumable_origin,
            channel=channel,
        )
        if offer is not None:
            return offer

    greeting_buttons = _greeting_buttons_for(tenant, greeting_override, opening_context)

    # No `send_consent_notice` here: the gate above returns for
    # every subject with a NULL `lgpd_accepted_at`, so anything
    # reaching this far has already accepted. The greeting keeps
    # its buttons on this path, which is why the interactive-body
    # budget (services/greeting_template.py) still governs it.
    return _ReplyContext(
        channel=channel,
        conversation_id=conversation.id,
        patient_ref=patient_ref,
        inbound_body=body or "",
        greeting_override=greeting_override,
        greeting_buttons=greeting_buttons,
    )
