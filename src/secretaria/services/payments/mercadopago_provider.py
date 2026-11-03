"""Mercado Pago behind the `PaymentProvider` contract (services/payments/provider.py).

The wire lives in `mercadopago.py`; this module translates the Orders API vocabulary to the
provider-neutral types and back. Nothing outside this module and `mercadopago*.py` may read a
Mercado Pago payload.

Facts encoded here (owner's guide z_prompts/REFERENCIA_MERCADO_PAGO_GUIA_DOC_2026-11-02.md, and the
official page https://www.mercadopago.com.br/developers/pt/docs/checkout-api-orders/payment-integration/websites/pix
accessed 2026-11-02):
  * a Pix is `POST /v1/orders` with the CLINIC's OAuth access token; `payer.email` is the only
    required payer field (R14) and the only one sent (no name: the sandbox proof uses
    `payer.first_name` as its own test switch); `payer.identification` is sent only when a
    document was given (field name NAO PROVADO, G1). No `description` is sent at all, so no
    clinical text can leave the system;
  * `transactions.payments[].expiration_time` (ISO 8601 duration) accepts 30 minutes to 30 days:
    a shorter hold is sent as `PT30M` and OUR expiry job voids the order at the hold's end
    (`cancel_charge`). The order-level `expiration_time` is for manual mode only: never sent;
  * the Pix is paid when the order is `processed` with `status_detail` `accredited`;
  * an order can be cancelled only while unpaid; a 404/409 on a cancel is ambiguous and is
    resolved with `get_charge`, never guessed;
  * the notification carries no event id: `event_id` is built from action + order + status.

Idempotency (ruling R3): `X-Idempotency-Key` is `ChargeRequest.external_reference`, our deposit id.
`booking_charge.begin_payment` and `deposit_lifecycle.maybe_create_deposit` draw a fresh uuid4
deposit id per LOGICAL attempt (a new QR is a new deposit, hence a new key); the only repeat of the
same id is `_create_with_one_retry` after a transient failure (timeout/429/5xx), which is exactly
when Mercado Pago wants the SAME key so a lost answer does not create a second order.

HTTP 429 (ruling R4): the client already waits `Retry-After` within its cap and retries once; this
module never waits again. A 429 that escapes is `retryable=True`, reason `rate_limited`.

Failures (prompt item 1): every `ProviderError` carries `reason` (a `FailureReason` from
`failure_reason.classify`), `stage` (`config` / `charge` / `get` / `cancel`) and `code_hint` (the
client's short symbolic code, never text). The one exception is `payer_email_required`: a routine
question for the patient, not a provider failure, so it has no reason (stage `config`). A missing
QR is not an error here (the order exists and must stay voidable): `copy_paste=None`, and
`booking_charge` records it as `qr_unavailable` at stage `qr`, as for Asaas.

Paid amount (ruling R5): `paid_amount_cents` is the GROSS amount the payer paid, never a net or fee
field (`net_received_amount`, `fee`, ... are never read). Order of preference: order
`total_paid_amount`, else the sum of `transactions.payments[].paid_amount`, else `total_amount`
(only for a PAID order: a Pix is all-or-nothing). NAO PROVADO: the official Pix page (above,
accessed 2026-11-02) shows only `total_amount` / `amount` in its example response; the reference
page https://www.mercadopago.com.br/developers/pt/reference/order/online-payments/get-order/get
answered HTTP 404 on 2026-11-02. The first two names come from the plan, not from a fetched doc,
and no sandbox order proved any of them (no test account exists, ruling R11).

Refunds (`ChargeState.refunds`, prompt item 2): "some" when the order's `status` or
`status_detail` is `refunded` / `partially_refunded`; otherwise "absent" (the fail-safe). "none"
is never returned: the official page "Reembolsos e cancelamentos" (section payment-management of
https://www.mercadopago.com.br/developers/pt/docs/checkout-api-orders, accessed 2026-11-02; the
full URL is in the TASK-074 task-6 report, kept out of this file for the D15 source guard)
documents no refund list on the order. NAO PROVADO: that the refund state
shows up in `status`/`status_detail` at all (names from the plan; no sandbox).

`ChargeRequest.notifications_disabled` is Asaas-only (the clinic's test charge, ruling R8): ignored.

There is NO refund method and no `split`/`application_fee` anywhere (decision D15, spec 19).
`payer_email` / `payer_document` are transient: sent, never stored, never logged.
"""

import json
import math
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID

from secretaria.config import get_settings
from secretaria.core.logging import get_logger
from secretaria.services.payments import mp_gate
from secretaria.services.payments.failure_reason import FailureReason, classify
from secretaria.services.payments.mercadopago import MercadoPagoClient, MpError
from secretaria.services.payments.mp_signature import verify_signature
from secretaria.services.payments.provider import (
    ChargeRequest,
    ChargeState,
    CreatedCharge,
    NormalizedPaymentEvent,
    PaymentAccount,
    PaymentStatus,
    ProviderError,
)

