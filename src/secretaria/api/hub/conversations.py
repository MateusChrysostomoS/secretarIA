"""Doctor hub — per-conversation manual handover control + staff messaging.

GET  /tenants/me/conversations                     - list every conversation
                                                       for the authenticated
                                                       tenant, newest activity
                                                       first. `?mine=true`
                                                       ("Meus pacientes",
                                                       TASK-046) narrows it to
                                                       the viewer's own
                                                       patients - a filter,
                                                       never a permission.
POST /tenants/me/conversations/{id}/handover        - flip a conversation
                                                       between BOT_ACTIVE and
                                                       HUMAN_ACTIVE.
GET  /tenants/me/conversations/{id}/messages        - full thread for one
                                                       conversation, oldest
                                                       first.
GET  /tenants/me/conversations/{id}/appointments    - the conversation's patient's
                                                      whole appointment history
                                                      (TASK-110): every status, split
                                                      into their own and the ones
                                                      booked for someone else; scoped
                                                      like the agenda.
POST /tenants/me/conversations/{id}/messages        - staff sends a message
                                                       from the console: JSON
                                                       text, or multipart with
                                                       ONE file (Brain-Message).
GET  /tenants/me/conversations/{id}/messages/{mid}/media
                                                     - that message's file,
                                                       streamed.
POST /tenants/me/conversations/{id}/messages/read   - staff has seen the
                                                       thread up to a cursor
                                                       (Brain-Message only).

GET  /tenants/me/conversations/{id}/typing          - read automation/patient typing.
POST /tenants/me/conversations/{id}/typing          - staff heartbeat (Portal only).

The state flip itself is never reimplemented here — it goes through
`services/handover.py::HandoverManager`, which also stamps
`last_human_message_at` when a human takes over (that timestamp starts the
inactivity-timeout clock that eventually hands the conversation back to the
bot). The manager flushes but does not commit; this router owns the
transaction boundary, same as `api/hub/professionals.py`.

A takeover from here is the clinic's OWN act, so it never sends the
`human_handoff_alert` mail ("a secretária virtual não conseguiu resolver..."):
that alert is for a handoff the patient or the automation started
(workers/shared/handover.py), when nobody at the clinic knows yet. The
occurrence pointer still rotates (`activate_human_handoff`), so a later
patient/automation handoff is a new occurrence and is alerted as before.

A staff send is recorded the same way `smb_message_echoes` already records a
human reply sent from the WhatsApp app
(`workers/tasks.py::_persist_human_echo`): `Message(direction=OUTBOUND,
sender=MessageSender.HUMAN)` + `HandoverManager.set_human_active`, so the two
paths never diverge in behavior. Delivery goes through `_staff_sender`, which
picks a `services/channel_sender.py::ChannelSender` by `Patient.channel` — the
single place in this router that knows more than one channel exists.
"""

import inspect
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.attachment_http import (
    checked_upload,
    is_multipart,
    read_attachment_form,
    read_json_body,
    refusal,
    stream_attachment,
)
from secretaria.api.hub.deps import get_agenda_viewer, get_current_tenant
from secretaria.core import attachments
from secretaria.core.database import get_session
from secretaria.core.logging import get_logger
from secretaria.models import Tenant
from secretaria.models.conversation import Conversation, HandoverState
from secretaria.models.message import Message, MessageDirection, MessageSender, status_of
from secretaria.models.patient import Patient
from secretaria.schemas.conversation import (
    ConversationAppointmentRead,
    ConversationAppointmentsRead,
    ConversationRead,
    HandoverUpdate,
    InteractiveRead,
    MessageRead,
    MessageSend,
    MessageSendForm,
    MessagesReadMark,
    MessagesReadResult,
    TypingBeat,
    TypingRead,
    attachment_read_or_none,
    interactive_read_or_none,
)
from secretaria.services import media_storage, message_status
from secretaria.services.agenda_visibility import AgendaViewer
from secretaria.services.channel_sender import (
    CHANNEL_BRAIN_MESSAGE,
    RECORDED_MESSAGE_ID,
    BrainMessageSender,
    ChannelSender,
    sender_persists_outbound,
    sender_sends_media,
)
from secretaria.services.doctor_patients import is_patient_of
from secretaria.services.handoff_notification import activate_human_handoff
from secretaria.services.handover import HandoverManager
from secretaria.services.patient_appointment_history import load_patient_history
from secretaria.services.tenant_config import get_waba_token
from secretaria.services.typing_indicator import clear_typing, mark_typing, typing_by
from secretaria.services.whatsapp import TenantWhatsAppCredentialMissing, WhatsAppClient

