"""Secrets, payer data and the refund/split guards of the Mercado Pago code (TASK-074)."""

import ast
import json
import pathlib
from datetime import UTC, date, datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from httpx import AsyncClient

from secretaria.api import webhook_mercadopago_app
from secretaria.api.hub import mp_connect
from secretaria.api.hub.deps import get_current_tenant, require_clinic_manager
from secretaria.config import get_settings
from secretaria.core.database import get_session
from secretaria.core.logging import redact_free_text, redact_secrets
from secretaria.models import Tenant
from secretaria.services import tenant_config as cfg
from secretaria.services.payments import (
    accounts,
    mercadopago,
    mercadopago_provider,
    mp_oauth,
    mp_tokens,
)
from secretaria.services.payments.mercadopago import MercadoPagoClient, MpError
from secretaria.services.payments.mercadopago_provider import MercadoPagoProvider
from secretaria.services.payments.provider import ChargeRequest, PaymentAccount, ProviderError
from tests import test_payment_arch
from tests.mp_support import ACCESS, CODE, REFRESH, FakeMercadoPagoOAuth
from tests.payments_support import FakeArqPool, make_sessionmaker

ROOT = pathlib.Path(__file__).resolve().parent.parent / "src" / "secretaria"
MP_SOURCES = sorted(
    [
        *(ROOT / "services" / "payments").glob("mercadopago*.py"),
        *(ROOT / "services" / "payments").glob("mp_*.py"),
        ROOT / "api" / "webhook_mercadopago_app.py",
        ROOT / "api" / "hub" / "mp_connect.py",
    ]
)
_EXPECTED_MP_FILES = {
    "mercadopago.py",
    "mercadopago_provider.py",
    "mp_gate.py",
    "mp_oauth.py",
    "mp_signature.py",
    "mp_tokens.py",
    "webhook_mercadopago_app.py",
    "mp_connect.py",
}

_FORBIDDEN_NAMES = ("refund_payment", "refund_charge", "refundcharge", "create_refund", "do_refund")
_FORBIDDEN_TOKENS = {"split", "splits", "application_fee", "marketplace_fee", "splitrefunds"}
_LOG_LEVELS = {"debug", "info", "warning", "error", "exception", "critical"}
_FORBIDDEN_LOG_FIELDS = {
    "access_token", "refresh_token", "token", "code", "state", "verifier", "code_verifier",
    "client_secret", "webhook_secret", "secret", "payer_email", "payer_document", "email",
    "account", "request", "body", "headers", "payload", "authorization",
}  # fmt: skip


def _names(path: pathlib.Path):
    """Every identifier and string literal of the file."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value, node
        elif isinstance(node, ast.Name):
            yield node.id, node
        elif isinstance(node, ast.Attribute):
            yield node.attr, node
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            yield node.name, node
        elif isinstance(node, ast.arg):
            yield node.arg, node
        elif isinstance(node, ast.keyword) and node.arg:
            yield node.arg, node


def _literals(path: pathlib.Path):
    """String literals and keyword names only: where a request BODY would be built (a method
    call such as `"a,b".split(",")` is an attribute, not a `split` field)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value, node
        elif isinstance(node, ast.keyword) and node.arg:
            yield node.arg, node


def test_the_guards_scan_every_mercado_pago_source_and_the_core_guard_does_too():
    assert {path.name for path in MP_SOURCES} >= _EXPECTED_MP_FILES
    core = set(test_payment_arch.PAYMENT_SOURCES)
    assert ROOT / "api" / "hub" / "mp_connect.py" in core
    assert ROOT / "api" / "webhook_mercadopago_app.py" in core


@pytest.mark.parametrize("path", MP_SOURCES, ids=lambda p: p.name)
def test_no_mercado_pago_source_defines_or_calls_a_refund_or_a_split(path):
    assert path.exists(), path
    for text, node in _names(path):
        lowered = text.lower()
        for forbidden in _FORBIDDEN_NAMES:
            assert forbidden not in lowered, f"{path.name}:{node.lineno} mentions {forbidden}"
        assert "/refund" not in lowered, f"{path.name}:{node.lineno} has a refund URL path"
    for text, node in _literals(path):
        assert text.lower() not in _FORBIDDEN_TOKENS, f"{path.name}:{node.lineno} builds {text!r}"


