"""Start and complete the Mercado Pago OAuth flow: one-shot state, PKCE, tenant isolation."""

import base64
import hashlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
import pytest_asyncio

from secretaria.config import get_settings
from secretaria.core import signing
from secretaria.core.crypto import decrypt
from secretaria.models import ClinicPaymentAccount, PixDeposit, Tenant
from secretaria.models.pix_deposit import FULFILLMENT_PROMOTING, PixDepositStatus
from secretaria.services import tenant_config as cfg
from secretaria.services.payments import accounts, mp_oauth
from secretaria.services.payments.mercadopago import MpError
from tests.mp_support import ACCESS, CODE, REFRESH, FakeMercadoPagoOAuth
from tests.payments_support import make_sessionmaker

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
CALLBACK = "https://api.example.test/oauth/mercadopago/callback"
STATE_SECRET = "state-secret-for-tests"
ENV = {
    "MERCADOPAGO_CONNECT_ENABLED": "true",
    "MERCADOPAGO_CLIENT_ID": "app-1",
    "MERCADOPAGO_CLIENT_SECRET": "client-secret-0123",
    "MERCADOPAGO_OAUTH_REDIRECT_URI": CALLBACK,
    "OAUTH_STATE_SECRET": STATE_SECRET,
    "MERCADOPAGO_WEBHOOK_SECRET": "platform-webhook-secret-0123",
    "OAUTH_STATE_MAX_AGE": "600",
}


@pytest_asyncio.fixture
async def world(monkeypatch):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MERCADOPAGO_STATE_CHANNEL", raising=False)
    get_settings.cache_clear()
    engine, maker = await make_sessionmaker()
    async with maker() as session:
        a = Tenant(id=uuid4(), clinic_name="A", phone_number_id="pn-a")
        b = Tenant(id=uuid4(), clinic_name="B", phone_number_id="pn-b")
        session.add_all([a, b])
        await session.commit()
    yield SimpleNamespace(a=a.id, b=b.id, maker=maker)
    get_settings.cache_clear()
    await engine.dispose()


async def _start(world, tenant_id) -> str:
    async with world.maker() as session:
        url = await mp_oauth.start_connect(session, tenant_id=tenant_id)
        await session.commit()
    return url


def _query(url: str) -> dict:
    return {key: values[0] for key, values in parse_qs(urlparse(url).query).items()}


def _state(url: str) -> str:
    return _query(url)["state"]


async def _complete(world, tenant_id, token, oauth, *, code=CODE):
    async with world.maker() as session:
        return await mp_oauth.complete_connect(
            session, tenant_id=tenant_id, code=code, token=token, now=NOW, client=oauth
        )


async def _row(world, tenant_id) -> ClinicPaymentAccount | None:
    async with world.maker() as session:
        return await accounts.get_account_row(session, tenant_id=tenant_id, provider="mercadopago")


async def test_start_builds_the_authorization_url_with_a_signed_state_and_s256_pkce(world):
    url = await _start(world, world.a)
    query = _query(url)
    assert url.startswith("https://auth.mercadopago.com/authorization?")
    assert (query["client_id"], query["response_type"]) == ("app-1", "code")
    assert query["platform_id"] == "mp"
    assert query["redirect_uri"] == CALLBACK and query["code_challenge_method"] == "S256"

    row = await _row(world, world.a)
    assert row.status == "pending"
    verifier = cfg.get_payment_account_pkce_verifier(row)
    assert verifier not in url and verifier not in row.oauth_pkce_verifier_encrypted
    digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    assert query["code_challenge"] == digest.rstrip(b"=").decode()
    payload = signing.verify(query["state"], STATE_SECRET, 600)
    assert payload == {"tenant_id": str(world.a), "n": mp_oauth.nonce_of(verifier)}


async def test_the_redirect_query_channel_carries_the_token_in_the_redirect_uri(world, monkeypatch):
    monkeypatch.setenv("MERCADOPAGO_STATE_CHANNEL", "redirect_query")
    get_settings.cache_clear()
    url = await _start(world, world.a)
    query = _query(url)
    assert "state" not in query and query["redirect_uri"].startswith(f"{CALLBACK}?f=")
    token = _query(query["redirect_uri"])["f"]

    oauth = FakeMercadoPagoOAuth()
    result = await _complete(world, world.a, token, oauth)
    assert result.outcome == "connected"
    assert oauth.calls[0][2] == query["redirect_uri"]  # the same redirect_uri as the authorization


