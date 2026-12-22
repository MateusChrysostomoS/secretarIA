"""inbound - split out of workers/tasks.py (TASK-023)."""

import re
from dataclasses import replace
from hashlib import sha256
from uuid import UUID, uuid4

from arq import Retry
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.config import Settings, get_settings
from secretaria.core.attachments import attachment_body
from secretaria.core.crypto import EncryptionError
from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import (
    ConsentEvent,
    Conversation,
    Message,
    MessageDirection,
    Patient,
    ProcessedEvent,
    Tenant,
)
from secretaria.models.portal_orphaned_media import (
    REASON_COPIED_ORIGINAL,
    REASON_NOT_WRITTEN,
    REASON_RESCOPE_UNAVAILABLE,
)
from secretaria.schemas.webhook import decode_action_id
from secretaria.services import (
    list_options,
    media_storage,
    orphaned_media,
    visit_activity,
    visit_merge_queue,
)
from secretaria.services.channel_sender import (
    CHANNEL_BRAIN_MESSAGE,
)
from secretaria.services.flow_router import calendar_day_row_id, calendar_slot_row_id
from secretaria.services.payments.service_change import CHOICE_ACTIONS, REFUND_ACTIONS
from secretaria.services.pending_identity import IdentityState, probe_identity
from secretaria.services.portal_otp import OtpConversation, open_queue_text, scrub_address_text
from secretaria.services.release_offer import RELEASE_OFFER_ACTIONS
from secretaria.services.reminder_text import REMINDER_ROW_ACTIONS
from secretaria.services.revision_offer import REVISION_ACTIONS
from secretaria.workers.orchestrator import (
    _send_bot_reply,
)
from secretaria.workers.shared.context import (
    _ReplyContext,
)
from secretaria.workers.shared.db import (
    _event_already_processed,
)
from secretaria.workers.shared.flow_simulation_input import (
    attach_unit_options_for_scopes,
    load_simulation_inputs,
)
from secretaria.workers.turn_router import (
    _route_inbound_turn,
)

logger = get_logger(__name__)


class VisitRecordGone(Exception):
    """The visit's record vanished between the turn's read and its write: a merge committed
    in that window (TASK-107). Not a duplicate - the job must try again, and the retry finds
    the visit joined (the durable row) and answers in the account."""


def _is_foreign_key_violation(exc: IntegrityError) -> bool:
    orig = getattr(exc, "orig", None)
    cause = getattr(orig, "__cause__", None)
    for source in (orig, cause):
        code = getattr(source, "sqlstate", None) or getattr(source, "pgcode", None)
        if code == "23503":
            return True
    return "foreign key" in str(orig).lower()


# Use Redis's clock and update each bucket atomically across worker processes.
# The silence key preserves the count at the time the bucket was exceeded and
# returns its remaining lifetime in ms so auxiliary flood caches expire with it.
_ADMIT_PORTAL_MESSAGE = """
local silence_count = redis.call('GET', KEYS[2])
if silence_count then
    local ttl_ms = redis.call('PTTL', KEYS[2])
    return {0, tonumber(silence_count), 0, ttl_ms}
end
local clock = redis.call('TIME')
local now = tonumber(clock[1]) * 1000 + math.floor(tonumber(clock[2]) / 1000)
local window = tonumber(ARGV[2]) * 1000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now - window)
local count = redis.call('ZCARD', KEYS[1])
if count >= tonumber(ARGV[1]) then
    local silence = tonumber(ARGV[3])
    if silence > 0 then
        redis.call('SET', KEYS[2], count, 'EX', silence)
        return {0, count, 1, silence * 1000}
    end
    return {0, count, 1, 0}
end
redis.call('ZADD', KEYS[1], now, ARGV[4])
redis.call('PEXPIRE', KEYS[1], window)
return {1, count + 1, 0, 0}
"""

# Verified Portal identities are monotonic (once an e-mail is proven at brain-api
# it does not revert to pending); caching avoids an internal HTTP round-trip on
# every conversational turn of a logged-in patient.
_PORTAL_VERIFIED_CACHE_TTL_SECONDS = 300