@pytest.mark.parametrize("path", MP_SOURCES, ids=lambda p: p.name)
def test_no_mercado_pago_module_passes_a_secret_or_payer_field_to_the_logger_or_prints(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if getattr(node.func, "id", "") == "print":
            pytest.fail(f"{path.name}:{node.lineno} prints")
        if isinstance(node.func, ast.Attribute) and node.func.attr in _LOG_LEVELS:
            if getattr(node.func.value, "id", "") == "logger":
                for keyword in node.keywords:
                    assert (keyword.arg or "").lower() not in _FORBIDDEN_LOG_FIELDS, (
                        f"{path.name}:{node.lineno} logs {keyword.arg}"
                    )


def test_a_mercado_pago_token_inside_any_string_is_redacted_by_the_logging_pipeline():
    hidden = f"call failed for {ACCESS}, then {REFRESH} and {CODE} at step 2"
    out = redact_secrets(None, "warning", {"event": "x", "error": hidden, "n": 3})
    for secret in (ACCESS, REFRESH, CODE):
        assert secret not in out["error"]
    assert "***REDACTED***" in out["error"] and "call failed" in out["error"] and out["n"] == 3
    job_line = f"→ send_thing({{'note': 'hello {ACCESS}'}}, 'plain')"
    assert ACCESS not in redact_free_text(job_line)


def test_a_test_credential_shape_is_redacted_whichever_prefix_it_carries():
    # A test-environment token may start with `APP_USR-` as well as `TEST-` (prompt item 9):
    # the redactor matches the SHAPE of both and infers nothing else from the prefix.
    for secret in (
        "TEST-1234567890123456-092913-abcdef0123456789",
        "APP_USR-1234567890123456-092913-abcdef0123456789-987654321",
    ):
        out = redact_secrets(None, "info", {"event": "x", "note": f"got {secret}."})
        assert out["note"] == "got ***REDACTED***."
        assert redact_free_text(f"x({secret!r})") == "x('***REDACTED***')"


@pytest.mark.parametrize(
    "plain",
    [
        "TEST-short",  # below the minimum length: not a credential shape
        "UNITTEST-0123456789abcdef",  # no word boundary before the prefix
        "test-0123456789abcdef",  # prefixes are case-sensitive
        "status TG-1 ok",
    ],
)
def test_text_that_only_resembles_a_token_is_left_untouched(plain):
    out = redact_secrets(None, "info", {"event": "x", "note": plain})
    assert out["note"] == plain
    assert redact_free_text(plain) == plain


class _RecordingLogger:
    """Stand-in for a module's structlog logger. structlog caches loggers on first use, so
    neither capsys nor `capture_logs` reliably sees them (tests/test_arq_log_secret_redaction.py):
    record every call, RAW (before any redaction), directly."""

    def __init__(self, sink: list[str]) -> None:
        self._sink = sink

    def bind(self, **_kwargs):
        return self

    def __getattr__(self, _level: str):
        def emit(event, *args, **kwargs):
            self._sink.append(repr((event, args, kwargs)))

        return emit


@pytest.fixture
def recorded(monkeypatch) -> list[str]:
    sink: list[str] = []
    for module in (
        mp_oauth,
        mp_tokens,
        mercadopago,
        mercadopago_provider,
        mp_connect,
        webhook_mercadopago_app,
    ):
        monkeypatch.setattr(module, "logger", _RecordingLogger(sink))
    return sink


@pytest_asyncio.fixture
async def hub(monkeypatch):
    from fastapi import Depends

    from secretaria.main import app

    env = {
        "MERCADOPAGO_CONNECT_ENABLED": "true",
        "MERCADOPAGO_CLIENT_ID": "app-1",
        "MERCADOPAGO_CLIENT_SECRET": "client-secret-0123",
        "MERCADOPAGO_OAUTH_REDIRECT_URI": "https://api.example.test/oauth/mercadopago/callback",
        "MERCADOPAGO_POST_OAUTH_REDIRECT": "https://front.example.test/contexto/",
        "OAUTH_STATE_SECRET": "state-secret-for-tests",
        "MERCADOPAGO_WEBHOOK_SECRET": "platform-webhook-secret-0123",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("MERCADOPAGO_STATE_CHANNEL", raising=False)
    get_settings.cache_clear()
    engine, maker = await make_sessionmaker()
    async with maker() as session:
        tenant = Tenant(id=uuid4(), clinic_name="Clinic", phone_number_id="pn-a")
        session.add(tenant)
        await session.commit()

    async def _session():
        async with maker() as session:
            yield session

    async def _tenant(session=Depends(get_session)):
        return await session.get(Tenant, tenant.id)

    app.dependency_overrides[get_session] = _session
    app.dependency_overrides[get_current_tenant] = _tenant
    app.dependency_overrides[require_clinic_manager] = _tenant
    monkeypatch.setattr(app.state, "arq_pool", FakeArqPool(), raising=False)
    monkeypatch.setattr(mp_oauth, "MercadoPagoOAuthClient", lambda: FakeMercadoPagoOAuth())
    yield SimpleNamespace(maker=maker, tenant_id=tenant.id)
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_current_tenant, None)
    app.dependency_overrides.pop(require_clinic_manager, None)
    get_settings.cache_clear()
    await engine.dispose()


def _charge_request(email: str | None = "payer@example.test") -> ChargeRequest:
    return ChargeRequest(
        amount_cents=6000,
        external_reference="dep-1",
        description="Sinal",
        due_date=date(2026, 9, 29),
        payer_name="Maria",
        payer_email=email,
        expires_at=datetime(2026, 9, 29, 16, 0, tzinfo=UTC),
    )


async def test_the_whole_oauth_flow_puts_no_token_code_or_verifier_in_any_log_or_response(
    client: AsyncClient, hub, recorded, monkeypatch
):
    base = "/tenants/me/payment-accounts/mercadopago"
    headers = {"content-type": "application/json"}

    # 1. connect: the state token and the PKCE verifier are born here
    connect = await client.post(f"{base}/connect")
    token = parse_qs(urlparse(connect.json()["authorization_url"]).query)["state"][0]
    async with hub.maker() as session:
        row = await accounts.get_account_row(
            session, tenant_id=hub.tenant_id, provider="mercadopago"
        )
        verifier = cfg.get_payment_account_pkce_verifier(row)
    assert verifier

    # 2. the public callback (the ONLY place the code travels is the redirect to the front)
    callback = await client.get(
        "/oauth/mercadopago/callback", params={"code": CODE, "state": token}, follow_redirects=False
    )

    # 3. complete, a replay (refused) and a malformed body (never echoed)
    complete = await client.post(
        f"{base}/complete", content=json.dumps({"code": CODE, "state": token}), headers=headers
    )
    assert complete.status_code == 200
    again = await client.post(
        f"{base}/complete", content=json.dumps({"code": CODE, "state": token}), headers=headers
    )
    assert again.status_code == 422
    broken = await client.post(
        f"{base}/complete", content=b"{broken " + CODE.encode(), headers=headers
    )
    assert broken.status_code == 422

    # 4. a charge whose first call answers 401: the token is renewed ONCE (stored pair rotates)
    renewing = FakeMercadoPagoOAuth()
    echoed_401 = {"error": "unauthorized", "message": f"bad token {ACCESS} payer@example.test"}

    def orders(request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") == f"Bearer {ACCESS}":
            return httpx.Response(401, json=echoed_401)
        return httpx.Response(
            201,
            json={
                "id": "ORDER1",
                "transactions": {"payments": [{"payment_method": {"qr_code": "000201pix"}}]},
            },
        )

    async def refresher(tenant_id, stale):
        async with hub.maker() as session:
            outcome, fresh = await mp_tokens.refresh_account(
                session, tenant_id=tenant_id, stale_access_token=stale, oauth=renewing
            )
        return fresh if outcome in ("refreshed", "fresh_already") else None

    monkeypatch.setattr(
        mercadopago_provider,
        "client_for",
        lambda access: MercadoPagoClient(access, transport=httpx.MockTransport(orders)),
    )
    monkeypatch.setattr(mercadopago_provider, "_token_refresher", refresher)
    async with hub.maker() as session:
        account = await cfg.get_payment_account(session, hub.tenant_id, "mercadopago")
    assert account.access_token == ACCESS
    created = await MercadoPagoProvider().create_pix_charge(account, _charge_request())
    assert created.provider_charge_id == "ORDER1" and renewing.called("refresh") == 1
    renewed_access, renewed_refresh = f"{ACCESS}-n1", f"{REFRESH}-n1"

    # 5. a refused renewal (the grant was revoked at Mercado Pago) logs too
    async with hub.maker() as session:
        refused = FakeMercadoPagoOAuth(errors={"refresh": MpError(400, "invalid_grant")})
        outcome = await mp_tokens.refresh_account(
            session, tenant_id=hub.tenant_id, stale_access_token=renewed_access, oauth=refused
        )
    assert outcome == ("reauth_required", None)

    # 6. disconnect
    deleted = await client.delete(base)
    assert deleted.status_code == 200

    logged = "\n".join(recorded)
    assert "mp_oauth_invalid_state" in logged and "mp_refresh_refused" in logged
    assert "mp_http_error" in logged  # the 401 was logged, with a status only
    secrets = (
        ACCESS,
        REFRESH,
        renewed_access,
        renewed_refresh,
        CODE,
        token,
        verifier,
        "client-secret-0123",
        "state-secret-for-tests",
        "payer@example.test",
    )
    for secret in secrets:
        assert secret not in logged, "a secret reached a log call"
    responses = (connect, complete, again, broken, deleted)
    bodies = "".join(r.text + r.headers.get("location", "") for r in responses)
    for secret in (*secrets[:4], verifier, "client-secret-0123", "state-secret-for-tests"):
        assert secret not in bodies
    assert CODE not in again.text and CODE not in broken.text and CODE not in complete.text
    assert CODE in callback.headers["location"]  # the ONLY place the code travels: the redirect


async def test_a_webhook_secret_is_never_logged_by_the_application_webhook(
    client: AsyncClient, recorded, monkeypatch
):
    from tests.mp_support import WEBHOOK_SECRET, order_webhook

    monkeypatch.setenv("MERCADOPAGO_WEBHOOK_SECRET", WEBHOOK_SECRET)
    get_settings.cache_clear()
    headers, raw, query = order_webhook("paid", secret="wrong-secret-0123456789")
    try:
        await client.post("/webhooks/mercadopago-app", content=raw, params=query, headers=headers)
    finally:
        get_settings.cache_clear()
    logged = "\n".join(recorded)
    for secret in (WEBHOOK_SECRET, "wrong-secret-0123456789", headers["x-signature"]):
        assert secret not in logged


async def test_provider_and_client_errors_carry_no_response_body_and_no_payer_email(
    monkeypatch, recorded
):
    email = "payer@example.test"
    echoed = {"errors": [{"code": "bad_request", "message": f"{email} {ACCESS}"}]}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json=echoed)

    monkeypatch.setattr(
        mercadopago_provider,
        "client_for",
        lambda token: MercadoPagoClient(token, transport=httpx.MockTransport(handler)),
    )
    account = PaymentAccount(tenant_id=uuid4(), provider="mercadopago", access_token=ACCESS)
    request = _charge_request(email)
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().create_pix_charge(account, request)

    logged = "\n".join(recorded)
    rendered = f"{error.value!s} {error.value!r} {request!r} {account!r}"
    assert "mp_http_error" in logged  # it was logged, and only with a status
    for secret in (email, ACCESS, "bad_request"):
        assert secret not in logged and secret not in rendered
    assert error.value.code == "charge_failed" and error.value.retryable is False
    cause = error.value.__cause__
    assert isinstance(cause, MpError)
    assert email not in str(cause) and ACCESS not in str(cause) and ACCESS not in repr(cause)


# --------------------------------------------------------------------------
# final review F7: the uvicorn access log never carries the OAuth query string
# --------------------------------------------------------------------------


def _access_record(path: str, args=None):
    import logging

    return logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        args if args is not None else ("127.0.0.1:5000", "GET", path, "1.1", 302),
        None,
    )


