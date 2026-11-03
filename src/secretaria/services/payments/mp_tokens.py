"""Atomic renewal of a clinic's Mercado Pago OAuth pair (spec sections 6.2 and 9).

Every renewal returns a NEW refresh token (Mercado Pago docs, "guarde o novo"); whether the old
one dies at once is NOT VERIFIED (proof G6), so we treat it as dead. That makes the rotation the
most dangerous write of the integration: two renewals racing, or a crash between the provider's
answer and our commit, would strand the clinic with a dead token. The rules:

* `refresh_account` takes `SELECT ... FOR UPDATE` on the account row, RE-CHECKS under the lock
  (is the token the caller used still the current one? is the expiry still near?), calls
  `/oauth/token` at most once, writes the new access + refresh + expiry and COMMITS before the
  lock is released. Whoever comes second sees the new pair and never calls the provider;
* a provider refusal (any 4xx but 408/429, e.g. `invalid_grant`) leaves the old pair, marks the
  account `reauth_required` and the clinic is alerted by the next daily step, which also retries
  the renewal of such an account ONCE a day (a success restores `connected`);
* `invalid_client` / `unauthorized_client` are a verdict on the PLATFORM's application
  credentials, not on the clinic's grant: transient for the clinic (row untouched) and a
  `logger.critical("mp_platform_credentials_rejected")` for us (no secret in it); a temporary
  failure (connection, 408, 429, 5xx) or an answer without the full pair changes nothing. The
  Retry-After wait of a 429 lives in the HTTP client (ruling R4), never here;
* if the COMMIT itself fails after the provider answered, the new pair is lost: the account is
  marked `reauth_required` (best effort) and the exception is raised, never retried with the old
  token.
Nothing here logs a token; the secrets only ever move through `tenant_config`.
"""

from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import Tenant
from secretaria.models.clinic_payment_account import (
    ACCOUNT_CONNECTED,
    ACCOUNT_PENDING,
    ACCOUNT_REAUTH_REQUIRED,
    ACCOUNT_REVOKED,
    PROVIDER_MERCADOPAGO,
    ClinicPaymentAccount,
)
from secretaria.services import tenant_config as cfg
from secretaria.services.payments import alerts, jobs
from secretaria.services.payments.mercadopago import MercadoPagoOAuthClient, MpError
from secretaria.services.payments.provider import ProviderError

logger = get_logger(__name__)

REFRESH_WITHIN = timedelta(days=30)
ALERT_WITHIN = timedelta(days=15)
DEFAULT_ACCESS_LIFETIME = timedelta(days=180)
REASON_REAUTH = "mp_reauth_required"
# 4xx answers that are NOT a verdict on the grant: a timeout and the rate limit are temporary.
_TEMPORARY_4XX = frozenset({408, 429})
# OAuth error codes that reject OUR application credentials (client_id / client_secret), not the
# clinic's grant: marking the clinic `reauth_required` would ask it to fix what only we can.
_PLATFORM_REJECTIONS = frozenset({"invalid_client", "unauthorized_client"})


def _is_refusal(exc: MpError) -> bool:
    """Mercado Pago rejected the grant itself (invalid_grant, revoked app, bad client...)."""
    return 400 <= exc.status_code < 500 and exc.status_code not in _TEMPORARY_4XX


def _alert_item(account_id: UUID, kind: str) -> UUID:
    """A stable debounce key per (account, kind) for `alerts.send_payment_alert`, which only
    sends when given one: the 6 h debounce then holds the daily reminder to one e-mail a day."""
    return uuid5(NAMESPACE_URL, f"secretaria:mp-account:{account_id}:{kind}")


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _lifetime(value: object) -> timedelta:
    try:
        seconds = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return DEFAULT_ACCESS_LIFETIME
    return timedelta(seconds=seconds) if seconds > 0 else DEFAULT_ACCESS_LIFETIME


