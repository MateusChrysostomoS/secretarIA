"""identity - split out of workers/tasks.py (TASK-023)."""

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select, update

from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import (
    ConsentEvent,
    Conversation,
    FlowState,
    Message,
    Patient,
    Tenant,
)
from secretaria.services.booking_hold import (
    HeldSlot,
    appointment_stands_in,
    live_hold_in,
    refresh_code_hold,
)
from secretaria.services.patient_name import (
    NAME_REQUEST_AFTER_EMAIL_MESSAGE,
    NAME_REQUEST_MESSAGE,
)
from secretaria.services.pending_identity import (
    ACCOUNT_CODE_GIVE_UP_MESSAGE,
    CODE_ACCEPTED_MESSAGE,
    CODE_LATER_MESSAGE,
    CODE_NOTICE_BUTTONS,
    EMAIL_CHANGED_CODE_LATER_MESSAGE,
    EMAIL_REQUEST_MESSAGE,
    EXISTING_ACCOUNT_CODE_BUTTONS,
    IDENTITY_BACK_ACTION,
    IDENTITY_CHANGE_EMAIL_ACTION,
    IDENTITY_MISSING_CODE_ACTION,
    IDENTITY_RESEND_ACTION,
    ClaimResult,
    IdentityState,
    RequestCodeOutcome,
    RequestCodeResult,
    booking_gate_body,
    cancel_pending_code,
    code_give_up_message,
    code_notice_body,
    existing_account_code_body,
    probe_identity,
    request_code,
    unbooked_code_notice_body,
)
from secretaria.services.portal_otp import (
    OtpAction,
    OtpConversation,
    help_body,
)
from secretaria.workers.shared.booking_hold import (
    _hold_when,
)
from secretaria.workers.shared.channel_policy import policy_for
from secretaria.workers.shared.context import (
    _ReplyContext,
)
from secretaria.workers.shared.dispatch import (
    _send_buttons_reply,
    _send_consent_notice,
    _send_name_question,
    _send_plain_reply,
)
from secretaria.workers.shared.opening import (
    _send_context_opening,
)
from secretaria.workers.shared.sentinels import (
    _handle_show_main_menu,
)
from secretaria.workers.shared.state_expiry import (
    _write_flow_state,
)

logger = get_logger(__name__)


async def _send_code_notice(
    reply: _ReplyContext,
    *,
    tenant: Tenant,
    waba_token: str | None,
    email_masked: str | None,
    event: str,
    pre_consent: bool = False,
) -> None:
    """Show the right stage's code notice with the same three actions.

    Post-consent wording must reflect whether a booking stands, is on hold
    or can no longer be claimed.
    """
    if pre_consent:
        body = existing_account_code_body(email_masked)
    else:
        stands, held = await _code_wait_booking(reply.conversation_id)
        if stands:
            body = code_notice_body(email_masked)
        elif held is not None:
            body = booking_gate_body(email_masked, when=_hold_when(held, tenant))
        else:
            body = unbooked_code_notice_body(email_masked)
    await _send_buttons_reply(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=body,
        buttons=list(EXISTING_ACCOUNT_CODE_BUTTONS if pre_consent else CODE_NOTICE_BUTTONS),
        event=event,
    )

async def _code_wait_booking(conversation_id: UUID | None) -> tuple[bool, HeldSlot | None]:
    """What a post-consent code wait confirms: (an appointment stands, the live hold).

    Since the gate the usual answer is "nothing booked, a slot held for ten
    minutes", and after those minutes "nothing at all"; an appointment stands
    only on the paths that still book before the code (`appointment_stands_in`).
    Own short session, like `_conversation_patient_has_name`. A read failure
    answers (False, None): a message must never claim a booking we could not see.
    """
    if conversation_id is None:
        return False, None
    try:
        async with async_session_factory() as session:
            conversation = await session.get(Conversation, conversation_id)
            if conversation is None or conversation.patient_id is None:
                return False, None
            held = await live_hold_in(session, conversation_id)
            stands = await appointment_stands_in(
                session,
                tenant_id=conversation.tenant_id,
                patient_id=conversation.patient_id,
                conversation_id=conversation_id,
            )
            return stands, held
    except Exception as exc:
        logger.warning(
            "code_wait_booking_read_failed",
            error_type=type(exc).__name__,
            conversation_id=str(conversation_id),
        )
        return False, None