async def _portal_bucket_allows(
    redis,
    *,
    tenant_id: UUID,
    key: str,
    bucket_scope: str,
    limit: int,
    settings: Settings,
) -> tuple[bool, int]:
    allowed, count, entered_silence, silence_ttl_ms = await redis.eval(
        _ADMIT_PORTAL_MESSAGE,
        2,
        f"{key}:window",
        f"{key}:silence",
        limit,
        settings.PORTAL_RATE_LIMIT_WINDOW_SECONDS,
        max(settings.PORTAL_RATE_LIMIT_SILENCE_SECONDS, 0),
        uuid4().hex,
    )
    if entered_silence:
        logger.info(
            "portal_rate_limited",
            tenant_id=str(tenant_id),
            scope=bucket_scope,
            count=count,
        )
    return bool(allowed), max(int(silence_ttl_ms), 0)


async def _admit_portal_message(redis, tenant_id: UUID, external_id: str) -> bool:
    """Sliding-window inbound rate limit for Brain-Message text/tap turns.

    Mirrors `workers/whatsapp/rate_limit.py::_is_rate_limited` in two ways:
    - Silence on flood: returns False so the caller drops the turn before writing
      an inbound Message row or invoking any LLM/flow path.
    - Fail-open on Redis absence/error: an accepted 202 job must never silently
      lose a real patient's message when Redis is absent (tests) or hiccups.
    """
    if redis is None or not hasattr(redis, "eval"):
        return True

    settings = get_settings()
    window = settings.PORTAL_RATE_LIMIT_WINDOW_SECONDS
    max_per_patient = settings.PORTAL_RATE_LIMIT_MAX_MESSAGES
    max_unverified = settings.PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES
    if window <= 0 or (max_per_patient <= 0 and max_unverified <= 0):
        return True

    # The hash avoids placing the raw patient handle in Redis. The braces
    # colocate each tenant's keys when Redis uses hash slots.
    scope = f"ratelimit:portal:{{{tenant_id}}}"
    subject = sha256(external_id.encode()).hexdigest()
    verified_key = f"{scope}:verified:{subject}"
    blocked_unclaimed_key = f"{scope}:blocked_unclaimed:{subject}"
    try:
        if max_per_patient > 0:
            allowed, _ = await _portal_bucket_allows(
                redis,
                tenant_id=tenant_id,
                key=f"{scope}:subject:{subject}",
                bucket_scope="patient",
                limit=max_per_patient,
                settings=settings,
            )
            if not allowed:
                return False

        if max_unverified <= 0:
            return True

        if await redis.exists(verified_key):
            return True
        # An unclaimed visit blocked during clinic silence never ran a turn that
        # could claim an e-mail, so it cannot verify until silence ends.
        if await redis.exists(blocked_unclaimed_key):
            return False

        try:
            state = await probe_identity(tenant_id, external_id)
        except Exception as exc:
            logger.warning(
                "portal_rate_limit_identity_probe_failed",
                tenant_id=str(tenant_id),
                error_type=type(exc).__name__,
            )
            state = IdentityState.UNAVAILABLE

        # Consent and existing local patient rows do not prove Portal identity.
        # Only brain-api's explicit verification exempts a visit from the clinic cap.
        if state.is_verified:
            await redis.set(verified_key, "1", ex=_PORTAL_VERIFIED_CACHE_TTL_SECONDS)
            return True

        allowed, silence_ttl_ms = await _portal_bucket_allows(
            redis,
            tenant_id=tenant_id,
            key=f"{scope}:unverified",
            bucket_scope="clinic_unverified",
            limit=max_unverified,
            settings=settings,
        )
        if (
            not allowed
            and silence_ttl_ms > 0
            and state in (IdentityState.PENDING_UNCLAIMED, IdentityState.UNKNOWN)
        ):
            await redis.set(blocked_unclaimed_key, "1", px=silence_ttl_ms)
        return allowed
    except Exception as exc:
        logger.warning(
            "portal_rate_limit_check_failed",
            tenant_id=str(tenant_id),
            error_type=type(exc).__name__,
        )
        return True


# How far back a Brain-Message tap may reach: the option must be on one of
# this many most recent cards (reply buttons or lists) of the conversation.
# Generous against a patient scrolling up, tight against a stale card driving
# a flow that has long moved on; WhatsApp itself lets a patient tap any old
# card, and the router copes with that today, so the window is a bound on
# what an unsigned client can inject, not on what the flow accepts.
BRAIN_MESSAGE_TAP_WINDOW = 10