async def test_start_is_blocked_while_disabled_and_creates_nothing(world, monkeypatch):
    monkeypatch.setenv("MERCADOPAGO_CONNECT_ENABLED", "false")
    get_settings.cache_clear()
    with pytest.raises(mp_oauth.ConnectBlocked) as blocked:
        await _start(world, world.a)
    assert blocked.value.code == "mercadopago_not_enabled"
    assert await _row(world, world.a) is None


async def test_a_completed_flow_stores_the_pair_encrypted_and_marks_the_clinic_connected(world):
    url = await _start(world, world.a)
    oauth = FakeMercadoPagoOAuth()
    result = await _complete(world, world.a, _state(url), oauth)

    assert (result.outcome, result.status, result.code) == ("connected", "connected", None)
    assert result.capabilities == {"orders": True}
    row = await _row(world, world.a)
    stored = (decrypt(row.access_token_encrypted), decrypt(row.refresh_token_encrypted))
    assert stored == (ACCESS, REFRESH)
    assert ACCESS not in row.access_token_encrypted and REFRESH not in row.refresh_token_encrypted
    assert row.external_account_id == "123456789"
    assert _utc(row.oauth_access_expires_at) == NOW + timedelta(seconds=15552000)
    assert (row.status, row.incomplete_reason) == ("connected", None)
    assert _utc(row.connected_at) == NOW and _utc(row.last_verified_at) == NOW
    assert row.oauth_pkce_verifier_encrypted is None  # consumed
    [(_, code, redirect_uri, verifier)] = oauth.calls
    assert (code, redirect_uri) == (CODE, CALLBACK) and len(verifier) >= 43


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def test_a_state_can_be_used_only_once(world):
    token = _state(await _start(world, world.a))
    oauth = FakeMercadoPagoOAuth()
    assert (await _complete(world, world.a, token, oauth)).outcome == "connected"
    again = await _complete(world, world.a, token, oauth)
    assert (again.outcome, again.code) == ("refused", "invalid_state")
    assert oauth.called("exchange_code") == 1


async def test_a_state_started_by_another_clinic_is_refused_at_complete_and_nothing_is_written(
    world,
):
    """OAuth fixation: the attacker (B) builds an authorization URL with B's state and sends it to
    a victim logged in as A. The victim's browser then completes it AS A: refused."""
    token_of_b = _state(await _start(world, world.b))
    oauth = FakeMercadoPagoOAuth()
    refused = await _complete(world, world.a, token_of_b, oauth)

    assert (refused.outcome, refused.code) == ("refused", "invalid_state")
    assert oauth.calls == [] and await _row(world, world.a) is None
    # B's flow was not consumed by the attempt: B can still finish it
    assert (await _complete(world, world.b, token_of_b, oauth)).outcome == "connected"


async def test_a_second_connect_invalidates_the_first_state(world):
    first = _state(await _start(world, world.a))
    second = _state(await _start(world, world.a))
    oauth = FakeMercadoPagoOAuth()
    stale = await _complete(world, world.a, first, oauth)
    assert (stale.outcome, stale.code) == ("refused", "invalid_state")
    assert (await _complete(world, world.a, second, oauth)).outcome == "connected"


async def test_a_tampered_or_expired_state_is_refused(world, monkeypatch):
    token = _state(await _start(world, world.a))
    oauth = FakeMercadoPagoOAuth()
    for bad in (
        token[:-3] + ("AAA" if token[-3:] != "AAA" else "BBB"),
        signing.sign({"tenant_id": str(world.a), "n": "x"}, "another-secret"),
        "not-a-token",
        "",
    ):
        result = await _complete(world, world.a, bad, oauth)
        assert (result.outcome, result.code) == ("refused", "invalid_state")

    real = signing.time.time
    monkeypatch.setattr(signing.time, "time", lambda: real() - 10_000)
    old = _state(await _start(world, world.a))  # signed 10 000 s ago: past the 600 s limit
    monkeypatch.setattr(signing.time, "time", real)
    result = await _complete(world, world.a, old, oauth)
    assert (result.outcome, result.code) == ("refused", "invalid_state")
    assert oauth.calls == []


async def test_a_signed_state_with_no_flow_in_progress_is_refused(world):
    orphan = signing.sign({"tenant_id": str(world.a), "n": "x"}, STATE_SECRET)
    result = await _complete(world, world.a, orphan, FakeMercadoPagoOAuth())
    assert (result.outcome, result.code) == ("refused", "invalid_state")