async def _code_appointment_stands_in(
    session, conversation: Conversation, patient: Patient, origin: FlowState
) -> bool:
    """`_code_wait_booking`'s appointment half, inside the inbound transaction.

    For the "quer continuar?" offer that `_route_inbound_turn` builds when a
    code wait expires. Only a POST-consent code wait can have a booking behind
    it; every other origin answers False without a query.
    """
    if origin != FlowState.AWAITING_EMAIL_CODE or not patient.lgpd_accepted:
        return False
    return await appointment_stands_in(
        session,
        tenant_id=conversation.tenant_id,
        patient_id=patient.id,
        conversation_id=conversation.id,
    )

async def _email_can_change(reply: _ReplyContext) -> bool:
    """May the name question carry "📩 Mudar e-mail"? Only for an address still to be proved.

    An account that owes the terms (TASK-112) has its address proved already: a new one typed here
    would be refused by brain-api and silently dropped.
    """
    if not policy_for(reply.channel).has_inline_identity or reply.tenant_id is None:
        return False
    return not (await probe_identity(reply.tenant_id, reply.patient_ref)).is_verified


async def _wait_for_a_later_code(
    reply: _ReplyContext,
    *,
    tenant: Tenant | None,
    waba_token: str | None,
    event: str,
    body: str = CODE_LATER_MESSAGE,
) -> None:
    """The per-minute limit, or a mailer hiccup (TASK-130): the address and any chosen slot stay,
    and the same card sends the code in a moment."""
    await _write_flow_state(reply.conversation_id, FlowState.AWAITING_EMAIL_CODE)
    if reply.conversation_id is not None:
        await refresh_code_hold(reply.conversation_id)
    await _send_buttons_reply(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=body,
        buttons=list(CODE_NOTICE_BUTTONS),
        event=event,
    )


async def _continue_after_email_claim(
    reply: _ReplyContext,
    claim: ClaimResult,
    *,
    tenant: Tenant,
    waba_token: str | None,
) -> None:
    """Pick the question that follows an acknowledged e-mail, before consent.

    The e-mail is what tells a new visitor from a known one (owner,
    2026-09-20), so this is the Portal half of the name step's channel
    decision — the WhatsApp half is `_asks_name_at_first_contact`.

      * `account_exists` -> NO name question: the code, straight away, on the
        existing three-button card, naming the inbox with the mask brain-api
        returned on the claim (falling back to the one the code request
        returns — brain-api guarantees they are the same string). The wait
        reuses AWAITING_EMAIL_CODE and `verify_code` as they are; what differs
        is only what a success and a dead end lead to, and that is decided by
        consent (`_finish_account_code_before_consent`), not by a new state.
        If the code could not be mailed there is nothing to wait for: the
        conversation carries on to the LGPD notice, still without asking a
        known person their name.
      * a new address -> AWAITING_NAME and the name question; the LGPD notice
        follows the answer (`name_captured`).
    """
    if claim.account_exists:
        result = RequestCodeResult(RequestCodeOutcome.UNAVAILABLE)
        if reply.tenant_id is not None:
            result = await request_code(reply.tenant_id, reply.patient_ref)
        if result.outcome is RequestCodeOutcome.SENT:
            await _write_flow_state(reply.conversation_id, FlowState.AWAITING_EMAIL_CODE)
            await _send_code_notice(
                reply,
                tenant=tenant,
                waba_token=waba_token,
                email_masked=claim.email_masked or result.email_masked,
                event="existing_account_code_requested",
                pre_consent=True,
            )
            return
        if result.outcome is RequestCodeOutcome.RETRYABLE:
            await _wait_for_a_later_code(
                reply,
                tenant=tenant,
                waba_token=waba_token,
                event="existing_account_code_retryable",
            )
            return
        logger.warning(
            "existing_account_code_unavailable",
            outcome=result.outcome.value,
            conversation_id=str(reply.conversation_id),
            tenant_id=str(reply.tenant_id),
        )
        await _write_flow_state(reply.conversation_id, FlowState.IDLE)
        await _send_consent_notice(reply, tenant=tenant, waba_token=waba_token)
        return

    await _write_flow_state(reply.conversation_id, FlowState.AWAITING_NAME)
    # With "📩 Mudar e-mail": the address was typed a message ago and may be wrong.
    await _send_name_question(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=NAME_REQUEST_AFTER_EMAIL_MESSAGE,
        event="patient_name_requested",
        offer_email_change=True,
    )

