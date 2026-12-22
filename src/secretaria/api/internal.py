"""Internal service-to-service API (`/internal/*`) — INTERNAL ONLY.

secretaria faces nothing public (see `auth-jwt-multitenant`): no browser, no human, no
JWT ever reaches it. This router is the ONLY inbound *data* surface for sibling Brain Co
services — today brain-api fetching a tenant's appointments and patients to render the
doctor portal. EVERY route is gated by `require_internal_api_key` at the router level, so
there is no anonymous access and no route to forget to protect.

The acting tenant is ALWAYS taken from the URL path and every query is scoped to it
(`WHERE tenant_id = :tenant_id`), so one caller can never read another tenant's rows. The
caller (brain-api) derives that path id from its own validated JWT, never from client
input — the internal network + shared key is the trust boundary, the path id is the scope.

This is a DIFFERENT mechanism from:
  * `services/precheck.py` — the OUTBOUND `X-Internal-Api-Key` we *send* to precheck.
  * `api/admin/panel.py` — the `X-Admin-Token` admin surface (a separate secret).
"""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    Security,
    status,
)
from fastapi.security import APIKeyHeader
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.attachment_http import (
    checked_upload,
    is_multipart,
    read_attachment_form,
    read_json_body,
    stream_attachment,
)
from secretaria.config import get_settings
from secretaria.core import attachments
from secretaria.core.crypto import EncryptionError
from secretaria.core.database import get_session
from secretaria.core.logging import get_logger, short_ref
from secretaria.models import (
    Appointment,
    Conversation,
    HandoverState,
    Message,
    MessageDirection,
    Patient,
    Tenant,
)
from secretaria.models.message import status_of
from secretaria.schemas.conversation import (
    ConversationAppointmentsRead,
    MessagesReadResult,
    attachment_read_or_none,
    interactive_read_or_none,
)
from secretaria.schemas.internal import (
    BrainMessageAck,
    BrainMessageInbound,
    BrainMessageInboundForm,
    BrainMessageMessage,
    BrainMessageMessageList,
    BrainMessageOpen,
    BrainMessageOptionsPage,
    BrainMessageOptionsQuery,
    BrainMessageOtpSilence,
    BrainMessagePatientUpdate,
    BrainMessageReadMark,
    BrainMessageTyping,
    BrainMessageVisitDiscard,
    BrainMessageVisitDiscardOut,
    BrainMessageVisitMerge,
    BrainMessageVisitMergeState,
    BrainMessageVisitMergeStateOut,
    InternalAppointment,
    InternalAppointmentList,
    InternalPatient,
    InternalPatientList,
    PatientInsuranceOverviewOut,
    RegisteredPatientIn,
    RegisteredPatientReady,
    TypingAck,
)
from secretaria.services import (
    list_options,
    media_storage,
    message_status,
    visit_activity,
    visit_merge_queue,
)
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.services.clinic_patients import (
    known_patient,
    link_registered_patient,
    patient_conversation,
)
from secretaria.services.patient_appointment_history import history_read, load_patient_history
from secretaria.services.patient_insurance_overview import patient_insurance_overview
from secretaria.services.portal_otp import (
    HELP_PREFIX,
    OtpConversation,
    scrub_address_text,
    seal_queue_text,
    show_help_address,
)
from secretaria.services.typing_indicator import mark_typing, typing_by as typing_by_for
from secretaria.services.visit_merge import discard_empty_visit

# The read-only loader of the snapshots `flow_router.route()` receives (the hub's
# simulation route reuses it the same way): the options route must rebuild a card's
# list from exactly what the router built it from.
from secretaria.workers.shared.flow_simulation_input import (
    attach_unit_options_for_scopes,
    load_simulation_inputs,
)

logger = get_logger(__name__)

# Declaring the scheme (instead of a bare Header dependency) makes Swagger render the
# "Authorize" lock on these routes; auto_error is off so we return our own status/message.
_internal_key_scheme = APIKeyHeader(
    name="X-Internal-Api-Key",
    auto_error=False,
    description="Service-to-service shared secret. Configure via the INTERNAL_API_KEY env var.",
)


def require_internal_api_key(
    key: Annotated[str | None, Security(_internal_key_scheme)] = None,
) -> None:
    """Gate `/internal/*` on the `X-Internal-Api-Key` shared secret. Fail CLOSED.

    Compared in constant time (`secrets.compare_digest`); the key is NEVER logged.

    Rejection codes are 401/403 (NOT the 503 that `api/admin/panel.py` uses for an
    unconfigured admin token): the internal contract returns 401/403 in every reject
    case, and returning the same family whether the server is unconfigured or the caller
    is wrong avoids advertising server-config state to an unauthenticated caller.

    Accepts INTERNAL_API_KEY_PREVIOUS as well as INTERNAL_API_KEY (any-of) so a key
    can be rotated without downtime: deploy the new value as INTERNAL_API_KEY, keep
    the old one as INTERNAL_API_KEY_PREVIOUS until every caller has switched, then
    drop it. We only ever SEND INTERNAL_API_KEY outbound (services/precheck.py and
    core/subscription.py never send the previous value).
    """
    settings = get_settings()
    expected = settings.INTERNAL_API_KEY
    if not expected:
        # No server-side key => the surface is locked, not "try again later".
        logger.warning("internal_auth_unconfigured")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Internal API not configured.",
        )
    previous = settings.INTERNAL_API_KEY_PREVIOUS
    is_current = bool(key) and secrets.compare_digest(key, expected)
    is_previous = bool(key) and bool(previous) and secrets.compare_digest(key, previous)
    if not (is_current or is_previous):
        # Never log `key` (the candidate secret) — only that auth failed.
        logger.warning("internal_auth_failed")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid internal API key.",
        )


router = APIRouter(
    prefix="/internal",
    tags=["internal"],
    dependencies=[Depends(require_internal_api_key)],
)

_DEFAULT_PAGE = 50
_MAX_PAGE = 200

_INTERNAL_RESPONSES = {
    401: {"description": "Missing or invalid X-Internal-Api-Key."},
    403: {"description": "INTERNAL_API_KEY not configured on the server."},
}


def _appointment_dto(row: Appointment) -> InternalAppointment:
    """Project an Appointment field-by-field (never `model_validate` — no Google ids)."""
    return InternalAppointment(
        id=row.id,
        patient_id=row.patient_id,
        appointment_type=row.appointment_type,
        start_at=row.start_at,
        end_at=row.end_at,
        status=row.status,
        phone=row.phone,
    )


def _patient_dto(row: Patient) -> InternalPatient:
    """Project a Patient field-by-field."""
    return InternalPatient(
        id=row.id,
        name=row.name,
        wa_id=row.wa_id,
        channel=row.channel,
        external_id=row.external_id,
        created_at=row.created_at,
    )


