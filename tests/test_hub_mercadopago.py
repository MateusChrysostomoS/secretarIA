"""Hub endpoints and the public callback of the Mercado Pago connection (spec section 12.3)."""

import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select

from secretaria.api.hub.deps import (
    get_current_tenant,
    require_clinic_clinician,
    require_clinic_manager,
)
from secretaria.config import get_settings
from secretaria.core.database import get_session
from secretaria.models import ClinicPaymentAccount, PixDeposit, Tenant
from secretaria.models.pix_deposit import PixDepositStatus
from secretaria.schemas.payment_accounts import PaymentAccountStatusOut
from secretaria.services.payments import mp_oauth
from tests.hub_auth import install_fake_brain_api, make_hub_token, reset_fake_brain_api
from tests.mp_support import ACCESS, CODE, REFRESH, FakeMercadoPagoOAuth
from tests.payments_support import FakeArqPool, make_sessionmaker

BASE = "/tenants/me/payment-accounts/mercadopago"
CALLBACK = "/oauth/mercadopago/callback"
FRONT = "https://front.example.test/contexto/"
ENV = {
    "MERCADOPAGO_CONNECT_ENABLED": "true",
    "MERCADOPAGO_CLIENT_ID": "app-1",
    "MERCADOPAGO_CLIENT_SECRET": "client-secret-0123",
    "MERCADOPAGO_OAUTH_REDIRECT_URI": "https://api.example.test/oauth/mercadopago/callback",
    "MERCADOPAGO_POST_OAUTH_REDIRECT": FRONT,
    "OAUTH_STATE_SECRET": "state-secret-for-tests",
    "MERCADOPAGO_WEBHOOK_SECRET": "platform-webhook-secret-0123",
}


@pytest_asyncio.fixture
async def world(monkeypatch):
    from fastapi import Depends

    from secretaria.main import app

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
    current = {"id": a.id}

    async def _session():
        async with maker() as session:
            yield session

    async def _tenant(session=Depends(get_session)):
        return await session.get(Tenant, current["id"])

    pool, oauth = FakeArqPool(), FakeMercadoPagoOAuth()
    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_current_tenant] = _tenant
    # Happy-path tests skip the role check (as a manager would pass it); the role tests call
    # `enforce_roles()`, which removes this override so the REAL TASK-020 dependency runs.
    app.dependency_overrides[require_clinic_manager] = _tenant
    app.dependency_overrides[require_clinic_clinician] = lambda: None  # the listing's guard
    monkeypatch.setattr(app.state, "arq_pool", pool, raising=False)
    monkeypatch.setattr(mp_oauth, "MercadoPagoOAuthClient", lambda: oauth)

    def enforce_roles() -> None:
        app.dependency_overrides.pop(require_clinic_manager, None)
        install_fake_brain_api(monkeypatch)

    yield SimpleNamespace(
        a=a.id,
        b=b.id,
        maker=maker,
        pool=pool,
        oauth=oauth,
        current=current,
        enforce_roles=enforce_roles,
    )
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_current_tenant, None)
    app.dependency_overrides.pop(require_clinic_manager, None)
    app.dependency_overrides.pop(require_clinic_clinician, None)
    reset_fake_brain_api()
    get_settings.cache_clear()
    await engine.dispose()


async def _connect(client: AsyncClient) -> str:
    response = await client.post(f"{BASE}/connect")
    assert response.status_code == 200
    return parse_qs(urlparse(response.json()["authorization_url"]).query)["state"][0]


async def _complete(client: AsyncClient, body):
    content = body if isinstance(body, (bytes, str)) else json.dumps(body)
    return await client.post(
        f"{BASE}/complete", content=content, headers={"content-type": "application/json"}
    )


def _query(response) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(response.headers["location"]).query).items()}


async def _no_rows(world) -> None:
    async with world.maker() as session:
        assert (await session.scalars(select(ClinicPaymentAccount))).all() == []


# --- connect ---------------------------------------------------------------------------------


async def test_connect_answers_the_authorization_url_and_nothing_else(client, world):
    response = await client.post(f"{BASE}/connect")
    assert response.status_code == 200
    assert set(response.json()) == {"authorization_url"}
    url = response.json()["authorization_url"]
    assert url.startswith("https://auth.mercadopago.com/authorization?")