logger = get_logger(__name__)

MIN_EXPIRATION_MINUTES = 30
MAX_EXPIRATION_MINUTES = 30 * 24 * 60

_OPEN_STATUSES = frozenset({"created", "processing", "action_required"})
_GONE_STATUSES = frozenset({"canceled", "expired", "failed"})
_RETURNED_MARKERS = frozenset({"refunded", "partially_refunded"})

TokenRefresher = Callable[[UUID, str], Awaitable[str | None]]
# Replaced by tests (and by nothing else): the default is mp_tokens.refresh_in_new_session.
_token_refresher: TokenRefresher | None = None


def client_for(access_token: str) -> MercadoPagoClient:
    """The ONE construction seam of the Orders client (tests monkeypatch it)."""
    return MercadoPagoClient(access_token)


def set_token_refresher(refresher: TokenRefresher | None) -> None:
    global _token_refresher
    _token_refresher = refresher


def _now() -> datetime:
    return datetime.now(UTC)


def _default_refresher() -> TokenRefresher:
    """`mp_tokens.refresh_in_new_session`, imported at call time only because mp_tokens imports
    this module. A failing import is a real defect and propagates: it is never read as "no
    refresher" (every 401 would then silently look like a dead token)."""
    from secretaria.services.payments import mp_tokens

    return mp_tokens.refresh_in_new_session


async def _refresh(tenant_id: UUID, stale_access_token: str) -> str | None:
    """The renewed access token, or None when the refresher has none to give."""
    refresher = _token_refresher or _default_refresher()
    return await refresher(tenant_id, stale_access_token)


def _retryable(status_code: int) -> bool:
    return status_code == 0 or status_code == 429 or status_code >= 500


def _provider_error(exc: MpError, code: str, stage: str) -> ProviderError:
    status = exc.status_code
    return ProviderError(
        "mp_unauthorized" if status == 401 else code,
        status_code=status or None,
        retryable=False if status == 401 else _retryable(status),
        reason=classify(stage, status, exc.code_hint, None),
        stage=stage,
        code_hint=exc.code_hint,
    )


def _failure(
    code: str,
    stage: str,
    status_code: int,
    *,
    retryable: bool = False,
    claim_status: bool = True,
) -> ProviderError:
    """A failure we detect ourselves (no MpError): classified from the status alone.
    `claim_status=False` classifies as `status_code` without reporting an HTTP status that
    Mercado Pago never sent."""
    return ProviderError(
        code,
        status_code=(status_code or None) if claim_status else None,
        retryable=retryable,
        reason=classify(stage, status_code, None, None),
        stage=stage,
    )