@router.get(
    "/tenants/{tenant_id}/appointments",
    response_model=InternalAppointmentList,
    summary="Appointments for a tenant (internal)",
    description=(
        "Returns the tenant's appointments (lean projection — no Google event ids). "
        "Scoped to the path tenant_id. Requires the X-Internal-Api-Key header."
    ),
    responses=_INTERNAL_RESPONSES,
)
@router.get(
    "/tenants/{tenant_id}/professionals/{professional_id}/appointments",
    response_model=InternalAppointmentList,
)
async def list_tenant_appointments(
    tenant_id: Annotated[UUID, Path(description="Tenant UUID — the only scope.")],
    limit: Annotated[int, Query(ge=1, le=_MAX_PAGE)] = _DEFAULT_PAGE,
    offset: Annotated[int, Query(ge=0)] = 0,
    professional_id: UUID | None = None,
    session: AsyncSession = Depends(get_session),
) -> InternalAppointmentList:
    stmt = (
        select(Appointment)
        .where(Appointment.tenant_id == tenant_id)
        # Dated appointments first (newest start), then undated block-slots; stable tiebreak.
        # `is_(None)` orders portably (False<True) without relying on NULLS LAST syntax.
        .order_by(
            Appointment.start_at.is_(None),
            Appointment.start_at.desc(),
            Appointment.created_at.desc(),
            Appointment.id,
        )
        .limit(limit)
        .offset(offset)
    )
    if professional_id is not None:
        stmt = stmt.where(Appointment.professional_id == professional_id)
    rows = (await session.execute(stmt)).scalars().all()
    logger.info("internal_appointments_listed", tenant_id=str(tenant_id), count=len(rows))
    return InternalAppointmentList(data=[_appointment_dto(row) for row in rows])


@router.get(
    "/tenants/{tenant_id}/patients",
    response_model=InternalPatientList,
    summary="Patients for a tenant (internal)",
    description=(
        "Returns the tenant's patients. Scoped to the path tenant_id. "
        "Requires the X-Internal-Api-Key header."
    ),
    responses=_INTERNAL_RESPONSES,
)
@router.get(
    "/tenants/{tenant_id}/professionals/{professional_id}/patients",
    response_model=InternalPatientList,
)
async def list_tenant_patients(
    tenant_id: Annotated[UUID, Path(description="Tenant UUID — the only scope.")],
    limit: Annotated[int, Query(ge=1, le=_MAX_PAGE)] = _DEFAULT_PAGE,
    offset: Annotated[int, Query(ge=0)] = 0,
    professional_id: UUID | None = None,
    session: AsyncSession = Depends(get_session),
) -> InternalPatientList:
    stmt = (
        select(Patient)
        .where(Patient.tenant_id == tenant_id)
        .order_by(Patient.created_at.desc(), Patient.id)
        .limit(limit)
        .offset(offset)
    )
    if professional_id is not None:
        stmt = stmt.where(
            select(Appointment.id)
            .where(
                Appointment.tenant_id == tenant_id,
                Appointment.professional_id == professional_id,
                Appointment.patient_id == Patient.id,
            )
            .exists()
        )
    rows = (await session.execute(stmt)).scalars().all()
    logger.info("internal_patients_listed", tenant_id=str(tenant_id), count=len(rows))
    return InternalPatientList(data=[_patient_dto(row) for row in rows])


# --------------------------------------------------------------------------
# Brain-Message channel
# --------------------------------------------------------------------------
#
# The second surface a patient can reach a clinic on, alongside WhatsApp. Both
# routes below are called by the brain-api switchboard, which owns the
# patient's end-user session and decides whether a message belongs to
# secretarIA, to PreCheck, or to both. That is why they sit behind the SAME
# `require_internal_api_key` as everything else here rather than growing a
# patient-facing auth of their own: the caller is a service, and the only
# end-user identity involved was validated one hop earlier (`auth-jwt-multitenant`).
#
# Scope discipline is unchanged, just spelled with a different key: every query
# is pinned to `tenant_id` AND the patient's `external_id` AND
# `channel == "brain_message"`, so a caller can no more read another tenant's
# conversation here than it can on the tenant routes above.


_INBOUND_FORM_SCHEMA: dict = {
    "type": "object",
    "required": ["tenant_id", "external_id", "file"],
    "properties": {
        "tenant_id": {"type": "string", "format": "uuid"},
        "external_id": {"type": "string", "minLength": 1, "maxLength": 64},
        "text": {"type": "string", "description": "Optional caption."},
        "patient_name": {"type": "string", "maxLength": 255},
        "interactive_reply_id": {"type": "string"},
        "file": {
            "type": "string",
            "format": "binary",
            "description": "JPEG, PNG, WEBP, GIF or PDF (by content), 1 byte to 20 MiB.",
        },
    },
    "additionalProperties": False,
}

_QUOTA_WINDOW = timedelta(hours=24)


def _arq_pool_or_503(request: Request):
    """The queue, or 503: the caller must learn the message was NOT accepted."""
    arq_pool = getattr(request.app.state, "arq_pool", None)
    if arq_pool is None:
        logger.error("brain_message_arq_pool_unavailable")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Queue unavailable.",
        )
    return arq_pool


async def _inbound_attachment_bytes(
    session: AsyncSession, *, tenant_id: UUID, since: datetime, patient_id: UUID | None = None
) -> int:
    """Bytes PATIENTS stored since `since`, for the clinic or for one of its patients.

    Read from the rows themselves - the quota is as persistent as the messages - through
    the partial index `ix_messages_attachment_created_at` (only rows with a file). Staff
    uploads (OUTBOUND) never count against a patient or the clinic.
    """
    stmt = (
        select(Message.id, Message.attachment)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Conversation.tenant_id == tenant_id,
            Message.direction == MessageDirection.INBOUND,
            Message.attachment.is_not(None),
            Message.created_at >= since,
        )
    )
    if patient_id is not None:
        stmt = stmt.where(Conversation.patient_id == patient_id)
    total = 0
    for message_id, blob in (await session.execute(stmt)).all():
        record = attachments.stored_attachment_or_none(blob, message_id=message_id)
        if record is not None:
            total += record.size_bytes
    return total


async def _enforce_attachment_quota(
    session: AsyncSession, *, tenant_id: UUID, patient_id: UUID, incoming_bytes: int
) -> None:
    """Refuse (429, permanent for today) a file that would pass a daily byte quota.

    brain-api counts uploads per minute, in memory, per process; this is the persisted
    ceiling its CHECKPOINT §4.1 makes an obligation of this side - per patient and, the
    one that binds (an unverified visitor's identity costs one call), per clinic. What is
    counted is what is PERSISTED: a file stored but whose job has not written its row yet
    is not, so concurrent uploads can overshoot by what is in flight - bounded by
    brain-api's per-minute limits and the seconds a job takes.
    """
    settings = get_settings()
    since = datetime.now(UTC) - _QUOTA_WINDOW
    for scope, limit, owner in (
        ("patient", settings.ATTACHMENT_DAILY_BYTES_PER_PATIENT, patient_id),
        ("tenant", settings.ATTACHMENT_DAILY_BYTES_PER_TENANT, None),
    ):
        if limit <= 0:
            continue
        used = await _inbound_attachment_bytes(
            session, tenant_id=tenant_id, since=since, patient_id=owner
        )
        if used + incoming_bytes > limit:
            logger.warning(
                "brain_message_attachment_quota_exceeded",
                tenant_id=str(tenant_id),
                scope=scope,
                used_bytes=used,
                limit_bytes=limit,
            )
            raise attachments.AttachmentRefused(attachments.ATTACHMENT_QUOTA_EXCEEDED)