def offered_reply_ids(cards: list[dict | None]) -> set[str]:
    """Every option id the given `Message.interactive` blobs put on screen.

    Pure, and tolerant of a blob that lost its shape (a card with no options,
    an option with no id) - a malformed card simply offers nothing.
    """
    ids: set[str] = set()
    for card in cards:
        if not isinstance(card, dict):
            continue
        for option in card.get("options") or []:
            if isinstance(option, dict) and isinstance(option.get("id"), str):
                ids.add(option["id"])
        # A day tapped on the card's calendar comes back as a day row would.
        calendar = card.get("calendar")
        days = calendar.get("days") if isinstance(calendar, dict) else None
        listed = days if isinstance(days, list) else []
        offered_days = {day for day in listed if isinstance(day, str)}
        for day in offered_days:
            ids.add(calendar_day_row_id(day))
        # A time tapped under one of those days comes back as a row of its time list would.
        slots = calendar.get("slots") if isinstance(calendar, dict) else None
        for day, times in slots.items() if isinstance(slots, dict) else []:
            if day not in offered_days or not isinstance(times, list):
                continue
            for time in times:
                if isinstance(time, str):
                    ids.add(calendar_slot_row_id(day, time))
    return ids


async def _validated_brain_message_reply_id(
    session: AsyncSession, *, tenant: Tenant, patient: Patient, reply_id: str
) -> str | None:
    """`reply_id` if a recent card of this patient's conversation offered it, else None.

    A WhatsApp tap id arrives inside a webhook Meta signed; a Brain-Message
    tap id arrives from the patient's own browser, relayed by the switchboard.
    The switchboard vouches for WHO is speaking (their session) but not for
    the id itself, so before `_route_inbound_turn` may treat it as a tap -
    and re-attach its payload to the routing text - it has to be one of the
    ids THIS conversation actually put on screen, recently. Anything else is
    dropped: the turn is then routed on `text` alone, exactly as a typed
    message, and the event is logged. The set to check against is the column
    `Message.interactive` exists for; a patient's forged "prof|<other uuid>"
    never reaches `inbound_routing_text`.

    Scope is the patient's own conversation only: the id is looked up under
    (tenant, patient), so a patient cannot replay an id another conversation
    offered, even one of the same clinic.
    """
    conversation_id = await session.scalar(
        select(Conversation.id).where(
            Conversation.tenant_id == tenant.id,
            Conversation.patient_id == patient.id,
        )
    )
    offered: set[str] = set()
    cards: list = []
    if conversation_id is not None:
        cards = (
            await session.scalars(
                select(Message.interactive)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.direction == MessageDirection.OUTBOUND,
                    Message.interactive.is_not(None),
                )
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(BRAIN_MESSAGE_TAP_WINDOW)
            )
        ).all()
        offered = offered_reply_ids(list(cards))
    if reply_id in offered:
        return reply_id
    if await _offered_by_a_paged_card(session, tenant, list(cards), reply_id):
        return reply_id
    logger.warning(
        "brain_message_reply_id_rejected",
        tenant_id=str(tenant.id),
        conversation_id=str(conversation_id) if conversation_id is not None else None,
        offered_count=len(offered),
    )
    return None


async def _offered_by_a_paged_card(
    session: AsyncSession, tenant: Tenant, cards: list, reply_id: str
) -> bool:
    """Is `reply_id` a row of one of these cards' WHOLE lists (TASK-082, CONTRACT.md §d)?

    A paged Portal card stores page 1 only; a row the patient scrolled or searched to
    is on no stored `options`. It is honoured only when its prefix matches the card's
    kind (`svc|`/`prof|`/`ins|`) AND the card's stored scope, re-resolved now from THIS
    tenant's own catalogue (`services/list_options.py::contains`), still lists it - so
    another clinic's doctor, a forged name, a row of another kind or one removed since
    the card went out is still dropped. `cards` are this conversation's recent cards
    only (the caller's window query).
    """
    kind = list_options.kind_for_reply_id(reply_id)
    if kind is None:
        return False
    scopes = [
        source["scope"]
        for source in (list_options.stored_source(card) for card in cards)
        if source is not None and source["kind"] == kind
    ]
    if not scopes:
        return False
    inputs = await load_simulation_inputs(session, tenant)
    # The services-at-unit list (TASK-083) needs the doctors' units and marks.
    await attach_unit_options_for_scopes(session, tenant, inputs, scopes)
    return any(
        list_options.contains(kind, scope, inputs.tenant, inputs.professionals, reply_id)
        for scope in scopes
    )


