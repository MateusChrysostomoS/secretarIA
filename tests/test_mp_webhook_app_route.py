"""POST /webhooks/mercadopago-app (and the F1 slug route with the Mercado Pago provider)."""

import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import event as sa_event, select

from secretaria.config import get_settings
from secretaria.core.database import get_session
from secretaria.models import ClinicPaymentAccount, PaymentWebhookEvent, PixDeposit, Tenant
from secretaria.services import tenant_config as cfg
from secretaria.services.payments import accounts, registry
from tests.mp_support import ACCESS, WEBHOOK_SECRET, order_webhook
from tests.payments_support import FakeArqPool, make_sessionmaker

APP = "/webhooks/mercadopago-app"


@pytest_asyncio.fixture
async def world(monkeypatch):
    from secretaria.main import app

    engine, maker = await make_sessionmaker()
    async with maker() as session:
        a = Tenant(id=uuid4(), clinic_name="A", phone_number_id="pn-a")
        b = Tenant(id=uuid4(), clinic_name="B", phone_number_id="pn-b")
        session.add_all([a, b])
        await session.flush()
        slugs = {}
        for tenant, seller in ((a, "seller-a"), (b, "seller-b")):
            row = await accounts.get_or_create_account_row(
                session, tenant_id=tenant.id, provider="mercadopago"
            )
            row.status = "connected"
            row.external_account_id = seller
            # `order_webhook` sends `live_mode: false`, i.e. a test-environment account (R1)
            row.oauth_environment = "test"
            cfg.set_payment_account_secrets(row, access_token=ACCESS)
            slugs[tenant.id] = row.webhook_slug
        for tenant, charge, ref in ((a, "ORDA1", "ref-a"), (b, "ORDB1", "ref-b")):
            session.add(
                PixDeposit(
                    tenant_id=tenant.id,
                    amount_cents=6000,
                    percent_applied=30,
                    provider="mercadopago",
                    provider_charge_id=charge,
                    external_reference=ref,
                    deposit_timing="before",
                )
            )
        await session.commit()

    async def _session():
        async with maker() as session:
            yield session

    pool = FakeArqPool()
    app.dependency_overrides[get_session] = _session
    monkeypatch.setattr(app.state, "arq_pool", pool, raising=False)
    monkeypatch.setenv("MERCADOPAGO_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.delenv("MERCADOPAGO_SIGNATURE_MODE", raising=False)
    monkeypatch.delenv("MERCADOPAGO_USER_ID_CHECK", raising=False)
    monkeypatch.delenv("MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS", raising=False)
    get_settings.cache_clear()
    yield SimpleNamespace(
        a=a.id,
        b=b.id,
        slug_a=slugs[a.id],
        slug_b=slugs[b.id],
        maker=maker,
        engine=engine,
        pool=pool,
    )
    app.dependency_overrides.pop(get_session, None)
    get_settings.cache_clear()
    await engine.dispose()


async def _post(client: AsyncClient, path, headers, body, query):
    return await client.post(path, content=body, headers=headers, params=query)


async def _rows(maker):
    async with maker() as session:
        return (await session.scalars(select(PaymentWebhookEvent))).all()


def test_the_provider_is_registered_by_name():
    assert registry._BUILTIN["mercadopago"].endswith("mercadopago_provider:MercadoPagoProvider")
    assert registry.get_provider("mercadopago").name == "mercadopago"


async def test_a_signed_event_lands_in_the_row_of_the_clinic_that_owns_the_charge(client, world):
    headers, body, query = order_webhook("paid", order_id="ORDB1", reference="ref-b", user_id="x")
    payload = json.loads(body)
    payload["data"]["payer"] = {"email": "payer@example.test", "identification": {"number": "1"}}
    response = await _post(client, APP, headers, json.dumps(payload).encode(), query)

    assert response.status_code == 200 and response.json() == {"status": "ok"}
    [row] = await _rows(world.maker)
    assert (row.tenant_id, row.provider, row.status) == (world.b, "mercadopago", "received")
    assert row.provider_charge_id == "ORDB1"
    assert row.event_id == "order.processed:ORDB1:processed:accredited"
    assert "payer@example.test" not in json.dumps(row.payload)  # minimised before it is stored
    assert row.payload["normalized"]["status"] == "PAID"
    assert world.pool.jobs == [("process_payment_event", (str(row.id),), {})]


async def test_a_forged_signature_is_401_before_any_sql_and_with_no_row_and_no_job(client, world):
    statements = []
    sa_event.listen(
        world.engine.sync_engine, "before_cursor_execute", lambda *args: statements.append(args[2])
    )
    headers, body, query = order_webhook("paid", order_id="ORDB1")
    signature = headers["x-signature"]
    headers["x-signature"] = signature[:-1] + ("0" if signature[-1] != "0" else "1")
    response = await _post(client, APP, headers, body, query)

    assert response.status_code == 401 and response.content == b""
    assert statements == []
    assert await _rows(world.maker) == [] and world.pool.jobs == []


async def test_a_replayed_old_timestamp_is_401(client, world):
    old_ms = int(time.time() * 1000) - 10 * 60 * 1000
    headers, body, query = order_webhook("paid", order_id="ORDB1", ts_ms=old_ms)
    assert (await _post(client, APP, headers, body, query)).status_code == 401


async def test_a_replayed_request_is_a_duplicate_not_a_second_event(client, world):
    headers, body, query = order_webhook("paid", order_id="ORDA1", reference="ref-a", user_id="x")
    first = await _post(client, APP, headers, body, query)
    second = await _post(client, APP, headers, body, query)
    assert first.json() == {"status": "ok"} and second.json() == {"status": "duplicate"}
    assert len(await _rows(world.maker)) == 1 and len(world.pool.jobs) == 1


async def test_a_charge_we_never_created_is_ignored_with_a_200_and_stores_nothing(client, world):
    headers, body, query = order_webhook("paid", order_id="ORDZZ9")
    response = await _post(client, APP, headers, body, query)
    assert response.status_code == 200 and response.json() == {"status": "ignored"}
    assert await _rows(world.maker) == [] and world.pool.jobs == []


async def test_unsigned_is_refused_by_default_and_accepted_only_for_a_known_charge_in_hint_only(
    client, world, monkeypatch
):
    headers, body, query = order_webhook("paid", order_id="ORDB1", sign_it=False)
    assert (await _post(client, APP, headers, body, query)).status_code == 401

    monkeypatch.setenv("MERCADOPAGO_SIGNATURE_MODE", "hint_only")
    get_settings.cache_clear()
    assert (await _post(client, APP, headers, body, query)).json() == {"status": "ok"}
    unknown = order_webhook("paid", order_id="ORDZZ9", sign_it=False)
    response = await _post(client, APP, unknown[0], unknown[1], unknown[2])
    assert response.json() == {"status": "ignored"}
    assert len(await _rows(world.maker)) == 1


async def test_with_the_user_id_check_a_seller_mismatch_is_ignored_and_stores_nothing(
    client, world, monkeypatch
):
    monkeypatch.setenv("MERCADOPAGO_USER_ID_CHECK", "true")
    get_settings.cache_clear()
    wrong = order_webhook("paid", order_id="ORDB1", reference="ref-b", user_id="seller-a")
    assert (await _post(client, APP, *_args(wrong))).json() == {"status": "ignored"}
    assert await _rows(world.maker) == []

    right = order_webhook("paid", order_id="ORDB1", reference="ref-b", user_id="seller-b")
    assert (await _post(client, APP, *_args(right))).json() == {"status": "ok"}
    [row] = await _rows(world.maker)
    assert row.tenant_id == world.b


def _args(webhook):
    headers, body, query = webhook
    return headers, body, query


async def test_content_type_and_size_are_checked_first(client, world):
    headers, body, query = order_webhook("paid", order_id="ORDB1")
    assert (
        await client.post(APP, content=body, headers={**headers, "content-type": "text/plain"})
    ).status_code == 415
    big = await client.post(APP, content=b"x" * (64 * 1024 + 1), headers=headers, params=query)
    assert big.status_code == 413


async def test_a_queue_outage_still_answers_200_because_the_event_is_already_durable(
    client, world, monkeypatch
):
    from secretaria.main import app

    monkeypatch.setattr(app.state, "arq_pool", FakeArqPool(fail_enqueue=True), raising=False)
    headers, body, query = order_webhook("paid", order_id="ORDB1", reference="ref-b", user_id="x")
    response = await _post(client, APP, headers, body, query)
    assert response.status_code == 200 and response.json() == {"status": "ok"}
    assert len(await _rows(world.maker)) == 1


async def test_the_f1_slug_route_works_with_the_mercado_pago_provider_and_the_url_owns_the_tenant(
    client, world
):
    path = f"/webhooks/mercadopago/{world.slug_a}"
    headers, body, query = order_webhook("paid", order_id="ORDB1", reference="ref-b", user_id="x")
    response = await _post(client, path, headers, body, query)
    assert response.status_code == 200
    [row] = await _rows(world.maker)
    assert row.tenant_id == world.a  # the URL decides the tenant: processing then finds no match

    forged = dict(headers, **{"x-signature": "ts=1,v1=00"})
    assert (await _post(client, path, forged, body, query)).status_code == 401


def test_the_default_notification_mode_stays_app():
    from secretaria.services.payments import mp_gate

    assert mp_gate.notification_mode(get_settings()) == "app"


# --------------------------------------------------------------------------
# Fail closed on an empty application secret (deferred from Task 3)
# --------------------------------------------------------------------------


async def test_an_empty_application_secret_fails_closed_with_401_and_no_sql(
    client, world, monkeypatch
):
    monkeypatch.setenv("MERCADOPAGO_WEBHOOK_SECRET", "")
    get_settings.cache_clear()
    statements = []
    sa_event.listen(
        world.engine.sync_engine, "before_cursor_execute", lambda *args: statements.append(args[2])
    )
    # a request "signed" with the empty key must not pass, nor one signed with the real key
    for secret in ("", WEBHOOK_SECRET):
        headers, body, query = order_webhook("paid", order_id="ORDB1", secret=secret)
        response = await _post(client, APP, headers, body, query)
        assert response.status_code == 401 and response.content == b""
    assert statements == []
    assert await _rows(world.maker) == [] and world.pool.jobs == []


# --------------------------------------------------------------------------
# R1: `live_mode` of the event must match the environment of the clinic's account
# --------------------------------------------------------------------------

_MISSING = object()


async def _set_environment(maker, tenant_id, value):
    async with maker() as session:
        row = await session.scalar(
            select(ClinicPaymentAccount).where(
                ClinicPaymentAccount.tenant_id == tenant_id,
                ClinicPaymentAccount.provider == "mercadopago",
            )
        )
        row.oauth_environment = value
        await session.commit()


def _with_live_mode(webhook, live_mode):
    """The signed manifest covers id, request id and ts - not the body - so the body can be
    edited without re-signing."""
    headers, body, query = webhook
    payload = json.loads(body)
    if live_mode is _MISSING:
        payload.pop("live_mode", None)
    else:
        payload["live_mode"] = live_mode
    return headers, json.dumps(payload).encode(), query


@pytest.mark.parametrize(("environment", "live_mode"), [("test", False), ("prod", True)])
async def test_an_event_from_the_accounts_own_environment_is_stored(
    client, world, environment, live_mode
):
    await _set_environment(world.maker, world.b, environment)
    webhook = order_webhook("paid", order_id="ORDB1", reference="ref-b")
    response = await _post(client, APP, *_with_live_mode(webhook, live_mode))
    assert response.json() == {"status": "ok"}
    [row] = await _rows(world.maker)
    assert row.tenant_id == world.b and len(world.pool.jobs) == 1


@pytest.mark.parametrize(
    ("environment", "live_mode"),
    [
        ("test", True),  # a production event for a test account
        ("prod", False),  # a test event for a production account
        (None, False),  # an account with no recorded environment never matches
        (None, True),
        ("test", _MISSING),  # no `live_mode` at all is a mismatch (strict)
        ("prod", _MISSING),
        ("prod", "true"),  # not a boolean
    ],
)
async def test_an_event_from_the_other_environment_is_ignored_and_stores_nothing(
    client, world, environment, live_mode
):
    await _set_environment(world.maker, world.b, environment)
    webhook = order_webhook("paid", order_id="ORDB1", reference="ref-b")
    response = await _post(client, APP, *_with_live_mode(webhook, live_mode))
    assert response.status_code == 200 and response.json() == {"status": "ignored"}
    assert await _rows(world.maker) == [] and world.pool.jobs == []


async def test_the_environment_mismatch_log_carries_booleans_only(client, world, monkeypatch):
    from secretaria.api import webhook_mercadopago_app as route

    seen = []

    class _Recorder:
        def warning(self, event, **fields):
            seen.append((event, fields))

        def info(self, event, **fields):
            pass

        def error(self, event, **fields):
            pass

    monkeypatch.setattr(route, "logger", _Recorder())
    await _set_environment(world.maker, world.b, "prod")
    webhook = order_webhook("paid", order_id="ORDB1", reference="ref-b")
    await _post(client, APP, *_with_live_mode(webhook, _MISSING))

    [(_, fields)] = [s for s in seen if s[0] == "mp_app_webhook_environment_mismatch"]
    assert fields and all(isinstance(value, bool) for value in fields.values())
    assert fields["live_mode_present"] is False


# --------------------------------------------------------------------------
# final review F4: a difference (adjustment) charge is found through its deposit
# --------------------------------------------------------------------------


async def _add_adjustment(maker, tenant_id, charge_id, *, deposit_provider="mercadopago"):
    from secretaria.models import DepositAdjustment

    async with maker() as session:
        deposit = PixDeposit(
            tenant_id=tenant_id,
            amount_cents=6000,
            percent_applied=30,
            provider=deposit_provider,
            provider_charge_id=f"DEP-{charge_id}",
            external_reference=f"ref-{charge_id}",
            deposit_timing="before",
        )
        session.add(deposit)
        await session.flush()
        session.add(
            DepositAdjustment(
                tenant_id=tenant_id,
                deposit_id=deposit.id,
                kind="increase",
                status="awaiting_payment",
                old_service="Consulta",
                new_service="Retorno",
                diff_cents=2000,
                provider_charge_id=charge_id,
            )
        )
        await session.commit()


async def test_an_adjustment_charge_lands_in_the_row_of_the_clinic_that_owns_it(client, world):
    await _add_adjustment(world.maker, world.b, "ADJB1")
    headers, body, query = order_webhook("paid", order_id="ADJB1", reference="adj-b", user_id="x")
    response = await _post(client, APP, headers, body, query)

    assert response.status_code == 200 and response.json() == {"status": "ok"}
    [row] = await _rows(world.maker)
    assert (row.tenant_id, row.provider, row.provider_charge_id) == (
        world.b,
        "mercadopago",
        "ADJB1",
    )
    assert world.pool.jobs == [("process_payment_event", (str(row.id),), {})]


async def test_an_adjustment_of_an_asaas_deposit_is_never_matched(client, world):
    await _add_adjustment(world.maker, world.b, "ADJB2", deposit_provider="asaas")
    headers, body, query = order_webhook("paid", order_id="ADJB2", user_id="x")
    response = await _post(client, APP, headers, body, query)
    assert response.json() == {"status": "ignored"}
    assert await _rows(world.maker) == [] and world.pool.jobs == []