async def _attachment_gate(
    session: AsyncSession, tenant_id: UUID, external_id: str, incoming_bytes: int
) -> UUID:
    """ONE short read decides whether this file may be stored. Returns the patient's id.

    Consent (LGPD): a file - possibly health data - is refused (409) until THIS patient
    accepted the terms (`Patient.lgpd_accepted_at`, set by the consent gate in
    workers/tasks.py). An unknown patient has accepted nothing either: brain-api opens
    uploads to visitors who never verified an e-mail (its CHECKPOINT §6.3), so a new
    visitor's first message can be text, never a file. Nothing is stored on refusal.
    """
    patient = await session.scalar(
        select(Patient).where(
            Patient.tenant_id == tenant_id,
            Patient.channel == CHANNEL_BRAIN_MESSAGE,
            Patient.external_id == external_id,
        )
    )
    if patient is None or not patient.lgpd_accepted:
        raise attachments.AttachmentRefused(attachments.ATTACHMENT_CONSENT_REQUIRED)
    await _enforce_attachment_quota(
        session, tenant_id=tenant_id, patient_id=patient.id, incoming_bytes=incoming_bytes
    )
    return patient.id


async def _otp_paused(redis, tenant_id: UUID, external_id: str) -> bool:
    try:
        return await OtpConversation(redis, tenant_id, external_id).is_paused()
    except Exception as exc:
        logger.warning("portal_otp_pause_check_failed", error_type=type(exc).__name__)
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Queue unavailable."
        ) from None


_OTP_QUEUE_EXPIRES_SECONDS = 86_400


def _otp_queue_text_args(value: str | None) -> dict:
    try:
        encrypted = seal_queue_text(value)
    except EncryptionError:
        logger.warning("portal_otp_queue_encryption_unavailable")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "Queue unavailable."
        ) from None
    if encrypted is None:
        return {"text": value}
    return {
        "encrypted_text": encrypted,
        # The content is encrypted: it may wait as long as any other job (arq's own default),
        # so a stopped worker does not lose a message only because it carries an "@".
        "_expires": _OTP_QUEUE_EXPIRES_SECONDS,
    }


@router.get("/brain-message/otp-silence", responses=_INTERNAL_RESPONSES)
async def brain_message_otp_silence(
    request: Request,
    tenant_id: UUID,
    external_id: Annotated[str, Query(min_length=1, max_length=64)],
) -> BrainMessageOtpSilence:
    """Read the pause on this authenticated, clinic-scoped visit."""
    redis = _arq_pool_or_503(request)
    return BrainMessageOtpSilence(paused=await _otp_paused(redis, tenant_id, external_id))


async def _inbound_with_attachment(
    request: Request, session: AsyncSession, arq_pool
) -> BrainMessageAck:
    """The multipart branch: validate, gate, store, enqueue - in cost order.

    1. The body, read after auth and capped (413 before a byte past the ceiling is parsed).
    2. The file judged by its CONTENT, again - brain-api judged it too, and that is no
       reason to skip it here (defence in depth).
    3. The gate, in one short read (consent, then quota); the pooled connection goes back
       BEFORE the upload, never held through storage I/O.
    4. The bytes go to R2 HERE, in the API, not in the worker: the job carries a
       reference, never 20 MiB through Redis. If the enqueue then fails, the object is
       removed again.
    Every refusal is logged by CODE and clinic - never the file's name or a byte of it.
    """
    tenant_id: UUID | None = None
    try:
        fields, upload, form = await read_attachment_form(request, BrainMessageInboundForm)
        try:
            tenant_id = fields.tenant_id
            if await _otp_paused(arq_pool, fields.tenant_id, fields.external_id):
                return BrainMessageAck(status="paused")
            text_args = _otp_queue_text_args(fields.text)
            checked = await checked_upload(upload)
            patient_id = await _attachment_gate(
                session, fields.tenant_id, fields.external_id, checked.size_bytes
            )
            await session.close()
            key = media_storage.new_object_key(
                media_storage.object_key_prefix(fields.tenant_id, patient_id)
            )
            try:
                await media_storage.put_object(key, upload.file, checked.kind.content_type)
            except media_storage.MediaStorageUnavailable:
                raise attachments.AttachmentRefused(
                    attachments.ATTACHMENT_STORAGE_UNAVAILABLE
                ) from None
        finally:
            await form.close()
    except attachments.AttachmentRefused as refused:
        logger.info(
            "brain_message_attachment_refused",
            tenant_id=str(tenant_id) if tenant_id is not None else None,
            code=refused.code,
        )
        raise HTTPException(refused.status_code, refused.detail) from None

    try:
        await arq_pool.enqueue_job(
            "process_brain_message_inbound",
            str(fields.tenant_id),
            fields.external_id,
            patient_name=scrub_address_text(fields.patient_name),
            interactive_reply_id=scrub_address_text(fields.interactive_reply_id),
            attachment=attachments.attachment_record(checked, key),
            **text_args,
        )
    except Exception:
        await media_storage.delete_object(key)
        raise
    logger.info(
        "brain_message_inbound_queued",
        tenant_id=str(fields.tenant_id),
        ref=short_ref(fields.external_id),
        attachment_content_type=checked.kind.content_type,
        attachment_size_bytes=checked.size_bytes,
    )
    return BrainMessageAck(status="queued")