async def test_a_failed_exchange_consumes_the_state_and_stores_nothing(world):
    token = _state(await _start(world, world.a))
    oauth = FakeMercadoPagoOAuth(errors={"exchange_code": MpError(400, "invalid_grant")})
    result = await _complete(world, world.a, token, oauth)
    assert (result.outcome, result.code) == ("refused", "exchange_failed")
    row = await _row(world, world.a)
    assert row.status == "pending" and row.access_token_encrypted is None
    retry = await _complete(world, world.a, token, FakeMercadoPagoOAuth())
    assert (retry.outcome, retry.code) == ("refused", "invalid_state")  # the user restarts


async def test_a_token_without_a_refresh_token_is_refused_and_nothing_is_stored(world):
    token = _state(await _start(world, world.a))
    oauth = FakeMercadoPagoOAuth(exchange={"access_token": ACCESS, "expires_in": 100})
    result = await _complete(world, world.a, token, oauth)
    assert (result.outcome, result.code) == ("refused", "no_refresh_token")
    row = await _row(world, world.a)
    assert row.status == "pending" and row.access_token_encrypted is None
    assert row.refresh_token_encrypted is None


async def test_missing_expiry_and_user_id_fall_back_safely(world):
    token = _state(await _start(world, world.a))
    oauth = FakeMercadoPagoOAuth(exchange={"access_token": ACCESS, "refresh_token": REFRESH})
    assert (await _complete(world, world.a, token, oauth)).outcome == "connected"
    row = await _row(world, world.a)
    assert _utc(row.oauth_access_expires_at) == NOW + timedelta(days=180)
    assert row.external_account_id is None


async def test_disconnect_forgets_every_secret_and_is_idempotent(world):
    token = _state(await _start(world, world.a))
    await _complete(world, world.a, token, FakeMercadoPagoOAuth())
    async with world.maker() as session:
        result = await mp_oauth.disconnect_mercadopago_account(session, tenant_id=world.a)
        assert result == "revoked"
        await session.commit()
    row = await _row(world, world.a)
    assert row.status == "revoked" and row.access_token_encrypted is None
    assert row.refresh_token_encrypted is None and row.external_account_id is None
    async with world.maker() as session:
        result = await mp_oauth.disconnect_mercadopago_account(session, tenant_id=world.a)
        assert result == "not_connected"
        stranger = await mp_oauth.disconnect_mercadopago_account(session, tenant_id=uuid4())
        assert stranger == "not_connected"


@pytest.mark.parametrize(
    ("status", "fulfillment"),
    [(PixDepositStatus.AWAITING, "none"), (PixDepositStatus.PAID, FULFILLMENT_PROMOTING)],
)
async def test_disconnect_is_refused_while_a_charge_is_open(world, status, fulfillment):
    await _complete(world, world.a, _state(await _start(world, world.a)), FakeMercadoPagoOAuth())
    async with world.maker() as session:
        session.add(
            PixDeposit(
                tenant_id=world.a,
                amount_cents=6000,
                percent_applied=30,
                provider="mercadopago",
                provider_charge_id="ORDA1",
                external_reference="ref-a",
                status=status,
                fulfillment_status=fulfillment,
                deposit_timing="before",
            )
        )
        await session.commit()
    async with world.maker() as session:
        result = await mp_oauth.disconnect_mercadopago_account(session, tenant_id=world.a)
        assert result == "open_charges"
    assert (await _row(world, world.a)).status == "connected"
    assert (await _row(world, world.a)).access_token_encrypted is not None


# --- TASK-074 additions: R1 environment, R11 default-off gate, hygiene, disconnect scope ------


async def test_the_connection_is_off_by_default(world, monkeypatch):
    monkeypatch.delenv("MERCADOPAGO_CONNECT_ENABLED", raising=False)
    get_settings.cache_clear()
    assert get_settings().MERCADOPAGO_CONNECT_ENABLED is False
    with pytest.raises(mp_oauth.ConnectBlocked) as blocked:
        await _start(world, world.a)
    assert blocked.value.code == "mercadopago_not_enabled"
    assert await _row(world, world.a) is None


async def test_start_is_blocked_while_the_application_is_not_configured(world, monkeypatch):
    monkeypatch.setenv("MERCADOPAGO_CLIENT_SECRET", "")
    get_settings.cache_clear()
    with pytest.raises(mp_oauth.ConnectBlocked) as blocked:
        await _start(world, world.a)
    assert blocked.value.code == "mercadopago_not_configured"
    assert await _row(world, world.a) is None


