"""Doctor-hub endpoints to connect a clinic's Mercado Pago account (spec section 12.3).

    POST   /tenants/me/payment-accounts/mercadopago/connect    -> {"authorization_url": "..."}
    GET    /oauth/mercadopago/callback                          (public; only redirects)
    POST   /tenants/me/payment-accounts/mercadopago/complete    {"code", "state"} -> status
    DELETE /tenants/me/payment-accounts/mercadopago             disconnect

The connection's status is `GET /tenants/me/payment-accounts` (payment core, F1), which already
lists the Mercado Pago row. The flow is two-step so the state can be bound to the AUTHENTICATED
tenant (see `services/payments/mp_oauth.py` for the fixation attack this prevents): the public
callback never touches the code; the front finishes with `complete`.

`connect` and `complete` answer 409 `{"detail": {"code": "open_charges"}}` when a reconnect
would strand open Mercado Pago charges (see `mp_oauth`): the same code and status as the
disconnect refusal.

Rules: the `complete` body is parsed BY HAND (a Pydantic validation error would echo the
authorization code); every malformation is a fixed 422 `invalid_body`; responses are whitelists;
attempts are rate-limited per tenant (10 per 10 minutes, fail-closed without Redis).

Order of the answers on the three authenticated routes: role (dependency) -> flag/configuration
gate -> rate limiter -> body -> service. The disconnect route has no flag gate: a clinic must be
able to forget its tokens even after the owner switched the connection off.

Roles (TASK-020, spec D10): connect / complete / disconnect depend on `require_clinic_manager`,
which resolves the clinic AND enforces the manager role in the BACKEND (403 `role_claim_missing`
when the hub token has no role claim, 403 `forbidden_role` for a secretary). The public callback
has no dependency on purpose: it is a browser navigation from Mercado Pago and exchanges nothing.
It only forwards `code`/`state` after a strict shape check, always to OUR configured front URL
(`Settings.MERCADOPAGO_POST_OAUTH_REDIRECT_URL`, R6), so it is neither an open redirector nor a
reflection vector.
"""

import json
import re
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.hub.deps import require_clinic_manager
from secretaria.config import get_settings
from secretaria.core.database import get_session
from secretaria.core.logging import get_logger
from secretaria.models import Tenant
from secretaria.schemas.payment_accounts_mercadopago import MercadoPagoConnectionOut
from secretaria.services.payments import mp_gate, mp_oauth
from secretaria.services.payments.rate_limit import RateLimiterUnavailable, allow

logger = get_logger(__name__)
router = APIRouter(tags=["hub-mercadopago"])

BASE = "/tenants/me/payment-accounts/mercadopago"
CALLBACK = "/oauth/mercadopago/callback"
RATE_LIMIT_ATTEMPTS = 10
RATE_LIMIT_WINDOW_SECONDS = 600
MAX_BODY_BYTES = 4096
# Shapes accepted for what the callback forwards and `complete` reads: URL-safe characters only,
# bounded length. The signed state (`core.signing`) is base64url + ".".
_CODE = re.compile(r"[A-Za-z0-9._~-]{1,512}")
_TOKEN = re.compile(r"[A-Za-z0-9._-]{1,2048}")


def _detail(code: str) -> dict:
    return {"detail": {"code": code}}


def _blocked() -> JSONResponse | None:
    code = mp_gate.connect_blocker(get_settings())
    return JSONResponse(_detail(code), status_code=503) if code else None


async def _guard(request: Request, tenant: Tenant) -> JSONResponse | None:
    """Rate-limit a mutating attempt. None = allowed."""
    try:
        allowed = await allow(
            getattr(request.app.state, "arq_pool", None),
            key=f"payacct-mp:{tenant.id}",
            limit=RATE_LIMIT_ATTEMPTS,
            window_seconds=RATE_LIMIT_WINDOW_SECONDS,
        )
    except RateLimiterUnavailable:
        return JSONResponse(_detail("rate_limiter_unavailable"), status_code=503)
    return None if allowed else JSONResponse(_detail("rate_limited"), status_code=429)


