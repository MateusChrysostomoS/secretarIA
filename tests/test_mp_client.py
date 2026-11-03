"""Thin Mercado Pago clients: request shape, id safety, 429 handling and errors without a body."""

import json
from types import SimpleNamespace

import httpx
import pytest

from secretaria.services.payments import mercadopago as mp
from secretaria.services.payments.mercadopago import (
    MercadoPagoClient,
    MercadoPagoOAuthClient,
    MpError,
)

ACCESS = "APP_USR-access-secret-0123456789"
REFRESH = "TG-refresh-secret-0123456789"
CODE = "TG-authorization-code-0123456789"


@pytest.fixture(autouse=True)
def fake_settings(monkeypatch):
    """Settings stub, independent of which MERCADOPAGO_* fields have landed."""
    monkeypatch.setattr(
        mp,
        "get_settings",
        lambda: SimpleNamespace(
            MERCADOPAGO_BASE_URL="https://mp.test",
            MERCADOPAGO_TIMEOUT_SECONDS=5.0,
            MERCADOPAGO_CLIENT_ID="app-1",
            MERCADOPAGO_CLIENT_SECRET="client-secret-0123",
            MERCADOPAGO_RETRY_AFTER_CAP_SECONDS=5.0,
        ),
    )


@pytest.fixture
def sleeps(monkeypatch):
    waited = []

    async def fake_sleep(seconds):
        waited.append(seconds)

    monkeypatch.setattr(mp, "_sleep", fake_sleep)
    return waited


def _client(handler) -> MercadoPagoClient:
    return MercadoPagoClient(
        ACCESS, base_url="https://mp.test", timeout=5, transport=httpx.MockTransport(handler)
    )


def _oauth(handler) -> MercadoPagoOAuthClient:
    return MercadoPagoOAuthClient(
        base_url="https://mp.test", transport=httpx.MockTransport(handler)
    )


async def test_create_order_sends_bearer_idempotency_key_and_the_json_body():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(
            method=request.method,
            path=request.url.path,
            auth=request.headers.get("authorization"),
            idem=request.headers.get("x-idempotency-key"),
            body=json.loads(request.content),
        )
        return httpx.Response(201, json={"id": "ORD1"})

    assert await _client(handler).create_order({"total_amount": "60.00"}, "key-1") == {"id": "ORD1"}
    assert seen == {
        "method": "POST",
        "path": "/v1/orders",
        "auth": f"Bearer {ACCESS}",
        "idem": "key-1",
        "body": {"total_amount": "60.00"},
    }


async def test_get_and_cancel_use_the_documented_paths_and_a_cancel_idempotency_key():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("x-idempotency-key")))
        return httpx.Response(200, json={"id": "ORD1", "status": "canceled"})

    client = _client(handler)
    await client.get_order("ORD1")
    await client.cancel_order("ORD1")
    assert seen == [
        ("GET", "/v1/orders/ORD1", None),
        ("POST", "/v1/orders/ORD1/cancel", "ORD1:cancel"),
    ]


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "x" * 65, "ORD 1", "ORD1?x=1", "ORD1#"])
async def test_an_order_id_from_a_webhook_can_never_become_a_free_path(bad):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        raise AssertionError("no request may leave for an invalid id")

    for call in (_client(handler).get_order, _client(handler).cancel_order):
        with pytest.raises(MpError) as error:
            await call(bad)
        assert (error.value.status_code, error.value.code_hint) == (400, "invalid_id")


async def test_a_non_2xx_carries_status_and_a_symbolic_code_never_the_body():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            409,
            json={"errors": [{"code": "already_canceled", "message": f"secret text {ACCESS}"}]},
        )

    with pytest.raises(MpError) as error:
        await _client(handler).cancel_order("ORD1")
    assert (error.value.status_code, error.value.code_hint) == (409, "already_canceled")
    assert "secret text" not in str(error.value) and ACCESS not in str(error.value)
    assert error.value.retryable is False