def _locked_account(tenant_id: UUID):
    """The clinic's Mercado Pago row, locked and RE-READ from the database: `populate_existing`
    overwrites any copy this session already holds (sessions keep objects across commits), so
    the re-checks under the lock never compare against a stale token."""
    return (
        select(ClinicPaymentAccount)
        .where(
            ClinicPaymentAccount.tenant_id == tenant_id,
            ClinicPaymentAccount.provider == PROVIDER_MERCADOPAGO,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )


async def _mark_lost_rotation(
    session: AsyncSession, tenant_id: UUID, held_access_token: str | None
) -> None:
    """The provider answered with a new pair and we could not store it: mark the account so the
    clinic reconnects instead of the system retrying with a token that may be dead. Only when
    the row still carries the token this call held: if another process stored a newer pair in
    the meantime, that pair is good and must not be flagged."""
    try:
        await session.rollback()
        row = await session.scalar(_locked_account(tenant_id))
        if row is None or cfg.payment_account_from_row(row).access_token != held_access_token:
            await session.rollback()
            return
        row.status = ACCOUNT_REAUTH_REQUIRED
        row.incomplete_reason = REASON_REAUTH
        await session.commit()
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        logger.critical(
            "mp_refresh_rotation_lost_unrecorded",
            tenant_id=str(tenant_id),
            error_type=type(exc).__name__,
        )


async def refresh_account(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    now: datetime | None = None,
    stale_access_token: str | None = None,
    oauth: MercadoPagoOAuthClient | None = None,
    force: bool = False,
) -> tuple[str, str | None]:
    """Renew the clinic's pair under the row lock. See the module docstring for the rules.
    `force` skips the "expiry still far" re-check (the daily retry of a refused renewal)."""
    now = now or datetime.now(UTC)
    row = await session.scalar(_locked_account(tenant_id))
    if (
        row is None
        or row.status in (ACCOUNT_PENDING, ACCOUNT_REVOKED)
        or not row.refresh_token_encrypted
    ):
        await session.rollback()
        return "skipped", None

    current_access = cfg.payment_account_from_row(row).access_token
    expires_at = _aware(row.oauth_access_expires_at)
    if stale_access_token is not None and current_access != stale_access_token:
        await session.rollback()
        return "fresh_already", current_access  # someone renewed while we waited for the lock
    if (
        not force
        and stale_access_token is None
        and expires_at is not None
        and expires_at - now > REFRESH_WITHIN
    ):
        await session.rollback()
        return "fresh_already", current_access

    refresh_token = cfg.get_payment_account_refresh_token(row)
    try:
        tokens = await (oauth or MercadoPagoOAuthClient()).refresh(refresh_token or "")
    except MpError as exc:
        if exc.code_hint in _PLATFORM_REJECTIONS:
            await session.rollback()
            logger.critical(
                "mp_platform_credentials_rejected",
                tenant_id=str(tenant_id),
                status_code=exc.status_code,
                code_hint=exc.code_hint,
            )
            return "transient_failure", None
        if _is_refusal(exc):
            row.status = ACCOUNT_REAUTH_REQUIRED
            row.incomplete_reason = REASON_REAUTH
            await session.commit()
            logger.warning(
                "mp_refresh_refused", tenant_id=str(tenant_id), status_code=exc.status_code
            )
            return "reauth_required", None
        await session.rollback()
        logger.warning(
            "mp_refresh_unavailable", tenant_id=str(tenant_id), status_code=exc.status_code
        )
        return "transient_failure", None

    new_access, new_refresh = tokens.get("access_token"), tokens.get("refresh_token")
    if not (
        isinstance(new_access, str) and new_access and isinstance(new_refresh, str) and new_refresh
    ):
        await session.rollback()
        logger.warning(
            "mp_refresh_incomplete_response",
            tenant_id=str(tenant_id),
            has_access_token=bool(new_access),
            has_refresh_token=bool(new_refresh),
        )
        return "transient_failure", None

    cfg.set_payment_account_secrets(row, access_token=new_access, refresh_token=new_refresh)
    row.oauth_access_expires_at = now + _lifetime(tokens.get("expires_in"))
    if row.status == ACCOUNT_REAUTH_REQUIRED:
        # The grant just proved valid again. Any other status (e.g. `incomplete` set by another
        # check) is not ours to clear: a renewal only vouches for the tokens.
        row.status = ACCOUNT_CONNECTED
        row.incomplete_reason = None
    row.last_verified_at = now
    try:
        await session.commit()  # the lock is released HERE, with the new pair already durable
    except Exception as exc:
        await _mark_lost_rotation(session, tenant_id, current_access)
        logger.error(
            "mp_refresh_commit_failed", tenant_id=str(tenant_id), error_type=type(exc).__name__
        )
        raise
    return "refreshed", new_access


async def refresh_in_new_session(
    tenant_id: UUID, stale_access_token: str | None = None
) -> str | None:
    """The provider's default `TokenRefresher`: renew in a session of its own (the caller may be
    inside a transaction that must not be disturbed) and hand back a usable token."""
    async with async_session_factory() as session:
        outcome, token = await refresh_account(
            session,
            tenant_id=tenant_id,
            now=datetime.now(UTC),
            stale_access_token=stale_access_token,
        )
    if outcome in ("refreshed", "fresh_already"):
        return token
    if outcome == "transient_failure":
        raise ProviderError("mp_refresh_unavailable", retryable=True)
    return None


async def refresh_expiring_mp_accounts(session: AsyncSession, now: datetime, redis) -> None:
    """Daily step: renew every connected account whose token expires within 30 days (or whose
    expiry is unknown), retry ONCE the renewal of an account whose renewal was refused
    (`reauth_required` with our `mp_reauth_required` reason), and alert the clinics that must
    act. One clinic's failure never stops the next; the caller (`jobs.daily_maintenance`)
    commits after the step."""
    rows = (
        await session.execute(
            select(
                ClinicPaymentAccount.id,
                ClinicPaymentAccount.tenant_id,
                ClinicPaymentAccount.status,
                ClinicPaymentAccount.oauth_access_expires_at,
                ClinicPaymentAccount.incomplete_reason,
            ).where(
                ClinicPaymentAccount.provider == PROVIDER_MERCADOPAGO,
                ClinicPaymentAccount.status.in_((ACCOUNT_CONNECTED, ACCOUNT_REAUTH_REQUIRED)),
            )
        )
    ).all()
    for account_id, tenant_id, status, raw_expiry, reason in rows:
        expires_at = _aware(raw_expiry)
        kind: str | None = None
        if status == ACCOUNT_REAUTH_REQUIRED:
            kind = "mp_reauth_required"  # a reminder until the clinic reconnects
            if reason == REASON_REAUTH:
                # the refusal may have been passing: one forced attempt a day (this step runs
                # daily); a success restores `connected` and silences the reminder
                try:
                    outcome, _ = await refresh_account(
                        session, tenant_id=tenant_id, now=now, force=True
                    )
                except Exception as exc:  # noqa: BLE001 - never stops the next clinic
                    await session.rollback()
                    logger.warning(
                        "mp_daily_refresh_failed",
                        tenant_id=str(tenant_id),
                        error_type=type(exc).__name__,
                    )
                    outcome = "transient_failure"
                if outcome == "refreshed":
                    kind = None
        elif expires_at is None or expires_at - now <= REFRESH_WITHIN:
            try:
                outcome, _ = await refresh_account(session, tenant_id=tenant_id, now=now)
            except Exception as exc:  # noqa: BLE001 - never stops the next clinic
                await session.rollback()
                logger.warning(
                    "mp_daily_refresh_failed",
                    tenant_id=str(tenant_id),
                    error_type=type(exc).__name__,
                )
                outcome = "transient_failure"
            if outcome == "reauth_required":
                kind = "mp_reauth_required"
            elif (
                outcome == "transient_failure"
                and expires_at is not None
                and expires_at - now <= ALERT_WITHIN
            ):
                kind = "mp_token_expiring"
        if kind is not None:
            try:
                tenant = await session.get(Tenant, tenant_id)
                if tenant is not None:
                    await alerts.send_payment_alert(
                        redis, tenant, kind, item_id=_alert_item(account_id, kind)
                    )
            except Exception as exc:  # noqa: BLE001 - a failed alert never stops the next clinic
                await session.rollback()
                logger.warning(
                    "mp_daily_alert_failed",
                    tenant_id=str(tenant_id),
                    kind=kind,
                    error_type=type(exc).__name__,
                )


# Registered for its side effect when the worker imports `workers/payments_cron.py`.
jobs.register_daily_step(refresh_expiring_mp_accounts)