async def _continue_after_email_change(
    reply: _ReplyContext,
    claim: ClaimResult,
    *,
    tenant: Tenant,
    waba_token: str | None,
) -> None:
    """A patient who ALREADY consented typed a new address ("📩 Mudar e-mail").

    TASK-072 (owner, 2026-10-29 - the "Ivo" report): straight to the code mailed to the
    NEW address, with the booking in progress intact. Never the LGPD notice again
    (`Patient.lgpd_accepted` is already true), never the name question (consent means it
    was already asked), never the menu. The chosen slot (the code-phase hold row, carrying
    doctor, service, convenio and attendee) gets a fresh lease and the card names it, so a
    correct code books it through `_promote_booking_hold` and its commit-time double check.

    A code that cannot be mailed leaves the wait, exactly as a failed resend does
    (`code_give_up_message`): the patient is never parked on a code that is not coming.
    """
    result = RequestCodeResult(RequestCodeOutcome.UNAVAILABLE)
    if reply.tenant_id is not None:
        result = await request_code(reply.tenant_id, reply.patient_ref)
    if result.outcome is RequestCodeOutcome.SENT:
        await _write_flow_state(reply.conversation_id, FlowState.AWAITING_EMAIL_CODE)
        if reply.conversation_id is not None:
            await refresh_code_hold(reply.conversation_id)
        await _send_code_notice(
            reply,
            tenant=tenant,
            waba_token=waba_token,
            email_masked=result.email_masked or claim.email_masked,
            event="pending_email_changed_code_sent",
        )
        return
    if result.outcome is RequestCodeOutcome.RETRYABLE:
        await _wait_for_a_later_code(
            reply,
            tenant=tenant,
            waba_token=waba_token,
            body=EMAIL_CHANGED_CODE_LATER_MESSAGE,
            event="pending_email_changed_code_retryable",
        )
        return
    logger.warning(
        "pending_email_changed_code_unavailable",
        outcome=result.outcome.value,
        conversation_id=str(reply.conversation_id),
        tenant_id=str(reply.tenant_id),
    )
    await _write_flow_state(reply.conversation_id, FlowState.IDLE)
    stands, _held = await _code_wait_booking(reply.conversation_id)
    await _send_plain_reply(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=code_give_up_message(stands),
        event="pending_email_changed_code_unavailable",
    )


async def _account_code_dead_end(
    reply: _ReplyContext,
    *,
    tenant: Tenant,
    waba_token: str | None,
    event: str,
) -> None:
    """A known-address code that will not happen: carry on to consent.

    The pre-consent twin of `CODE_GIVE_UP_MESSAGE`, which would promise a
    consultation that does not exist. Leaves the wait and sends the LGPD
    notice, so the visitor continues exactly as a new one would.
    """
    await _write_flow_state(reply.conversation_id, FlowState.IDLE)
    await _send_plain_reply(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=ACCOUNT_CODE_GIVE_UP_MESSAGE,
        event=event,
    )
    await _send_consent_notice(reply, tenant=tenant, waba_token=waba_token)