async def test_an_error_without_json_has_no_hint_and_a_2xx_without_json_is_empty():
    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="<html>bad gateway</html>")

    with pytest.raises(MpError) as error:
        await _client(failing).get_order("ORD1")
    assert (error.value.status_code, error.value.code_hint) == (502, None)
    assert error.value.retryable is True

    def empty(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    assert await _client(empty).get_order("ORD1") == {}


async def test_a_connection_failure_is_status_zero():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    with pytest.raises(MpError) as error:
        await _client(handler).get_order("ORD1")
    assert (error.value.status_code, error.value.code_hint) == (0, "connection_error")
    assert error.value.retryable is True


async def test_oauth_exchange_sends_the_pkce_verifier_and_no_authorization_header():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(
            path=request.url.path,
            auth=request.headers.get("authorization"),
            body=json.loads(request.content),
        )
        return httpx.Response(200, json={"access_token": ACCESS})

    await _oauth(handler).exchange_code(
        CODE, redirect_uri="https://api.test/cb", code_verifier="ver-1"
    )
    assert seen["path"] == "/oauth/token" and seen["auth"] is None
    assert seen["body"] == {
        "client_id": "app-1",
        "client_secret": "client-secret-0123",
        "grant_type": "authorization_code",
        "code": CODE,
        "redirect_uri": "https://api.test/cb",
        "code_verifier": "ver-1",
    }


@pytest.mark.parametrize("asked", [True, False])
async def test_the_oauth_exchange_sends_test_token_only_when_asked(asked):
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={})

    await _oauth(handler).exchange_code(
        CODE, redirect_uri="https://a/cb", code_verifier="v", test_token=asked
    )
    assert ("test_token" in bodies[0]) is asked
    if asked:
        assert bodies[0]["test_token"] is True


async def test_oauth_refresh_sends_the_refresh_grant_and_errors_carry_only_the_code():
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(
            400, json={"error": "invalid_grant", "error_description": f"bad {REFRESH}"}
        )

    with pytest.raises(MpError) as error:
        await _oauth(handler).refresh(REFRESH)
    assert bodies == [
        {
            "client_id": "app-1",
            "client_secret": "client-secret-0123",
            "grant_type": "refresh_token",
            "refresh_token": REFRESH,
        }
    ]
    assert (error.value.status_code, error.value.code_hint) == (400, "invalid_grant")
    assert REFRESH not in str(error.value)


async def test_a_429_within_the_cap_waits_and_retries_once_with_the_same_key(sleeps):
    keys = []

    def handler(request: httpx.Request) -> httpx.Response:
        keys.append(request.headers.get("x-idempotency-key"))
        if len(keys) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(201, json={"id": "ORD1"})

    assert await _client(handler).create_order({}, "key-1") == {"id": "ORD1"}
    assert sleeps == [2.0] and keys == ["key-1", "key-1"]


async def test_a_429_above_the_cap_raises_at_once_without_waiting(sleeps):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "60"})

    with pytest.raises(MpError) as error:
        await _client(handler).create_order({}, "key-1")
    assert sleeps == [] and len(calls) == 1
    assert error.value.status_code == 429 and error.value.retryable is True
    assert error.value.retry_after_seconds == 60


async def test_a_second_429_after_the_retry_raises_and_never_tries_a_third_time(sleeps):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "1"})

    with pytest.raises(MpError) as error:
        await _client(handler).create_order({}, "key-1")
    assert sleeps == [1.0] and len(calls) == 2
    assert error.value.retryable is True and error.value.retry_after_seconds == 1


@pytest.mark.parametrize("raw", [None, "soon", "Wed, 21 Oct 2026 07:28:00 GMT"])
async def test_a_missing_or_unparsable_retry_after_is_zero(raw, sleeps):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={} if raw is None else {"Retry-After": raw})

    with pytest.raises(MpError) as error:
        await _client(handler).get_order("ORD1")
    assert error.value.retry_after_seconds == 0
    assert sleeps == [0.0]


def test_the_client_repr_never_shows_the_token():
    assert ACCESS not in repr(MercadoPagoClient(ACCESS, base_url="https://mp.test", timeout=1))


@pytest.mark.parametrize("key", ["", "   ", None])
async def test_create_order_without_an_idempotency_key_raises_and_sends_nothing(key):
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - must not run
        raise AssertionError("an order was sent without an idempotency key")

    with pytest.raises(MpError) as error:
        await _client(handler).create_order({"total_amount": "60.00"}, key)
    assert (error.value.status_code, error.value.code_hint) == (400, "missing_idempotency_key")
    assert error.value.retryable is False