logger = get_logger(__name__)
router = APIRouter(prefix="/tenants/me/conversations", tags=["hub-conversations"])

# The multipart body `send_message` takes next to JSON: ONE file, an optional caption.
_SEND_FORM_SCHEMA: dict = {
    "type": "object",
    "required": ["file"],
    "properties": {
        "file": {
            "type": "string",
            "format": "binary",
            "description": "JPEG, PNG, WEBP, GIF or PDF (by content), 1 byte to 20 MiB.",
        },
        "body": {"type": "string", "minLength": 1, "description": "Optional caption."},
    },
    "additionalProperties": False,
}


# The list row shows one line of the newest message; the rest stays in the thread.
_PREVIEW_CHARS = 200


@dataclass(frozen=True)
class _ListSignals:
    """What the console list needs beyond the conversation row (see ConversationRead)."""

    needs_human: bool = False
    unread_count: int = 0
    last_message_preview: str | None = None
    last_message_sender: str | None = None


def _read_model(
    conversation: Conversation,
    patient: Patient,
    last_message_at: datetime | None,
    signals: _ListSignals | None = None,
) -> ConversationRead:
    signals = signals or _ListSignals()
    return ConversationRead(
        id=str(conversation.id),
        patient_wa_id=patient.wa_id,
        patient_name=patient.name,
        patient_email=patient.email,
        handover_state=conversation.handover_state.value,
        last_message_at=last_message_at,
        created_at=conversation.created_at,
        needs_human=signals.needs_human,
        unread_count=signals.unread_count,
        last_message_preview=signals.last_message_preview,
        last_message_sender=signals.last_message_sender,
    )


def _preview(body: str | None) -> str | None:
    text = " ".join((body or "").split())
    return text[:_PREVIEW_CHARS] or None


