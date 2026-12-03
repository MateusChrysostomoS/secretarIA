"""Send the revisão question and act on its answer (TASK-112; rule: services/revision_offer.py).

The card opens the chat through two doors, the same two as the appointment reminder card: the
patient ENTERS the Portal (`opening._send_context_opening`) or WRITES after a silence
(`turn_router` picks it, `orchestrator` sends it and then answers the message).

The answer is an action button (`actions._handle_action_button`), tapped or typed. The id names an
appointment and is never trusted alone: the visit is looked up again for the patient of the
conversation that answered, in that clinic.

* "Sim" -> the booking flow with the "Revisão", the same doctor and the same attendee already
  chosen: what is left is the unit (when the doctor has several), the convênio, day and time.
* "Não" -> the usual menu question with Agendar / Outro.
"""

from uuid import UUID

from secretaria.ai.formatter import TextBubble
from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import Conversation, FlowState, Tenant
from secretaria.services.attendee import ATTENDEE_SELF
from secretaria.services.booking_scope import BOOKING_TOPOLOGY_MULTI, canonical_service_name
from secretaria.services.flow_router import (
    FlowRouterResult,
    MenuBubble,
    enter_guided_booking,
    main_menu_buttons,
    menu_label,
)
from secretaria.services.revision_offer import (
    ACTION_REVISION_YES,
    REVISION_SERVICE,
    RevisionOffer,
    find_revision_offer,
    revision_buttons,
)
from secretaria.services.tenant_config import get_waba_token, professional_appointment_types
from secretaria.workers.shared.context import _ReplyContext
from secretaria.workers.shared.dispatch import _send_buttons_reply, _send_plain_reply
from secretaria.workers.shared.draft_resolution import DraftContext, _load_draft_context
from secretaria.workers.shared.flow_runner import _apply_flow_result
from secretaria.workers.shared.llm_context import (
    _appointment_calendar,
    _appointment_calendar_target,
)

logger = get_logger(__name__)

NO_LONGER_AVAILABLE_TEXT = "Essa revisão já está marcada ou não está mais disponível."
BOOKING_IN_PROGRESS_TEXT = (
    "Você tem um agendamento esperando o pagamento do sinal. Conclua ou cancele esse agendamento "
    "primeiro; depois é só tocar em Agendar para marcar a revisão."
)
# A Pix is open for this conversation: the wait owns it, and an old card must not cost the patient
# the time they are paying for.
_PAYING = (FlowState.AWAITING_DEPOSIT, FlowState.AWAITING_PAYER_DATA)


async def send_revision_card(
    reply: _ReplyContext,
    *,
    tenant: Tenant,
    waba_token: str | None,
    body: str,
    appointment_id: UUID,
) -> bool:
    return await _send_buttons_reply(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=body,
        buttons=revision_buttons(appointment_id),
        event="revision_offer_sent",
    )


async def send_revision_opening(
    reply: _ReplyContext, *, tenant: Tenant, waba_token: str | None
) -> bool:
    """The card chosen by `turn_router` for this turn, read again now (time passed since)."""
    offer = await _current_offer(reply, tenant, reply.revision_opening_appointment_id)
    if offer is None:
        return False
    return await send_revision_card(
        reply,
        tenant=tenant,
        waba_token=waba_token,
        body=offer.body,
        appointment_id=offer.appointment_id,
    )


async def _current_offer(
    reply: _ReplyContext, tenant: Tenant, appointment_id: UUID | None
) -> RevisionOffer | None:
    if reply.conversation_id is None or appointment_id is None:
        return None
    async with async_session_factory() as session:
        conversation = await session.get(Conversation, reply.conversation_id)
        if (
            conversation is None
            or conversation.tenant_id != tenant.id
            or conversation.patient_id is None
        ):
            return None
        return await find_revision_offer(
            session, tenant, conversation.patient_id, appointment_id=appointment_id
        )


def _menu_result(tenant: Tenant, prefix: str | None = None) -> FlowRouterResult:
    menu = MenuBubble(body=menu_label(tenant), labels=main_menu_buttons())
    return FlowRouterResult(
        action="reply",
        bubbles=[TextBubble(body=prefix), menu] if prefix else [menu],
        flow_state=FlowState.MENU,
    )


async def _booking_result(
    reply: _ReplyContext, ctx: DraftContext, offer: RevisionOffer
) -> FlowRouterResult | None:
    """The booking with service, doctor and attendee chosen; None when the roster changed."""
    doctor = next((p for p in ctx.professionals if p.id == offer.professional_id), None)
    if doctor is None:
        return None
    services = professional_appointment_types(doctor, ctx.tenant_snapshot, ctx.service_catalog)
    service = canonical_service_name(services, REVISION_SERVICE)
    if service is None:
        return None
    async with async_session_factory() as session:
        calendar = await _appointment_calendar(
            session,
            ctx.tenant,
            _appointment_calendar_target(
                {"professional_id": offer.professional_id}, ctx.professional_rows
            ),
        )
    return await enter_guided_booking(
        ctx.tenant_snapshot,
        calendar,
        service,
        conversation_id=reply.conversation_id,
        professional_id=offer.professional_id,
        services=services if ctx.topology == BOOKING_TOPOLOGY_MULTI else None,
        professionals=ctx.professionals,
        attendee_name=offer.attendee_name or ATTENDEE_SELF,
    )


async def handle_revision_answer(
    reply: _ReplyContext, action: str, appointment_id: UUID, redis=None
) -> None:
    """A "Sim" / "Não" to the question. The inbound row that brought it here IS the record that the
    patient answered, so the question is not asked again for this visit whatever happens next."""
    if reply.conversation_id is None:
        return
    async with async_session_factory() as session:
        conversation = await session.get(Conversation, reply.conversation_id)
        tenant = await session.get(Tenant, conversation.tenant_id) if conversation else None
        if tenant is None:
            return
        waba_token = await get_waba_token(session, tenant.id)
        paying = conversation.flow_state in _PAYING
    if paying:
        await _send_plain_reply(
            reply,
            tenant=tenant,
            waba_token=waba_token,
            body=BOOKING_IN_PROGRESS_TEXT,
            event="revision_offer_while_paying",
        )
        return
    result = None
    if action == ACTION_REVISION_YES:
        offer = await _current_offer(reply, tenant, appointment_id)
        ctx = await _load_draft_context(reply, tenant) if offer is not None else None
        if offer is not None and ctx is not None:
            result = await _booking_result(reply, ctx, offer)
        outcome = "booking" if result is not None else "unavailable"
        result = result or _menu_result(tenant, NO_LONGER_AVAILABLE_TEXT)
    else:
        outcome = "declined"
        result = _menu_result(tenant)
    logger.info(
        "revision_offer_answered",
        conversation_id=str(reply.conversation_id),
        tenant_id=str(tenant.id),
        appointment_id=str(appointment_id),
        outcome=outcome,
        flow_step=result.flow_step,
    )
    await _apply_flow_result(
        reply, result, reply.patient_ref, redis=redis, tenant=tenant, waba_token=waba_token
    )
