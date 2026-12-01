"""The conversation side of a pending Pix: `FlowState.AWAITING_DEPOSIT` (spec sections 4.2, 9).

While a `before` deposit is open the conversation waits in `AWAITING_DEPOSIT`. The skill
`conversation-flow-state` requires every non-IDLE state to have an exit that does NOT depend on
the patient choosing it. This one has three, none of them the patient:

1. the payment lands -> `fulfillment.py` calls `leave_wait` (the consultation is confirmed);
2. the Pix window ends -> the expiry job runs `on_before_charge_expired` (registered below into
   `jobs.EXPIRY_HOOKS`), which frees the hold, parks the chat on the "choose another time?" card
   and tells the patient;
3. an inbound message arrives after the window (the cron has not run yet, or the worker was
   down) -> the lazy exit in `workers/tasks.py::_persist_inbound_message` uses `is_wait_over`.

The patient's own ways out (`Trocar horario`, `Cancelar reserva`, `/menu`) void the charge
first (`booking_charge.abandon_charge`) so the slot they may still be paying for is never
released while the Pix is payable.

Everything here is tenant-scoped and best-effort where it touches a chat: a patient who cannot be
told is logged, never an error that unwinds the money state.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.logging import get_logger
from secretaria.core.whatsapp_limits import strip_decoration
from secretaria.models import Conversation, FlowState, Patient, PixDeposit, Tenant
from secretaria.models.pix_deposit import DEPOSIT_TIMING_BEFORE, PixDepositStatus
from secretaria.services import tenant_config as cfg
from secretaria.services.payments import (
    booking_charge,
    deposit_lifecycle,
    jobs,
    notify,
    registry,
)
from secretaria.services.payments.provider import PaymentStatus

logger = get_logger(__name__)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


async def current_deposit(
    session: AsyncSession, conversation: Conversation, *, now: datetime | None = None
) -> PixDeposit | None:
    """The `before` deposit of this conversation a tap or a turn of the wait is ABOUT, or None.

    TASK-107 S4 (H-07): the OPEN one (`AWAITING`, window not over) - the newest if several - is
    preferred over any newer one that is already cancelled, expired or paid; the buttons of the
    waiting card carry no charge id, so "the Pix of this conversation" must be the one that can
    still be paid. Only when nothing is open does it fall back to the newest of any status (what
    the lazy exit and the "paid" verdict read)."""
    now = now or datetime.now(UTC)
    base = select(PixDeposit).where(
        PixDeposit.tenant_id == conversation.tenant_id,
        PixDeposit.conversation_id == conversation.id,
        PixDeposit.deposit_timing == DEPOSIT_TIMING_BEFORE,
    )
    open_one = await session.scalar(
        base.where(
            PixDeposit.status == PixDepositStatus.AWAITING,
            or_(PixDeposit.expires_at.is_(None), PixDeposit.expires_at > now),
        )
        .order_by(PixDeposit.created_at.desc())
        .limit(1)
    )
    if open_one is not None:
        return open_one
    return await session.scalar(base.order_by(PixDeposit.created_at.desc()).limit(1))


def _is_open(deposit: PixDeposit, now: datetime) -> bool:
    return deposit.status == PixDepositStatus.AWAITING and (
        deposit.expires_at is None or _aware(deposit.expires_at) > now
    )


async def open_deposits(
    session: AsyncSession, conversation: Conversation, *, now: datetime | None = None
) -> list[PixDeposit]:
    """Every `before` charge of this conversation that can still be paid, newest first."""
    now = now or datetime.now(UTC)
    rows = await session.scalars(
        select(PixDeposit)
        .where(
            PixDeposit.tenant_id == conversation.tenant_id,
            PixDeposit.conversation_id == conversation.id,
            PixDeposit.deposit_timing == DEPOSIT_TIMING_BEFORE,
            PixDeposit.status == PixDepositStatus.AWAITING,
        )
        .order_by(PixDeposit.created_at.desc())
    )
    return [row for row in rows if _is_open(row, now)]


async def tapped_deposit(
    session: AsyncSession, conversation: Conversation, charge_id: UUID
) -> PixDeposit | None:
    """The charge a card's button names, only when it is THIS clinic's `before` charge of THIS
    conversation (whatever its state); anything else is None - never another charge."""
    return await session.scalar(
        select(PixDeposit).where(
            PixDeposit.id == charge_id,
            PixDeposit.tenant_id == conversation.tenant_id,
            PixDeposit.conversation_id == conversation.id,
            PixDeposit.deposit_timing == DEPOSIT_TIMING_BEFORE,
        )
    )


Verdict = Literal["waiting", "paid", "over"]


def wait_verdict(deposit: PixDeposit | None, *, now: datetime | None = None) -> Verdict:
    """What an inbound message in `AWAITING_DEPOSIT` should treat the wait as.

    `waiting`: an open Pix inside its window. `paid`: the money arrived and the consultation is
    being confirmed (it must NEVER be told "your Pix expired"). `over`: nothing left to wait for
    - no deposit, an expired one, or an open one whose window ended (the cron voids the charge on
    its own tick; an inbound that arrives first must not keep the chat parked on a dead Pix).
    """
    if deposit is None:
        return "over"
    if deposit.status == PixDepositStatus.PAID:
        return "paid"
    if deposit.status != PixDepositStatus.AWAITING:
        return "over"
    if deposit.expires_at is not None and _aware(deposit.expires_at) <= (now or datetime.now(UTC)):
        return "over"
    return "waiting"


Tap = Literal["paid", "change", "cancel", "other"]


def _key(text: str | None) -> str:
    return " ".join(strip_decoration(text).casefold().split())


_TAP_BY_ID = {
    "deposit_paid": "paid",
    "deposit_change": "change",
    "deposit_cancel": "cancel",
}
TAP_ID_SEPARATOR = "|"


def split_tap_id(raw: str | None) -> tuple[str | None, UUID | None]:
    """`(button, charge id)` of a waiting-card id (`deposit_paid|<charge id>`, TASK-107 S5 H-10:
    the Portal's card says WHICH charge it is about, like the reminder / release-offer cards).
    The charge is None for the generic id of a card sent before S5, for every WhatsApp tap and
    for a malformed suffix; the button is None when the id is not a waiting-card id."""
    if not raw:
        return None, None
    base, _, suffix = raw.partition(TAP_ID_SEPARATOR)
    if base not in _TAP_BY_ID:
        return None, None
    if not suffix:
        return base, None
    try:
        return base, UUID(suffix)
    except ValueError:
        return base, None


def classify_tap(interactive_reply_id: str | None, body: str | None) -> Tap:
    """Which button of the waiting card the patient tapped (or typed). Matched by the card's
    own ids first and by LABEL otherwise: a WhatsApp tap arrives as its title, and a Portal id
    is revalidated against the cards the conversation offered."""
    base, _ = split_tap_id(interactive_reply_id)
    if base is not None:
        return _TAP_BY_ID[base]  # type: ignore[return-value]
    key = _key(body)
    if key == _key(deposit_lifecycle.LABEL_DEPOSIT_PAID):
        return "paid"
    if key == _key(deposit_lifecycle.LABEL_DEPOSIT_CHANGE):
        return "change"
    if key == _key(deposit_lifecycle.LABEL_DEPOSIT_CANCEL):
        return "cancel"
    return "other"


def park_on_retry(conversation: Conversation) -> None:
    """Leave `AWAITING_DEPOSIT` for the existing "choose another time?" step of the booking
    flow. The selection is kept, so choosing the same slot again is one tap. Mutates only."""
    from secretaria.services.flow_router import STEP_AWAITING_RETRY

    conversation.flow_state = FlowState.SERVICE_CATALOG
    conversation.flow_step = STEP_AWAITING_RETRY


@dataclass(frozen=True)
class PaymentCheck:
    outcome: Literal["paid", "pending", "unknown"]


async def check_paid(
    session: AsyncSession, tenant: Tenant, deposit: PixDeposit, enqueue
) -> PaymentCheck:
    """The patient says they paid: ask the provider (the authority) and, if it agrees, inject
    the SAME synthetic event the reconciliation job would (idempotent), so the promotion runs
    now instead of at the next tick. Never marks anything paid by itself."""
    provider = registry.find_provider(deposit.provider)
    account = await cfg.get_payment_account(session, tenant.id, deposit.provider)
    charge_id = deposit.provider_charge_id
    if provider is None or account is None or not charge_id:
        return PaymentCheck("unknown")
    try:
        state = await provider.get_charge(account, charge_id)
    except Exception as exc:  # noqa: BLE001 - the reconciliation job keeps looking
        logger.warning("payment_check_failed", error_type=type(exc).__name__)
        return PaymentCheck("unknown")
    if state.status is not PaymentStatus.PAID:
        return PaymentCheck("pending")
    if enqueue is not None:
        await jobs.inject_paid_event(session, deposit, state, enqueue)
    return PaymentCheck("paid")


def _clear_selection(conversation: Conversation) -> None:
    conversation.flow_step = None
    conversation.flow_selected_type = None
    conversation.flow_selected_day = None
    conversation.flow_selected_slot = None
    conversation.flow_selected_professional_id = None
    conversation.flow_selected_insurance = None
    conversation.flow_insurance_auto = None
    conversation.flow_attendee_name = None
    conversation.flow_selected_unit_id = None  # TASK-083: the unit of the booking that ended


async def _other_open_deposit(
    session: AsyncSession, conversation: Conversation, deposit: PixDeposit
) -> bool:
    found = await session.scalar(
        select(PixDeposit.id).where(
            PixDeposit.tenant_id == conversation.tenant_id,
            PixDeposit.conversation_id == conversation.id,
            PixDeposit.status == PixDepositStatus.AWAITING,
            PixDeposit.id != deposit.id,
        )
    )
    return found is not None


async def _conversation_of(session: AsyncSession, deposit: PixDeposit) -> Conversation | None:
    if deposit.conversation_id is None:
        return None
    conversation = await session.get(Conversation, deposit.conversation_id)
    if conversation is None or conversation.tenant_id != deposit.tenant_id:
        return None
    return conversation


async def leave_wait(session: AsyncSession, deposit: PixDeposit) -> bool:
    """The deposit is settled (paid and promoted): take its conversation out of
    `AWAITING_DEPOSIT` back to IDLE, clearing the booking selection. A conversation that is no
    longer waiting - or that waits for ANOTHER open deposit - is left alone. Does not commit."""
    conversation = await _conversation_of(session, deposit)
    if conversation is None or conversation.flow_state != FlowState.AWAITING_DEPOSIT:
        return False
    if await _other_open_deposit(session, conversation, deposit):
        return False
    conversation.flow_state = FlowState.IDLE
    _clear_selection(conversation)
    return True


async def on_before_charge_expired(session: AsyncSession, deposit: PixDeposit) -> None:
    """Expiry hook (`jobs.EXPIRY_HOOKS`): the Pix window ended and the charge was voided.

    Frees the reservation, parks the conversation on the existing "choose another time?" retry
    step (the selection is carried, so choosing the same slot again is one tap) and tells the
    patient once (`expired_notice_sent_at`). A patient who already moved on gets no notice.
    """
    if deposit.deposit_timing != DEPOSIT_TIMING_BEFORE:
        return
    await booking_charge.release_hold_of_charge(session, deposit)

    tenant = await session.get(Tenant, deposit.tenant_id)
    conversation = await _conversation_of(session, deposit)
    waiting = (
        conversation is not None
        and conversation.flow_state == FlowState.AWAITING_DEPOSIT
        and not await _other_open_deposit(session, conversation, deposit)
    )
    if waiting:
        park_on_retry(conversation)
    notice_owed = deposit.expired_notice_sent_at is None
    deposit.conversation_id = None
    deposit.expired_notice_sent_at = datetime.now(UTC)
    await session.commit()

    if not (waiting and notice_owed and tenant is not None and deposit.patient_id):
        return
    patient = await session.get(Patient, deposit.patient_id)
    if patient is None or patient.tenant_id != tenant.id:
        return
    from secretaria.services.flow_router import LABEL_RETRY_MENU, LABEL_RETRY_YES

    try:
        await notify.deliver(
            session,
            tenant,
            patient,
            [
                notify.Buttons(
                    deposit_lifecycle.BEFORE_EXPIRED_TEXT,
                    (("retry_yes", LABEL_RETRY_YES), ("retry_menu", LABEL_RETRY_MENU)),
                )
            ],
            conversation_id=conversation.id,
        )
    except notify.DeliveryError as exc:
        logger.warning("payment_expired_notice_undeliverable", code=exc.code)


jobs.register_expiry_hook(on_before_charge_expired)

__all__ = [
    "PaymentCheck",
    "check_paid",
    "classify_tap",
    "current_deposit",
    "leave_wait",
    "on_before_charge_expired",
    "open_deposits",
    "park_on_retry",
    "split_tap_id",
    "tapped_deposit",
    "wait_verdict",
]