async def _list_signals(
    session: AsyncSession, tenant: Tenant, only: UUID | None = None
) -> dict[UUID, _ListSignals]:
    """Per conversation of `tenant` (or just `only`): who waits, how much, and the preview.

    Three grouped reads for the whole list, never one per row, each joined to
    `Conversation.tenant_id` - no message of another clinic is ever read:

    * the newest patient and staff instants -> `needs_human` (HUMAN_ACTIVE and the
      patient spoke after staff last did - a handoff the patient or the automation
      started leaves staff silent, so it reads as waiting);
    * the patient's messages after the newest outbound one that staff has not marked
      read (`read_at`, set by POST .../messages/read - Brain-Message only) -> `unread_count`;
    * the newest message itself (ties broken by id) -> preview + sender.
    """
    scope = [Conversation.tenant_id == tenant.id]
    if only is not None:
        scope.append(Conversation.id == only)
    inbound = Message.direction == MessageDirection.INBOUND
    outbound = Message.direction == MessageDirection.OUTBOUND
    staff = Message.sender == MessageSender.HUMAN
    times = (
        await session.execute(
            select(
                Message.conversation_id,
                Conversation.handover_state,
                func.max(case((inbound, Message.created_at))).label("last_inbound"),
                func.max(case((staff, Message.created_at))).label("last_staff"),
            )
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(*scope)
            .group_by(Message.conversation_id, Conversation.handover_state)
        )
    ).all()

    last_out = (
        select(
            Message.conversation_id.label("conversation_id"),
            func.max(Message.created_at).label("at"),
        )
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(*scope, outbound)
        .group_by(Message.conversation_id)
        .subquery()
    )
    unread: dict[UUID, int] = {
        conversation_id: count
        for conversation_id, count in (
            await session.execute(
                select(Message.conversation_id, func.count())
                .join(Conversation, Conversation.id == Message.conversation_id)
                .outerjoin(last_out, last_out.c.conversation_id == Message.conversation_id)
                .where(
                    *scope,
                    inbound,
                    Message.read_at.is_(None),
                    or_(last_out.c.at.is_(None), Message.created_at > last_out.c.at),
                )
                .group_by(Message.conversation_id)
            )
        ).all()
    }

    ranked = (
        select(
            Message.conversation_id.label("conversation_id"),
            Message.body.label("body"),
            Message.sender.label("sender"),
            func.row_number()
            .over(
                partition_by=Message.conversation_id,
                order_by=(Message.created_at.desc(), Message.id.desc()),
            )
            .label("rank"),
        )
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(*scope)
        .subquery()
    )
    newest = {
        row.conversation_id: row
        for row in (
            await session.execute(
                select(ranked.c.conversation_id, ranked.c.body, ranked.c.sender).where(
                    ranked.c.rank == 1
                )
            )
        ).all()
    }

    signals: dict[UUID, _ListSignals] = {}
    for conversation_id, handover_state, last_inbound, last_staff in times:
        last = newest.get(conversation_id)
        signals[conversation_id] = _ListSignals(
            needs_human=handover_state == HandoverState.HUMAN_ACTIVE
            and last_inbound is not None
            and (last_staff is None or last_inbound > last_staff),
            unread_count=unread.get(conversation_id, 0),
            last_message_preview=_preview(last.body) if last is not None else None,
            last_message_sender=MessageSender(last.sender).value if last is not None else None,
        )
    return signals


async def _get_conversation(
    session: AsyncSession, tenant: Tenant, conversation_id: str
) -> Conversation:
    try:
        conv_uuid = UUID(conversation_id)
    except ValueError:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found") from None
    conversation = await session.scalar(
        select(Conversation).where(
            Conversation.id == conv_uuid, Conversation.tenant_id == tenant.id
        )
    )
    if conversation is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversation not found")
    return conversation


async def _last_message_at(session: AsyncSession, conversation_id: UUID) -> datetime | None:
    return await session.scalar(
        select(func.max(Message.created_at)).where(Message.conversation_id == conversation_id)
    )


def _interactive_read(message: Message) -> InteractiveRead | None:
    """The row's `interactive` blob in its wire shape, or None (tolerant)."""
    return interactive_read_or_none(message.interactive, message_id=message.id)


def _message_read_model(message: Message) -> MessageRead:
    return MessageRead(
        id=str(message.id),
        direction=message.direction.value,
        sender=message.sender.value,
        body=message.body,
        created_at=message.created_at,
        interactive=_interactive_read(message),
        interactive_reply_id=message.interactive_reply_id,
        attachment=attachment_read_or_none(message.attachment, message_id=message.id),
        status=status_of(message),
        delivered_at=message.delivered_at,
        read_at=message.read_at,
        failure_reason=message.failure_reason,
        updated_at=message.updated_at,
    )


def _extract_wam_id(send_response: dict) -> str | None:
    """Pull the wamid from a Cloud API send response, tolerating bad shapes.

    Mirrors `services/whatsapp.py::_extract_message_id` /
    `workers/tasks.py::_extract_sent_wam_id` — duplicated locally rather than
    imported so `api/` never reaches into another layer's private helper (the
    same 4-line parse is already duplicated once in this codebase for that
    reason).
    """
    try:
        return send_response["messages"][0]["id"]
    except (KeyError, IndexError, TypeError):
        return None