def _well_formed(code: object, token: object) -> bool:
    return (
        isinstance(code, str)
        and isinstance(token, str)
        and _CODE.fullmatch(code) is not None
        and _TOKEN.fullmatch(token) is not None
    )


def _to_front(**params: str) -> RedirectResponse:
    """Send the browser back to Brain-Message `/contexto/` with a status flag (R6: the derived
    URL, never anything taken from the request)."""
    base = get_settings().MERCADOPAGO_POST_OAUTH_REDIRECT_URL
    separator = "&" if "?" in base else "?"
    return RedirectResponse(url=f"{base}{separator}{urlencode(params)}", status_code=302)


@router.post(f"{BASE}/connect")
async def connect_mercadopago(
    request: Request,
    tenant: Tenant = Depends(require_clinic_manager),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    blocked = _blocked() or await _guard(request, tenant)
    if blocked is not None:
        return blocked
    try:
        url = await mp_oauth.start_connect(session, tenant_id=tenant.id)
    except mp_oauth.ConnectBlocked as exc:
        # open charges are the clinic's state, not the platform's: 409 like the disconnect
        status_code = 409 if exc.code == "open_charges" else 503
        return JSONResponse(_detail(exc.code), status_code=status_code)
    await session.commit()
    return JSONResponse({"authorization_url": url})


@router.get(CALLBACK, response_model=None)
async def mercadopago_callback(
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    f: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> RedirectResponse:
    """Mercado Pago redirects here. This route trusts nothing and does nothing: it validates the
    SHAPE of what it forwards and bounces the browser to the front, which completes the
    connection as the logged-in clinic. Nothing is logged but the event name."""
    token = f if mp_gate.state_channel(get_settings()) == "redirect_query" else state
    if error is not None:
        logger.warning("mp_oauth_callback_denied")
        return _to_front(pagamento="erro", motivo="denied")
    if not _well_formed(code, token):
        logger.warning("mp_oauth_callback_bad_request")
        return _to_front(pagamento="erro", motivo="invalid_request")
    return _to_front(pagamento="confirmar", code=code, state=token)


async def _read_body(request: Request) -> tuple[str, str] | None:
    """`(code, state)` of a body that is exactly `{"code": "<str>", "state": "<str>"}`."""
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(data, dict) or set(data) != {"code", "state"}:
        return None
    code, token = data["code"], data["state"]
    return (code, token) if _well_formed(code, token) else None


@router.post(f"{BASE}/complete")
async def complete_mercadopago(
    request: Request,
    tenant: Tenant = Depends(require_clinic_manager),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    blocked = _blocked() or await _guard(request, tenant)
    if blocked is not None:
        return blocked
    body = await _read_body(request)
    if body is None:
        return JSONResponse(_detail("invalid_body"), status_code=422)
    code, token = body
    result = await mp_oauth.complete_connect(session, tenant_id=tenant.id, code=code, token=token)
    del code, token, body  # never needed again; never logged
    if result.outcome != "connected":
        status_code = 409 if result.code == "open_charges" else 422
        return JSONResponse(_detail(result.code or "invalid_state"), status_code=status_code)
    out = MercadoPagoConnectionOut(
        status=result.status or "connected",
        incomplete_reason=result.incomplete_reason,
        capabilities=result.capabilities,
    )
    return JSONResponse(out.model_dump(), status_code=200)


@router.delete(BASE)
async def disconnect_mercadopago(
    request: Request,
    tenant: Tenant = Depends(require_clinic_manager),
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    blocked = await _guard(request, tenant)
    if blocked is not None:
        return blocked
    result = await mp_oauth.disconnect_mercadopago_account(session, tenant_id=tenant.id)
    if result == "not_connected":
        return JSONResponse(_detail("not_connected"), status_code=404)
    if result == "open_charges":
        return JSONResponse(_detail("open_charges"), status_code=409)
    await session.commit()
    return JSONResponse(MercadoPagoConnectionOut(status="revoked").model_dump(), status_code=200)