async def _finish_account_code_before_consent(
    reply: _ReplyContext,
    *,
    verified: bool,
    tenant: Tenant | None,
    waba_token: str | None,
    professionals: list | None,
    patient_wa: str | None,
    redis,
    account_name: str | None = None,
) -> None:
    """Close the known-address code wait (anything but a wrong code).

    Verified: the visit is now a verified account, so the same path a verified
    visitor takes on first contact applies — `_handle_pre_consent_identity`
    re-probes brain-api, mirrors the account's consent locally
    (`account_terms_verified`) and opens the menu. If that cannot be recorded
    the local LGPD notice goes out instead: a verified remote account never
    justifies skipping a local gate we failed to persist.

    `account_name` is the name brain-api returned with the verification (the
    account gave it at another clinic). Written first, so the identity branch
    finds it and does not ask a known person their name.
    """
    if tenant is None:
        return
    if not verified:
        await _account_code_dead_end(
            reply, tenant=tenant, waba_token=waba_token, event="existing_account_code_failed"
        )
        return
    if account_name:
        await _adopt_account_name(reply.conversation_id, account_name)
    await _write_flow_state(reply.conversation_id, FlowState.IDLE)
    await _send_plain_reply(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=CODE_ACCEPTED_MESSAGE,
        event="existing_account_code_verified",
    )
    if await _handle_pre_consent_identity(
        reply,
        tenant=tenant,
        professionals=professionals,
        patient_wa=patient_wa,
        redis=redis,
        waba_token=waba_token,
    ):
        return
    await _send_consent_notice(reply, tenant=tenant, waba_token=waba_token)

async def _typed_address(conversation_id: UUID | None) -> str | None:
    """The address this visit gave, as the clinic's patient record keeps it."""
    if conversation_id is None:
        return None
    async with async_session_factory() as session:
        return await session.scalar(
            select(Patient.email)
            .join(Conversation, Conversation.patient_id == Patient.id)
            .where(Conversation.id == conversation_id)
        )


async def _send_otp_help(
    reply: _ReplyContext,
    result: RequestCodeResult,
    *,
    tenant: Tenant | None,
    waba_token: str | None,
) -> None:
    """Name the address so a typo is visible, and point at the spam folder."""
    address = await _typed_address(reply.conversation_id) or result.email_masked
    await _send_buttons_reply(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=help_body(
            address or "que você digitou", sent=result.outcome is RequestCodeOutcome.SENT
        ),
        buttons=list(CODE_NOTICE_BUTTONS),
        event="pending_code_help",
    )


async def _handle_invalid_otp(
    reply: _ReplyContext,
    *,
    tenant: Tenant | None,
    waba_token: str | None,
    redis,
    pre_consent: bool,
) -> bool:
    """Keep the current attempt semantics; offer help at the chat's third failure."""
    if reply.tenant_id is None:
        return False
    otp = OtpConversation(redis, reply.tenant_id, reply.patient_ref)
    action = await otp.record_failure()
    if action is OtpAction.SHOW_HELP:
        result = await request_code(reply.tenant_id, reply.patient_ref)
        if result.outcome is RequestCodeOutcome.SENT and not pre_consent:
            if reply.conversation_id is not None:
                await refresh_code_hold(reply.conversation_id)
        await _send_otp_help(reply, result, tenant=tenant, waba_token=waba_token)
    return action is not OtpAction.ALLOW


async def _leave_otp_card_available(reply: _ReplyContext) -> None:
    """The ignored tap stays in the transcript without resolving its old card."""
    if reply.identity_tap_message_id is None:
        return
    async with async_session_factory() as session, session.begin():
        await session.execute(
            update(Message)
            .where(
                Message.id == reply.identity_tap_message_id,
                Message.conversation_id == reply.conversation_id,
            )
            .values(interactive_reply_id=None)
        )