async def _staff_sender(
    session: AsyncSession, tenant: Tenant, conversation: Conversation, patient: Patient
) -> tuple[ChannelSender, str | None]:
    """The sender that delivers a staff reply to `patient`, and the address it takes.

    The staff-side twin of `workers/tasks.py::_reply_sender`, keyed on
    `Patient.channel` because this path holds the patient row rather than a
    `_ReplyContext`. Like it, anything that is not Brain-Message is WhatsApp —
    the column holds only those two values today.

    The two channels disagree about what "delivered" MEANS (the asymmetry
    `services/channel_sender.py` documents as `persists_outbound`):

    - WhatsApp: exactly what this endpoint always did — the tenant's own client,
      failing closed on a missing credential (PROMPT_FIX_21), addressed to
      `wa_id`. Meta carrying the message IS the delivery; the caller writes the
      history row afterwards, from the send response.
    - Brain-Message: `BrainMessageSender` authored as HUMAN, writing into THIS
      request's session. No network leg and no phone number: the patient's
      portal polls `/internal/brain-message/conversations/{external_id}/messages`,
      so the row the sender writes IS the delivery — and because it is only
      flushed, it commits together with the caller's handover flip, or not at
      all (a sender committing on its own connection left a window where the
      reply was delivered but the bot still in charge). `external_id` is passed
      for symmetry; the sender addresses by conversation.

    History: this endpoint first built a `WhatsAppClient` unconditionally, and a
    `brain_message` patient (`wa_id=None` by design, migration `c7e1a4b9d0f3`)
    sent `"to": null` to the Graph API — Meta answered 400, surfaced to the
    console as a 502 (reproduced live 2026-09-09). `5b8bfdf` stopped that by
    skipping the call and writing the row in this router. Routing through the
    channel's own sender instead leaves ONE writer for the Brain-Message row
    format, bot and staff alike, rather than two to keep in step.
    """
    if patient.channel == CHANNEL_BRAIN_MESSAGE:
        sender = BrainMessageSender(
            conversation_id=conversation.id,
            session=session,
            author=MessageSender.HUMAN,
            media_key_prefix=media_storage.object_key_prefix(conversation.tenant_id, patient.id),
        )
        return sender, patient.external_id

    waba_token = await get_waba_token(session, tenant.id)
    return WhatsAppClient.for_tenant(tenant, waba_token), patient.wa_id


# Same code and sentence as GET /calendar/events?mine=true (api/hub/calendar.py).
_NO_OWN_AGENDA = {
    "code": "no_own_agenda",
    "message": "Seu usuário não está ligado a um profissional da clínica.",
}


@router.get("", response_model=list[ConversationRead])
async def list_conversations(
    request: Request,
    mine: bool = Query(
        default=False,
        description=(
            '"Meus pacientes": only conversations whose patient has or had an appointment '
            "with the viewer's own professional (any status but cancelled). A filter, never "
            "a permission: without it every viewer gets the whole clinic."
        ),
    ),
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[ConversationRead]:
    # Spec 2026-10-09 §5.D (owner, replacing the earlier role table): everyone at the
    # clinic sees every conversation. The viewer is read ONLY to answer `mine`; it never
    # narrows the default list, not even for a doctor restricted to his own agenda.
    own = None
    if mine:
        # Resolved only here, so the default list keeps its pre-R8 auth path (no second
        # token check, no new 401). Honours a test override of get_agenda_viewer.
        override = request.app.dependency_overrides.get(get_agenda_viewer)
        if override is not None:
            resolved = override()
            viewer: AgendaViewer = await resolved if inspect.isawaitable(resolved) else resolved
        else:
            viewer = await get_agenda_viewer(
                authorization=request.headers.get("authorization"),
                tenant=tenant,
                session=session,
            )
        own = viewer.professional_id
        if own is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, _NO_OWN_AGENDA)
    # One query: join Conversation -> Patient, LEFT OUTER join a grouped
    # subquery for the most recent message per conversation (regardless of
    # who sent it). No pagination — deliberately minimal for the dashboard.
    last_msg_sub = (
        select(Message.conversation_id, func.max(Message.created_at).label("last_message_at"))
        .group_by(Message.conversation_id)
        .subquery()
    )
    stmt = (
        select(Conversation, Patient, last_msg_sub.c.last_message_at)
        .join(Patient, Patient.id == Conversation.patient_id)
        .outerjoin(last_msg_sub, last_msg_sub.c.conversation_id == Conversation.id)
        .where(Conversation.tenant_id == tenant.id)
        # NULLS LAST is native to SQLite >= 3.30 and Postgres alike, so this
        # stays portable across the sqlite test DB and the real Postgres DB.
        .order_by(last_msg_sub.c.last_message_at.desc().nulls_last())
    )
    if own is not None:
        stmt = stmt.where(is_patient_of(own))
    rows = (await session.execute(stmt)).all()
    signals = await _list_signals(session, tenant)
    return [
        _read_model(conversation, patient, last_message_at, signals.get(conversation.id))
        for conversation, patient, last_message_at in rows
    ]


