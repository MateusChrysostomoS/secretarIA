"""Shared helpers for the Mercado Pago tests (TASK-074). Not a test module.

`sign` is an INDEPENDENT oracle of the signature scheme (it does not import the
implementation): a test that signs with it and verifies with `mp_signature` proves the two
agree on the documented manifest, not that the code agrees with itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from typing import Any

WEBHOOK_SECRET = "mp-app-webhook-secret-0123456789"
ACCESS = "APP_USR-access-secret-0123456789"
REFRESH = "TG-refresh-secret-0123456789"
CODE = "TG-authorization-code-0123456789"

# (status, status_detail) of an order in each state the tests need (Orders API, verified names).
ORDER_STATES = {
    "open": ("action_required", "waiting_transfer"),
    "paid": ("processed", "accredited"),
    "expired": ("expired", "expired"),
    "canceled": ("canceled", "canceled_transaction"),
    "refunded": ("refunded", "refunded"),
}


def money(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def sign(secret: str, *, data_id: str | None, request_id: str | None, ts_ms: int) -> str:
    """The `x-signature` header value for the documented manifest."""
    manifest = ""
    if data_id:
        manifest += f"id:{data_id.lower()};"
    if request_id:
        manifest += f"request-id:{request_id};"
    manifest += f"ts:{ts_ms};"
    digest = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return f"ts={ts_ms},v1={digest}"


def mp_order(
    state: str = "open",
    *,
    order_id: str = "pay_1",
    amount_cents: int = 6000,
    reference: str = "ref-1",
    paid_cents: int | None = None,
) -> dict:
    """A `GET /v1/orders/{id}` body for `state` (open | paid | expired | canceled | refunded)."""
    status, detail = ORDER_STATES[state]
    paid = (paid_cents if paid_cents is not None else amount_cents) if state == "paid" else 0
    payments = [
        {
            "id": "PAY-1",
            "status": status,
            "status_detail": detail,
            "amount": money(amount_cents),
            "paid_amount": money(paid),
        }
    ]
    return {
        "id": order_id,
        "type": "online",
        "status": status,
        "status_detail": detail,
        "external_reference": reference,
        "total_amount": money(amount_cents),
        "total_paid_amount": money(paid),
        "transactions": {"payments": payments},
    }


def order_webhook(
    kind: str,
    *,
    order_id: str = "pay_1",
    amount_cents: int = 6000,
    reference: str = "ref-1",
    paid_cents: int | None = None,
    secret: str = WEBHOOK_SECRET,
    ts_ms: int | None = None,
    request_id: str = "req-1",
    user_id: str = "seller-1",
    sign_it: bool = True,
) -> tuple[dict, bytes, dict]:
    """An Orders webhook (headers, raw body, query). kind: paid | expired | refunded | other."""
    state = {"paid": "paid", "expired": "expired", "refunded": "refunded", "other": "open"}[kind]
    order = mp_order(
        state,
        order_id=order_id,
        amount_cents=amount_cents,
        reference=reference,
        paid_cents=paid_cents,
    )
    body = {
        "action": f"order.{order['status']}",
        "api_version": "v1",
        "application_id": "app-1",
        "date_created": "2026-09-29T13:00:00.000-03:00",
        "live_mode": False,
        "type": "order",
        "user_id": user_id,
        "data": {
            key: order[key]
            for key in (
                "id",
                "status",
                "status_detail",
                "external_reference",
                "total_amount",
                "total_paid_amount",
                "transactions",
            )
        },
    }
    ts = ts_ms if ts_ms is not None else int(time.time() * 1000)
    headers = {"content-type": "application/json", "x-request-id": request_id}
    if sign_it:
        headers["x-signature"] = sign(secret, data_id=order_id, request_id=request_id, ts_ms=ts)
    return headers, json.dumps(body).encode(), {"data.id": order_id.lower()}


class FakeMercadoPagoClient:
    """The Orders API surface the provider uses. Every failure is injectable per method name.
    There is deliberately NO refund method: any code that wanted one would fail loudly."""

    def __init__(
        self,
        *,
        order: dict | None = None,
        errors: dict[str, Exception] | None = None,
        created_id: str = "ORDERFAKE1",
        qr: str | None = "00020126mpcopiaecola6304ABCD",
    ) -> None:
        self.order = order if order is not None else mp_order("open")
        self.errors = errors or {}
        self.created_id = created_id
        self.qr = qr
        self.calls: list[tuple] = []

    def _maybe_raise(self, name: str) -> None:
        if name in self.errors:
            raise self.errors[name]

    async def create_order(self, body: dict, idempotency_key: str) -> dict:
        self.calls.append(("create_order", body, idempotency_key))
        self._maybe_raise("create_order")
        method = {"id": "pix", "type": "bank_transfer", "ticket_url": "https://mp.example.test/t"}
        if self.qr is not None:
            method["qr_code"] = self.qr
        return {
            "id": self.created_id,
            "status": "action_required",
            "status_detail": "waiting_transfer",
            "external_reference": body["external_reference"],
            "total_amount": body["total_amount"],
            "transactions": {
                "payments": [
                    {"id": "PAYFAKE", "status": "action_required", "payment_method": method}
                ]
            },
        }

    async def get_order(self, order_id: str) -> dict:
        self.calls.append(("get_order", order_id))
        self._maybe_raise("get_order")
        return dict(self.order)

    async def cancel_order(self, order_id: str) -> dict:
        self.calls.append(("cancel_order", order_id))
        self._maybe_raise("cancel_order")
        return {"id": order_id, "status": "canceled"}

    def called(self, name: str) -> int:
        return sum(1 for call in self.calls if call[0] == name)


class FakeMercadoPagoOAuth:
    """The OAuth token endpoint. `refresh` hands out a NEW pair every call (like the real one),
    numbered so a test can tell exactly which call produced the stored pair."""

    def __init__(
        self,
        *,
        exchange: dict | None = None,
        errors: dict[str, Exception] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.exchange = (
            exchange
            if exchange is not None
            else {
                "access_token": ACCESS,
                "refresh_token": REFRESH,
                "expires_in": 15552000,
                "user_id": 123456789,
                "scope": "offline_access read write",
            }
        )
        self.errors = errors or {}
        self.delay = delay
        self.calls: list[tuple] = []
        self.refreshes = 0

    async def exchange_code(self, code: str, *, redirect_uri: str, code_verifier: str) -> dict:
        self.calls.append(("exchange_code", code, redirect_uri, code_verifier))
        if "exchange_code" in self.errors:
            raise self.errors["exchange_code"]
        return dict(self.exchange)

    async def refresh(self, refresh_token: str) -> dict[str, Any]:
        self.calls.append(("refresh", refresh_token))
        if self.delay:
            await asyncio.sleep(self.delay)
        if "refresh" in self.errors:
            raise self.errors["refresh"]
        self.refreshes += 1
        return {
            "access_token": f"{ACCESS}-n{self.refreshes}",
            "refresh_token": f"{REFRESH}-n{self.refreshes}",
            "expires_in": 15552000,
        }

    def called(self, name: str) -> int:
        return sum(1 for call in self.calls if call[0] == name)


# --- Task 9 (OAuth completion), appended per R13 -------------------------------------------
# The real `MercadoPagoOAuthClient.exchange_code` takes `test_token` (R1: sandbox credentials
# when the platform environment is `test`). The fake above predates it; this wrapper accepts
# the keyword WITHOUT changing the recorded `calls` tuple shape, and records it in `test_tokens`.
_fake_exchange_code_without_test_token = FakeMercadoPagoOAuth.exchange_code


async def _fake_exchange_code(
    self, code: str, *, redirect_uri: str, code_verifier: str, test_token: bool = False
) -> dict:
    self.__dict__.setdefault("test_tokens", []).append(test_token)
    return await _fake_exchange_code_without_test_token(
        self, code, redirect_uri=redirect_uri, code_verifier=code_verifier
    )


FakeMercadoPagoOAuth.exchange_code = _fake_exchange_code  # type: ignore[method-assign]
