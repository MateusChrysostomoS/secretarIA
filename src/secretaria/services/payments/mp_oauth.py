"""Start and complete the Mercado Pago OAuth connection of a clinic (spec section 12.3).

Flow: `start_connect` (authenticated hub call) -> the clinic authorises at Mercado Pago -> the
public callback only redirects the browser back to the front -> the front finishes with an
AUTHENTICATED `complete_connect`. Nothing here redirects (the hub route does, R6). Why two
steps, and the rules that make it safe:

* `state` is a signed (HMAC-SHA256, `OAUTH_STATE_SECRET`), time-limited token (`core.signing`
  stamps `ts`; it expires `OAUTH_STATE_MAX_AGE` seconds later) carrying the tenant id and a
  nonce derived from the PKCE verifier of THIS flow; it carries no secret. The verifier lives
  encrypted in the account row. Only the most recent flow of a clinic is valid (a new
  `start_connect` overwrites the verifier).
* `complete_connect` requires the tenant in the state to be the AUTHENTICATED tenant. Without it a
  fixation attack works (an attacker sends a victim an authorization URL built with the
  attacker's own state and challenge; the callback, having no session, would bind the VICTIM's
  Mercado Pago account to the attacker's clinic). PKCE alone does not stop that. A refused
  state writes nothing and never consumes anybody's flow.
* the state is single-use: the verifier is erased with a compare-and-clear `UPDATE ... RETURNING`
  and that is committed BEFORE the provider is called, so a replay, a double click or a retry can
  never exchange the same code twice.
* R1: the platform environment (`mp_gate.environment`) is stored on the row at completion and
  `test_token=true` is sent on the exchange when it is `test`. Never inferred from a token prefix.
* a reconnect never strands money: while Mercado Pago charges of the clinic are still open (the
  disconnect predicate), a `connected` clinic cannot start a new flow (`open_charges`; a
  `reauth_required` one may: its token is dead anyway), and a completion that would replace the
  stored seller by ANOTHER Mercado Pago account is refused with `open_charges`, keeping the old
  pair (the open charges belong to the old seller and only its token can read or void them).
* the authorization code, the verifier and the tokens are never logged nor put in an exception
  or a result; the pair is encrypted before it touches the database
  (`tenant_config.set_payment_account_secrets`).

Official reference (owner's guide 2026-11-02; page re-read 2026-11-03):
https://www.mercadopago.com.br/developers/pt/docs/checkout-bricks/additional-content/security/oauth/creation
- Confirmed there: host/path `https://auth.mercadopago.com/authorization`; params `client_id`,
  `response_type=code`, `platform_id=mp`, `state` (unique per attempt, no sensitive data),
  `redirect_uri`; with PKCE enabled `code_challenge` + `code_challenge_method` are mandatory;
  `POST /oauth/token` with `grant_type=authorization_code`, `code`, `redirect_uri`, `test_token`
  (true -> sandbox credentials) and `code_verifier` when PKCE is configured; the access token
  lasts 180 days and a refresh token is granted.
- NÃO PROVADO (no sandbox, R11): the page does not document the token RESPONSE body, so the
  field names `access_token`, `refresh_token`, `expires_in`, `user_id` come from the plan; the
  `state` coming back intact (gate G5, hence the `redirect_query` channel); whether a refresh
  token is always issued (gate G6, hence the `no_refresh_token` refusal).
"""

import base64
import hashlib
import hmac
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.config import get_settings
from secretaria.core.logging import get_logger
from secretaria.core.signing import sign, verify
from secretaria.models import PixDeposit
from secretaria.models.clinic_payment_account import (
    ACCOUNT_CONNECTED,
    ACCOUNT_REVOKED,
    PROVIDER_MERCADOPAGO,
    ClinicPaymentAccount,
)
from secretaria.models.pix_deposit import (
    FULFILLMENT_NONE,
    FULFILLMENT_PROMOTING,
    PixDepositStatus,
)
from secretaria.services import tenant_config as cfg
from secretaria.services.payments import accounts, mp_gate
from secretaria.services.payments.mercadopago import MercadoPagoOAuthClient, MpError

logger = get_logger(__name__)

DEFAULT_ACCESS_LIFETIME = timedelta(days=180)


class ConnectBlocked(Exception):
    """The connection cannot start (switched off, not configured, or `open_charges`); `code`
    says why."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class CompleteResult:
    outcome: str  # "connected" | "refused"
    code: str | None = None  # invalid_state | exchange_failed | no_refresh_token | open_charges
    status: str | None = None
    incomplete_reason: str | None = None
    capabilities: dict[str, bool] = field(default_factory=dict)


def new_pkce_pair() -> tuple[str, str]:
    """(verifier, challenge): a 64-char verifier (the documented range is 43-128) and its S256."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def nonce_of(verifier: str) -> str:
    """The flow id that travels in the state. Domain-separated from the (public) challenge, so
    the challenge in the authorization URL does not reveal it."""
    return hashlib.sha256(f"nonce:{verifier}".encode()).hexdigest()[:32]