def _log_discarded_attachment(attachment: dict | None, reason: str) -> None:
    """Report a file whose turn this job dropped before writing its row.

    The API stored the bytes before enqueueing; a job that returns without the
    `messages` row leaves them in the bucket with nothing pointing at them. The worker
    holds no storage credentials (services/media_storage.py), so it cannot delete them.
    The log carries the reason ONLY (S4, M-14: the key names the patient's record); the key
    goes to `portal_orphaned_media` (`_remember_discarded_attachment`), where the clinic
    cleanup - which holds the storage client - finds it.
    """
    if attachment is not None:
        logger.warning("brain_message_attachment_discarded", reason=reason)


async def _forget_copied_original(tenant_id: UUID, key: str) -> None:
    """Delete the original of a copied attachment; keep its `portal_orphaned_media` row unless the
    deletion is confirmed (then the clinic cleanup still finds it). Never raises."""
    try:
        await media_storage.delete_object_required(key)
    except media_storage.MediaStorageUnavailable:
        logger.warning("brain_message_attachment_original_not_deleted", tenant_id=str(tenant_id))
        return
    try:
        async with async_session_factory() as session:
            async with session.begin():
                await orphaned_media.forget(session, tenant_id, key)
    except Exception as exc:  # noqa: BLE001 - a leftover row only costs one idempotent delete later
        logger.warning("brain_message_orphan_not_cleared", error=type(exc).__name__)


async def _remember_discarded_attachment(
    tenant_id: UUID, attachment: dict | None, reason: str
) -> None:
    """Log the discard (no key) and record the key for the cleanup, in a short transaction of its
    own (the turn's was rolled back or is about to end). Never raises: the turn is already over."""
    _log_discarded_attachment(attachment, reason)
    if attachment is None:
        return
    try:
        async with async_session_factory() as session:
            async with session.begin():
                await orphaned_media.record(
                    session, tenant_id, [attachment.get("r2_object_key")], REASON_NOT_WRITTEN
                )
    except Exception as exc:  # noqa: BLE001 - nothing else can be done for this file here
        logger.warning("brain_message_orphan_not_recorded", error=type(exc).__name__)


_OTHER_PATIENT_KEY = re.compile(r"^[0-9a-fA-F-]{36}/[^/]+$")


async def _rescope_attachment(
    tenant_id: UUID, patient_id: UUID, attachment: dict
) -> tuple[dict | None, str | None]:
    """The file's record with a storage key under THIS patient's prefix (TASK-107, M01).

    The API stores a file under `brain-message/<tenant>/<patient uuid>/` BEFORE it enqueues the
    job. When the message was meant for a visit that was joined into an account (the visit's
    record is gone, the message is redirected), the key still names the VISIT's patient: the
    clinic cleanup (`tenant_patient_cleanup`) rejects a file outside its patient's prefix
    (`attachment_scope_invalid`), and an erasure by prefix would miss it. So the object is moved
    (copied, the old one forgotten after the commit) to the account's prefix. Returns
    `(record, key_to_forget)`; `(None, None)` when it cannot be done - a key outside this clinic,
    or a storage that cannot copy (the worker holds no storage credentials by design): the caller
    keeps the message WITHOUT the file and asks the patient to send it again.
    """
    key = attachment.get("r2_object_key")
    prefix = media_storage.object_key_prefix(tenant_id, patient_id)
    if not isinstance(key, str) or key.startswith(prefix):
        return attachment, None  # already this patient's (every normal turn, and an adoption)
    clinic_root = f"{media_storage.KEY_PREFIX}/{tenant_id}/"
    if (
        ".." in key.split("/")
        or not key.startswith(clinic_root)
        or not _OTHER_PATIENT_KEY.match(key.removeprefix(clinic_root))
    ):
        # Not the shape the API gives a file of ANOTHER patient of this clinic: not this
        # function's case (it never happens in production) - left as it was.
        return attachment, None
    target = media_storage.new_object_key(prefix)
    try:
        await media_storage.copy_object(key, target)
    except media_storage.MediaStorageUnavailable:
        logger.warning("brain_message_attachment_rescope_failed", tenant_id=str(tenant_id))
        return None, None
    return {**attachment, "r2_object_key": target}, key