def test_the_access_log_drops_the_query_of_an_oauth_path():
    from secretaria.core.logging import OAuthAccessLogQueryFilter

    code = "TG-authorization-code-0123456789"
    record = _access_record(f"/oauth/mercadopago/callback?code={code}&state=abc.def")
    assert OAuthAccessLogQueryFilter().filter(record) is True
    message = record.getMessage()
    assert message == '127.0.0.1:5000 - "GET /oauth/mercadopago/callback HTTP/1.1" 302'
    assert code not in message and "state" not in message


def test_the_access_log_keeps_every_other_path_untouched():
    from secretaria.core.logging import OAuthAccessLogQueryFilter

    path = "/webhooks/mercadopago-app?data.id=ord1&type=order"
    record = _access_record(path)
    assert OAuthAccessLogQueryFilter().filter(record) is True
    assert path in record.getMessage()
    plain = _access_record("/oauth/mercadopago/callback")
    OAuthAccessLogQueryFilter().filter(plain)
    assert plain.getMessage().endswith('"GET /oauth/mercadopago/callback HTTP/1.1" 302')


def test_an_unusual_access_record_is_rewritten_from_its_message():
    import logging

    from secretaria.core.logging import OAuthAccessLogQueryFilter

    record = logging.LogRecord(
        "uvicorn.access", logging.INFO, __file__, 1,
        'x - "GET /oauth/mercadopago/callback?code=SECRET1 HTTP/1.1" 302', (), None,
    )
    OAuthAccessLogQueryFilter().filter(record)
    assert "SECRET1" not in record.getMessage()
    assert "/oauth/mercadopago/callback HTTP/1.1" in record.getMessage()


def test_setup_installs_the_filter_on_the_uvicorn_access_logger_once():
    import logging

    from secretaria.core import logging as core_logging

    core_logging.install_access_log_oauth_filter()
    core_logging.install_access_log_oauth_filter()
    filters = logging.getLogger("uvicorn.access").filters
    assert sum(isinstance(f, core_logging.OAuthAccessLogQueryFilter) for f in filters) == 1