@router.post("/{conversation_id}/handover", response_model=ConversationRead)
async def update_handover(
    conversation_id: str,
    body: HandoverUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> ConversationRead:
    # Same message for "doesn't exist" and "belongs to another tenant" - don't
    # leak existence across tenants.
    conversation = await _get_conversation(session, tenant, conversation_id)

    manager = HandoverManager(session)
    if body.state == HandoverState.HUMAN_ACTIVE:
        # Staff's own takeover: no handoff alert (module docstring).
        await activate_human_handoff(session, conversation, manager=HandoverManager(session))
    else:
        await manager.set_bot_active(conversation)
    await session.commit()
    await session.refresh(conversation)

    patient = await session.get(Patient, conversation.patient_id)
    last_message_at = await _last_message_at(session, conversation.id)
    signals = await _list_signals(session, tenant, only=conversation.id)
    logger.info(
        "hub_conversation_handover_updated",
        tenant_id=str(tenant.id),
        conversation_id=str(conversation.id),
        state=conversation.handover_state.value,
    )
    return _read_model(conversation, patient, last_message_at, signals.get(conversation.id))


@router.get("/{conversation_id}/messages", response_model=list[MessageRead])
async def list_messages(
    conversation_id: str,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> list[MessageRead]:
    # Same tenant-scoped 404 as every other conversation lookup in this router.
    conversation = await _get_conversation(session, tenant, conversation_id)
    rows = (
        await session.scalars(
            select(Message)
            .where(Message.conversation_id == conversation.id)
            .order_by(Message.created_at.asc())
        )
    ).all()
    return [_message_read_model(message) for message in rows]


@router.get("/{conversation_id}/appointments", response_model=ConversationAppointmentsRead)
async def list_conversation_appointments(
    conversation_id: str,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> ConversationAppointmentsRead:
    """Every appointment of this conversation's patient, for the console's context panel.

    All statuses, past and upcoming, newest first, split into the patient's own (`own`) and the
    ones they booked for someone else (`for_others`, each naming that person). Read-only.

    NOT narrowed by who is looking (owner's decision, 2026-12-02, "Ver todas"): a doctor
    restricted to his own agenda sees the patient's whole history too, colleagues' appointments
    included. The conversation itself is open to everyone at the clinic, as in the rest of this
    router, so the history is no wider than the transcript beside it. Same tenant-scoped 404 as
    every other lookup here.
    """
    conversation = await _get_conversation(session, tenant, conversation_id)
    history = await load_patient_history(session, tenant.id, conversation.patient_id)
    rows = [
        ConversationAppointmentRead(
            id=str(entry.id),
            status=entry.status,
            service=entry.service,
            start=entry.start,
            end=entry.end,
            professional_name=entry.professional_name,
            unit_name=entry.unit_name,
            insurance=entry.insurance,
            attendee_name=entry.attendee_name,
            open_until=entry.open_until,
        )
        for entry in history.entries
    ]
    own = [row for row in rows if row.attendee_name is None]
    for_others = [row for row in rows if row.attendee_name is not None]
    # Counts only: an appointment is health context and an attendee name is a third party's.
    logger.info(
        "hub_conversation_appointments_listed",
        tenant_id=str(tenant.id),
        conversation_id=str(conversation.id),
        own=len(own),
        for_others=len(for_others),
        truncated=history.truncated,
    )
    return ConversationAppointmentsRead(
        own=own,
        for_others=for_others,
        # Never partial by role (owner's decision, 2026-12-02); the console still reads the flag.
        restricted=False,
        truncated=history.truncated,
    )


@router.get("/{conversation_id}/typing", response_model=TypingRead)
async def get_typing(
    conversation_id: str,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> TypingRead:
    """A cheap poll beside the transcript (which is a bare list, with no room for a flag)."""
    conversation = await _get_conversation(session, tenant, conversation_id)
    patient = await session.get(Patient, conversation.patient_id)
    if patient is None or patient.channel != CHANNEL_BRAIN_MESSAGE:
        return TypingRead(typing=False, by=None)
    pool = getattr(request.app.state, "arq_pool", None)
    by = await typing_by(pool, conversation.id, viewer="staff")
    return TypingRead(typing=by is not None, by=by)


@router.post("/{conversation_id}/typing", response_model=TypingBeat)
async def staff_typing(
    conversation_id: str,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> TypingBeat:
    """A heartbeat while a person types in the console: the Portal patient sees "digitando".

    Only a Brain-Message patient has a screen to show it on; a WhatsApp conversation answers
    `applied: false` and nothing is written.
    """
    conversation = await _get_conversation(session, tenant, conversation_id)
    patient = await session.get(Patient, conversation.patient_id)
    if patient is None or patient.channel != CHANNEL_BRAIN_MESSAGE:
        return TypingBeat(applied=False)
    await mark_typing(getattr(request.app.state, "arq_pool", None), conversation.id, "staff")
    return TypingBeat(applied=True)


@router.post("/{conversation_id}/messages/read", response_model=MessagesReadResult)
async def mark_messages_read(
    conversation_id: str,
    body: MessagesReadMark,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> MessagesReadResult:
    """The clinic's staff has seen this thread up to a cursor: the PATIENT's messages
    (inbound) up to it become read, so the patient's portal shows the blue ticks.

    Brain-Message only. A WhatsApp conversation answers `applied: false` and changes
    nothing - deliberately not an error, so the console may call this on every thread it
    opens without knowing the channel: a WhatsApp read is reported to the patient by
    WhatsApp itself, and marking it here would claim a read Meta never confirmed.
    Same tenant-scoped 404 as every other route in this router.
    """
    conversation = await _get_conversation(session, tenant, conversation_id)
    patient = await session.get(Patient, conversation.patient_id)
    if patient is None or patient.channel != CHANNEL_BRAIN_MESSAGE:
        logger.info(
            "hub_conversation_read_not_applicable",
            tenant_id=str(tenant.id),
            conversation_id=str(conversation.id),
            channel=patient.channel if patient is not None else None,
        )
        return MessagesReadResult(marked=0, applied=False)
    cutoff = await message_status.read_cutoff(
        session,
        conversation.id,
        up_to_message_id=body.up_to_message_id,
        up_to=body.up_to,
    )
    marked = 0
    if cutoff is not None:
        marked = await message_status.mark_read(
            session, conversation.id, direction=MessageDirection.INBOUND, cutoff=cutoff
        )
    await session.commit()
    logger.info(
        "hub_conversation_read_marked",
        tenant_id=str(tenant.id),
        conversation_id=str(conversation.id),
        side="staff",
        marked=marked,
        cursor_found=cutoff is not None,
    )
    return MessagesReadResult(marked=marked, applied=True)


@router.post(
    "/{conversation_id}/messages",
    response_model=MessageRead,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": MessageSend.model_json_schema()},
                "multipart/form-data": {"schema": _SEND_FORM_SCHEMA},
            },
        }
    },
)
async def send_message(
    conversation_id: str,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> MessageRead:
    """Staff reply: JSON `{"body"}` for text, or multipart with ONE file (part
    `file`) and an optional caption (`body`) - a file for Brain-Message patients only.

    Neither body is declared on the route, so FastAPI does not read it before the
    hub token is checked (api/attachment_http.py).
    """
    if is_multipart(request):
        return await _send_attachment(conversation_id, request, tenant, session)
    body = await read_json_body(request, MessageSend)
    conversation = await _get_conversation(session, tenant, conversation_id)
    patient = await session.get(Patient, conversation.patient_id)

    # Both 502s come only from the WhatsApp branch — an upstream the clinic
    # depends on. A Brain-Message send is a write into this request's own
    # transaction: if it, or anything after it up to the commit below, fails,
    # the error propagates as the 500 it is and the whole unit of work rolls
    # back — no reply delivered, no takeover — so a retry cannot duplicate it.
    try:
        sender, to = await _staff_sender(session, tenant, conversation, patient)
        send_response = await sender.send_text_message(to=to, body=body.body)
    except TenantWhatsAppCredentialMissing:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "WhatsApp not configured for this tenant"
        ) from None
    except httpx.HTTPError:
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "Failed to deliver message via WhatsApp"
        ) from None

    if sender_persists_outbound(sender):
        # Brain-Message: the sender already wrote the row into this session, and
        # that row IS the delivery (the commit below publishes it together with
        # the takeover). Answer with it; writing here would be a second.
        message = await session.get(Message, UUID(send_response[RECORDED_MESSAGE_ID]))
    else:
        # WhatsApp: the history copy of what Meta carried, in the same shape as
        # `smb_message_echoes` (workers/tasks.py::_persist_human_echo).
        message = Message(
            conversation_id=conversation.id,
            direction=MessageDirection.OUTBOUND,
            sender=MessageSender.HUMAN,
            wam_id=_extract_wam_id(send_response),
            body=body.body,
        )
        session.add(message)
    # A human send always takes the conversation over, whichever channel carried
    # it and whether it came from the WhatsApp app or from here - silently: the
    # person who would be alerted is the one replying (module docstring).
    await activate_human_handoff(session, conversation, manager=HandoverManager(session))
    await session.commit()
    await clear_typing(getattr(request.app.state, "arq_pool", None), conversation.id, "staff")
    await session.refresh(message)

    logger.info(
        "hub_conversation_message_sent",
        tenant_id=str(tenant.id),
        conversation_id=str(conversation.id),
        channel=patient.channel,
    )
    return _message_read_model(message)


async def _send_attachment(
    conversation_id: str, request: Request, tenant: Tenant, session: AsyncSession
) -> MessageRead:
    """The multipart branch of `send_message`: ONE file to a Brain-Message patient.

    Cost order: the conversation and its channel are checked before a byte of the body
    is read, and the read transaction is ENDED before the body is read at the client's
    pace - `get_current_tenant` opened it on this same session, and holding a pooled
    connection through a slow upload is how brain-api once exhausted its pool (its
    CHECKPOINT §6.13). `expire_on_commit` is off (core/database.py), so the rows loaded
    here stay usable after that commit, which has nothing to write.
    """
    try:
        conversation = await _get_conversation(session, tenant, conversation_id)
        patient = await session.get(Patient, conversation.patient_id)
        if patient.channel != CHANNEL_BRAIN_MESSAGE:
            # The clinic sends files to a WhatsApp patient from its own WhatsApp app,
            # never through the bot's outbound (no media send exists on WhatsAppClient).
            raise attachments.AttachmentRefused(attachments.ATTACHMENT_UNSUPPORTED_FOR_CHANNEL)
        await session.commit()
        fields, upload, form = await read_attachment_form(request, MessageSendForm)
        try:
            checked = await checked_upload(upload)
            sender, to = await _staff_sender(session, tenant, conversation, patient)
            if not sender_sends_media(sender):  # Brain-Message only, checked above
                raise attachments.AttachmentRefused(attachments.ATTACHMENT_UNSUPPORTED_FOR_CHANNEL)
            send_response = await sender.send_media(
                to, file=upload.file, attachment=checked, caption=fields.body
            )
        finally:
            await form.close()
    except attachments.AttachmentRefused as refused:
        # By CODE only - never the file's name (it may carry PII) or a byte of it.
        logger.info("hub_attachment_refused", tenant_id=str(tenant.id), code=refused.code)
        raise HTTPException(refused.status_code, refused.detail) from None
    except media_storage.MediaStorageUnavailable:
        raise refusal(attachments.ATTACHMENT_STORAGE_UNAVAILABLE) from None

    message = await session.get(Message, UUID(send_response[RECORDED_MESSAGE_ID]))
    stored_key = message.attachment["r2_object_key"]
    try:
        # A human send always takes the conversation over - a file as much as a text,
        # and as silently (no handoff alert, module docstring).
        await activate_human_handoff(session, conversation, manager=HandoverManager(session))
        await session.commit()
    except Exception:
        # The row rolls back with the session; the bytes would stay behind with nothing
        # pointing at them. Remove them (best effort), then fail exactly as before. The
        # one case this gets wrong is a COMMIT that landed but was reported as failed
        # (connection lost after the server committed): that row's file then answers
        # 404 - rarer, and louder, than a silent orphan.
        await media_storage.delete_object(stored_key)
        raise
    await clear_typing(getattr(request.app.state, "arq_pool", None), conversation.id, "staff")
    await session.refresh(message)
    logger.info(
        "hub_conversation_message_sent",
        tenant_id=str(tenant.id),
        conversation_id=str(conversation.id),
        channel=patient.channel,
        attachment_content_type=checked.kind.content_type,
        attachment_size_bytes=checked.size_bytes,
    )
    return _message_read_model(message)


@router.get(
    "/{conversation_id}/messages/{message_id}/media",
    response_class=Response,
    summary="The file one message carries (staff console)",
    responses={
        200: {
            "description": "The file's bytes, typed by what was stored.",
            "content": {content_type: {} for content_type in attachments.ALLOWED_KINDS},
        },
        404: {"description": "No such file in this tenant's conversation - one answer."},
        503: {"description": "Attachment storage unavailable."},
    },
)
async def get_message_media(
    conversation_id: str,
    message_id: str,
    tenant: Tenant = Depends(get_current_tenant),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Stream a message's file to the clinic's staff - never a storage URL.

    Ownership is decided in ONE query: the message, in THIS conversation, of THIS
    tenant (the hub token's), with a file. Anything else - another clinic's message, a
    message of another conversation, a message without a file, an id that is not a
    UUID - is the same 404, so the route confirms nothing about what exists elsewhere.
    """
    try:
        conv_uuid = UUID(conversation_id)
        msg_uuid = UUID(message_id)
    except ValueError:
        raise refusal(attachments.ATTACHMENT_NOT_FOUND) from None
    row = (
        await session.execute(
            select(Message.id, Message.attachment)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .where(
                Message.id == msg_uuid,
                Message.conversation_id == conv_uuid,
                Conversation.tenant_id == tenant.id,
                Message.attachment.is_not(None),
            )
        )
    ).first()
    # Nothing to write: hand the pooled connection back before streaming.
    await session.close()
    record = (
        attachments.stored_attachment_or_none(row.attachment, message_id=row.id)
        if row is not None
        else None
    )
    return await stream_attachment(record)