async def _send_email_question_after_code(
    reply: _ReplyContext,
    *,
    tenant: Tenant | None,
    waba_token: str | None,
    event: str,
) -> None:
    """Ask for the address after moving back to AWAITING_EMAIL."""
    if reply.tenant_id is not None:
        # The old challenge must not keep the Portal input locked to six digits.
        await cancel_pending_code(reply.tenant_id, reply.patient_ref)
    await _send_plain_reply(
        reply, tenant=tenant, waba_token=waba_token, body=EMAIL_REQUEST_MESSAGE, event=event
    )


async def _handle_identity_card_action(
    reply: _ReplyContext,
    *,
    tenant: Tenant | None,
    waba_token: str | None,
    professionals: list | None,
    patient_wa: str | None,
    redis,
    pre_consent: bool = False,
) -> None:
    """Handle a validated tap on the Portal's OTP card."""
    if tenant is None:
        logger.warning(
            "pending_identity_card_action_without_tenant",
            conversation_id=str(reply.conversation_id),
        )
        return

    if reply.identity_action == IDENTITY_BACK_ACTION:
        # Out to the menu. `_handle_show_main_menu` re-writes the flow state
        # through `_apply_flow_result` (to MENU), which supersedes the IDLE
        # written upstream; that IDLE is what remains if this send fails, and
        # IDLE is the right resting place either way. The account offer is not
        # withdrawn: the code is still valid, and the existing reactivation
        # machinery can still bring the patient back to it.
        await _handle_show_main_menu(
            reply,
            tenant,
            professionals,
            patient_wa,
            redis=redis,
            waba_token=waba_token,
            source="identity_card",
        )
        return

    if reply.identity_action == IDENTITY_CHANGE_EMAIL_ACTION:
        # The router already moved this visit back to the address question.
        await _send_email_question_after_code(
            reply,
            tenant=tenant,
            waba_token=waba_token,
            event="pending_email_change_requested",
        )
        return

    if reply.identity_action not in {IDENTITY_RESEND_ACTION, IDENTITY_MISSING_CODE_ACTION}:
        return

    result = RequestCodeResult(RequestCodeOutcome.UNAVAILABLE)
    if reply.tenant_id is not None:
        otp = OtpConversation(redis, reply.tenant_id, reply.patient_ref)
        action = await otp.before_resend(
            help_requested=reply.identity_action == IDENTITY_MISSING_CODE_ACTION
        )
        if action is OtpAction.PAUSED:
            await _leave_otp_card_available(reply)
            return
        result = await request_code(reply.tenant_id, reply.patient_ref)
        if result.outcome is RequestCodeOutcome.NO_EMAIL:
            await _write_flow_state(reply.conversation_id, FlowState.AWAITING_EMAIL)
            await _send_email_question_after_code(
                reply,
                tenant=tenant,
                waba_token=waba_token,
                event="pending_email_expired_reasked",
            )
            return
        if action is OtpAction.SHOW_HELP or (
            action is OtpAction.RESEND_AFTER_HELP and result.outcome is not RequestCodeOutcome.SENT
        ):
            if result.outcome is RequestCodeOutcome.SENT:
                if not pre_consent and reply.conversation_id is not None:
                    await refresh_code_hold(reply.conversation_id)
            await _send_otp_help(reply, result, tenant=tenant, waba_token=waba_token)
            return
    if result.outcome is RequestCodeOutcome.SENT:
        # Re-asserted rather than assumed: the state is already
        # AWAITING_EMAIL_CODE on the happy path, and writing it again costs
        # one short transaction while covering the case where something else
        # moved it between the tap and here.
        await _write_flow_state(reply.conversation_id, FlowState.AWAITING_EMAIL_CODE)
        if not pre_consent and reply.conversation_id is not None:
            # A new code for the same booking: the chosen slot keeps travelling (TASK-072).
            await refresh_code_hold(reply.conversation_id)
        await _send_code_notice(
            reply,
            tenant=tenant,
            waba_token=waba_token,
            email_masked=result.email_masked,
            event="pending_code_resent",
            pre_consent=pre_consent,
        )
        return
    if result.outcome is RequestCodeOutcome.RETRYABLE:
        await _send_buttons_reply(
            reply,
            tenant=tenant,
            waba_token=waba_token,
            body="Não consegui reenviar o código agora. Se já recebeu um código, tente digitá-lo.",
            buttons=list(CODE_NOTICE_BUTTONS),
            event="pending_code_resend_retryable",
        )
        return
    if pre_consent:
        await _account_code_dead_end(
            reply, tenant=tenant, waba_token=waba_token, event="pending_code_resend_unavailable"
        )
        return
    # NOT_PENDING / UNAVAILABLE. Leave the wait: the patient just
    # asked for a code that is not coming, so keeping them in a state that
    # only reads six digits would strand them until the silence floor.
    await _write_flow_state(reply.conversation_id, FlowState.IDLE)
    stands, _held = await _code_wait_booking(reply.conversation_id)
    await _send_plain_reply(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=code_give_up_message(stands),
        event="pending_code_resend_unavailable",
    )