def _money(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def _cents(value: object) -> int | None:
    """Mercado Pago sends amounts as decimal strings; go through Decimal (no float drift)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int((Decimal(str(value)) * 100).to_integral_value())
    except (InvalidOperation, ValueError):
        return None


def _parse_iso(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)


def _expiration_minutes(expires_at: datetime | None) -> int:
    if expires_at is None:
        return MIN_EXPIRATION_MINUTES
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    minutes = math.ceil((expires_at - _now()).total_seconds() / 60)
    return max(MIN_EXPIRATION_MINUTES, min(MAX_EXPIRATION_MINUTES, minutes))


def _status(order: Mapping) -> PaymentStatus:
    status = str(order.get("status") or "")
    detail = str(order.get("status_detail") or "")
    if status == "processed":
        if detail == "accredited":
            return PaymentStatus.PAID
        if detail == "partially_refunded":
            return PaymentStatus.REFUNDED
        return PaymentStatus.OTHER
    if status in _OPEN_STATUSES:
        return PaymentStatus.PENDING
    if status in _GONE_STATUSES:
        return PaymentStatus.EXPIRED
    if status == "refunded":
        return PaymentStatus.REFUNDED
    return PaymentStatus.OTHER  # charged_back and anything new: logged and ignored, never guessed


def _returned_entries(order: Mapping) -> str:
    """`ChargeState.refunds` from what the docs let us read (see the module docstring)."""
    markers = {str(order.get("status") or ""), str(order.get("status_detail") or "")}
    return "some" if markers & _RETURNED_MARKERS else "absent"


def _payments(order: Mapping) -> list[dict]:
    transactions = order.get("transactions")
    payments = transactions.get("payments") if isinstance(transactions, dict) else None
    return [p for p in payments if isinstance(p, dict)] if isinstance(payments, list) else []


def _paid_cents(order: Mapping, status: PaymentStatus) -> int | None:
    """GROSS amount paid (ruling R5). Never reads a net or fee field."""
    total_paid = _cents(order.get("total_paid_amount"))
    if total_paid:
        return total_paid
    summed = sum(_cents(p.get("paid_amount")) or 0 for p in _payments(order))
    if summed:
        return summed
    if status is PaymentStatus.PAID:
        return _cents(order.get("total_amount"))  # a Pix is all-or-nothing
    return None


def _body_data_id(raw_body: bytes) -> str | None:
    """`data.id` of the notification body, or None when the body has none."""
    try:
        payload = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        return None
    data = payload.get("data") if isinstance(payload, dict) else None
    value = data.get("id") if isinstance(data, dict) else None
    if value is None or isinstance(value, (bool, dict, list)):
        return None
    return str(value)


def _notification_url(account: PaymentAccount) -> str | None:
    settings = get_settings()
    if mp_gate.notification_mode(settings) != "per_order" or not account.webhook_slug:
        return None
    base = settings.payments_webhook_base_url
    return f"{base}/webhooks/mercadopago/{account.webhook_slug}" if base else None


class MercadoPagoProvider:
    name = "mercadopago"
    # The signature covers the query `data.id`, the request id and ts, never the body's
    # status: a non-PAID event is acted on only once `get_charge` agrees (event_processor).
    webhook_body_trusted = False

    async def _call(
        self,
        account: PaymentAccount,
        operation: Callable[[MercadoPagoClient], Awaitable[Any]],
        failure_code: str,
        stage: str,
    ) -> Any:
        """Run one Orders call with the clinic's token. A 401 renews the token ONCE (under the
        row lock, in its own session) and retries ONCE; a second 401 is `mp_unauthorized`."""
        token = account.access_token
        if not token:
            raise ProviderError("no_access_token", reason=FailureReason.no_account, stage="config")
        try:
            return await operation(client_for(token))
        except MpError as exc:
            if exc.status_code != 401:
                raise _provider_error(exc, failure_code, stage) from exc
            first_401 = exc
        try:
            fresh = await _refresh(account.tenant_id, token)
        except ProviderError as exc:
            # the refresher (mp_tokens) speaks codes only: give the failure the closed reason
            # and this call's stage, or the booking cannot tell "go on without the deposit"
            if exc.reason is None:
                exc.reason = classify(stage, 0, exc.code_hint, None)
                exc.stage = stage
            raise
        if not fresh:
            raise _provider_error(first_401, failure_code, stage)
        try:
            return await operation(client_for(fresh))
        except MpError as exc:
            raise _provider_error(exc, failure_code, stage) from exc

    async def create_pix_charge(
        self, account: PaymentAccount, request: ChargeRequest
    ) -> CreatedCharge:
        if not request.payer_email:
            raise ProviderError("payer_email_required", stage="config")
        if request.amount_cents <= 0:
            raise _failure("invalid_amount", "charge", 400, claim_status=False)
        minutes = _expiration_minutes(request.expires_at)
        amount = _money(request.amount_cents)
        payer: dict = {"email": request.payer_email}
        if request.payer_document:
            # field name NAO PROVADO for the Orders API (proof G1); sent only when given
            payer["identification"] = {"type": "CPF", "number": request.payer_document}
        body: dict = {
            "type": "online",
            "total_amount": amount,
            "external_reference": request.external_reference,
            "processing_mode": "automatic",
            "transactions": {
                "payments": [
                    {
                        "amount": amount,
                        "payment_method": {"id": "pix", "type": "bank_transfer"},
                        "expiration_time": f"PT{minutes}M",
                    }
                ]
            },
            "payer": payer,
        }
        notification_url = _notification_url(account)
        if notification_url:
            body["notification_url"] = notification_url

        order = await self._call(
            account,
            lambda client: client.create_order(body, request.external_reference),
            "charge_failed",
            "charge",
        )
        order_id = order.get("id")
        if not order_id:
            raise ProviderError("charge_missing_id", reason=FailureReason.unknown, stage="charge")
        payments = _payments(order)
        method = (payments[0].get("payment_method") if payments else None) or {}
        copy_paste = (method.get("qr_code") or None) if isinstance(method, dict) else None
        if copy_paste is None:
            logger.warning("mp_qr_missing")  # no id, no body: the caller records qr_unavailable
        return CreatedCharge(
            provider_charge_id=str(order_id),
            copy_paste=copy_paste,
            expires_at=_now() + timedelta(minutes=minutes),
            provider_customer_id=None,
        )

    def verify_webhook(
        self,
        account: PaymentAccount,
        headers: Mapping[str, str],
        raw_body: bytes,
        query: Mapping[str, str] | None = None,
    ) -> bool:
        settings = get_settings()
        if mp_gate.signature_mode(settings) == "hint_only":
            # proof G3 negative: the guards are the charge id and `get_charge`; still, only a
            # body that IS an order webhook passes the filter
            try:
                return bool(self.parse_webhook(raw_body, headers))
            except ValueError:
                return False
        # The signature covers the QUERY `data.id`, not the body: bind the two, or a signed
        # request could carry the body of another order. Absent or different -> refused.
        query_id = (query or {}).get("data.id")
        body_id = _body_data_id(raw_body)
        if not query_id or body_id is None or str(query_id).lower() != body_id.lower():
            return False
        # empty secrets are skipped by verify_signature: no secret at all fails closed
        return verify_signature(
            secrets=[account.webhook_secret or "", settings.MERCADOPAGO_WEBHOOK_SECRET or ""],
            headers=headers,
            query=query,
            tolerance_seconds=mp_gate.ts_tolerance_seconds(settings),
        )

    def parse_webhook(
        self, raw_body: bytes, headers: Mapping[str, str] | None = None
    ) -> list[NormalizedPaymentEvent]:
        try:
            payload = json.loads(raw_body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("not a JSON body") from exc
        if not isinstance(payload, dict):
            raise ValueError("not a JSON object")

        data = payload.get("data")
        kind = payload.get("type")
        if (kind is not None and kind != "order") or not isinstance(data, dict):
            return []
        if data.get("id") is None:
            return []
        order_id = str(data["id"])
        status = _status(data)
        if status is PaymentStatus.PENDING:
            status = PaymentStatus.OTHER  # an event is never PENDING (F1 contract)
        action = str(payload.get("action") or "")
        detail = str(data.get("status_detail") or "")
        event_id = f"{action}:{order_id}:{data.get('status')}:{detail}"[:160]
        return [
            NormalizedPaymentEvent(
                provider=self.name,
                event_id=event_id,
                provider_charge_id=order_id,
                status=status,
                paid_amount_cents=_paid_cents(data, status),
                paid_at=_parse_iso(payload.get("date_created"))
                if status is PaymentStatus.PAID
                else None,
                external_reference=data.get("external_reference") or None,
                event_type=action,
            )
        ]

    async def _fetch_order(self, account: PaymentAccount, provider_charge_id: str) -> dict:
        return await self._call(
            account,
            lambda client: client.get_order(provider_charge_id),
            "get_charge_failed",
            "get",
        )

    async def get_charge(self, account: PaymentAccount, provider_charge_id: str) -> ChargeState:
        order = await self._fetch_order(account, provider_charge_id)
        status = _status(order)
        return ChargeState(
            status=status,
            paid_amount_cents=_paid_cents(order, status) if status is PaymentStatus.PAID else None,
            external_reference=order.get("external_reference") or None,
            refunds=_returned_entries(order),
        )

    async def cancel_charge(self, account: PaymentAccount, provider_charge_id: str) -> None:
        try:
            answer = await self._call(
                account,
                lambda client: client.cancel_order(provider_charge_id),
                "cancel_failed",
                "cancel",
            )
        except ProviderError as exc:
            if exc.status_code not in (404, 409):
                raise
            # 404 or 409 is ambiguous: already cancelled (success), ALREADY PAID (never
            # success: the money is real), a state that cannot be cancelled, or an endpoint
            # that does not exist (proof G7). Ask what the order is; never guess.
            await self._confirm_void(account, provider_charge_id, exc.status_code)
            return
        status = _status(answer) if isinstance(answer, dict) else None
        if status is PaymentStatus.EXPIRED:
            return
        # a 2xx that still says "paid" (or "returned") is never a void: the money is real
        if status in (PaymentStatus.PAID, PaymentStatus.REFUNDED):
            raise _failure("charge_already_paid", "cancel", 409)
        # a 2xx that says neither "gone" nor "paid": only the order itself can tell
        await self._confirm_void(account, provider_charge_id, 0)

    async def _confirm_void(
        self, account: PaymentAccount, provider_charge_id: str, refused_with: int
    ) -> None:
        """Return (success) only when the order is shown gone; raise otherwise."""
        try:
            order = await self._fetch_order(account, provider_charge_id)
        except ProviderError as lookup:
            if lookup.status_code == 404:
                return  # the order does not exist at all: nothing to void
            raise
        status = _status(order)
        if status is PaymentStatus.EXPIRED:
            return
        # paid, refunded or charged back: money moved, retrying the cancel can never succeed
        moved = status in (PaymentStatus.PAID, PaymentStatus.REFUNDED)
        if moved or str(order.get("status") or "") == "charged_back":
            raise _failure("charge_already_paid", "cancel", 409)
        if refused_with:
            raise _failure("cancel_failed", "cancel", refused_with, retryable=True)
        # a 2xx cancel left the order open: no HTTP failure to report, still retryable
        raise _failure("cancel_failed", "cancel", 409, retryable=True, claim_status=False)
