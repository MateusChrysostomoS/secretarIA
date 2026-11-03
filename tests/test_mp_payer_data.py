"""Ruling R14: a clinic on Mercado Pago asks the patient ONLY for the e-mail, through the existing
payer-data path (`payer_data.py` / `payer_email.py`), with the REAL `MercadoPagoProvider` behind
the booking gate (not a stand-in): the provider's own `payer_email_required` is what makes the gate
ask, no CPF question is ever produced, and the order goes out with the e-mail and no document.

The Asaas side is the existing `tests/test_payer_data_flow.py` (unchanged); the contrast here only
pins that the two providers map to different fields.
"""

import pytest_asyncio
from sqlalchemy import select

from secretaria.config import Settings
from secretaria.models import BookingHold, PixDeposit
from secretaria.services import booking_hold as holds, email, tenant_config as cfg
from secretaria.services.payments import (
    accounts,
    booking_charge,
    deposit_failure_notice,
    mercadopago_provider,
    payer_data as pdata,
    registry,
)
from secretaria.services.payments.mercadopago_provider import MercadoPagoProvider
from secretaria.services.pending_identity import RequestCodeOutcome, RequestCodeResult
from tests._patching import workers_ns
from tests.before_support import SLOT_END, SLOT_START, make_world
from tests.mp_support import ACCESS, FakeMercadoPagoClient
from tests.payments_support import FakeRedis, make_sessionmaker

EMAIL = "maria.silva@example.com"


@pytest_asyncio.fixture
async def db(monkeypatch):
    engine, maker = await make_sessionmaker()
    for module in (workers_ns, holds, booking_charge):
        monkeypatch.setattr(module, "async_session_factory", maker)
    monkeypatch.setattr(workers_ns, "get_settings", lambda: Settings(BOT_ALLOWLIST_WA_IDS=""))
    yield maker
    await engine.dispose()


@pytest_asyncio.fixture
async def mp(monkeypatch):
    client = FakeMercadoPagoClient(created_id="ORDNEW1")
    alerts: list = []

    async def request_code(tenant_id, external_id):
        return RequestCodeResult(RequestCodeOutcome.NOT_PENDING, email_masked="m***a@gmail.com")

    async def send_email(*args, **kwargs):
        alerts.append(args)

    async def notify(**kwargs):
        alerts.append(kwargs)

    monkeypatch.setattr(holds, "request_code", request_code)
    monkeypatch.setattr(email, "send_payment_alert", send_email)
    monkeypatch.setattr(deposit_failure_notice, "notify_deposit_failure", notify)
    monkeypatch.setattr(mercadopago_provider, "client_for", lambda token: client)
    monkeypatch.setitem(registry._PROVIDERS, "mercadopago", MercadoPagoProvider())
    client.alerts = alerts
    return client


async def _mp_world(db):
    async with db() as session:
        world = await make_world(session, provider="mercadopago")
        row = await accounts.get_account_row(
            session, tenant_id=world.tenant_id, provider="mercadopago"
        )
        cfg.set_payment_account_secrets(row, access_token=ACCESS)
        await session.commit()
    return world


def _gate(world, redis) -> holds.BookingGate:
    return holds.BookingGate(
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        patient_id=None,
        external_id=world.patient.external_id or "",
        armed=False,
        redis=redis,
    )


async def _decide(gate):
    return await gate.decide(
        start_at=SLOT_START,
        end_at=SLOT_END,
        professional_id=None,
        appointment_type="Consulta",
        insurance=None,
    )


async def _rows(db, model):
    async with db() as session:
        return list(await session.scalars(select(model)))


async def test_a_mercado_pago_clinic_asks_only_for_the_email_and_never_the_cpf(db, mp):
    world = await _mp_world(db)

    decision = await _decide(_gate(world, FakeRedis()))

    assert (decision.outcome, decision.payer_field, decision.payer_provider) == (
        "needs_payer_data",
        "email",
        "mercadopago",
    )
    question = pdata.ask_text(decision.payer_field, decision.payer_provider)
    assert "e-mail" in question and "Mercado Pago" in question
    assert "CPF" not in question and question != pdata.ASK_DOCUMENT_TEXT
    assert mp.calls == []  # the provider refused before any HTTP call
    assert await _rows(db, BookingHold) == [] and await _rows(db, PixDeposit) == []
    assert mp.alerts == []  # a question is not a failure: the clinic is not alerted


async def test_with_the_email_given_the_order_goes_out_with_the_email_and_no_document(db, mp):
    world = await _mp_world(db)
    redis = FakeRedis()
    kept = await pdata.remember(
        redis,
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        kind="email",
        value=EMAIL,
    )
    assert kept is True

    decision = await _decide(_gate(world, redis))

    assert decision.outcome == "awaiting_payment"
    [(_name, body, idempotency_key)] = [c for c in mp.calls if c[0] == "create_order"]
    assert body["payer"] == {"email": EMAIL}  # no `identification`: nobody asked for a CPF
    assert idempotency_key == body["external_reference"]
    assert redis.store == {}  # forgotten the moment the order exists
    [deposit] = await _rows(db, PixDeposit)
    assert (deposit.provider, deposit.provider_charge_id) == ("mercadopago", "ORDNEW1")


def test_the_two_providers_ask_for_different_fields():
    assert pdata.kind_for_code("payer_email_required") == "email"
    assert pdata.kind_for_code("payer_document_required") == "document"
    assert pdata.ask_text("document", "asaas") == pdata.ASK_DOCUMENT_TEXT
    assert "Mercado Pago" not in pdata.ask_text("document", "asaas")
