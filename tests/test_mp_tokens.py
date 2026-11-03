"""Atomic renewal of the Mercado Pago OAuth pair (spec section 6.2) and the daily step."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from structlog.testing import capture_logs

from secretaria.core.crypto import decrypt
from secretaria.models import ClinicPaymentAccount, Tenant
from secretaria.models.clinic_payment_account import (
    ACCOUNT_CONNECTED,
    ACCOUNT_PENDING,
    ACCOUNT_REAUTH_REQUIRED,
    ACCOUNT_REVOKED,
)
from secretaria.services import tenant_config as cfg
from secretaria.services.payments import accounts, jobs, mp_tokens
from secretaria.services.payments.mercadopago import MpError
from secretaria.services.payments.provider import ProviderError
from tests.mp_support import ACCESS, REFRESH, FakeMercadoPagoOAuth
from tests.payments_support import FakeRedis, make_sessionmaker

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def db():
    engine, maker = await make_sessionmaker()
    yield maker
    await engine.dispose()


async def _seed(
    maker, *, days_left=10, status=ACCOUNT_CONNECTED, refresh=REFRESH, provider="mercadopago"
):
    async with maker() as session:
        tenant = Tenant(
            id=uuid4(),
            clinic_name="Clinic",
            phone_number_id=str(uuid4())[:12],
            contact_email="clinic@example.test",
        )
        session.add(tenant)
        await session.flush()
        row = await accounts.get_or_create_account_row(
            session, tenant_id=tenant.id, provider=provider
        )
        cfg.set_payment_account_secrets(row, access_token=ACCESS, refresh_token=refresh)
        row.status = status
        if days_left is not None:
            row.oauth_access_expires_at = NOW + timedelta(days=days_left)
        else:
            row.oauth_access_expires_at = None
        await session.commit()
        return tenant.id


async def _row(maker, tenant_id, provider="mercadopago") -> ClinicPaymentAccount:
    async with maker() as session:
        return await accounts.get_account_row(session, tenant_id=tenant_id, provider=provider)


def _pair(row) -> tuple[str, str]:
    return decrypt(row.access_token_encrypted), decrypt(row.refresh_token_encrypted)


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _refresh(maker, tenant_id, oauth, **kwargs):
    async with maker() as session:
        return await mp_tokens.refresh_account(
            session, tenant_id=tenant_id, now=NOW, oauth=oauth, **kwargs
        )


async def test_a_renewal_rotates_both_tokens_stores_them_encrypted_and_moves_the_expiry(db):
    tenant_id = await _seed(db)
    oauth = FakeMercadoPagoOAuth()
    assert await _refresh(db, tenant_id, oauth) == ("refreshed", f"{ACCESS}-n1")

    row = await _row(db, tenant_id)
    assert _pair(row) == (f"{ACCESS}-n1", f"{REFRESH}-n1")
    assert f"{ACCESS}-n1" not in row.access_token_encrypted
    assert f"{REFRESH}-n1" not in row.refresh_token_encrypted
    assert _utc(row.oauth_access_expires_at) == NOW + timedelta(days=180)
    assert (row.status, row.incomplete_reason) == (ACCOUNT_CONNECTED, None)
    assert _utc(row.last_verified_at) == NOW
    assert oauth.calls == [("refresh", REFRESH)]  # the OLD refresh token was the one presented


async def test_a_fresh_account_is_left_alone(db):
    tenant_id = await _seed(db, days_left=100)
    oauth = FakeMercadoPagoOAuth()
    assert await _refresh(db, tenant_id, oauth) == ("fresh_already", ACCESS)
    assert oauth.refreshes == 0


async def test_an_unknown_expiry_is_renewed_so_the_daily_step_learns_it(db):
    tenant_id = await _seed(db, days_left=None)
    oauth = FakeMercadoPagoOAuth()
    assert (await _refresh(db, tenant_id, oauth))[0] == "refreshed"


async def test_a_second_renewal_with_the_stale_token_reuses_the_first_pair_and_calls_mp_once(db):
    tenant_id = await _seed(db, days_left=100)  # far from expiry: only the stale token forces it
    oauth = FakeMercadoPagoOAuth()
    first = await _refresh(db, tenant_id, oauth, stale_access_token=ACCESS)
    second = await _refresh(db, tenant_id, oauth, stale_access_token=ACCESS)

    assert first == ("refreshed", f"{ACCESS}-n1")
    assert second == ("fresh_already", f"{ACCESS}-n1")  # the caller's token is no longer current
    assert oauth.refreshes == 1
    assert _pair(await _row(db, tenant_id)) == (f"{ACCESS}-n1", f"{REFRESH}-n1")


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_a_refusal_by_mercado_pago_marks_reauth_required_and_keeps_the_old_pair(db, status):
    tenant_id = await _seed(db)
    oauth = FakeMercadoPagoOAuth(errors={"refresh": MpError(status, "invalid_grant")})
    assert await _refresh(db, tenant_id, oauth) == ("reauth_required", None)
    row = await _row(db, tenant_id)
    assert (row.status, row.incomplete_reason) == (ACCOUNT_REAUTH_REQUIRED, "mp_reauth_required")
    assert _pair(row) == (ACCESS, REFRESH)


@pytest.mark.parametrize(
    "failure", [MpError(503), MpError(0, "connection_error"), MpError(429), MpError(408)]
)
async def test_a_temporary_failure_changes_nothing(db, failure):
    tenant_id = await _seed(db)
    oauth = FakeMercadoPagoOAuth(errors={"refresh": failure})
    assert await _refresh(db, tenant_id, oauth) == ("transient_failure", None)
    row = await _row(db, tenant_id)
    assert row.status == ACCOUNT_CONNECTED and _pair(row) == (ACCESS, REFRESH)


async def test_an_incomplete_answer_never_overwrites_the_stored_pair(db):
    class OnlyAccess:
        async def refresh(self, refresh_token):
            return {"access_token": "only-an-access-token", "expires_in": 100}

    tenant_id = await _seed(db)
    assert await _refresh(db, tenant_id, OnlyAccess()) == ("transient_failure", None)
    assert _pair(await _row(db, tenant_id)) == (ACCESS, REFRESH)


async def test_a_commit_failure_after_the_provider_answered_marks_reauth_and_keeps_no_half_state(
    db, monkeypatch
):
    tenant_id = await _seed(db)
    oauth = FakeMercadoPagoOAuth()
    async with db() as session:
        original = session.commit
        attempts = {"n": 0}

        async def flaky_commit():
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise RuntimeError("database went away")
            return await original()

        monkeypatch.setattr(session, "commit", flaky_commit)
        with pytest.raises(RuntimeError):
            await mp_tokens.refresh_account(session, tenant_id=tenant_id, now=NOW, oauth=oauth)

    row = await _row(db, tenant_id)
    assert row.status == ACCOUNT_REAUTH_REQUIRED
    assert _pair(row) == (ACCESS, REFRESH)  # nothing half-written: the new pair was never stored


@pytest.mark.parametrize(
    "seed",
    [
        {"status": ACCOUNT_REVOKED},
        {"status": ACCOUNT_PENDING},
        {"refresh": None},
        {"provider": "asaas"},
    ],
)
async def test_accounts_that_cannot_be_renewed_are_skipped(db, seed):
    tenant_id = await _seed(db, **seed)
    oauth = FakeMercadoPagoOAuth()
    assert await _refresh(db, tenant_id, oauth) == ("skipped", None)
    assert oauth.refreshes == 0


async def test_renewing_one_clinic_never_touches_another(db):
    a = await _seed(db)
    b = await _seed(db)
    oauth = FakeMercadoPagoOAuth()
    await _refresh(db, a, oauth)
    assert _pair(await _row(db, b)) == (ACCESS, REFRESH)


async def test_refresh_in_new_session_maps_every_outcome(db, monkeypatch):
    monkeypatch.setattr(mp_tokens, "async_session_factory", db)
    oauth = FakeMercadoPagoOAuth()
    monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)

    tenant_id = await _seed(db)
    assert await mp_tokens.refresh_in_new_session(tenant_id, ACCESS) == f"{ACCESS}-n1"
    assert await mp_tokens.refresh_in_new_session(tenant_id, ACCESS) == f"{ACCESS}-n1"  # not again
    assert oauth.refreshes == 1
    assert await mp_tokens.refresh_in_new_session(uuid4(), ACCESS) is None  # no account: skipped

    refused = await _seed(db)
    oauth.errors["refresh"] = MpError(400, "invalid_grant")
    assert await mp_tokens.refresh_in_new_session(refused, ACCESS) is None

    flaky = await _seed(db)
    oauth.errors["refresh"] = MpError(503)
    with pytest.raises(ProviderError) as error:
        await mp_tokens.refresh_in_new_session(flaky, ACCESS)
    assert (error.value.code, error.value.retryable) == ("mp_refresh_unavailable", True)


@pytest.fixture
def alerts_sent(monkeypatch):
    sent = []

    async def fake_send(redis, tenant, kind, *, item_id=None):
        assert item_id is not None  # without one `alerts` never sends (it is the debounce key)
        sent.append((tenant.id, kind))
        return True

    monkeypatch.setattr(mp_tokens.alerts, "send_payment_alert", fake_send)
    return sent


async def test_the_daily_step_renews_due_accounts_skips_the_rest_and_alerts_the_refused(
    db, monkeypatch, alerts_sent
):
    oauth = FakeMercadoPagoOAuth()
    monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)
    due = await _seed(db, days_left=10)
    far = await _seed(db, days_left=100)
    reauth = await _seed(db, status=ACCOUNT_REAUTH_REQUIRED)
    revoked = await _seed(db, status=ACCOUNT_REVOKED, days_left=1)
    asaas = await _seed(db, days_left=1, provider="asaas")

    async with db() as session:
        await mp_tokens.refresh_expiring_mp_accounts(session, NOW, FakeRedis())

    assert _pair(await _row(db, due))[0] == f"{ACCESS}-n1"
    for untouched in (far, reauth, revoked):
        assert _pair(await _row(db, untouched)) == (ACCESS, REFRESH)
    assert _pair(await _row(db, asaas, "asaas")) == (ACCESS, REFRESH)
    assert oauth.refreshes == 1
    assert alerts_sent == [(reauth, "mp_reauth_required")]


async def test_a_refused_renewal_alerts_reauth(db, monkeypatch, alerts_sent):
    oauth = FakeMercadoPagoOAuth(errors={"refresh": MpError(400, "invalid_grant")})
    monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)
    tenant_id = await _seed(db, days_left=10)
    async with db() as session:
        await mp_tokens.refresh_expiring_mp_accounts(session, NOW, FakeRedis())
    assert alerts_sent == [(tenant_id, "mp_reauth_required")]
    assert (await _row(db, tenant_id)).status == ACCOUNT_REAUTH_REQUIRED


async def test_a_failing_renewal_alerts_only_inside_the_last_fifteen_days(
    db, monkeypatch, alerts_sent
):
    oauth = FakeMercadoPagoOAuth(errors={"refresh": MpError(503)})
    monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)
    soon = await _seed(db, days_left=10)  # <= 15 days: the clinic must hear about it
    later = await _seed(db, days_left=20)  # due (<= 30) but not urgent
    async with db() as session:
        await mp_tokens.refresh_expiring_mp_accounts(session, NOW, FakeRedis())
    assert alerts_sent == [(soon, "mp_token_expiring")]
    assert later not in {tenant for tenant, _ in alerts_sent}
    assert oauth.refreshes == 0


def test_the_daily_step_is_registered_and_the_worker_imports_it():
    from secretaria.workers import payments_cron  # noqa: F401 - import registers the step

    assert mp_tokens.refresh_expiring_mp_accounts in jobs.DAILY_STEPS
    assert mp_tokens.REFRESH_WITHIN == timedelta(days=30)
    assert mp_tokens.ALERT_WITHIN == timedelta(days=15)


async def test_a_successful_renewal_restores_a_reauth_account_but_not_another_check_verdict(db):
    reauth = await _seed(db, status=ACCOUNT_REAUTH_REQUIRED)
    incomplete = await _seed(db, status="incomplete")
    async with db() as session:
        row = await accounts.get_account_row(
            session, tenant_id=incomplete, provider="mercadopago"
        )
        row.incomplete_reason = "some_other_check"
        await session.commit()
    oauth = FakeMercadoPagoOAuth()
    assert (await _refresh(db, reauth, oauth))[0] == "refreshed"
    assert (await _refresh(db, incomplete, oauth))[0] == "refreshed"
    row = await _row(db, reauth)
    assert (row.status, row.incomplete_reason) == (ACCOUNT_CONNECTED, None)
    row = await _row(db, incomplete)
    assert (row.status, row.incomplete_reason) == ("incomplete", "some_other_check")


async def test_no_token_ever_reaches_a_log_line(db, monkeypatch, alerts_sent):
    monkeypatch.setattr(mp_tokens, "async_session_factory", db)
    oauth = FakeMercadoPagoOAuth()
    monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)
    ok = await _seed(db)
    refused = await _seed(db)
    with capture_logs() as logs:
        await mp_tokens.refresh_in_new_session(ok, ACCESS)
        oauth.errors["refresh"] = MpError(400, "invalid_grant")
        await mp_tokens.refresh_in_new_session(refused, ACCESS)
        oauth.errors["refresh"] = MpError(503)
        async with db() as session:
            await mp_tokens.refresh_expiring_mp_accounts(session, NOW, FakeRedis())
    dumped = repr(logs)
    assert logs  # the outcomes above are logged...
    for secret in (ACCESS, REFRESH):
        assert secret not in dumped  # ...and no token (old or new) is in any of them


async def test_the_recheck_under_the_lock_never_trusts_a_copy_the_session_already_holds(db):
    tenant_id = await _seed(db, days_left=100)
    async with db() as session:
        cached = await accounts.get_account_row(
            session, tenant_id=tenant_id, provider="mercadopago"
        )
        assert cfg.payment_account_from_row(cached).access_token == ACCESS  # OLD token in memory
        await session.commit()  # expire_on_commit=False: the stale copy stays in the session

        await _refresh(db, tenant_id, FakeMercadoPagoOAuth(), stale_access_token=ACCESS)

        late = FakeMercadoPagoOAuth()
        outcome = await mp_tokens.refresh_account(
            session, tenant_id=tenant_id, now=NOW, oauth=late, stale_access_token=ACCESS
        )
    assert outcome == ("fresh_already", f"{ACCESS}-n1")
    assert late.refreshes == 0 and late.calls == []
    assert _pair(await _row(db, tenant_id)) == (f"{ACCESS}-n1", f"{REFRESH}-n1")


async def test_a_lost_commit_never_flags_a_pair_another_process_stored_meanwhile(
    db, monkeypatch
):
    tenant_id = await _seed(db)
    async with db() as session:
        original = session.commit
        attempts = {"n": 0}

        async def commit_after_someone_else_rotated():
            attempts["n"] += 1
            if attempts["n"] == 1:
                async with db() as other:
                    row = await accounts.get_account_row(
                        other, tenant_id=tenant_id, provider="mercadopago"
                    )
                    cfg.set_payment_account_secrets(
                        row, access_token="newer-access", refresh_token="newer-refresh"
                    )
                    await other.commit()
                raise RuntimeError("database went away")
            return await original()

        monkeypatch.setattr(session, "commit", commit_after_someone_else_rotated)
        with pytest.raises(RuntimeError):
            await mp_tokens.refresh_account(
                session, tenant_id=tenant_id, now=NOW, oauth=FakeMercadoPagoOAuth()
            )

    row = await _row(db, tenant_id)
    assert row.status == ACCOUNT_CONNECTED
    assert _pair(row) == ("newer-access", "newer-refresh")


async def test_a_failing_alert_never_stops_the_next_clinic(db, monkeypatch):
    oauth = FakeMercadoPagoOAuth()
    monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)
    attempts = []

    async def broken_send(redis, tenant, kind, *, item_id=None):
        attempts.append(tenant.id)
        raise RuntimeError("smtp exploded")

    monkeypatch.setattr(mp_tokens.alerts, "send_payment_alert", broken_send)
    first = await _seed(db, status=ACCOUNT_REAUTH_REQUIRED)
    second = await _seed(db, status=ACCOUNT_REAUTH_REQUIRED)
    due = await _seed(db, days_left=10)

    async with db() as session:
        await mp_tokens.refresh_expiring_mp_accounts(session, NOW, FakeRedis())

    # Whatever the row order, a raising alert was followed by more work: both alerts were tried
    # (the second after the first raised) and the due clinic was renewed.
    assert sorted(map(str, attempts)) == sorted(map(str, (first, second)))
    assert _pair(await _row(db, due))[0] == f"{ACCESS}-n1"


# --- final review F5: platform credential failures and the daily reauth retry ---------------


@pytest.mark.parametrize("hint", ["invalid_client", "unauthorized_client"])
async def test_a_rejected_platform_credential_is_transient_and_critical(db, hint):
    tenant_id = await _seed(db)
    oauth = FakeMercadoPagoOAuth(errors={"refresh": MpError(401, hint)})
    with capture_logs() as logs:
        assert await _refresh(db, tenant_id, oauth) == ("transient_failure", None)
    row = await _row(db, tenant_id)
    assert (row.status, row.incomplete_reason) == (ACCOUNT_CONNECTED, None)
    assert _pair(row) == (ACCESS, REFRESH)
    [critical] = [entry for entry in logs if entry["event"] == "mp_platform_credentials_rejected"]
    assert critical["log_level"] == "critical"
    for secret in (ACCESS, REFRESH, "client-secret"):
        assert secret not in repr(logs)


async def _seed_reauth(maker, *, reason="mp_reauth_required", days_left=100):
    tenant_id = await _seed(maker, status=ACCOUNT_REAUTH_REQUIRED, days_left=days_left)
    async with maker() as session:
        row = await accounts.get_account_row(session, tenant_id=tenant_id, provider="mercadopago")
        row.incomplete_reason = reason
        await session.commit()
    return tenant_id


async def test_the_daily_step_retries_a_refused_renewal_once_and_restores_it(
    db, monkeypatch, alerts_sent
):
    oauth = FakeMercadoPagoOAuth()
    monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)
    tenant_id = await _seed_reauth(db)  # far from expiry: the retry is forced
    async with db() as session:
        await mp_tokens.refresh_expiring_mp_accounts(session, NOW, FakeRedis())
    row = await _row(db, tenant_id)
    assert (row.status, row.incomplete_reason) == (ACCOUNT_CONNECTED, None)
    assert _pair(row)[0] == f"{ACCESS}-n1"
    assert oauth.refreshes == 1 and alerts_sent == []


async def test_a_daily_retry_that_is_refused_again_keeps_reminding(db, monkeypatch, alerts_sent):
    oauth = FakeMercadoPagoOAuth(errors={"refresh": MpError(400, "invalid_grant")})
    monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)
    tenant_id = await _seed_reauth(db)
    async with db() as session:
        await mp_tokens.refresh_expiring_mp_accounts(session, NOW, FakeRedis())
    assert oauth.called("refresh") == 1
    assert (await _row(db, tenant_id)).status == ACCOUNT_REAUTH_REQUIRED
    assert alerts_sent == [(tenant_id, "mp_reauth_required")]


async def test_a_reauth_row_for_another_reason_is_not_retried(db, monkeypatch, alerts_sent):
    oauth = FakeMercadoPagoOAuth()
    monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)
    tenant_id = await _seed_reauth(db, reason="something_else")
    async with db() as session:
        await mp_tokens.refresh_expiring_mp_accounts(session, NOW, FakeRedis())
    assert oauth.called("refresh") == 0
    assert alerts_sent == [(tenant_id, "mp_reauth_required")]
