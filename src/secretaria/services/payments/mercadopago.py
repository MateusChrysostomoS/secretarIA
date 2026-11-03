"""Thin async clients for the Mercado Pago APIs: the Orders API (Pix) and the OAuth token endpoint.

The Orders calls authenticate with the CLINIC's OAuth access token (`Authorization: Bearer`), so a
charge is created in the clinic's own Mercado Pago account, never the platform's. The OAuth client
authenticates with the platform application's id and secret (`Settings`).

Every method tolerates unknown fields on a 2xx (no schema validation) and raises `MpError` on any
non-2xx WITHOUT ever putting response body text in the exception or a log line: only the HTTP
status and a short symbolic code (`errors[0].code` or `error`) - never `message` or
`error_description`, which may echo request data (tokens, e-mail). There is no money-return method
and no commission field (decision D15).

Idempotency: `X-Idempotency-Key` is whatever the caller passes (the provider passes the charge's
`external_reference`); this module never invents one for order creation. A retry after a lost answer
must reuse the same key.

HTTP 429: the `Retry-After` header (integer seconds; absent or unparsable -> 0) is exposed as
`MpError.retry_after_seconds`. When it is within `MERCADOPAGO_RETRY_AFTER_CAP_SECONDS` (default 5.0,
read defensively) the client waits and repeats the SAME request once (same idempotency key);
otherwise, or on a second 429, it raises a retryable error at once.

Nothing here inspects a token prefix to decide anything, and `get_order` returns the parsed JSON
as is (the provider computes amounts).

Wire facts (access date 2026-11-02): POST /v1/orders, GET /v1/orders/{id} and
POST /v1/orders/{id}/cancel come from the owner's reference
(z_prompts/REFERENCIA_MERCADO_PAGO_GUIA_DOC_2026-11-02.md). The OAuth body fields
(`grant_type` authorization_code / refresh_token, `code_verifier` for PKCE, `test_token`)
follow that
same guide; the official reference
https://www.mercadopago.com.br/developers/pt/reference/oauth/_oauth_token/post answered HTTP 404 to
automated fetch on 2026-11-02 (also the /en/ variant), so the exact field names, the JSON content
type and the refresh-token rotation are NAO PROVADO until the sandbox proof.
"""

import asyncio
import re

import httpx

from secretaria.config import get_settings
from secretaria.core.logging import get_logger

logger = get_logger(__name__)

# An order id arrives inside a webhook body (untrusted): it may only ever be an opaque token.
_ORDER_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Module-level so tests can replace it and never actually wait.
_sleep = asyncio.sleep


class MpError(Exception):
    """A failed Mercado Pago call. `status_code` 0 means the connection failed."""

    def __init__(
        self, status_code: int, code_hint: str | None = None, retry_after_seconds: float = 0.0
    ) -> None:
        self.status_code = status_code
        self.code_hint = code_hint
        self.retry_after_seconds = retry_after_seconds
        self.retryable = status_code in (0, 429) or status_code >= 500
        suffix = f" ({code_hint})" if code_hint else ""
        super().__init__(f"Mercado Pago request failed: HTTP {status_code}{suffix}")


def _code_hint(response: httpx.Response) -> str | None:
    try:
        data = response.json()
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    errors = data.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        code = errors[0].get("code")
        if isinstance(code, str):
            return code[:64]
    error = data.get("error")  # OAuth style: {"error": "invalid_grant", ...}
    return error[:64] if isinstance(error, str) else None


def _retry_after(response: httpx.Response) -> float:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return 0.0
    try:
        return float(max(int(raw.strip()), 0))
    except ValueError:
        return 0.0


