"""Mercado Pago through the F1 payment core: webhook -> durable row -> `get_charge` authority.

No new production code: these tests pass only if the provider (Task 6) and the webhook routes
(Task 7) fit `event_processor.process_payment_event_row` unchanged. Fakes only, no network.
"""

from types import SimpleNamespace
from uuid import uuid4

import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select

from secretaria.config import get_settings
from secretaria.core.database import get_session
from secretaria.models import PaymentAttentionItem, PaymentWebhookEvent, PixDeposit, Tenant
from secretaria.models.pix_deposit import PixDepositStatus
from secretaria.services import tenant_config as cfg
from secretaria.services.payments import accounts, event_processor, mercadopago_provider, registry
from secretaria.services.payments.mercadopago import MpError
from secretaria.services.payments.mercadopago_provider import MercadoPagoProvider
from tests.mp_support import WEBHOOK_SECRET, FakeMercadoPagoClient, mp_order, order_webhook
from tests.payments_support import FakeArqPool, make_sessionmaker

APP = "/webhooks/mercadopago-app"
TOKEN_A = "access-token-of-clinic-a"
TOKEN_B = "access-token-of-clinic-b"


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
        for tenant, seller, token in ((a, "seller-a", TOKEN_A), (b, "seller-b", TOKEN_B)):
            row = await accounts.get_or_create_account_row(
                session, tenant_id=tenant.id, provider="mercadopago"
            )
            row.status = "connected"
            row.external_account_id = seller
            # `order_webhook` sends `live_mode: false`, i.e. a test-environment account (R1)
            row.oauth_environment = "test"
            cfg.set_payment_account_secrets(row, access_token=token)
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

    fakes = {
        TOKEN_A: FakeMercadoPagoClient(order=mp_order("paid", order_id="ORDA1", reference="ref-a")),
        TOKEN_B: FakeMercadoPagoClient(order=mp_order("paid", order_id="ORDB1", reference="ref-b")),
    }
    monkeypatch.setattr(mercadopago_provider, "client_for", lambda token: fakes[token])
    monkeypatch.setattr(mercadopago_provider, "_token_refresher", None)
    monkeypatch.setitem(registry._PROVIDERS, "mercadopago", MercadoPagoProvider())

    async def _session():
        async with maker() as session:
            yield session

    app.dependency_overrides[get_session] = _session
    monkeypatch.setattr(app.state, "arq_pool", FakeArqPool(), raising=False)
    monkeypatch.setenv("MERCADOPAGO_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.delenv("MERCADOPAGO_SIGNATURE_MODE", raising=False)
    monkeypatch.delenv("MERCADOPAGO_USER_ID_CHECK", raising=False)
    monkeypatch.delenv("MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS", raising=False)
    get_settings.cache_clear()
    yield SimpleNamespace(
        a=a.id, b=b.id, slug_a=slugs[a.id], slug_b=slugs[b.id], maker=maker, fakes=fakes
    )
    app.dependency_overrides.pop(get_session, None)
    get_settings.cache_clear()
    await engine.dispose()


async def _deliver(client: AsyncClient, order_id, reference, *, paid_cents=None, path=APP):
    headers, body, query = order_webhook(
        "paid", order_id=order_id, reference=reference, paid_cents=paid_cents, user_id="x"
    )
    response = await client.post(path, content=body, headers=headers, params=query)
    assert response.status_code == 200
    return response


async def _process(maker) -> list[str]:
    async with maker() as session:
        ids = (
            await session.scalars(
                select(PaymentWebhookEvent.id).where(PaymentWebhookEvent.status == "received")
            )
        ).all()
    outcomes = []
    for row_id in ids:
        async with maker() as session:
            result = await event_processor.process_payment_event_row(session, row_id)
            outcomes.append(result.outcome)
    return outcomes


async def _deposit(maker, charge_id) -> PixDeposit:
    async with maker() as session:
        return await session.scalar(
            select(PixDeposit).where(PixDeposit.provider_charge_id == charge_id)
        )


async def _items(maker) -> list[str]:
    async with maker() as session:
        return sorted((await session.scalars(select(PaymentAttentionItem.reason))).all())


async def test_a_signed_paid_event_marks_the_deposit_paid_only_after_get_charge_confirms(
    client, world
):
    await _deliver(client, "ORDB1", "ref-b")
    assert await _process(world.maker) == ["paid_before"]

    deposit = await _deposit(world.maker, "ORDB1")
    assert deposit.status == PixDepositStatus.PAID and deposit.paid_amount_cents == 6000
    assert deposit.confirming_event_id == "order.processed:ORDB1:processed:accredited"
    assert world.fakes[TOKEN_B].called("get_order") == 1
    assert world.fakes[TOKEN_A].called("get_order") == 0
    assert (await _deposit(world.maker, "ORDA1")).status == PixDepositStatus.AWAITING
    assert await _items(world.maker) == []


async def test_the_per_clinic_slug_route_feeds_the_same_processing(client, world):
    await _deliver(client, "ORDB1", "ref-b", path=f"/webhooks/mercadopago/{world.slug_b}")
    assert await _process(world.maker) == ["paid_before"]
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.PAID
    assert world.fakes[TOKEN_B].called("get_order") == 1


async def test_both_routes_deliver_one_event_row_for_the_same_notification(client, world):
    await _deliver(client, "ORDB1", "ref-b")
    await _deliver(client, "ORDB1", "ref-b", path=f"/webhooks/mercadopago/{world.slug_b}")
    assert await _process(world.maker) == ["paid_before"]
    assert world.fakes[TOKEN_B].called("get_order") == 1


async def test_a_replayed_event_is_one_row_and_never_asks_the_provider_twice(client, world):
    await _deliver(client, "ORDB1", "ref-b")
    await _deliver(client, "ORDB1", "ref-b")
    assert await _process(world.maker) == ["paid_before"]
    async with world.maker() as session:
        [row] = (await session.scalars(select(PaymentWebhookEvent))).all()
        again = await event_processor.process_payment_event_row(session, row.id)
    assert again.outcome == "replay_noop"
    assert world.fakes[TOKEN_B].called("get_order") == 1


async def test_a_forged_paid_event_for_an_open_order_changes_nothing(client, world):
    world.fakes[TOKEN_B].order = mp_order("open", order_id="ORDB1", reference="ref-b")
    await _deliver(client, "ORDB1", "ref-b")  # a leaked secret can sign this; get_charge says no
    assert await _process(world.maker) == ["ignored_not_paid_at_provider"]
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.AWAITING
    assert await _items(world.maker) == []


async def test_a_smaller_amount_is_not_promoted_and_asks_the_clinic(client, world):
    world.fakes[TOKEN_B].order = mp_order(
        "paid", order_id="ORDB1", reference="ref-b", paid_cents=5000
    )
    await _deliver(client, "ORDB1", "ref-b", paid_cents=5000)
    assert await _process(world.maker) == ["amount_under"]
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.AWAITING
    assert await _items(world.maker) == ["amount_under"]


async def test_the_webhook_amount_is_a_hint_get_charge_decides_the_amount(client, world):
    """The notification claims the full amount; the provider says less: not promoted."""
    world.fakes[TOKEN_B].order = mp_order(
        "paid", order_id="ORDB1", reference="ref-b", paid_cents=5000
    )
    await _deliver(client, "ORDB1", "ref-b")
    assert await _process(world.maker) == ["amount_under"]
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.AWAITING


async def test_a_reference_the_provider_reports_differently_opens_an_item_and_does_not_pay(
    client, world
):
    world.fakes[TOKEN_B].order = mp_order("paid", order_id="ORDB1", reference="someone-elses")
    await _deliver(client, "ORDB1", "ref-b")
    assert await _process(world.maker) == ["ignored_mismatch"]
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.AWAITING
    assert await _items(world.maker) == ["reference_mismatch"]


async def test_an_event_for_another_clinics_order_never_touches_either_clinic(client, world):
    """B's order id delivered to A's own slug URL: the row lands under A (the URL decides), the
    processor finds no deposit of A's with that id, and nobody's money state moves."""
    await _deliver(client, "ORDB1", "ref-b", path=f"/webhooks/mercadopago/{world.slug_a}")
    assert await _process(world.maker) == ["ignored_unknown_charge"]
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.AWAITING
    assert (await _deposit(world.maker, "ORDA1")).status == PixDepositStatus.AWAITING
    assert world.fakes[TOKEN_A].called("get_order") == 0
    assert world.fakes[TOKEN_B].called("get_order") == 0
    assert await _items(world.maker) == []


async def test_an_expired_event_never_marks_a_deposit_paid(client, world):
    world.fakes[TOKEN_B].order = mp_order("expired", order_id="ORDB1", reference="ref-b")
    headers, body, query = order_webhook(
        "expired", order_id="ORDB1", reference="ref-b", user_id="x"
    )
    assert (await client.post(APP, content=body, headers=headers, params=query)).status_code == 200
    await _process(world.maker)
    assert (await _deposit(world.maker, "ORDB1")).status != PixDepositStatus.PAID


async def test_an_expired_token_during_the_confirmation_renews_once_and_still_pays(
    client, world, monkeypatch
):
    fresh = FakeMercadoPagoClient(order=mp_order("paid", order_id="ORDB1", reference="ref-b"))
    world.fakes["FRESH"] = fresh
    world.fakes[TOKEN_B].errors["get_order"] = MpError(401, "invalid_token")
    asked = []

    async def refresher(tenant_id, stale):
        asked.append((tenant_id, stale))
        return "FRESH"

    monkeypatch.setattr(mercadopago_provider, "_token_refresher", refresher)
    await _deliver(client, "ORDB1", "ref-b")
    assert await _process(world.maker) == ["paid_before"]
    assert asked == [(world.b, TOKEN_B)]
    assert world.fakes[TOKEN_B].called("get_order") == 1
    assert fresh.called("get_order") == 1
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.PAID


# --------------------------------------------------------------------------
# final review F2: a non-PAID Mercado Pago body is never trusted on its own
# --------------------------------------------------------------------------


async def _post_kind(client: AsyncClient, kind, order_id="ORDB1", reference="ref-b"):
    headers, body, query = order_webhook(kind, order_id=order_id, reference=reference, user_id="x")
    response = await client.post(APP, content=body, headers=headers, params=query)
    assert response.status_code == 200


async def _mark_paid(maker, charge_id):
    from datetime import UTC, datetime

    async with maker() as session:
        deposit = await session.scalar(
            select(PixDeposit).where(PixDeposit.provider_charge_id == charge_id)
        )
        deposit.status = PixDepositStatus.PAID
        deposit.paid_at = datetime.now(UTC)
        await session.commit()


def test_mercado_pago_bodies_are_untrusted_and_asaas_keeps_the_default():
    from secretaria.services.payments.asaas_provider import AsaasProvider

    assert MercadoPagoProvider.webhook_body_trusted is False
    assert getattr(AsaasProvider(), "webhook_body_trusted", True) is True


async def test_an_expired_event_on_an_order_still_open_changes_nothing(client, world):
    world.fakes[TOKEN_B].order = mp_order("open", order_id="ORDB1", reference="ref-b")
    await _post_kind(client, "expired")
    assert await _process(world.maker) == ["ignored_not_confirmed_at_provider"]
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.AWAITING
    assert world.fakes[TOKEN_B].called("get_order") == 1


async def test_an_expired_event_expires_the_deposit_once_the_provider_confirms(client, world):
    world.fakes[TOKEN_B].order = mp_order("expired", order_id="ORDB1", reference="ref-b")
    await _post_kind(client, "expired")
    assert await _process(world.maker) == ["expired"]
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.EXPIRED


async def test_an_expired_event_for_an_order_gone_at_the_provider_expires_the_deposit(
    client, world
):
    world.fakes[TOKEN_B].errors["get_order"] = MpError(404)
    await _post_kind(client, "expired")
    assert await _process(world.maker) == ["expired"]
    assert (await _deposit(world.maker, "ORDB1")).status == PixDepositStatus.EXPIRED


async def test_a_refunded_event_on_a_paid_order_opens_nothing(client, world):
    await _mark_paid(world.maker, "ORDB1")
    world.fakes[TOKEN_B].order = mp_order("paid", order_id="ORDB1", reference="ref-b")
    await _post_kind(client, "refunded")
    assert await _process(world.maker) == ["ignored_not_confirmed_at_provider"]
    assert await _items(world.maker) == []


async def test_a_refunded_event_for_an_unknown_order_opens_nothing(client, world):
    await _mark_paid(world.maker, "ORDB1")
    world.fakes[TOKEN_B].errors["get_order"] = MpError(404)
    await _post_kind(client, "refunded")
    assert await _process(world.maker) == ["ignored_not_confirmed_at_provider"]
    assert await _items(world.maker) == []


async def test_a_refunded_event_confirmed_at_the_provider_opens_the_item(client, world):
    await _mark_paid(world.maker, "ORDB1")
    world.fakes[TOKEN_B].order = mp_order("refunded", order_id="ORDB1", reference="ref-b")
    await _post_kind(client, "refunded")
    assert await _process(world.maker) == ["refund_observed"]
    assert await _items(world.maker) == ["refunded_externally"]


async def _add_adjustment(maker, tenant_id, charge_id):
    from secretaria.models import DepositAdjustment

    async with maker() as session:
        deposit = await session.scalar(
            select(PixDeposit).where(PixDeposit.provider_charge_id == "ORDB1")
        )
        adjustment = DepositAdjustment(
            tenant_id=tenant_id,
            deposit_id=deposit.id,
            kind="increase",
            status="awaiting_payment",
            old_service="Consulta",
            new_service="Retorno",
            diff_cents=2000,
            provider_charge_id=charge_id,
        )
        session.add(adjustment)
        await session.commit()
        return adjustment.id


async def _adjustment_status(maker, adjustment_id):
    from secretaria.models import DepositAdjustment

    async with maker() as session:
        return (await session.get(DepositAdjustment, adjustment_id)).status


async def test_an_expired_event_on_an_open_adjustment_order_changes_nothing(client, world):
    adjustment_id = await _add_adjustment(world.maker, world.b, "ADJB1")
    world.fakes[TOKEN_B].order = mp_order("open", order_id="ADJB1", reference="adj")
    await _post_kind(client, "expired", order_id="ADJB1", reference="adj")
    assert await _process(world.maker) == ["ignored_not_confirmed_at_provider"]
    assert await _adjustment_status(world.maker, adjustment_id) == "awaiting_payment"


async def test_an_expired_adjustment_order_confirmed_at_the_provider_expires_it(client, world):
    adjustment_id = await _add_adjustment(world.maker, world.b, "ADJB1")
    world.fakes[TOKEN_B].order = mp_order("expired", order_id="ADJB1", reference="adj")
    await _post_kind(client, "expired", order_id="ADJB1", reference="adj")
    assert await _process(world.maker) == ["adjustment_expired"]
    assert await _adjustment_status(world.maker, adjustment_id) == "expired"


async def test_a_refunded_event_on_a_paid_adjustment_order_is_not_trusted(client, world):
    await _add_adjustment(world.maker, world.b, "ADJB1")
    world.fakes[TOKEN_B].order = mp_order("paid", order_id="ADJB1", reference="adj")
    await _post_kind(client, "refunded", order_id="ADJB1", reference="adj")
    assert await _process(world.maker) == ["ignored_not_confirmed_at_provider"]