@router.post(
    "/brain-message/inbound",
    response_model=BrainMessageAck,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Deliver a Brain-Message patient message (internal)",
    description=(
        "Accepts one inbound message from a patient on the Brain-Message channel and "
        "queues it for the same agent pipeline WhatsApp uses. Returns 202 immediately; "
        "the reply appears on the messages endpoint. `application/json` carries text; "
        "`multipart/form-data` carries ONE file (part `file`: JPEG, PNG, WEBP, GIF or PDF "
        "by content, up to 20 MiB) plus the same fields as form fields, `text` becoming an "
        "optional caption. Refusals of a file are 4xx with "
        '`{"detail": {"code", "message"}}`. Requires the X-Internal-Api-Key header.'
    ),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": BrainMessageInbound.model_json_schema()},
                "multipart/form-data": {"schema": _INBOUND_FORM_SCHEMA},
            },
        }
    },
    responses={
        **_INTERNAL_RESPONSES,
        409: {"description": "A file before the patient accepted the LGPD terms."},
        413: {"description": "The file, or the whole body, is over the 20 MiB ceiling."},
        415: {"description": "The file's content is not one of the five accepted types."},
        422: {"description": "Malformed body, or a file name that contradicts its content."},
        429: {"description": "Daily attachment byte quota (patient or clinic) exhausted."},
        503: {"description": "Queue or attachment storage unavailable."},
    },
)
async def brain_message_inbound(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> BrainMessageAck:
    """Enqueue one Brain-Message turn. ACK FAST — no model call happens here.

    The `whatsapp-webhook-arq` golden rule, applied to a channel Meta has
    nothing to do with: an agent turn takes seconds, so it belongs on the arq
    worker and never inside a request. The temptation to call the pipeline
    inline is real — this handler already has everything it needs — and it is
    exactly the trap that rule exists to prevent, so the new channel gets no
    exception. `process_brain_message_inbound` is registered in
    `workers/arq_worker.py` alongside `process_webhook_event`.

    Fail-closed on a missing queue with 503: the caller must learn the message
    was NOT accepted. Answering 202 with nothing enqueued would silently drop a
    patient's message.

    Two encodings on one path (brain-api CHECKPOINT §4.1). Neither body is declared
    on the route: FastAPI would otherwise read - for a file, spool to disk - the whole
    request before `require_internal_api_key` runs (api/attachment_http.py). A text
    message enqueues exactly the job it always did (no `attachment` argument), so a
    worker that predates files still runs it.
    """
    if is_multipart(request):
        return await _inbound_with_attachment(request, session, _arq_pool_or_503(request))
    payload = await read_json_body(request, BrainMessageInbound)
    arq_pool = _arq_pool_or_503(request)
    if await _otp_paused(arq_pool, payload.tenant_id, payload.external_id):
        return BrainMessageAck(status="paused")
    await arq_pool.enqueue_job(
        "process_brain_message_inbound",
        str(payload.tenant_id),
        payload.external_id,
        patient_name=scrub_address_text(payload.patient_name),
        dedupe_id=scrub_address_text(payload.dedupe_id),
        interactive_reply_id=scrub_address_text(payload.interactive_reply_id),
        **_otp_queue_text_args(payload.text),
    )
    logger.info(
        "brain_message_inbound_queued",
        tenant_id=str(payload.tenant_id),
        # Never the identifier itself (TASK-107 S5, M-18): a short, non-reversible reference.
        ref=short_ref(payload.external_id),
    )
    return BrainMessageAck(status="queued")


async def _brain_message_conversation_started(
    session: AsyncSession, tenant_id: UUID, external_id: str
) -> bool:
    """Has this patient's Portal conversation already carried a message?

    ONE indexed read, and the only thing the open route needs in order to
    choose its status code. The same three-link scope every route here uses
    (tenant, channel, external_id), so an `external_id` that belongs to another
    clinic - or to a WhatsApp patient who happens to share the string - reads
    as "not started" rather than leaking that it exists.

    Deliberately ANY message, inbound or outbound: the question is whether this
    thread has begun at all, and a thread the patient has already written in
    must not be reopened with an unsolicited greeting on top.
    """
    started = await session.scalar(
        select(Message.id)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .join(Patient, Patient.id == Conversation.patient_id)
        .where(
            Conversation.tenant_id == tenant_id,
            Patient.tenant_id == tenant_id,
            Patient.channel == CHANNEL_BRAIN_MESSAGE,
            Patient.external_id == external_id,
        )
        .limit(1)
    )
    return started is not None


@router.post(
    "/brain-message/open",
    response_model=BrainMessageAck,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Open a Brain-Message conversation and greet first (internal)",
    description=(
        "Starts the conversation for a patient who has opened the clinic's portal link "
        "and typed NOTHING, and queues the same first-contact turn an inbound message "
        "would have produced - greeting, then the e-mail question or the terms notice. "
        "202 `queued` when the greeting is on its way; 200 `exists` when this "
        "conversation had already started, in which case NOTHING is sent. Idempotent per "
        "(tenant_id, external_id): a refresh that resumes the same visit produces one "
        "greeting, never two. No inbound message is ever created - the patient did not "
        "write one. Requires the X-Internal-Api-Key header."
    ),
    responses={
        **_INTERNAL_RESPONSES,
        200: {
            "description": "The conversation had already started; nothing was sent.",
            # Spelled out because FastAPI attaches `response_model` only to the
            # route's DECLARED status code (202): without this, a client
            # generated from the published spec sees the `exists` answer as an
            # untyped empty body, which is precisely the branch the caller has
            # to distinguish.
            "content": {"application/json": {"schema": BrainMessageAck.model_json_schema()}},
        },
        422: {"description": "Malformed body."},
        503: {"description": "Queue unavailable."},
    },
)
async def brain_message_open(
    payload: BrainMessageOpen,
    response: Response,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> BrainMessageAck:
    """Queue the unsolicited opening turn. ACK FAST, exactly like `/inbound`.

    The greeting costs a tenant-config load, an entitlement read and a
    brain-api identity probe, so it belongs on the worker for the same reason
    an agent turn does (the `whatsapp-webhook-arq` golden rule). brain-api
    calls this fire-and-forget after committing the visit, so this handler
    must be cheap and must never be the reason a patient's visit fails.

    The read below is the CHEAP half of idempotency and cannot be the whole of
    it: two concurrent opens both see an unstarted conversation. The durable
    half is the worker's `ProcessedEvent` claim
    (`workers/tasks.py::_open_ledger_key`), and it is what actually guarantees
    one greeting.

    Fail-closed on a missing queue with 503, like `/inbound`: answering 202
    with nothing enqueued would promise a greeting that never comes.
    """
    redis = getattr(request.app.state, "arq_pool", None)
    if await _otp_paused(redis, payload.tenant_id, payload.external_id):
        response.status_code = status.HTTP_200_OK
        return BrainMessageAck(status="exists")
    if payload.entry_context is not None or await _brain_message_conversation_started(
        session,
        payload.tenant_id,
        payload.external_id,
    ):
        response.status_code = status.HTTP_200_OK
        # A patient ENTERING a conversation that already has history (owner,
        # 2026-10-05): the worker decides whether the context-aware opening is
        # due (`workers/portal/open.py::_brain_message_entry_decision`) - it
        # stays silent mid-flow, mid-onboarding and right after the last
        # message. Best effort on purpose: the answer is still `exists`, and a
        # Redis hiccup here costs one opening, never the patient's visit.
        await session.close()
        try:
            kwargs = (
                {"entry_context": payload.entry_context.model_dump(mode="json")}
                if payload.entry_context is not None
                else {}
            )
            await _arq_pool_or_503(request).enqueue_job(
                "process_brain_message_enter",
                str(payload.tenant_id),
                payload.external_id,
                **kwargs,
            )
        except Exception as exc:
            logger.warning("brain_message_enter_enqueue_failed", error_type=type(exc).__name__)
        logger.info(
            "brain_message_open_exists",
            tenant_id=str(payload.tenant_id),
            ref=short_ref(payload.external_id),
        )
        return BrainMessageAck(status="exists")

    arq_pool = _arq_pool_or_503(request)
    # Nothing left to read: hand the pooled connection back before the Redis
    # round trip, the same discipline the multipart branch above applies before
    # its upload.
    await session.close()
    try:
        await arq_pool.enqueue_job(
            "process_brain_message_open",
            str(payload.tenant_id),
            payload.external_id,
            patient_name=scrub_address_text(payload.patient_name),
        )
    except Exception as exc:
        # `_arq_pool_or_503` only proves a pool OBJECT exists; the enqueue
        # itself can still fail against Redis, and an uncaught 500 here would
        # contradict this route's own promise to fail closed. The caller is
        # fire-and-forget, so the status code is all it can act on.
        logger.error("brain_message_open_enqueue_failed", error_type=type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Queue unavailable.",
        ) from exc
    logger.info(
        "brain_message_open_queued",
        tenant_id=str(payload.tenant_id),
        ref=short_ref(payload.external_id),
    )
    return BrainMessageAck(status="queued")


@router.post(
    "/brain-message/registered-patients",
    response_model=RegisteredPatientReady,
    summary="Put a patient the clinic registered in its Chat (internal)",
    description=(
        "TASK-112. brain-api calls this when the clinic finishes registering a patient in "
        '"Nova consulta". Creates, if missing, the patient and an EMPTY conversation, so the '
        "clinic's Chat lists them at once. Nothing is sent and no job is queued: the greeting "
        "and the terms still wait for the patient's own first entry. Idempotent; a name or "
        "e-mail already stored is never overwritten. Requires the X-Internal-Api-Key header."
    ),
    responses={**_INTERNAL_RESPONSES, 404: {"description": "Unknown tenant."}},
)
async def registered_patient(
    payload: RegisteredPatientIn,
    session: AsyncSession = Depends(get_session),
) -> RegisteredPatientReady:
    tenant = await session.get(Tenant, payload.tenant_id)
    if tenant is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Tenant not found.")
    patient = await link_registered_patient(
        session,
        tenant,
        external_id=payload.external_id,
        name=payload.name,
        email=payload.email,
    )
    await patient_conversation(session, tenant, patient)
    await session.commit()
    logger.info(
        "registered_patient_ready",
        tenant_id=str(payload.tenant_id),
        ref=short_ref(payload.external_id),
    )
    return RegisteredPatientReady()


@router.patch(
    "/brain-message/patient",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Overwrite a Brain-Message patient's name/e-mail (internal)",
    description=(
        "TASK-113. brain-api forwards a name or e-mail the patient changed in the Portal "
        "account. Finds the patient of THIS clinic by `patient_ref` (the Brain-Message "
        "`external_id` used by /open and /inbound) and OVERWRITES the stored value - unlike "
        "/registered-patients, which only fills blanks. 204 on success, 404 when this clinic "
        "has no such patient. Requires the X-Internal-Api-Key header."
    ),
    responses={
        **_INTERNAL_RESPONSES,
        404: {"description": "Unknown patient at this clinic."},
        422: {"description": "Malformed body."},
    },
)
async def update_brain_message_patient(
    payload: BrainMessagePatientUpdate,
    session: AsyncSession = Depends(get_session),
) -> Response:
    patient = await known_patient(session, payload.tenant_id, payload.patient_ref)
    if patient is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail={"code": "patient_not_found"}
        )
    if payload.name is not None:
        patient.name = payload.name
    if payload.email is not None:
        patient.email = payload.email
    await session.commit()
    # Which fields changed, never their values (PII).
    logger.info(
        "brain_message_patient_updated",
        tenant_id=str(payload.tenant_id),
        ref=short_ref(payload.patient_ref),
        name=payload.name is not None,
        email=payload.email is not None,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get(
    "/brain-message/consultation-history",
    response_model=ConversationAppointmentsRead,
    summary="A Brain-Message patient's own appointment history (internal)",
    description=(
        "TASK-113. brain-api calls this on behalf of a Portal patient; `tenant_id` and "
        "`patient_ref` come from that patient's session. Same body as the console's "
        "`GET /tenants/me/conversations/{id}/appointments` (same order, cap and 'em aberto'), "
        "`restricted` always false. A patient this clinic does not know yet answers 200 with "
        "empty lists. Read-only. Requires the X-Internal-Api-Key header."
    ),
    responses=_INTERNAL_RESPONSES,
)
async def brain_message_consultation_history(
    tenant_id: Annotated[
        UUID, Query(description="Tenant UUID - REQUIRED; from the patient's session.")
    ],
    patient_ref: Annotated[
        str,
        Query(
            min_length=1,
            max_length=64,
            description="The patient's id on the Brain-Message channel (external_id).",
        ),
    ],
    session: AsyncSession = Depends(get_session),
) -> ConversationAppointmentsRead:
    patient = await known_patient(session, tenant_id, patient_ref)
    if patient is None:
        return ConversationAppointmentsRead(own=[], for_others=[], restricted=False)
    body = history_read(await load_patient_history(session, tenant_id, patient.id))
    # Counts only: an appointment is health context and an attendee name is a third party's.
    logger.info(
        "brain_message_consultation_history_listed",
        tenant_id=str(tenant_id),
        ref=short_ref(patient_ref),
        own=len(body.own),
        for_others=len(body.for_others),
        truncated=body.truncated,
    )
    return body


@router.get(
    "/brain-message/conversations/{external_id}/messages",
    response_model=BrainMessageMessageList,
    summary="Messages of one Brain-Message patient (internal)",
    description=(
        "Returns the message history of ONE patient on the Brain-Message channel, "
        "scoped to tenant_id + external_id. Without `since` it returns the NEWEST `limit` "
        "messages, oldest first, and `has_more` says whether older ones exist; `before` "
        "(a `created_at` cursor, e.g. the oldest one already shown) pages further back. "
        "`since` returns only messages CHANGED "
        "(`updated_at`: created, or their delivery status moved) strictly after that "
        "instant, ordered by `updated_at` - a message already fetched comes back when it "
        "is read; upsert by `id`; `has_more` is always false there, and `since` cannot be "
        "combined with `before`. Requires the X-Internal-Api-Key header."
    ),
    responses=_INTERNAL_RESPONSES,
)
async def list_brain_message_messages(
    request: Request,
    response: Response,
    external_id: Annotated[str, Path(description="The patient's id on the Brain-Message channel.")],
    tenant_id: Annotated[UUID, Query(description="Tenant UUID — REQUIRED; the outer scope.")],
    since: Annotated[
        datetime | None,
        Query(
            description=(
                "Return only messages whose `updated_at` is strictly after this instant "
                "(new, or status changed). Next cursor: the largest `updated_at` received."
            )
        ),
    ] = None,
    before: Annotated[
        datetime | None,
        Query(
            description=(
                "Page backwards: only messages created strictly before this instant. "
                "Only valid without `since`."
            )
        ),
    ] = None,
    limit: Annotated[
        int,
        Query(
            ge=1,
            le=_MAX_PAGE,
            description=(
                "Page size. A page never ends INSIDE a group of rows with an equal cursor "
                "timestamp (written together by one transaction), so it may exceed `limit` "
                "by that group: `created_at` groups without `since`, `updated_at` with it."
            ),
        ),
    ] = _DEFAULT_PAGE,
    session: AsyncSession = Depends(get_session),
) -> BrainMessageMessageList:
    """One patient's messages. Both scopes are REQUIRED and both are enforced.

    `tenant_id` is a required query parameter rather than an optional filter on
    purpose: an `external_id` alone is a bearer-like handle, and making the
    tenant optional would turn a guessed id into a cross-tenant read. Requiring
    it means the caller must already know which clinic it is asking about, and
    422s if it does not.

    The scope chain is three links and every one of them is in the SQL: the
    patient is looked up by (tenant_id, channel="brain_message", external_id),
    the conversation by (tenant_id, that patient), and the messages by that
    conversation id. A WhatsApp patient who happens to share the string is not
    reachable here — the channel predicate excludes them.

    An unknown patient returns an empty list, not 404. This endpoint is polled;
    a patient who has been created but whose first turn has not committed yet is
    an ordinary state, not an error, and answering 404 would also confirm to a
    caller which external_ids do not exist.
    """
    if since is not None and before is not None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="`since` and `before` cannot be combined.",
        )
    patient = await session.scalar(
        select(Patient).where(
            Patient.tenant_id == tenant_id,
            Patient.channel == CHANNEL_BRAIN_MESSAGE,
            Patient.external_id == external_id,
        )
    )
    if patient is None:
        logger.info("brain_message_messages_unknown_patient", tenant_id=str(tenant_id))
        return BrainMessageMessageList(data=[])

    found = (
        await session.execute(
            select(Conversation.id, Conversation.handover_state).where(
                Conversation.tenant_id == tenant_id,
                Conversation.patient_id == patient.id,
            )
        )
    ).one_or_none()
    if found is None:
        return BrainMessageMessageList(data=[])
    conversation_id, handover_state = found

    stmt = select(Message).where(Message.conversation_id == conversation_id)
    has_more = False
    if since is None:
        # The first load and every Portal poll: the NEWEST `limit` rows, returned oldest
        # first. Ordering ascending with a LIMIT used to hand back the oldest page and
        # freeze any conversation past `limit` messages (LACUNAS_PORTAL L1). `limit + 1`
        # rows are read only to learn whether older ones exist.
        if before is not None:
            stmt = stmt.where(Message.created_at < before)
        newest_first = list(
            (
                await session.execute(
                    stmt.order_by(Message.created_at.desc(), Message.id.desc()).limit(limit + 1)
                )
            )
            .scalars()
            .all()
        )
        has_more = len(newest_first) > limit
        page = newest_first[:limit]
        if has_more and newest_first[limit].created_at == page[-1].created_at:
            # The caller's next `before` is the oldest `created_at` it received, strict `<`:
            # the rest of a group of equal `created_at` cut by `limit` (one transaction
            # stamps its rows with the same now()) would never be served again. So the page
            # is completed with the rest of that group, as the `since` page below does (it
            # may exceed `limit` by that group), and `has_more` is asked again: the group
            # may have been the oldest one.
            # Column-to-column, not the loaded value re-bound (same reason as below).
            seen = {row.id for row in page}
            group_created_at = (
                select(Message.created_at).where(Message.id == page[-1].id).scalar_subquery()
            )
            group_rest = await session.scalars(
                select(Message)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.created_at == group_created_at,
                )
                .order_by(Message.id.desc())
            )
            page.extend(row for row in group_rest.all() if row.id not in seen)
            has_more = (
                await session.scalar(
                    select(Message.id)
                    .where(
                        Message.conversation_id == conversation_id,
                        Message.created_at < group_created_at,
                    )
                    .limit(1)
                )
                is not None
            )
        rows = list(reversed(page))
    else:
        # The poll: everything that CHANGED since the cursor - new rows and rows whose
        # status moved (`updated_at`, bumped by every write). `created_at` here would
        # never return a message again once fetched, so its ticks would freeze at
        # whatever they were on the first fetch. Ordered by the cursor column.
        stmt = stmt.where(Message.updated_at > since).order_by(Message.updated_at, Message.id)
        rows = list((await session.execute(stmt.limit(limit))).scalars().all())
        if len(rows) == limit:
            # A page never ends INSIDE a group of equal `updated_at`: one read mark stamps
            # every row it touches with the same now(), and the caller's next cursor is the
            # last `updated_at` it received - with a strict `>`, the rest of a group cut by
            # `limit` would never be served again. So the page is completed with the rest
            # of the last row's group (it may exceed `limit` by that group).
            # Column-to-column, not the loaded value re-bound: a datetime round-trip need not
            # compare equal to what the database stored.
            seen = {row.id for row in rows}
            last_updated_at = (
                select(Message.updated_at).where(Message.id == rows[-1].id).scalar_subquery()
            )
            tail = await session.scalars(
                select(Message)
                .where(
                    Message.conversation_id == conversation_id,
                    Message.updated_at == last_updated_at,
                )
                .order_by(Message.id)
            )
            rows.extend(row for row in tail.all() if row.id not in seen)
    logger.info(
        "brain_message_messages_listed",
        tenant_id=str(tenant_id),
        conversation_id=str(conversation_id),
        count=len(rows),
    )
    redis = getattr(request.app.state, "arq_pool", None)
    typing = await typing_by_for(redis, conversation_id, viewer="patient")
    otp = OtpConversation(redis, tenant_id, external_id)
    try:
        paused = await otp.is_paused()
    except Exception as exc:
        logger.warning("portal_otp_pause_read_failed", error_type=type(exc).__name__)
        paused = False  # the thread remains readable when a message cannot be sent
    response.headers["Cache-Control"] = "no-store"
    data = []
    for row in rows:
        body = row.body
        interactive = interactive_read_or_none(row.interactive, message_id=row.id)
        if interactive is not None and interactive.body.startswith(HELP_PREFIX):
            address = await otp.read_card(row.id)
            if address is not None:
                body = show_help_address(body, address) if body is not None else None
                interactive = interactive.model_copy(
                    update={"body": show_help_address(interactive.body, address)}
                )
        data.append(
            BrainMessageMessage(
                id=row.id,
                direction=row.direction,
                sender=row.sender,
                body=body,
                created_at=row.created_at,
                interactive=interactive,
                interactive_reply_id=row.interactive_reply_id,
                attachment=attachment_read_or_none(row.attachment, message_id=row.id),
                status=status_of(row),
                delivered_at=row.delivered_at,
                read_at=row.read_at,
                updated_at=row.updated_at,
            )
        )
    return BrainMessageMessageList(
        data=data,
        has_more=has_more,
        typing=typing is not None and not paused,
        typing_by=None if paused else typing,
        accepts_typing=handover_state == HandoverState.HUMAN_ACTIVE and not paused,
        paused=paused,
    )