async def test_connect_is_503_until_the_flag_is_turned_on(client, world, monkeypatch):
    monkeypatch.setenv("MERCADOPAGO_CONNECT_ENABLED", "false")
    get_settings.cache_clear()
    response = await client.post(f"{BASE}/connect")
    assert (response.status_code, response.json()) == (
        503,
        {"detail": {"code": "mercadopago_not_enabled"}},
    )
    assert (await _complete(client, {"code": CODE, "state": "s"})).status_code == 503
    await _no_rows(world)


async def test_the_shipped_default_is_off(client, world, monkeypatch):
    monkeypatch.delenv("MERCADOPAGO_CONNECT_ENABLED", raising=False)
    get_settings.cache_clear()
    assert get_settings().MERCADOPAGO_CONNECT_ENABLED is False
    for response in (
        await client.post(f"{BASE}/connect"),
        await _complete(client, {"code": CODE, "state": "s"}),
    ):
        assert (response.status_code, response.json()) == (
            503,
            {"detail": {"code": "mercadopago_not_enabled"}},
        )
    await _no_rows(world)
    assert world.pool.store == {}  # the gate answers before the limiter counts anything


async def test_connect_without_configuration_is_503_not_configured(client, world, monkeypatch):
    monkeypatch.setenv("MERCADOPAGO_CLIENT_SECRET", "")
    get_settings.cache_clear()
    response = await client.post(f"{BASE}/connect")
    assert (response.status_code, response.json()) == (
        503,
        {"detail": {"code": "mercadopago_not_configured"}},
    )
    await _no_rows(world)


async def test_the_eleventh_attempt_in_the_window_is_429_and_no_redis_fails_closed(
    client, world, monkeypatch
):
    statuses = [(await client.post(f"{BASE}/connect")).status_code for _ in range(11)]
    assert statuses == [200] * 10 + [429]
    assert (await client.post(f"{BASE}/connect")).json() == {"detail": {"code": "rate_limited"}}
    from secretaria.main import app

    monkeypatch.setattr(app.state, "arq_pool", None, raising=False)
    for response in (
        await client.post(f"{BASE}/connect"),
        await _complete(client, {"code": CODE, "state": "s"}),
        await client.delete(BASE),
    ):
        assert (response.status_code, response.json()) == (
            503,
            {"detail": {"code": "rate_limiter_unavailable"}},
        )


async def test_the_limit_is_per_clinic(client, world):
    for _ in range(10):
        await client.post(f"{BASE}/connect")
    assert (await client.post(f"{BASE}/connect")).status_code == 429
    world.current["id"] = world.b
    assert (await client.post(f"{BASE}/connect")).status_code == 200


# --- public callback -------------------------------------------------------------------------