async def _persist_brain_message_inbound(
    *,
    tenant_id: UUID,
    external_id: str,
    text: str | None,
    patient_name: str | None = None,
    dedupe_id: str | None = None,
    interactive_reply_id: str | None = None,
    attachment: dict | None = None,
) -> _ReplyContext | None:
    """Resolve a Brain-Message turn and hand it to the channel-neutral core.

    The Brain-Message twin of `_persist_inbound_message`: same shape, same
    transaction discipline, different resolution. Where the WhatsApp wrapper
    turns a `phone_number_id` into a tenant and a `wa_id` into a patient, this
    one is handed the tenant id outright (the brain-api switchboard derived it
    from its own validated session) and keys the patient on
    `(tenant, channel="brain_message", external_id)`.

    Two gates from the WhatsApp wrapper are deliberately NOT here:

      * the `wa_id` allowlist. It is the hard boundary of the WhatsApp
        Coexistence test window and is expressed as a set of phone-number
        digits (`config.py::bot_allowlist_wa_ids`); a Brain-Message patient has
        no phone number, so there is nothing to compare. Reaching this endpoint
        at all already requires the internal API key AND a brain-api session.
      * `ProcessedEvent` dedupe, unless the caller supplies `dedupe_id`. On
        WhatsApp it is mandatory because Meta redelivers; here the switchboard
        makes one call per patient action over an authenticated request. The
        hook is kept so it can be turned on from the caller's side without
        touching this function.
    """
    forget_after_commit: str | None = None
    copied_to: str | None = None
    original_attachment = attachment
    async with async_session_factory() as session:
        try:
            async with session.begin():
                if dedupe_id is not None:
                    if await _event_already_processed(session, dedupe_id):
                        logger.info("brain_message_duplicate", dedupe_id=dedupe_id)
                        await _remember_discarded_attachment(tenant_id, attachment, "duplicate")
                        return None
                    session.add(ProcessedEvent(event_id=dedupe_id))

                tenant = await session.get(Tenant, tenant_id)
                if tenant is None:
                    logger.error("brain_message_tenant_unresolved", tenant_id=str(tenant_id))
                    _log_discarded_attachment(attachment, "tenant_unresolved")
                    return None

                # `Tenant.is_active` is the WhatsApp go-live flag: the internal
                # activation endpoint deliberately requires a connected WhatsApp
                # number in addition to calendar/services/hours. Brain-Message is
                # a separate entitled channel and must not inherit that transport
                # gate, otherwise a portal-only clinic can never create a
                # conversation. `_send_bot_reply` still fails closed on the
                # authoritative subscription/secretaria entitlement, while the
                # ordinary booking flow continues to validate its own runtime
                # configuration and calendar.

                patient = await session.scalar(
                    select(Patient).where(
                        Patient.tenant_id == tenant.id,
                        Patient.channel == CHANNEL_BRAIN_MESSAGE,
                        Patient.external_id == external_id,
                    )
                )
                if patient is None:
                    # TASK-107: a visit that was already JOINED into an account is never
                    # recreated under its old handle - the durable row decides (the Redis
                    # mark is only a shortcut). The message is the account's.
                    joined_into = await visit_merge_queue.merged_account_for(
                        session, tenant.id, external_id
                    )
                    if joined_into is not None:
                        logger.info(
                            "brain_message_inbound_joined_visit_redirected",
                            tenant_id=str(tenant.id),
                        )
                        external_id = joined_into
                        patient = await session.scalar(
                            select(Patient).where(
                                Patient.tenant_id == tenant.id,
                                Patient.channel == CHANNEL_BRAIN_MESSAGE,
                                Patient.external_id == external_id,
                            )
                        )
                is_returning_patient = patient is not None
                if patient is None:
                    # `wa_id` stays NULL: this person has no WhatsApp number.
                    # That is what the nullable column shipped for - see
                    # models/patient.py.
                    patient = Patient(
                        tenant_id=tenant.id,
                        channel=CHANNEL_BRAIN_MESSAGE,
                        external_id=external_id,
                        name=patient_name,
                    )
                    session.add(patient)
                    await session.flush()
                    # One consent event per new patient row, exactly as on
                    # WhatsApp. `ConsentEvent.wa_id` is NOT NULL and has no
                    # channel column of its own (models/consent_event.py), so
                    # the subject is identified by the only handle this channel
                    # has: their external_id. Widening that model is a separate
                    # migration, not a side effect of this pipeline.
                    session.add(
                        ConsentEvent(
                            tenant_id=tenant.id,
                            wa_id=external_id,
                            kind="first_contact_service",
                            legal_basis=(
                                "TODO_LAWYER: execução de contrato vs consentimento — "
                                "pendencias_advogado.md item pendente"
                            ),
                        )
                    )
                elif patient_name and not patient.name:
                    patient.name = patient_name

                # A tap id from this channel is the patient's own browser's
                # word for it, not Meta's: only honoured when it names an
                # option a recent card of THIS conversation offered.
                tap_rejected = False
                if interactive_reply_id is not None:
                    interactive_reply_id = await _validated_brain_message_reply_id(
                        session, tenant=tenant, patient=patient, reply_id=interactive_reply_id
                    )
                    # TASK-107 S6 (H-14): a tap the validation refused (an old card, out of the
                    # window of the last cards) is NOT a typed message: its button's text must never
                    # be read as a command.
                    tap_rejected = interactive_reply_id is None
                # TASK-032 R3: a reminder button tapped in the Portal is an ACTION,
                # as on WhatsApp - decoded only AFTER the line above proved the id
                # was on one of THIS conversation's recent cards, and only for the
                # reminder-row family, whose handler checks the row against the
                # conversation's patient again (workers/shared/reminder_actions.py).
                # Older action ids keep today's title routing on this channel.
                action_button = None
                decoded = decode_action_id(interactive_reply_id) if interactive_reply_id else None
                if decoded is not None and (
                    decoded[0] in REMINDER_ROW_ACTIONS
                    or decoded[0] in RELEASE_OFFER_ACTIONS
                    or decoded[0] in REFUND_ACTIONS
                    or decoded[0] in CHOICE_ACTIONS
                    or decoded[0] in REVISION_ACTIONS  # TASK-112
                ):
                    # TASK-052: the choices on a released PAID slot are ACTIONS on this channel
                    # too (the card was recorded with its options, so the id was validated above).
                    # 2026-10-26: so is the answer to "quer a diferença do sinal de volta?".
                    # TASK-085 R: and the three choices after a change's Pix expired unpaid.
                    action_button = decoded

                # A file stored for another record of the same person (a visit joined into
                # this account) is filed under THIS patient's prefix, or not attached at all.
                file_lost = False
                original_filename = (attachment or {}).get("filename") or "anexo"
                body = (
                    text
                    if attachment is None
                    else attachment_body(text, attachment.get("filename") or "anexo")
                )
                if attachment is not None:
                    attachment, forget_after_commit = await _rescope_attachment(
                        tenant.id, patient.id, attachment
                    )
                    file_lost = attachment is None
                    copied_to = attachment.get("r2_object_key") if forget_after_commit else None
                    if forget_after_commit:
                        # S5 (L-06): the message points at the COPY now; the original is recorded in
                        # the SAME transaction that swaps the reference, and its row goes only once
                        # the storage confirmed the deletion (below).
                        await orphaned_media.record(
                            session, tenant.id, [forget_after_commit], REASON_COPIED_ORIGINAL
                        )
                    if file_lost:
                        body = attachment_body(text, original_filename)
                        # S4 (M-13): no message points at the stored original any more: keep its key
                        # (same transaction) for the clinic cleanup, which holds the storage client.
                        await orphaned_media.record(
                            session,
                            tenant.id,
                            [original_attachment.get("r2_object_key")],
                            REASON_RESCOPE_UNAVAILABLE,
                        )
                inbound_message_id = uuid4()
                reply = await _route_inbound_turn(
                    session,
                    tenant=tenant,
                    patient=patient,
                    patient_ref=external_id,
                    channel=CHANNEL_BRAIN_MESSAGE,
                    is_returning_patient=is_returning_patient,
                    # A file's row is never empty: its caption, or the placeholder.
                    body=body,
                    # No Meta id exists for a message Meta never carried.
                    inbound_wam_id=None,
                    interactive_reply_id=interactive_reply_id,
                    action_button=action_button,
                    attachment=attachment,
                    attachment_lost=file_lost,
                    tap_rejected=tap_rejected,
                    inbound_message_id=inbound_message_id,
                )
                if reply is not None and reply.identity_action is not None:
                    reply = replace(reply, identity_tap_message_id=inbound_message_id)
        except IntegrityError as exc:
            if copied_to is not None:
                await media_storage.delete_object(copied_to)
            if _is_foreign_key_violation(exc):
                # The visit's record was joined into an account under this very write: the
                # message is NOT a duplicate and must not be lost - retry (TASK-107).
                logger.info("brain_message_visit_record_gone", tenant_id=str(tenant_id))
                raise VisitRecordGone from exc
            # A concurrent call already claimed this dedupe id, or raced us to
            # the (tenant, channel, external_id) constraint.
            logger.info("brain_message_duplicate_race", dedupe_id=dedupe_id)
            await _remember_discarded_attachment(tenant_id, original_attachment, "integrity_race")
            return None
        if forget_after_commit is not None:
            # The row points at the account's copy now: the visit-scoped original can go - and its
            # record with it, but only after the storage CONFIRMED the deletion (L-06).
            await _forget_copied_original(tenant_id, forget_after_commit)
        return reply