@router.post(
    "/brain-message/messages/read",
    response_model=MessagesReadResult,
    summary="The patient has seen their Brain-Message conversation up to a point (internal)",
    description=(
        "Marks the CLINIC's messages (outbound) in this patient's conversation as read, up "
        "to `up_to_message_id` (that message's creation) or `up_to` (an offset-aware "
        "instant) - exactly one. Idempotent: already-read rows are left as they are and not "
        "counted. Scoped to tenant_id + external_id + channel brain_message; an unknown "
        "patient answers `applied: false`, never 404. Requires the X-Internal-Api-Key header."
    ),
    responses={
        **_INTERNAL_RESPONSES,
        422: {"description": "Not exactly one cursor, or a naive `up_to`."},
    },
)
async def mark_brain_message_read(
    payload: BrainMessageReadMark,
    session: AsyncSession = Depends(get_session),
) -> MessagesReadResult:
    """brain-api calls this when the PATIENT's portal shows the conversation.

    The patient is looked up with the same three-link scope as the transcript route
    (tenant, channel, external_id), so a WhatsApp patient can never be marked from here -
    a WhatsApp read is only ever Meta's receipt (services/message_status.py). Unknown
    patient or conversation: `applied: false`, the same answer the transcript gives
    with an empty list, confirming nothing about which ids exist.
    """
    conversation_id = await session.scalar(
        select(Conversation.id)
        .join(Patient, Patient.id == Conversation.patient_id)
        .where(
            Conversation.tenant_id == payload.tenant_id,
            Patient.tenant_id == payload.tenant_id,
            Patient.channel == CHANNEL_BRAIN_MESSAGE,
            Patient.external_id == payload.external_id,
        )
    )
    if conversation_id is None:
        logger.info("brain_message_read_unknown_patient", tenant_id=str(payload.tenant_id))
        return MessagesReadResult(marked=0, applied=False)
    cutoff = await message_status.read_cutoff(
        session,
        conversation_id,
        up_to_message_id=payload.up_to_message_id,
        up_to=payload.up_to,
    )
    marked = 0
    if cutoff is not None:
        marked = await message_status.mark_read(
            session, conversation_id, direction=MessageDirection.OUTBOUND, cutoff=cutoff
        )
    await session.commit()
    logger.info(
        "brain_message_read_marked",
        tenant_id=str(payload.tenant_id),
        conversation_id=str(conversation_id),
        side="patient",
        marked=marked,
        cursor_found=cutoff is not None,
    )
    return MessagesReadResult(marked=marked, applied=True)


