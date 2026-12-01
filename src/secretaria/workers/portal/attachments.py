"""attachments - split out of workers/tasks.py (TASK-023)."""

from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import (
    Tenant,
)
from secretaria.services.entitlements_client import get_entitlements
from secretaria.workers.shared.context import (
    _ReplyContext,
)
from secretaria.workers.shared.payment_notice import send_payment_notice_once
from secretaria.workers.shared.sender import (
    _reply_sender,
    _send_simple_text,
)
from secretaria.workers.shared.unit_gate import reply_blocked_no_usable_unit

logger = get_logger(__name__)


#: The bot's whole answer to a file: transport, not analysis. No OCR, no vision, no
#: summary - reading the file is the clinic's job (that is PreCheck's differentiator
#: for the exams it receives, not a capability of this channel).
ATTACHMENT_RECEIVED_MESSAGE = "Recebi seu arquivo, a equipe da clínica vai conferir."

#: TASK-107 (M01): the file reached a visit that had just been joined into the account and
#: could not be filed under the account's record - never attached to the wrong record, so
#: it is asked for again.
ATTACHMENT_RESEND_MESSAGE = "Não consegui guardar seu arquivo agora. Pode enviá-lo de novo?"

async def _handle_attachment_received(reply: _ReplyContext, redis=None) -> None:
    """Acknowledge a file with the fixed receipt - entitlement-gated, on the channel's
    own sender. The shape of `_handle_service_unavailable`: resolve the tenant the
    context carries, fail closed on entitlement, send through `_reply_sender`. On
    Brain-Message (the only channel a file arrives on) the sender records the row.
    """
    if reply.tenant_id is None:
        logger.error("attachment_receipt_no_tenant")
        return
    async with async_session_factory() as session:
        tenant = await session.get(Tenant, reply.tenant_id)
    if tenant is None:
        logger.error("attachment_receipt_no_tenant", tenant_id=str(reply.tenant_id))
        return
    summary = await get_entitlements(tenant.id, redis)
    if summary is None or not (summary.active and summary.secretaria_enabled):
        logger.warning(
            "bot_reply_suppressed_unentitled",
            tenant_id=str(tenant.id),
            status=summary.status if summary is not None else None,
        )
        # TASK-093: o anexo é mensagem do paciente - recebe só o aviso neutro (1 por dia).
        await send_payment_notice_once(
            reply, tenant=tenant, waba_token=None, summary=summary, redis=redis
        )
        return
    if await reply_blocked_no_usable_unit(tenant.id, conversation_id=reply.conversation_id):
        return
    sender = _reply_sender(reply, tenant, None)
    if sender is None:
        return
    await _send_simple_text(
        reply.patient_ref,
        ATTACHMENT_RESEND_MESSAGE if reply.attachment_lost else ATTACHMENT_RECEIVED_MESSAGE,
        client=sender,
    )