def redirect_uri_for(settings, token: str) -> str:
    """The `redirect_uri` of this flow. In the `redirect_query` channel (proof G5) the binding
    token rides in it as `?f=`; the token exchange must send the SAME value."""
    base = settings.MERCADOPAGO_OAUTH_REDIRECT_URI
    if mp_gate.state_channel(settings) != "redirect_query":
        return base
    return f"{base}{'&' if '?' in base else '?'}{urlencode({'f': token})}"


def build_authorization_url(settings, token: str, challenge: str) -> str:
    params = {
        "client_id": settings.MERCADOPAGO_CLIENT_ID,
        "response_type": "code",
        "platform_id": "mp",
        "redirect_uri": redirect_uri_for(settings, token),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if mp_gate.state_channel(settings) == "state":
        params["state"] = token
    return f"{settings.MERCADOPAGO_AUTH_URL}?{urlencode(params)}"


async def start_connect(session: AsyncSession, *, tenant_id: UUID) -> str:
    """Begin a connection: returns the Mercado Pago authorization URL. Does not commit.
    Raises `ConnectBlocked` (and creates nothing) while `mp_gate.connect_blocker` objects."""
    settings = get_settings()
    blocker = mp_gate.connect_blocker(settings)
    if blocker:
        raise ConnectBlocked(blocker)
    existing = await accounts.get_account_row(
        session, tenant_id=tenant_id, provider=PROVIDER_MERCADOPAGO
    )
    if (
        existing is not None
        and existing.status == ACCOUNT_CONNECTED
        and await has_open_charges(session, tenant_id=tenant_id)
    ):
        # a new flow could bind another seller and drop the token the open charges need
        raise ConnectBlocked("open_charges")
    row = await accounts.get_or_create_account_row(
        session, tenant_id=tenant_id, provider=PROVIDER_MERCADOPAGO
    )
    verifier, challenge = new_pkce_pair()
    cfg.set_payment_account_secrets(row, pkce_verifier=verifier)  # overwrites: latest flow wins
    token = sign(
        {"tenant_id": str(tenant_id), "n": nonce_of(verifier)}, settings.OAUTH_STATE_SECRET
    )
    await session.flush()
    return build_authorization_url(settings, token, challenge)


def _refused(code: str) -> CompleteResult:
    return CompleteResult("refused", code=code)


def _refused_state(tenant_id: UUID) -> CompleteResult:
    """Every `invalid_state` refusal is logged (tenant id only): a burst of them is what a
    fixation or replay attempt looks like."""
    logger.warning("mp_oauth_invalid_state", tenant_id=str(tenant_id))
    return _refused("invalid_state")


def _verified_state(settings, token: str) -> dict | None:
    """The state payload, or None for anything malformed (never raises on hostile input)."""
    if not isinstance(token, str) or not token or not settings.OAUTH_STATE_SECRET:
        return None
    try:
        payload = verify(token, settings.OAUTH_STATE_SECRET, settings.OAUTH_STATE_MAX_AGE)
    except (UnicodeError, ValueError, TypeError):
        return None
    return payload if isinstance(payload, dict) else None


async def complete_connect(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    code: str,
    token: str,
    now: datetime | None = None,
    client: MercadoPagoOAuthClient | None = None,
    settings=None,
) -> CompleteResult:
    """Finish a connection for the AUTHENTICATED tenant (`token` = the signed state returned by
    Mercado Pago). Commits on every path that changed something (state consumed / connected);
    a refused state writes nothing."""
    settings = settings or get_settings()
    now = now or datetime.now(UTC)

    payload = _verified_state(settings, token)
    if not payload or payload.get("tenant_id") != str(tenant_id):
        return _refused_state(tenant_id)

    row = await accounts.get_account_row(
        session, tenant_id=tenant_id, provider=PROVIDER_MERCADOPAGO
    )
    verifier = cfg.get_payment_account_pkce_verifier(row) if row is not None else None
    if row is None or not verifier:
        return _refused_state(tenant_id)
    if not hmac.compare_digest(nonce_of(verifier), str(payload.get("n", ""))):
        return _refused_state(tenant_id)  # the state belongs to an older flow
    if not (isinstance(code, str) and code):
        return _refused("exchange_failed")  # nothing to exchange: the flow stays usable

    # Single use: erase the verifier we read, and only if it is still that one.
    consumed = await session.execute(
        update(ClinicPaymentAccount)
        .where(
            ClinicPaymentAccount.id == row.id,
            ClinicPaymentAccount.oauth_pkce_verifier_encrypted == row.oauth_pkce_verifier_encrypted,
        )
        .values(oauth_pkce_verifier_encrypted=None)
        .returning(ClinicPaymentAccount.id)
        .execution_options(synchronize_session=False)
    )
    if consumed.scalar_one_or_none() is None:
        await session.rollback()
        return _refused_state(tenant_id)  # a concurrent completion won
    await session.commit()  # the state is spent BEFORE the provider is called

    environment = mp_gate.environment(settings)
    try:
        tokens = await (client or MercadoPagoOAuthClient()).exchange_code(
            code,
            redirect_uri=redirect_uri_for(settings, token),
            code_verifier=verifier,
            test_token=environment == "test",
        )
    except MpError as exc:
        logger.warning(
            "mp_oauth_exchange_failed", tenant_id=str(tenant_id), status_code=exc.status_code
        )
        return _refused("exchange_failed")
    if not isinstance(tokens, dict):
        return _refused("exchange_failed")
    access, refresh = tokens.get("access_token"), tokens.get("refresh_token")
    if not (isinstance(access, str) and access):
        logger.warning("mp_oauth_exchange_failed", tenant_id=str(tenant_id), status_code=200)
        return _refused("exchange_failed")
    if not (isinstance(refresh, str) and refresh):
        # Without `offline_access` there is no refresh token: the connection would die at 180 days.
        logger.warning("mp_oauth_no_refresh_token", tenant_id=str(tenant_id))
        return _refused("no_refresh_token")

    await session.refresh(row)
    user_id = tokens.get("user_id")
    seller = str(user_id) if user_id not in (None, "") else None
    if seller != row.external_account_id and await has_open_charges(
        session, tenant_id=tenant_id
    ):
        # another Mercado Pago account: the open charges belong to the stored seller and only
        # its token can read or void them. Keep the old pair; write nothing.
        logger.warning(
            "mp_oauth_seller_change_refused", tenant_id=str(tenant_id), open_charges=True
        )
        return _refused("open_charges")
    cfg.set_payment_account_secrets(row, access_token=access, refresh_token=refresh)
    row.external_account_id = seller
    try:
        lifetime = timedelta(seconds=int(tokens["expires_in"]))
        lifetime = lifetime if lifetime.total_seconds() > 0 else DEFAULT_ACCESS_LIFETIME
    except (KeyError, TypeError, ValueError, OverflowError):
        lifetime = DEFAULT_ACCESS_LIFETIME
    row.oauth_access_expires_at = now + lifetime
    row.oauth_environment = environment
    row.status = ACCOUNT_CONNECTED
    row.incomplete_reason = None
    row.connected_at = now
    row.last_verified_at = now
    row.capabilities = {"orders": True}
    await session.commit()
    logger.info("mp_oauth_connected", tenant_id=str(tenant_id), environment=environment)
    return CompleteResult("connected", status=ACCOUNT_CONNECTED, capabilities={"orders": True})


async def has_open_charges(session: AsyncSession, *, tenant_id: UUID) -> bool:
    """Whether a Mercado Pago charge of this clinic still needs the token: an unpaid one (to
    `get_charge`/cancel) or a paid one not yet promoted. The same predicate as
    `settings.provider_switch_blockers`, scoped to this provider."""
    open_charges = await session.scalar(
        select(func.count())
        .select_from(PixDeposit)
        .where(
            PixDeposit.tenant_id == tenant_id,
            PixDeposit.provider == PROVIDER_MERCADOPAGO,
            or_(
                PixDeposit.status == PixDepositStatus.AWAITING,
                (PixDeposit.status == PixDepositStatus.PAID)
                & PixDeposit.fulfillment_status.in_((FULFILLMENT_NONE, FULFILLMENT_PROMOTING)),
            ),
        )
    )
    return bool(open_charges)


async def disconnect_mercadopago_account(session: AsyncSession, *, tenant_id: UUID) -> str:
    """Forget the tokens: `"revoked"` | `"not_connected"` | `"open_charges"`.

    Refused while a Mercado Pago charge of this clinic still needs the token (an unpaid one to
    `get_charge`/cancel, or a paid one not yet promoted): the same predicate as
    `settings.provider_switch_blockers`, scoped to this provider. Without the token a payment
    could be lost unheard. There is no documented revoke endpoint: the seller may also revoke
    the application in their own Mercado Pago account. Does not commit."""
    row = await accounts.get_account_row(
        session, tenant_id=tenant_id, provider=PROVIDER_MERCADOPAGO
    )
    if row is None or row.status == ACCOUNT_REVOKED:
        return "not_connected"
    if await has_open_charges(session, tenant_id=tenant_id):
        return "open_charges"
    cfg.clear_payment_account_secrets(row)
    row.status = ACCOUNT_REVOKED
    row.external_account_id = None
    row.oauth_access_expires_at = None
    row.oauth_environment = None
    row.incomplete_reason = None
    row.connected_at = None
    row.last_verified_at = None
    row.capabilities = {}
    return "revoked"