@router.get(
    "/brain-message/media/{message_id}",
    response_class=Response,
    summary="The file one Brain-Message message carries (internal)",
    description=(
        "Streams the bytes of a message's file, typed by what was stored. The caller "
        "(brain-api) serves it to the patient; this route never returns a storage URL. "
        "Ownership is checked here, in one query, against tenant_id + external_id. "
        "Requires the X-Internal-Api-Key header."
    ),
    responses={
        **_INTERNAL_RESPONSES,
        200: {
            "description": "The file's bytes.",
            "content": {content_type: {} for content_type in attachments.ALLOWED_KINDS},
        },
        404: {"description": "No such file in this patient's conversation - one answer."},
        503: {"description": "Attachment storage unavailable (retryable)."},
    },
)
async def get_brain_message_media(
    message_id: Annotated[str, Path(description="The message's id (messages.id, a UUID).")],
    tenant_id: Annotated[UUID, Query(description="Tenant UUID — REQUIRED; the outer scope.")],
    external_id: Annotated[
        str,
        Query(min_length=1, max_length=64, description="The patient's Brain-Message id."),
    ],
    session: AsyncSession = Depends(get_session),
) -> Response:
    """The file, only inside its owner's conversation (brain-api CHECKPOINT §4.3).

    THIS route is what stops patient B reading patient A's file - brain-api only
    guarantees that both query values come from the patient's session. So ownership is
    decided in ONE query by (message id, tenant, channel, external_id), never by id first
    and a comparison after. A message of another patient or clinic, one without a file,
    an unknown or malformed id: the same 404, confirming nothing.
    """
    try:
        message_uuid: UUID | None = UUID(message_id)
    except ValueError:
        message_uuid = None
    record = None
    if message_uuid is not None:
        row = (
            await session.execute(
                select(Message.id, Message.attachment)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .join(Patient, Patient.id == Conversation.patient_id)
                .where(
                    Message.id == message_uuid,
                    Conversation.tenant_id == tenant_id,
                    Patient.tenant_id == tenant_id,
                    Patient.channel == CHANNEL_BRAIN_MESSAGE,
                    Patient.external_id == external_id,
                    Message.attachment.is_not(None),
                )
            )
        ).first()
        if row is not None:
            record = attachments.stored_attachment_or_none(row.attachment, message_id=row.id)
    # Nothing to write: hand the pooled connection back before streaming.
    await session.close()
    if record is None:
        logger.info("brain_message_media_not_found", tenant_id=str(tenant_id))
    return await stream_attachment(record)