async def _record_verified_account_consent(conversation_id: UUID | None) -> bool:
    """Mirror brain-api's verified-account fact into the local LGPD gate.

    `IdentityState.VERIFIED` is authoritative: the e-mail is proven and the Terms owe nothing
    (an account that still owes them is `VERIFIED_TERMS_PENDING`). This local stamp
    prevents a new clinic's freshly-created Patient row from asking for the same account
    consent again.
    The distinct audit kind avoids pretending the click happened in this chat.
    """
    if conversation_id is None:
        return False
    try:
        async with async_session_factory() as session:
            async with session.begin():
                conversation = await session.get(Conversation, conversation_id)
                if conversation is None or conversation.patient_id is None:
                    return False
                patient = await session.get(Patient, conversation.patient_id)
                if patient is None:
                    return False
                subject_ref = patient.external_id or patient.wa_id
                if not subject_ref:
                    return False
                if not patient.lgpd_accepted:
                    patient.lgpd_accepted_at = datetime.now(UTC)
                    patient.lgpd_accepted = True
                    session.add(
                        ConsentEvent(
                            tenant_id=conversation.tenant_id,
                            wa_id=subject_ref,
                            kind="account_terms_verified",
                            legal_basis=(
                                "consentimento de conta previamente verificado "
                                "pelo brain-api"
                            ),
                        )
                    )
        return True
    except Exception as exc:
        logger.warning(
            "verified_account_consent_write_failed",
            error_type=type(exc).__name__,
            conversation_id=str(conversation_id),
        )
        return False

async def _conversation_patient_has_name(conversation_id: UUID | None) -> bool:
    """Whether this conversation's Patient row already carries a name.

    A read failure answers True — i.e. "do not ask": the name is a courtesy the
    flow can live without (`services/patient_name.py`), so an unreadable row
    must not park a verified account in a question it may already have answered.
    """
    if conversation_id is None:
        return True
    try:
        async with async_session_factory() as session:
            conversation = await session.get(Conversation, conversation_id)
            if conversation is None or conversation.patient_id is None:
                return True
            patient = await session.get(Patient, conversation.patient_id)
            return patient is None or bool((patient.name or "").strip())
    except Exception as exc:
        logger.warning(
            "patient_name_read_failed",
            error_type=type(exc).__name__,
            conversation_id=str(conversation_id),
        )
        return True

