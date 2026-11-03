"""Mercado Pago switches, the release gate, the secret accessors and the alert kinds (TASK-074)."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from secretaria.config import Settings, get_settings
from secretaria.models import ClinicPaymentAccount, Tenant
from secretaria.services import email, tenant_config as cfg
from secretaria.services.payments import accounts, alerts, mp_gate
from tests.payments_support import make_sessionmaker


def _settings(**overrides):
    base = {
        "MERCADOPAGO_CONNECT_ENABLED": True,
        "MERCADOPAGO_CLIENT_ID": "app-1",
        "MERCADOPAGO_CLIENT_SECRET": "client-secret",
        "MERCADOPAGO_OAUTH_REDIRECT_URI": "https://api.example.test/oauth/mercadopago/callback",
        "OAUTH_STATE_SECRET": "state-secret",
        "MERCADOPAGO_STATE_CHANNEL": "state",
        "MERCADOPAGO_ORDER_NOTIFICATION_MODE": "app",
        "MERCADOPAGO_SIGNATURE_MODE": "app_secret",
        "MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS": 300,
        "MERCADOPAGO_ENVIRONMENT": "test",
        "MERCADOPAGO_WEBHOOK_SECRET": "webhook-secret",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest_asyncio.fixture
async def db():
    engine, maker = await make_sessionmaker()
    yield maker
    await engine.dispose()


def test_connect_is_disabled_and_fails_closed_by_default(monkeypatch):
    monkeypatch.delenv("MERCADOPAGO_CONNECT_ENABLED", raising=False)
    get_settings.cache_clear()
    settings = get_settings()
    assert settings.MERCADOPAGO_CONNECT_ENABLED is False
    assert mp_gate.connect_blocker(settings) == "mercadopago_not_enabled"
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "missing",
    [
        "MERCADOPAGO_CLIENT_ID",
        "MERCADOPAGO_CLIENT_SECRET",
        "MERCADOPAGO_OAUTH_REDIRECT_URI",
        "OAUTH_STATE_SECRET",
    ],
)
def test_enabled_but_incomplete_configuration_is_not_configured(missing):
    assert mp_gate.connect_blocker(_settings(**{missing: ""})) == "mercadopago_not_configured"


def test_app_secret_mode_without_the_webhook_secret_is_not_configured():
    no_secret = _settings(MERCADOPAGO_WEBHOOK_SECRET="")
    assert mp_gate.connect_blocker(no_secret) == "mercadopago_not_configured"
    # an unknown mode falls back to app_secret, so it is blocked too
    unknown = _settings(MERCADOPAGO_WEBHOOK_SECRET="", MERCADOPAGO_SIGNATURE_MODE="off")
    assert mp_gate.connect_blocker(unknown) == "mercadopago_not_configured"
    hint_only = _settings(MERCADOPAGO_WEBHOOK_SECRET="", MERCADOPAGO_SIGNATURE_MODE="hint_only")
    assert mp_gate.connect_blocker(hint_only) is None


def test_enabled_and_configured_has_no_blocker():
    assert mp_gate.connect_blocker(_settings()) is None
    assert mp_gate.connect_blocker(_settings(MERCADOPAGO_CONNECT_ENABLED=False)) == (
        "mercadopago_not_enabled"
    )


def test_every_switch_accepts_both_documented_values_and_falls_back_to_the_strict_one():
    assert mp_gate.state_channel(_settings(MERCADOPAGO_STATE_CHANNEL=" REDIRECT_QUERY ")) == (
        "redirect_query"
    )
    assert mp_gate.state_channel(_settings(MERCADOPAGO_STATE_CHANNEL="cookie")) == "state"
    per_order = _settings(MERCADOPAGO_ORDER_NOTIFICATION_MODE="per_order")
    assert mp_gate.notification_mode(per_order) == "per_order"
    assert mp_gate.notification_mode(_settings(MERCADOPAGO_ORDER_NOTIFICATION_MODE="x")) == "app"
    assert mp_gate.signature_mode(_settings(MERCADOPAGO_SIGNATURE_MODE="HINT_ONLY")) == "hint_only"
    assert mp_gate.signature_mode(_settings(MERCADOPAGO_SIGNATURE_MODE="off")) == "app_secret"


def test_environment_accepts_test_and_prod_and_falls_back_to_test():
    assert mp_gate.environment(_settings(MERCADOPAGO_ENVIRONMENT=" PROD ")) == "prod"
    assert mp_gate.environment(_settings(MERCADOPAGO_ENVIRONMENT="test")) == "test"
    assert mp_gate.environment(_settings(MERCADOPAGO_ENVIRONMENT="live")) == "test"
    assert mp_gate.environment(_settings(MERCADOPAGO_ENVIRONMENT="")) == "test"


def test_the_timestamp_tolerance_is_never_negative_and_survives_garbage():
    def tolerance(value):
        return mp_gate.ts_tolerance_seconds(
            _settings(MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS=value)
        )

    assert (tolerance(90), tolerance(-5), tolerance("x")) == (90, 0, 300)


def test_new_settings_defaults():
    s = Settings(_env_file=None)
    assert s.MERCADOPAGO_ENVIRONMENT == "test"
    assert s.MERCADOPAGO_RETRY_AFTER_CAP_SECONDS == 5.0
    assert s.MERCADOPAGO_PANEL_URL == "https://www.mercadopago.com.br/"
    assert s.MERCADOPAGO_POST_OAUTH_REDIRECT == ""
    assert s.MERCADOPAGO_CONNECT_ENABLED is False


def test_post_oauth_redirect_url_three_branches():
    explicit = Settings(
        _env_file=None,
        MERCADOPAGO_POST_OAUTH_REDIRECT="https://x.test/back/",
        BRAIN_MESSAGE_PUBLIC_URL="https://portal.example",
    )
    assert explicit.MERCADOPAGO_POST_OAUTH_REDIRECT_URL == "https://x.test/back/"
    derived = Settings(_env_file=None, BRAIN_MESSAGE_PUBLIC_URL=" https://portal.example/ ")
    assert derived.MERCADOPAGO_POST_OAUTH_REDIRECT_URL == "https://portal.example/contexto/"
    fallback = Settings(_env_file=None, BRAIN_MESSAGE_PUBLIC_URL="")
    assert fallback.MERCADOPAGO_POST_OAUTH_REDIRECT_URL == "http://localhost:3000/contexto/"


async def test_refresh_token_and_verifier_are_decrypted_only_through_tenant_config(db):
    async with db() as session:
        tenant = Tenant(id=uuid4(), clinic_name="Clinic", phone_number_id="pn-gate")
        session.add(tenant)
        await session.flush()
        row = await accounts.get_or_create_account_row(
            session, tenant_id=tenant.id, provider="mercadopago"
        )
        assert cfg.get_payment_account_refresh_token(row) is None
        assert cfg.get_payment_account_pkce_verifier(row) is None
        cfg.set_payment_account_secrets(
            row, refresh_token="REFRESH-PLAIN", pkce_verifier="VER-PLAIN"
        )
        assert row.refresh_token_encrypted not in (None, "REFRESH-PLAIN")
        assert row.oauth_pkce_verifier_encrypted not in (None, "VER-PLAIN")
        assert cfg.get_payment_account_refresh_token(row) == "REFRESH-PLAIN"
        assert cfg.get_payment_account_pkce_verifier(row) == "VER-PLAIN"


@pytest.mark.parametrize("value", ["test", "prod", None])
async def test_oauth_environment_column_stores_test_prod_or_null(db, value):
    assert hasattr(ClinicPaymentAccount, "oauth_environment")
    async with db() as session:
        tenant = Tenant(id=uuid4(), clinic_name="Clinic", phone_number_id=f"pn-{uuid4().hex[:8]}")
        session.add(tenant)
        await session.flush()
        row = await accounts.get_or_create_account_row(
            session, tenant_id=tenant.id, provider="mercadopago"
        )
        row.oauth_environment = value
        await session.commit()
        await session.refresh(row)
        assert row.oauth_environment == value


def test_the_two_mercado_pago_alert_kinds_exist_and_the_mail_table_stays_in_sync():
    assert {"mp_token_expiring", "mp_reauth_required"} <= alerts.ALERT_KINDS
    assert set(email._PAYMENT_ALERTS) == alerts.ALERT_KINDS
    for kind in ("mp_token_expiring", "mp_reauth_required"):
        subject, what, todo = email._PAYMENT_ALERTS[kind]
        text = f"{subject} {what} {todo}"
        assert "Mercado Pago" in text and "Contexto" in text
        assert "http" not in text and "token" not in text.lower()


@pytest.mark.xfail(reason="sandbox proof not recorded yet (Task 14 sets RECORDED_ON)", strict=False)
def test_release_gate_sandbox_outcomes_recorded():
    assert mp_gate.RECORDED_ON is not None


# --- final review F11: a production deployment left on the test environment ----------------


@pytest.mark.parametrize(
    ("production", "enabled", "environment", "flagged"),
    [
        (True, True, "test", True),
        (True, True, "typo", True),  # the strict fallback is `test`
        (True, True, "prod", False),
        (True, False, "test", False),
        (False, True, "test", False),
    ],
)
def test_a_production_connection_on_the_test_environment_is_flagged(
    production, enabled, environment, flagged
):
    settings = _settings(
        is_production=production,
        MERCADOPAGO_CONNECT_ENABLED=enabled,
        MERCADOPAGO_ENVIRONMENT=environment,
    )
    assert mp_gate.test_environment_in_production(settings) is flagged


def test_startup_logs_a_critical_line_for_the_test_environment_in_production():
    from structlog.testing import capture_logs

    from secretaria import main

    risky = _settings(is_production=True)
    safe = _settings(is_production=True, MERCADOPAGO_ENVIRONMENT="prod")
    with capture_logs() as logs:
        main.warn_on_risky_payment_settings(risky)
        main.warn_on_risky_payment_settings(safe)
    assert [(e["event"], e["log_level"]) for e in logs] == [
        ("mercadopago_test_environment_in_production", "critical")
    ]


def test_the_lifespan_runs_the_startup_payment_check():
    import inspect

    from secretaria import main

    assert "warn_on_risky_payment_settings(settings)" in inspect.getsource(main.lifespan)