async def process_brain_message_inbound(
    ctx: dict,
    tenant_id: str,
    external_id: str,
    text: str | None = None,
    patient_name: str | None = None,
    dedupe_id: str | None = None,
    interactive_reply_id: str | None = None,
    attachment: dict | None = None,
    encrypted_text: str | None = None,
) -> None:
    """arq job: run one Brain-Message turn end to end.

    `attachment` (optional, so jobs enqueued by an older API still run) is the
    stored file record the API wrote to the bucket before enqueueing - the job
    carries a reference, never the bytes.

    The same ack-fast/work-async split the WhatsApp webhook uses (see the
    `whatsapp-webhook-arq` skill's golden rule): the HTTP handler enqueues this
    and returns 202 immediately, so an LLM turn never runs inside a request.
    Nothing about that rule was specific to Meta - it is about not holding a
    connection open for seconds of model latency - so the new channel follows it
    rather than taking an exception for itself.
    """
    tenant = UUID(tenant_id)
    redis = ctx.get("redis")
    # TASK-104: the whole turn holds this handle "busy", so a merge of the visit waits for
    # the booking, the Pix and the confirmation this turn may still be writing. Marked
    # BEFORE asking about the merge (see services/visit_activity.py).
    async with visit_activity.VisitWork(redis, tenant, external_id) as work:
        # TASK-107: a merge of this visit is about to run (or running): step back BEFORE
        # anything is written - the message is not lost (it is still in the queue), and it is
        # never diverted to the account before the merge committed.
        if work.merge_starting:
            logger.info("brain_message_inbound_merge_starting_retry", tenant_id=tenant_id)
            raise Retry(defer=visit_activity.VISIT_JOB_RETRY_SECONDS)
        # A turn still queued at the merge's commit belongs to the account.
        if work.merged_into is not None:
            logger.info("brain_message_inbound_merged_visit_redirected", tenant_id=tenant_id)
            external_id = work.merged_into
            await work.release()
        otp = OtpConversation(redis, tenant, external_id)
        if await otp.is_paused():
            await _remember_discarded_attachment(tenant, attachment, "portal_otp_pause")
            return
        async with otp.turn_lock() as acquired:
            if not acquired:
                raise Retry(defer=visit_activity.VISIT_JOB_RETRY_SECONDS)
            if await otp.is_paused():
                await _remember_discarded_attachment(tenant, attachment, "portal_otp_pause")
                return
            # The attachment's budget is charged at upload time.
            if attachment is None and not await _admit_portal_message(redis, tenant, external_id):
                return
            if encrypted_text is not None:
                try:
                    text = open_queue_text(encrypted_text)
                except EncryptionError:
                    # A stale ciphertext after rotation is an unusable answer,
                    # never a reason to log/deliver the ciphertext as patient text.
                    logger.warning("portal_otp_queue_text_unavailable")
                    text = None
            try:
                reply = await _persist_brain_message_inbound(
                    tenant_id=tenant,
                    external_id=external_id,
                    text=text,
                    patient_name=scrub_address_text(patient_name) if patient_name else None,
                    dedupe_id=dedupe_id,
                    interactive_reply_id=interactive_reply_id,
                    attachment=attachment,
                )
            except VisitRecordGone as exc:
                raise Retry(defer=visit_activity.VISIT_JOB_RETRY_SECONDS) from exc
            if reply is not None:
                await _send_bot_reply(reply, redis=redis)