async def _adopt_account_name(conversation_id: UUID | None, name: str) -> None:
    """Put the account's name on this conversation's Patient row, if it has none.

    Only ever called with a name brain-api returned for a PROVEN account (the
    verification of the known-address code). Never overwrites: a name typed here
    is the patient's own and outranks one learned from another clinic. Written
    to `Patient.name` and nowhere else, so the pseudonymizer masks it like any
    other (`services/patient_name.py`). A failed write is logged and swallowed:
    the worst case is that the name is asked once.
    """
    if conversation_id is None:
        return
    try:
        async with async_session_factory() as session:
            async with session.begin():
                conversation = await session.get(Conversation, conversation_id)
                if conversation is None or conversation.patient_id is None:
                    return
                patient = await session.get(Patient, conversation.patient_id)
                if patient is not None and not (patient.name or "").strip():
                    patient.name = name
    except Exception as exc:
        logger.warning(
            "account_name_write_failed",
            error_type=type(exc).__name__,
            conversation_id=str(conversation_id),
        )

async def _handle_pre_consent_identity(
    reply: _ReplyContext,
    *,
    tenant: Tenant,
    professionals: list | None,
    patient_wa: str | None,
    redis,
    waba_token: str | None,
    reminder: bool = False,
) -> bool:
    """Resolve brain-api identity before sending any local LGPD notice.

    Returns True when the identity branch sent the complete answer for this
    turn. PENDING_CLAIMED/UNKNOWN/UNAVAILABLE return False so the caller keeps
    the pre-existing LGPD behaviour.

    `reminder`: the patient was already asked for the terms and said something else.
    """
    if reply.tenant_id is None:
        return False
    state = await probe_identity(reply.tenant_id, reply.patient_ref)
    if state is IdentityState.PENDING_UNCLAIMED:
        await _write_flow_state(reply.conversation_id, FlowState.AWAITING_EMAIL)
        await _send_plain_reply(
            reply,
            tenant=tenant,
            waba_token=waba_token,
            body=EMAIL_REQUEST_MESSAGE,
            event="pending_email_requested",
        )
        return True
    if not state.is_verified:
        return False
    owes_terms = state is IdentityState.VERIFIED_TERMS_PENDING
    if owes_terms and reminder:
        # The caller's own re-prompt; the name had its turn before the terms did.
        return False
    if not owes_terms and not await _record_verified_account_consent(reply.conversation_id):
        # Fail closed on the local audit write: a verified remote account does
        # not justify bypassing a local gate we failed to persist.
        return False
    if not await _conversation_patient_has_name(reply.conversation_id):
        # The clinic needs the name — the calendar event's title, the
        # professional's e-mail, the PreCheck hand-off (owner, 2026-09-24).
        # brain-api sends it on the `open` when the ACCOUNT already gave one at
        # another clinic, and then this is skipped; otherwise it is asked once,
        # here, and still no e-mail and no code. The answer leaves AWAITING_NAME
        # through `name_captured`, which sends a consented patient to the menu and
        # whoever still owes the terms to the terms.
        await _write_flow_state(reply.conversation_id, FlowState.AWAITING_NAME)
        await _send_plain_reply(
            reply,
            tenant=tenant,
            waba_token=waba_token,
            body=NAME_REQUEST_MESSAGE,
            event="verified_account_name_requested",
        )
        return True
    if owes_terms:
        # The terms come before anything with buttons; what the patient's context calls for
        # follows the acceptance (`_send_context_opening(after_consent=True)`). The state is
        # written because the claim race arrives here from AWAITING_EMAIL.
        await _write_flow_state(reply.conversation_id, FlowState.IDLE)
        await _send_consent_notice(reply, tenant=tenant, waba_token=waba_token, change_name=True)
        return True
    # A known account: the context-aware opening (upcoming appointment, the
    # first visit after a consult, or the menu) instead of the bare menu.
    await _send_context_opening(
        reply,
        tenant,
        patient_wa,
        redis=redis,
        waba_token=waba_token,
        source="verified_account",
    )
    return True