async def test_the_public_callback_never_exchanges_the_code(client, world):
    response = await client.get(
        CALLBACK, params={"code": CODE, "state": "signed.token-1"}, follow_redirects=False
    )
    assert response.status_code == 302
    location = urlparse(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == FRONT
    assert _query(response) == {
        "pagamento": "confirmar",
        "code": CODE,
        "state": "signed.token-1",
    }
    assert world.oauth.calls == []  # nothing was exchanged, nothing was stored
    await _no_rows(world)


@pytest.mark.parametrize(
    ("params", "motivo"),
    [
        ({"error": "access_denied", "state": "s"}, "denied"),
        ({"error": "access_denied", "code": CODE, "state": "s"}, "denied"),
        ({"state": "signed.token-1"}, "invalid_request"),
        ({"code": CODE}, "invalid_request"),
        ({}, "invalid_request"),
        ({"code": "<script>alert(1)</script>", "state": "s"}, "invalid_request"),
        ({"code": CODE, "state": "a b"}, "invalid_request"),
        ({"code": CODE, "state": "x&pagamento=confirmar"}, "invalid_request"),
        ({"code": "https://evil.example/", "state": "s"}, "invalid_request"),
        ({"code": "x" * 600, "state": "s"}, "invalid_request"),
        ({"code": CODE, "state": "y" * 3000}, "invalid_request"),
    ],
)
async def test_the_callback_turns_any_problem_into_an_error_flag_and_never_echoes_input(
    client, world, params, motivo
):
    response = await client.get(CALLBACK, params=params, follow_redirects=False)
    assert response.status_code == 302
    location = urlparse(response.headers["location"])
    assert f"{location.scheme}://{location.netloc}{location.path}" == FRONT
    assert _query(response) == {"pagamento": "erro", "motivo": motivo}
    assert world.oauth.calls == []


async def test_the_callback_reads_the_redirect_query_token_in_that_channel(
    client, world, monkeypatch
):
    monkeypatch.setenv("MERCADOPAGO_STATE_CHANNEL", "redirect_query")
    get_settings.cache_clear()
    response = await client.get(
        CALLBACK, params={"code": CODE, "f": "signed.token-2"}, follow_redirects=False
    )
    query = _query(response)
    assert query["pagamento"] == "confirmar" and query["state"] == "signed.token-2"


async def test_the_callback_redirect_falls_back_to_the_brain_message_url(
    client, world, monkeypatch
):
    monkeypatch.setenv("MERCADOPAGO_POST_OAUTH_REDIRECT", "")
    monkeypatch.setenv("BRAIN_MESSAGE_PUBLIC_URL", "https://portal.example.test/")
    get_settings.cache_clear()
    response = await client.get(
        CALLBACK, params={"code": CODE, "state": "signed.token-1"}, follow_redirects=False
    )
    assert response.status_code == 302
    assert response.headers["location"].startswith("https://portal.example.test/contexto/?")


async def test_the_callback_answers_even_with_the_flag_off(client, world, monkeypatch):
    monkeypatch.setenv("MERCADOPAGO_CONNECT_ENABLED", "false")
    get_settings.cache_clear()
    response = await client.get(
        CALLBACK, params={"code": CODE, "state": "signed.token-1"}, follow_redirects=False
    )
    assert response.status_code == 302  # complete will refuse with 503; nothing happens here


# --- complete --------------------------------------------------------------------------------


async def test_complete_connects_and_the_response_carries_only_the_status(client, world):
    token = await _connect(client)
    response = await _complete(client, {"code": CODE, "state": token})

    assert response.status_code == 200
    assert response.json() == {
        "provider": "mercadopago",
        "status": "connected",
        "incomplete_reason": None,
        "capabilities": {"orders": True},
    }
    for secret in (ACCESS, REFRESH, CODE, token):
        assert secret not in response.text
    listed = (await client.get("/tenants/me/payment-accounts")).json()
    [mp] = [item for item in listed if item["provider"] == "mercadopago"]
    assert (mp["status"], mp["ready_for_before"]) == ("connected", True)
    assert all(secret not in json.dumps(listed) for secret in (ACCESS, REFRESH))


async def test_the_listing_keeps_the_f1_shape_and_never_exposes_the_token_expiry(client, world):
    await _complete(client, {"code": CODE, "state": await _connect(client)})
    listed = (await client.get("/tenants/me/payment-accounts")).json()
    [mp] = [item for item in listed if item["provider"] == "mercadopago"]
    assert set(mp) == set(PaymentAccountStatusOut.model_fields)
    assert mp["capabilities"] == {"orders": True} and mp["incomplete_reason"] is None
    text = json.dumps(listed)
    assert "expires" not in text and "environment" not in text and "verifier" not in text


async def test_after_connect_the_listing_shows_the_mercadopago_row_as_pending(client, world):
    await _connect(client)
    listed = (await client.get("/tenants/me/payment-accounts")).json()
    [mp] = [item for item in listed if item["provider"] == "mercadopago"]
    assert set(mp) == set(PaymentAccountStatusOut.model_fields)
    assert (mp["status"], mp["incomplete_reason"], mp["ready_for_before"]) == (
        "pending",
        None,
        False,
    )
    assert mp["capabilities"] == {} and mp["connected_at"] is None
    text = json.dumps(listed)
    assert "expires" not in text and "verifier" not in text


async def test_complete_with_another_clinics_state_is_422(client, world):
    world.current["id"] = world.b
    token_of_b = await _connect(client)
    world.current["id"] = world.a  # the victim's session
    response = await _complete(client, {"code": CODE, "state": token_of_b})

    assert (response.status_code, response.json()) == (422, {"detail": {"code": "invalid_state"}})
    async with world.maker() as session:
        rows = (await session.scalars(select(ClinicPaymentAccount))).all()
    assert [(row.tenant_id, row.access_token_encrypted) for row in rows] == [(world.b, None)]
    assert world.oauth.calls == []


async def test_a_state_completes_once(client, world):
    token = await _connect(client)
    assert (await _complete(client, {"code": CODE, "state": token})).status_code == 200
    again = await _complete(client, {"code": CODE, "state": token})
    assert (again.status_code, again.json()) == (422, {"detail": {"code": "invalid_state"}})
    assert world.oauth.called("exchange_code") == 1


@pytest.mark.parametrize(
    "body",
    [
        {"code": 5, "state": "x"},
        {},
        {"code": CODE},
        {"code": CODE, "state": "s", "extra": "field"},
        {"code": CODE, "state": None},
        [CODE],
        "not json " + CODE,
        b"{broken " + CODE.encode(),
        b"",
        {"code": CODE + "x" * 5000, "state": "s"},
        {"code": "has spaces " + CODE, "state": "s"},
        {"code": "", "state": "s"},
    ],
)
async def test_a_malformed_complete_body_is_422_and_never_echoes_what_was_sent(client, world, body):
    response = await _complete(client, body)
    assert (response.status_code, response.json()) == (422, {"detail": {"code": "invalid_body"}})
    assert CODE not in response.text and "x" * 50 not in response.text
    assert world.oauth.calls == []


async def test_an_exchange_failure_is_a_clean_422(client, world):
    from secretaria.services.payments.mercadopago import MpError

    token = await _connect(client)
    world.oauth.errors["exchange_code"] = MpError(400, "invalid_grant")
    response = await _complete(client, {"code": CODE, "state": token})
    assert (response.status_code, response.json()) == (422, {"detail": {"code": "exchange_failed"}})
    assert CODE not in response.text


async def test_a_grant_without_a_refresh_token_is_422_no_refresh_token(client, world):
    token = await _connect(client)
    world.oauth.exchange = {"access_token": ACCESS, "expires_in": 15552000, "user_id": 1}
    response = await _complete(client, {"code": CODE, "state": token})
    assert (response.status_code, response.json()) == (
        422,
        {"detail": {"code": "no_refresh_token"}},
    )
    assert ACCESS not in response.text
    async with world.maker() as session:
        row = (await session.scalars(select(ClinicPaymentAccount))).one()
    assert row.access_token_encrypted is None and row.status != "connected"


# --- disconnect ------------------------------------------------------------------------------


async def test_disconnect_revokes_then_404_and_is_409_while_a_charge_is_open(client, world):
    await _complete(client, {"code": CODE, "state": await _connect(client)})
    async with world.maker() as session:
        session.add(
            PixDeposit(
                tenant_id=world.a,
                amount_cents=6000,
                percent_applied=30,
                provider="mercadopago",
                provider_charge_id="ORDA1",
                external_reference="ref-a",
                status=PixDepositStatus.AWAITING,
                deposit_timing="before",
            )
        )
        await session.commit()
    blocked = await client.delete(BASE)
    assert (blocked.status_code, blocked.json()) == (409, {"detail": {"code": "open_charges"}})

    async with world.maker() as session:
        deposit = (await session.scalars(select(PixDeposit))).one()
        deposit.status = PixDepositStatus.EXPIRED
        await session.commit()
    ok = await client.delete(BASE)
    assert (ok.status_code, ok.json()) == (
        200,
        {
            "provider": "mercadopago",
            "status": "revoked",
            "incomplete_reason": None,
            "capabilities": {},
        },
    )
    async with world.maker() as session:
        row = (await session.scalars(select(ClinicPaymentAccount))).one()
    assert row.access_token_encrypted is None and row.refresh_token_encrypted is None
    again = await client.delete(BASE)
    assert (again.status_code, again.json()) == (404, {"detail": {"code": "not_connected"}})


async def test_disconnect_without_any_row_is_404(client, world):
    response = await client.delete(BASE)
    assert (response.status_code, response.json()) == (404, {"detail": {"code": "not_connected"}})


# --- roles (TASK-020) ------------------------------------------------------------------------

CONNECTION_ROUTES = (
    ("POST", f"{BASE}/connect", None),
    ("POST", f"{BASE}/complete", {"code": CODE, "state": "signed.token-1"}),
    ("DELETE", BASE, None),
)


def _hub_headers(tenant_id, role, **flags) -> dict[str, str]:
    """`Authorization` for a hub token whose introspection body carries `role` (None = a brain-api
    that predates TASK-020: no role keys at all)."""
    return {"Authorization": f"Bearer {make_hub_token(tenant_id=tenant_id, role=role, **flags)}"}


def _error_code(response) -> str:
    """The error code of a TASK-020 refusal, whether wrapped in `detail` or not."""
    body = response.json()
    inner = body.get("detail") if isinstance(body.get("detail"), dict) else body
    return inner["code"]


async def _call(client: AsyncClient, method: str, path: str, body, headers):
    content = None if body is None else json.dumps(body)
    return await client.request(
        method, path, content=content, headers={"content-type": "application/json", **headers}
    )


async def _nothing_was_written(world) -> None:
    await _no_rows(world)
    assert world.oauth.calls == [] and world.pool.jobs == []
    assert world.pool.store == {}  # the limiter never counted a refused caller


async def test_a_secretary_is_403_forbidden_role_on_connect_complete_and_disconnect(client, world):
    world.enforce_roles()
    headers = _hub_headers(world.a, "secretary")
    for method, path, body in CONNECTION_ROUTES:
        response = await _call(client, method, path, body, headers)
        assert (response.status_code, _error_code(response)) == (403, "forbidden_role"), path
        assert CODE not in response.text


async def test_a_hub_token_without_a_role_claim_is_403_role_claim_missing(client, world):
    world.enforce_roles()
    headers = _hub_headers(world.a, None)  # a token issued before brain-api emitted the role
    for method, path, body in CONNECTION_ROUTES:
        response = await _call(client, method, path, body, headers)
        assert (response.status_code, _error_code(response)) == (403, "role_claim_missing"), path


async def test_a_manager_passes_the_role_check_and_reaches_the_route(client, world):
    world.enforce_roles()
    headers = _hub_headers(world.a, "manager")
    response = await _call(client, "POST", f"{BASE}/connect", None, headers)
    assert response.status_code == 200 and set(response.json()) == {"authorization_url"}


async def test_a_doctor_is_forbidden_unless_they_own_the_clinic(client, world):
    world.enforce_roles()
    plain = await _call(client, "POST", f"{BASE}/connect", None, _hub_headers(world.a, "doctor"))
    assert (plain.status_code, _error_code(plain)) == (403, "forbidden_role")
    owner = await _call(
        client, "POST", f"{BASE}/connect", None, _hub_headers(world.a, "doctor", is_owner=True)
    )
    assert owner.status_code == 200  # the solo clinic owner is a manager for require_clinic_manager


async def test_a_refused_role_writes_nothing_and_calls_nothing(client, world, monkeypatch):
    world.enforce_roles()
    monkeypatch.setenv("MERCADOPAGO_CONNECT_ENABLED", "false")  # the role answer still comes first
    get_settings.cache_clear()
    for role in ("secretary", None):
        for method, path, body in CONNECTION_ROUTES:
            response = await _call(client, method, path, body, _hub_headers(world.a, role))
            assert response.status_code == 403
    await _nothing_was_written(world)


async def test_the_role_check_comes_before_the_rate_limiter_without_redis(
    client, world, monkeypatch
):
    from secretaria.main import app

    world.enforce_roles()
    monkeypatch.setattr(app.state, "arq_pool", None, raising=False)
    for method, path, body in CONNECTION_ROUTES:
        response = await _call(client, method, path, body, _hub_headers(world.a, "secretary"))
        assert (response.status_code, _error_code(response)) == (403, "forbidden_role"), path


def test_the_three_connection_routes_declare_require_clinic_manager_and_the_callback_does_not():
    from fastapi.routing import APIRoute

    from secretaria.main import app

    guarded: dict[tuple[str, str], bool] = {}
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = route.path
        for method in route.methods or ():
            calls = {dep.call for dep in route.dependant.dependencies}
            guarded[(method, path)] = require_clinic_manager in calls
    for method, path, _ in CONNECTION_ROUTES:
        assert guarded[(method, path)] is True, f"{method} {path} is not role-guarded"
    assert guarded[("GET", CALLBACK)] is False  # public navigation from Mercado Pago


# --- final review F3: the new 409 open_charges on connect and complete -----------------------


async def _add_open_charge(world, charge_id="ORDOPEN"):
    async with world.maker() as session:
        session.add(
            PixDeposit(
                tenant_id=world.a,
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


async def test_connect_is_409_open_charges_for_a_connected_clinic_with_open_charges(
    client, world
):
    await _complete(client, {"code": CODE, "state": await _connect(client)})
    await _add_open_charge(world)
    response = await client.post(f"{BASE}/connect")
    assert (response.status_code, response.json()) == (409, {"detail": {"code": "open_charges"}})


async def test_complete_is_409_open_charges_when_another_seller_would_replace_the_token(
    client, world
):
    from secretaria.services.payments import accounts

    await _complete(client, {"code": CODE, "state": await _connect(client)})
    async with world.maker() as session:
        row = await accounts.get_account_row(session, tenant_id=world.a, provider="mercadopago")
        row.status = "reauth_required"
        await session.commit()
    token = await _connect(client)
    await _add_open_charge(world)
    world.oauth.exchange = {**world.oauth.exchange, "user_id": 987654321}
    response = await _complete(client, {"code": CODE, "state": token})
    assert (response.status_code, response.json()) == (409, {"detail": {"code": "open_charges"}})