@router.post(
    "/brain-message/messages/{message_id}/options",
    response_model=BrainMessageOptionsPage,
    summary="One page of a Portal list card's options, optionally searched (internal)",
    description=(
        "A Portal catalogue card (services, doctors, convênios) carries page 1 of its list; "
        "this route serves the rest, 10 at a time, and searches the WHOLE list with `q`. "
        "A POST with everything in the JSON body: the search text is what the patient typed, "
        "and a URL ends up in every access log on the way. The list is rebuilt from the "
        "card's own stored pointer, so the caller cannot choose what is listed. Ownership is "
        "checked in one query against tenant_id + external_id. Requires the "
        "X-Internal-Api-Key header."
    ),
    responses={
        **_INTERNAL_RESPONSES,
        404: {"description": "No such list card in this patient's conversation - one answer."},
        422: {"description": "invalid_cursor, or page_size outside 1..10."},
    },
)
async def get_brain_message_options(
    message_id: Annotated[str, Path(description="The card's message id (messages.id, a UUID).")],
    payload: BrainMessageOptionsQuery,
    session: AsyncSession = Depends(get_session),
) -> BrainMessageOptionsPage:
    """Page / search one card's list, only inside its owner's conversation (TASK-082).

    Same one-query ownership as the media route: a card of another patient or clinic,
    an inbound row, a card without a pointer (sent before TASK-082, or not a catalogue
    list), an unknown or malformed id - the same 404, confirming nothing. `q` is the
    patient's own words: it is never logged, not even its length.
    """
    tenant_id, external_id, cursor = payload.tenant_id, payload.external_id, payload.cursor
    try:
        list_options.decode_cursor(cursor)
    except list_options.InvalidCursor:
        raise HTTPException(status_code=422, detail={"code": "invalid_cursor"}) from None
    try:
        message_uuid: UUID | None = UUID(message_id)
    except ValueError:
        message_uuid = None
    source = None
    if message_uuid is not None:
        card = await session.scalar(
            select(Message.interactive)
            .join(Conversation, Conversation.id == Message.conversation_id)
            .join(Patient, Patient.id == Conversation.patient_id)
            .where(
                Message.id == message_uuid,
                Message.direction == MessageDirection.OUTBOUND,
                Conversation.tenant_id == tenant_id,
                Patient.tenant_id == tenant_id,
                Patient.channel == CHANNEL_BRAIN_MESSAGE,
                Patient.external_id == external_id,
                Message.interactive.is_not(None),
            )
        )
        source = list_options.stored_source(card)
    tenant = await session.get(Tenant, tenant_id) if source is not None else None
    if source is None or tenant is None:
        logger.info("brain_message_options_not_found", tenant_id=str(tenant_id))
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail={"code": "options_not_found"}
        )
    # The same snapshots the flow router built the card from (THIS tenant's only).
    inputs = await load_simulation_inputs(session, tenant)
    # The services-at-unit list (TASK-083) needs the doctors' units and marks.
    await attach_unit_options_for_scopes(session, tenant, inputs, [source["scope"]])
    await session.close()
    page = list_options.options_page(
        source["kind"],
        source["scope"],
        inputs.tenant,
        inputs.professionals,
        cursor=cursor,
        page_size=payload.page_size,
        q=payload.q,
    )
    return BrainMessageOptionsPage(items=page.items, next_cursor=page.next_cursor, total=page.total)