class _MpHttp:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        settings = get_settings()
        self._base_url = (base_url or settings.MERCADOPAGO_BASE_URL).rstrip("/")
        self._timeout = settings.MERCADOPAGO_TIMEOUT_SECONDS if timeout is None else timeout
        self._transport = transport

    async def _send(
        self, method: str, path: str, headers: dict | None, json: dict | None
    ) -> httpx.Response:
        try:
            async with httpx.AsyncClient(timeout=self._timeout, transport=self._transport) as http:
                return await http.request(
                    method, f"{self._base_url}{path}", headers=headers, json=json
                )
        except httpx.HTTPError as exc:
            logger.error("mp_connection_error", error_type=type(exc).__name__)
            raise MpError(0, "connection_error") from exc

    async def _request(
        self, method: str, path: str, *, headers: dict | None = None, json: dict | None = None
    ) -> dict:
        response = await self._send(method, path, headers, json)
        if response.status_code == 429:
            wait = _retry_after(response)
            cap = float(getattr(get_settings(), "MERCADOPAGO_RETRY_AFTER_CAP_SECONDS", 5.0))
            if wait > cap:
                logger.error("mp_rate_limited", retry_after_seconds=wait, waited=False)
                raise MpError(429, "rate_limited", wait)
            logger.warning("mp_rate_limited", retry_after_seconds=wait, waited=True)
            await _sleep(min(wait, cap))
            response = await self._send(method, path, headers, json)
        if response.status_code >= 300:
            logger.error("mp_http_error", method=method, status_code=response.status_code)
            hint = _code_hint(response)
            if response.status_code == 429:
                raise MpError(429, hint or "rate_limited", _retry_after(response))
            raise MpError(response.status_code, hint)
        if not response.content:
            return {}
        try:
            data = response.json()
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


class MercadoPagoClient(_MpHttp):
    """The Orders API, scoped to ONE clinic's access token."""

    def __init__(self, access_token: str, **kwargs) -> None:
        super().__init__(**kwargs)
        self._access_token = access_token

    def __repr__(self) -> str:
        return "MercadoPagoClient(<redacted>)"

    def _headers(self, idempotency_key: str | None = None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._access_token}",
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["X-Idempotency-Key"] = idempotency_key
        return headers

    @staticmethod
    def _checked(order_id: str) -> str:
        if not isinstance(order_id, str) or not _ORDER_ID.fullmatch(order_id):
            raise MpError(400, "invalid_id")
        return order_id

    async def create_order(self, body: dict, idempotency_key: str) -> dict:
        """POST /v1/orders with the caller's idempotency key (a retry returns the SAME order).
        A blank key is refused BEFORE any request: an order is never sent without the header."""
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise MpError(400, "missing_idempotency_key")
        return await self._request(
            "POST", "/v1/orders", headers=self._headers(idempotency_key), json=body
        )

    async def get_order(self, order_id: str) -> dict:
        return await self._request(
            "GET", f"/v1/orders/{self._checked(order_id)}", headers=self._headers()
        )

    async def cancel_order(self, order_id: str) -> dict:
        """POST /v1/orders/{id}/cancel: a paid order answers 409 (never success)."""
        checked = self._checked(order_id)
        return await self._request(
            "POST", f"/v1/orders/{checked}/cancel", headers=self._headers(f"{checked}:cancel")
        )


class MercadoPagoOAuthClient(_MpHttp):
    """The OAuth token endpoint, authenticated by the platform application (not a clinic)."""

    @staticmethod
    def _credentials() -> dict[str, str]:
        settings = get_settings()
        return {
            "client_id": settings.MERCADOPAGO_CLIENT_ID,
            "client_secret": settings.MERCADOPAGO_CLIENT_SECRET,
        }

    async def _token(self, body: dict) -> dict:
        return await self._request(
            "POST", "/oauth/token", headers={"Content-Type": "application/json"}, json=body
        )

    async def exchange_code(
        self, code: str, *, redirect_uri: str, code_verifier: str, test_token: bool = False
    ) -> dict:
        body = {
            **self._credentials(),
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
        }
        if test_token:
            body["test_token"] = True
        return await self._token(body)

    async def refresh(self, refresh_token: str) -> dict:
        return await self._token(
            {
                **self._credentials(),
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            }
        )
