"""Discard a Portal visit superseded by the clinic's existing account."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from arq import Retry
from sqlalchemy import select

from secretaria.config import get_settings
from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import Conversation, Message, MessageDirection, Patient, Tenant
from secretaria.services import visit_activity
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.services.entitlements_client import get_entitlements
from secretaria.services.visit_merge import discard_visit
from secretaria.workers.portal.open import (
    _enter_ledger_key,
    _latest_message,
    _open_ledger_key,
    _portal_conversation_has,
    process_brain_message_open,
)
from secretaria.workers.shared.context import _ReplyContext
from secretaria.workers.shared.jobs import _claim_event, _release_event
from secretaria.workers.shared.opening import _send_context_opening
from secretaria.workers.shared.text import _as_utc
from secretaria.workers.shared.unit_gate import reply_blocked_no_usable_unit

logger = get_logger(__name__)


async def merge_brain_message_visit(
    ctx: dict,
    tenant_id: str,
    visit_external_id: str,
    into_external_id: str,
) -> None:
    """arq job: a Portal visit was merged into an existing account - throw the visit away.

    The visit's conversation (greeting, e-mail, code) is deleted; it is NOT carried over, by
    the owner's decision: the opening shows once, the first time ever. The account's own
    conversation then gets the main menu so a patient who returns mid-flow is never left
    staring at a stale step. An account that never had a conversation here gets the normal
    opening instead (that IS its first time).

    A visit that BOOKED before the merge (TASK-103: the code could not be mailed at the start)
    keeps its consultation: `discard_visit` carries it, its payment rows, its step and the
    bot's messages from the booking on into the account first. When messages were carried the
    patient lands on them (the confirmation, a Pix card still to pay): no opening is stacked on
    top, whatever their age - an opening would also reset a carried Pix wait to the menu.

    Idempotent through a ledger key, like the open job. The discard is committed BEFORE
    anything is sent, so a send failure can never resurrect the visit.
    """
    if visit_external_id == into_external_id:
        logger.warning("brain_message_merge_self_refused", tenant_id=tenant_id)
        return
    tenant_uuid = UUID(tenant_id)
    await _wait_until_the_visit_is_quiet(ctx, tenant_uuid, visit_external_id, into_external_id)
    key = f"brain_message_merge:{tenant_id}:{visit_external_id}"
    try:
        claimed = await _claim_event(key)
    except Exception as exc:
        logger.warning(
            "brain_message_merge_claim_retry", tenant_id=tenant_id, error=type(exc).__name__
        )
        raise Retry(defer=5) from exc
    if not claimed:
        logger.info("brain_message_merge_already_claimed", tenant_id=tenant_id)
        return

    try:
        await _finish_merge(ctx, tenant_uuid, tenant_id, visit_external_id, into_external_id)
    except Exception as exc:
        await _release_event(key, event="brain_message_merge_release_failed")
        logger.warning("brain_message_merge_retry", tenant_id=tenant_id, error=type(exc).__name__)
        raise Retry(defer=5) from exc


async def _wait_until_the_visit_is_quiet(
    ctx: dict, tenant_id: UUID, visit_external_id: str, into_external_id: str
) -> None:
    """TASK-104: never throw away a visit that is still being written to.

    The turn that proved the code at the end is what makes the Portal switch screens and
    brain-api enqueue this job - so the merge usually starts while that same turn is still
    booking, asking for the Pix and writing the confirmation, or while its post-booking hooks
    job runs. This records "merging" FIRST (so any newer work on the visit goes to the
    account), THEN asks whether the visit is busy and, while it is, comes back in a few
    seconds (arq Retry, before the ledger claim - nothing to give back).

    It stops waiting, and the merge goes on exactly as before, when the visit stayed busy
    past the ceiling (a stuck turn; logged) or arq's tries are nearly spent. Redis down
    reads as "not busy": today's behaviour.
    """
    redis = ctx.get("redis")
    await visit_activity.mark_merging(redis, tenant_id, visit_external_id, into_external_id)
    if not await visit_activity.is_busy(redis, tenant_id, visit_external_id):
        return
    enqueued = ctx.get("enqueue_time")
    waited = (
        (datetime.now(UTC) - _as_utc(enqueued)).total_seconds()
        if isinstance(enqueued, datetime)
        else 0.0
    )
    job_try = ctx.get("job_try") or 1
    last_wait = visit_activity.MERGE_MAX_TRIES - visit_activity.MERGE_TRIES_KEPT_FOR_FAILURES
    if waited >= visit_activity.MERGE_WAIT_CEILING_SECONDS or job_try >= last_wait:
        logger.warning(
            "brain_message_merge_forced_busy",
            tenant_id=str(tenant_id),
            waited_seconds=round(waited),
            job_try=job_try,
        )
        return
    logger.info(
        "brain_message_merge_waiting_busy_visit",
        tenant_id=str(tenant_id),
        waited_seconds=round(waited),
        job_try=job_try,
    )
    raise Retry(defer=visit_activity.MERGE_WAIT_DEFER_SECONDS)


async def _finish_merge(
    ctx: dict, tenant_uuid: UUID, tenant_id: str, visit_external_id: str, into_external_id: str
) -> None:
    async with async_session_factory() as session:
        discarded = await discard_visit(
            session, tenant_uuid, visit_external_id, into_external_id=into_external_id
        )
        await session.commit()
    logger.info(
        "brain_message_merge_discarded",
        tenant_id=tenant_id,
        status=discarded.status,
        carried_appointments=discarded.carried_appointments,
    )
    if discarded.carried_messages:
        logger.info("brain_message_merge_opening_carried", tenant_id=tenant_id)
        return

    async with async_session_factory() as session:
        account = await session.scalar(
            select(Patient).where(
                Patient.tenant_id == tenant_uuid,
                Patient.channel == CHANNEL_BRAIN_MESSAGE,
                Patient.external_id == into_external_id,
            )
        )
        conversation = (
            await session.scalar(
                select(Conversation).where(
                    Conversation.tenant_id == tenant_uuid, Conversation.patient_id == account.id
                )
            )
            if account is not None
            else None
        )
        has_history = (
            conversation is not None
            and await session.scalar(
                select(Message.id).where(Message.conversation_id == conversation.id).limit(1)
            )
            is not None
        )
        tenant = await session.get(Tenant, tenant_uuid)

    if tenant is None:
        return
    summary = await get_entitlements(tenant_uuid, ctx.get("redis"))
    if summary is None or not (summary.active and summary.secretaria_enabled):
        logger.warning(
            "bot_reply_suppressed_unentitled",
            tenant_id=tenant_id,
            entitlement_unknown=summary is None,
            conversation_id=str(conversation.id) if conversation is not None else None,
        )
        return
    if await reply_blocked_no_usable_unit(
        tenant_uuid, conversation_id=conversation.id if conversation is not None else None
    ):
        return
    if not has_history:
        # The account's identity never had a conversation here: this IS the first time.
        try:
            await process_brain_message_open(ctx, tenant_id, into_external_id)
        except Exception:
            await _release_event(
                _open_ledger_key(tenant_uuid, into_external_id),
                event="brain_message_merge_open_release_failed",
            )
            raise
        if not await _portal_conversation_has(
            tenant_uuid, into_external_id, direction=MessageDirection.OUTBOUND
        ):
            raise RuntimeError("merge_open_not_sent")
        return

    reply = _ReplyContext(
        channel=CHANNEL_BRAIN_MESSAGE,
        conversation_id=conversation.id,
        patient_ref=into_external_id,
        inbound_body="",
        tenant_id=tenant_uuid,
    )
    # Same ledger key as the entry trigger: the screen switches to this very
    # conversation right after the code and announces the entry, and whichever
    # of the two runs first is the one that speaks - the patient never gets the
    # opening twice.
    async with async_session_factory() as session:
        latest = await _latest_message(session, conversation.id)
    quiet = timedelta(minutes=get_settings().PORTAL_ENTRY_QUIET_MINUTES)
    if datetime.now(UTC) - _as_utc(latest.created_at) < quiet:
        # The entry trigger already spoke here (or the conversation is live):
        # the patient lands on that message, never on a second opening.
        logger.info("brain_message_merge_opening_recent", tenant_id=tenant_id)
        return
    entry_key = _enter_ledger_key(conversation.id, latest.id)
    if not await _claim_event(entry_key):
        logger.info("brain_message_merge_opening_already_sent", tenant_id=tenant_id)
        return
    try:
        rendered = await _send_context_opening(
            reply,
            tenant,
            into_external_id,
            redis=ctx.get("redis"),
            source="merged_visit",
        )
    except Exception:
        # The retry must be able to speak: a key left claimed here would turn
        # every later attempt into "already sent" and the patient into silence.
        await _release_event(entry_key, event="brain_message_merge_opening_release_failed")
        raise
    if not rendered:
        await _release_event(entry_key, event="brain_message_merge_opening_release_failed")
        raise RuntimeError("merge_menu_not_sent")