@pytest.mark.parametrize(
    ("configured", "stored", "test_token"),
    [
        (None, "test", True),
        ("test", "test", True),
        ("prod", "prod", False),
        ("bogus", "test", True),
    ],
)
async def test_the_platform_environment_is_stored_and_drives_test_token(
    world, monkeypatch, configured, stored, test_token
):
    if configured is None:
        monkeypatch.delenv("MERCADOPAGO_ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("MERCADOPAGO_ENVIRONMENT", configured)
    get_settings.cache_clear()
    token = _state(await _start(world, world.a))
    oauth = FakeMercadoPagoOAuth()
    assert (await _complete(world, world.a, token, oauth)).outcome == "connected"
    assert oauth.test_tokens == [test_token]
    assert (await _row(world, world.a)).oauth_environment == stored


async def test_a_refused_completion_does_not_set_the_environment(world):
    token = _state(await _start(world, world.a))
    oauth = FakeMercadoPagoOAuth(exchange={"access_token": ACCESS})
    assert (await _complete(world, world.a, token, oauth)).code == "no_refresh_token"
    assert (await _row(world, world.a)).oauth_environment is None


async def test_a_foreign_state_does_not_consume_the_victims_own_flow(world):
    own = _state(await _start(world, world.a))
    foreign = _state(await _start(world, world.b))
    oauth = FakeMercadoPagoOAuth()
    assert (await _complete(world, world.a, foreign, oauth)).code == "invalid_state"
    assert oauth.calls == []
    row = await _row(world, world.a)
    assert row.status == "pending" and row.access_token_encrypted is None
    assert row.oauth_pkce_verifier_encrypted is not None
    assert (await _complete(world, world.a, own, oauth)).outcome == "connected"


async def test_the_state_carries_no_secret(world):
    url = await _start(world, world.a)
    row = await _row(world, world.a)
    verifier = cfg.get_payment_account_pkce_verifier(row)
    payload = signing.verify(_state(url), STATE_SECRET, 600)
    serialized = repr(payload)
    for secret in (verifier, STATE_SECRET, ENV["MERCADOPAGO_CLIENT_SECRET"]):
        assert secret not in serialized and secret not in url


async def test_no_code_verifier_or_token_reaches_the_logs_or_the_result(world):
    from structlog.testing import capture_logs

    with capture_logs() as logs:
        token = _state(await _start(world, world.a))
        row = await _row(world, world.a)
        verifier = cfg.get_payment_account_pkce_verifier(row)
        results = [
            await _complete(world, world.a, token, FakeMercadoPagoOAuth(exchange={})),
            await _complete(world, world.a, "tampered", FakeMercadoPagoOAuth()),
        ]
        token = _state(await _start(world, world.a))
        results.append(
            await _complete(
                world,
                world.a,
                token,
                FakeMercadoPagoOAuth(errors={"exchange_code": MpError(400, "invalid_grant")}),
            )
        )
        token = _state(await _start(world, world.a))
        results.append(await _complete(world, world.a, token, FakeMercadoPagoOAuth()))
    assert [r.outcome for r in results] == ["refused", "refused", "refused", "connected"]
    visible = repr(logs) + repr(results)
    for secret in (CODE, ACCESS, REFRESH, verifier, STATE_SECRET, ENV["MERCADOPAGO_CLIENT_SECRET"]):
        assert secret not in visible
    assert token not in visible


async def test_disconnect_is_refused_while_a_paid_charge_awaits_promotion(world):
    await _complete(world, world.a, _state(await _start(world, world.a)), FakeMercadoPagoOAuth())
    async with world.maker() as session:
        session.add(
            PixDeposit(
                tenant_id=world.a,
                amount_cents=6000,
                percent_applied=30,
                provider="mercadopago",
                provider_charge_id="ORDA2",
                external_reference="ref-a2",
                status=PixDepositStatus.PAID,
                fulfillment_status="none",
                deposit_timing="before",
            )
        )
        await session.commit()
    async with world.maker() as session:
        assert (
            await mp_oauth.disconnect_mercadopago_account(session, tenant_id=world.a)
            == "open_charges"
        )


async def test_open_charges_of_another_provider_or_clinic_do_not_block_disconnect(world):
    await _complete(world, world.a, _state(await _start(world, world.a)), FakeMercadoPagoOAuth())
    async with world.maker() as session:
        session.add_all(
            [
                PixDeposit(
                    tenant_id=world.a,
                    amount_cents=6000,
                    percent_applied=30,
                    provider="asaas",
                    provider_charge_id="pay_asaas",
                    external_reference="ref-asaas",
                    status=PixDepositStatus.AWAITING,
                    deposit_timing="before",
                ),
                PixDeposit(
                    tenant_id=world.b,
                    amount_cents=6000,
                    percent_applied=30,
                    provider="mercadopago",
                    provider_charge_id="ORDB1",
                    external_reference="ref-b",
                    status=PixDepositStatus.AWAITING,
                    deposit_timing="before",
                ),
            ]
        )
        await session.commit()
    async with world.maker() as session:
        result = await mp_oauth.disconnect_mercadopago_account(session, tenant_id=world.a)
        assert result == "revoked"
        await session.commit()
    row = await _row(world, world.a)
    assert row.status == "revoked" and row.oauth_environment is None


# --- final review F3: a reconnect never strands money ----------------------------------------


async def _open_charge(world, tenant_id, charge_id="ORDOPEN"):
    async with world.maker() as session:
        session.add(
            PixDeposit(
                tenant_id=tenant_id,
                amount_cents=6000,
                percent_applied=30,
                provider="mercadopago",
                provider_charge_id=charge_id,
                external_reference=f"ref-{charge_id}",
                status=PixDepositStatus.AWAITING,
                deposit_timing="before",
            )
        )
        await session.commit()


async def test_a_connected_clinic_with_open_charges_cannot_start_a_new_connection(world):
    await _complete(world, world.a, _state(await _start(world, world.a)), FakeMercadoPagoOAuth())
    await _open_charge(world, world.a)
    before = await _row(world, world.a)
    with pytest.raises(mp_oauth.ConnectBlocked) as blocked:
        await _start(world, world.a)
    assert blocked.value.code == "open_charges"
    after = await _row(world, world.a)
    assert after.oauth_pkce_verifier_encrypted is None  # no flow was started
    assert after.access_token_encrypted == before.access_token_encrypted


async def test_a_clinic_whose_token_died_may_reconnect_even_with_open_charges(world):
    await _complete(world, world.a, _state(await _start(world, world.a)), FakeMercadoPagoOAuth())
    await _open_charge(world, world.a)
    async with world.maker() as session:
        row = await accounts.get_account_row(session, tenant_id=world.a, provider="mercadopago")
        row.status = "reauth_required"
        row.incomplete_reason = "mp_reauth_required"
        await session.commit()
    url = await _start(world, world.a)
    result = await _complete(world, world.a, _state(url), FakeMercadoPagoOAuth())
    assert result.outcome == "connected"  # the same seller: the open charge keeps its token


async def test_a_connected_clinic_without_open_charges_may_reconnect(world):
    await _complete(world, world.a, _state(await _start(world, world.a)), FakeMercadoPagoOAuth())
    url = await _start(world, world.a)
    assert url.startswith("https://auth.mercadopago.com/authorization?")


async def test_a_reconnect_to_another_seller_with_open_charges_keeps_the_old_pair(world):
    await _complete(world, world.a, _state(await _start(world, world.a)), FakeMercadoPagoOAuth())
    async with world.maker() as session:
        row = await accounts.get_account_row(session, tenant_id=world.a, provider="mercadopago")
        row.status = "reauth_required"
        await session.commit()
    token = _state(await _start(world, world.a))
    await _open_charge(world, world.a)
    before = await _row(world, world.a)
    other_seller = FakeMercadoPagoOAuth(
        exchange={
            "access_token": "APP_USR-other-seller-access-0123",
            "refresh_token": "TG-other-seller-refresh-0123",
            "expires_in": 15552000,
            "user_id": 987654321,
        }
    )
    result = await _complete(world, world.a, token, other_seller)
    assert (result.outcome, result.code) == ("refused", "open_charges")
    after = await _row(world, world.a)
    assert after.access_token_encrypted == before.access_token_encrypted
    assert after.refresh_token_encrypted == before.refresh_token_encrypted
    assert (after.external_account_id, after.status) == ("123456789", "reauth_required")


async def test_a_reconnect_to_another_seller_without_open_charges_connects(world):
    await _complete(world, world.a, _state(await _start(world, world.a)), FakeMercadoPagoOAuth())
    token = _state(await _start(world, world.a))
    other_seller = FakeMercadoPagoOAuth(
        exchange={
            "access_token": "APP_USR-other-seller-access-0123",
            "refresh_token": "TG-other-seller-refresh-0123",
            "expires_in": 15552000,
            "user_id": 987654321,
        }
    )
    result = await _complete(world, world.a, token, other_seller)
    assert result.outcome == "connected"
    assert (await _row(world, world.a)).external_account_id == "987654321"