@router.post(
    "/brain-message/typing",
    response_model=TypingAck,
    summary="The patient is typing - recorded only while a human conducts (internal)",
    description=(
        "A heartbeat from the patient's client. Recorded ONLY when a human conducts the "
        "conversation (the clinic's console is the only reader); with the automation "
        "conducting nothing is written and `applied` is false. Unknown patient: `applied: "
        "false`, never 404. Requires the X-Internal-Api-Key header."
    ),
    responses=_INTERNAL_RESPONSES,
)
async def patient_typing(
    payload: BrainMessageTyping,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> TypingAck:
    found = (
        await session.execute(
            select(Conversation.id, Conversation.handover_state)
            .join(Patient, Patient.id == Conversation.patient_id)
            .where(
                Conversation.tenant_id == payload.tenant_id,
                Patient.tenant_id == payload.tenant_id,
                Patient.channel == CHANNEL_BRAIN_MESSAGE,
                Patient.external_id == payload.external_id,
            )
        )
    ).one_or_none()
    if found is None:
        return TypingAck(applied=False)
    conversation_id, handover_state = found
    if handover_state != HandoverState.HUMAN_ACTIVE:
        return TypingAck(applied=False)
    await mark_typing(getattr(request.app.state, "arq_pool", None), conversation_id, "patient")
    return TypingAck(applied=True)


@router.post(
    "/brain-message/visits/merge",
    response_model=BrainMessageAck,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Ask to join a Portal visit into an existing account (internal)",
    description=(
        "brain-api calls this after a visit's code proved an address that already had an "
        "identity at the clinic - at the code check (`browser_completed: false`, an early "
        "request) and again at `/pending/complete` (`browser_completed: true`; ABSENT, the legacy "
        "body of the old brain-api that asks only after the complete, reads as `true`). The "
        "request is recorded as a durable queue row FIRST (idempotent: never demotes a merged "
        "one, `browser_completed` is stamped once) and the join job is enqueued; returns 202 "
        "immediately, even when the queue refuses the job (the row stays and the sweep runs it). "
        "The state of the join is read with `/visits/merge-state`. Requires the X-Internal-Api-Key "
        "header."
    ),
    responses={**_INTERNAL_RESPONSES, 422: {"description": "Visit and account are the same."}},
)
async def merge_brain_message_visit_route(
    payload: BrainMessageVisitMerge,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> BrainMessageAck:
    if payload.visit_external_id == payload.into_external_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A visit cannot be merged into itself.",
        )
    # S4 (M-08): the request is a ROW first. Without a queue (no pool, or it refuses the job) the
    # answer is still 202: the row is durable and the sweep (every 15 s) runs it as soon as a
    # worker can - a 503 here would only make brain-api lose the request.
    await visit_merge_queue.ensure_request(
        session,
        payload.tenant_id,
        payload.visit_external_id,
        payload.into_external_id,
        browser_completed=payload.browser_switched,
    )
    await session.commit()
    pool = getattr(request.app.state, "arq_pool", None)
    enqueued = False
    if pool is not None:
        try:
            # Always enqueued (no push lock): an explicit request is never swallowed, and a
            # duplicate job is harmless - the row's lock serialises the runs.
            await pool.enqueue_job(
                "merge_brain_message_visit",
                str(payload.tenant_id),
                payload.visit_external_id,
                payload.into_external_id,
            )
            enqueued = True
        except Exception as exc:  # noqa: BLE001 - the row is saved; the sweep takes over
            logger.warning("brain_message_merge_enqueue_failed", error=type(exc).__name__)
    else:
        logger.warning("brain_message_merge_no_queue_row_kept")
    logger.info(
        "brain_message_visit_merge_queued",
        tenant_id=str(payload.tenant_id),
        browser_completed=payload.browser_switched,
        enqueued=enqueued,
    )
    return BrainMessageAck(status="queued")


@router.post(
    "/brain-message/visits/merge-state",
    response_model=BrainMessageVisitMergeStateOut,
    summary="Has this Portal visit been joined into the account yet? (internal)",
    description=(
        "brain-api polls this every ~4 s while the Portal waits. `none`: nothing to wait for "
        "(the visit never accepted the terms) - switch now. `waiting`: the visit is not quiet "
        "(a payment or a question in flight) or the join keeps failing - stay on the visit. "
        "`merging`: quiet, the join was nudged - show the loading message. `merged`: "
        "done - switch. Cheap: indexed reads and one Redis read, no lock; logs no identifier. "
        "Requires the X-Internal-Api-Key header."
    ),
    responses={**_INTERNAL_RESPONSES, 422: {"description": "Visit and account are the same."}},
)
async def brain_message_visit_merge_state(
    payload: BrainMessageVisitMergeState,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> BrainMessageVisitMergeStateOut:
    if payload.visit_external_id == payload.into_external_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="A visit cannot be merged into itself.",
        )
    pool = getattr(request.app.state, "arq_pool", None)
    answer = await visit_merge_queue.answer_merge_state(
        session,
        pool,
        payload.tenant_id,
        payload.visit_external_id,
        payload.into_external_id,
    )
    if answer.push and pool is not None:
        # The visit is quiet: nudge the queue (no duplicate in a burst of polls). Best effort -
        # the sweep (every 15 s) is the safety net.
        if await visit_activity.claim_push(pool, payload.tenant_id, payload.visit_external_id):
            try:
                await pool.enqueue_job(
                    "merge_brain_message_visit",
                    str(payload.tenant_id),
                    payload.visit_external_id,
                    payload.into_external_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("brain_message_merge_push_failed", error=type(exc).__name__)
    logger.info(
        "brain_message_visit_merge_state",
        tenant_id=str(payload.tenant_id),
        state=answer.state,
    )
    return BrainMessageVisitMergeStateOut(state=answer.state)


@router.post(
    "/brain-message/visits/discard",
    response_model=BrainMessageVisitDiscardOut,
    summary="Retention: discard a Portal visit that only opened the link (internal)",
    description=(
        "brain-api's retention job (TASK-042) calls this for a visit older than 24 h with no "
        "e-mail and no verification, BEFORE deleting its own rows. Synchronous: 200 means "
        "this side is clean (`discarded` now, or `absent` already) and brain-api may delete "
        "its side. 409 `visit_not_empty` means the patient wrote, booked or holds a slot: "
        "nothing is deleted and brain-api must keep the visit. Idempotent. Requires the "
        "X-Internal-Api-Key header."
    ),
    responses={
        **_INTERNAL_RESPONSES,
        409: {"description": "The visit has a patient message, an appointment or a live hold."},
    },
)
async def discard_brain_message_visit_route(
    payload: BrainMessageVisitDiscard,
    session: AsyncSession = Depends(get_session),
) -> BrainMessageVisitDiscardOut:
    result = await discard_empty_visit(session, payload.tenant_id, payload.external_id)
    if result.status == "not_empty":
        await session.rollback()
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="visit_not_empty")
    await session.commit()
    logger.info(
        "brain_message_visit_retention_discard",
        tenant_id=str(payload.tenant_id),
        status=result.status,
    )
    return BrainMessageVisitDiscardOut(status=result.status)


@router.get(
    "/brain-message/insurance-overview",
    response_model=PatientInsuranceOverviewOut,
    summary="The clinic's convenios as a patient may see them (internal)",
    description=(
        "TASK-053 (owner decision 2026-10-12). brain-api calls this on behalf of a Portal "
        "patient; `tenant_id` comes from that patient's session. Returns the convenios of the "
        "list the booking flow offers that carry the clinic's own note (TASK-085 R U1b: a plan "
        "without a note is left out; `plans` may be empty), and the clinic's one Pix deposit "
        "rule (TASK-085 R D-R12: a convenio never exempts it, so there is no per-plan deposit "
        "nor per-plan payment text). Never ids, doctors, catalog notes or patient data. "
        "Read-only. Requires the X-Internal-Api-Key header."
    ),
    responses={**_INTERNAL_RESPONSES, 404: {"description": "Unknown tenant."}},
)
async def brain_message_insurance_overview(
    tenant_id: Annotated[
        UUID, Query(description="Tenant UUID - REQUIRED; from the patient's session.")
    ],
    session: AsyncSession = Depends(get_session),
) -> PatientInsuranceOverviewOut:
    overview = await patient_insurance_overview(session, tenant_id)
    if overview is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail={"code": "tenant_not_found"}
        )
    return PatientInsuranceOverviewOut.model_validate(overview)
