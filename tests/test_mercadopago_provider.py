"""MercadoPagoProvider: the F1 contract suite (unchanged) plus the Mercado Pago specifics."""

import json
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from secretaria.config import get_settings
from secretaria.services.payments import mercadopago_provider as mp_provider
from secretaria.services.payments.failure_reason import FailureReason
from secretaria.services.payments.mercadopago import (
    MercadoPagoClient,
    MercadoPagoOAuthClient,
    MpError,
)
from secretaria.services.payments.mercadopago_provider import MercadoPagoProvider
from secretaria.services.payments.provider import (
    ChargeRequest,
    PaymentAccount,
    PaymentStatus,
    ProviderError,
)
from tests.mp_support import (
    WEBHOOK_SECRET,
    FakeMercadoPagoClient,
    mp_order,
    order_webhook,
    sign,
)
from tests.payment_provider_contract import AMOUNT, CHARGE_ID, REFERENCE, ProviderContract

TENANT = uuid4()
TOKEN = "access-token-secret-0123456789"
NOW = datetime(2026, 9, 29, 15, 0, tzinfo=UTC)


def _account(**overrides) -> PaymentAccount:
    fields = {
        "tenant_id": TENANT,
        "provider": "mercadopago",
        "webhook_slug": "slug-1",
        "access_token": TOKEN,
        "webhook_secret": WEBHOOK_SECRET,
    }
    fields.update(overrides)
    return PaymentAccount(**fields)


@pytest.fixture(autouse=True)
def _clean_settings(monkeypatch):
    for name in (
        "MERCADOPAGO_WEBHOOK_SECRET",
        "MERCADOPAGO_SIGNATURE_MODE",
        "MERCADOPAGO_ORDER_NOTIFICATION_MODE",
        "MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS",
        "PAYMENTS_WEBHOOK_BASE_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _install(monkeypatch, fake: FakeMercadoPagoClient) -> FakeMercadoPagoClient:
    monkeypatch.setattr(mp_provider, "client_for", lambda token: fake)
    return fake


class TestMercadoPagoProviderContract(ProviderContract):
    provider = MercadoPagoProvider()
    account = _account()

    def webhook_request(
        self,
        kind,
        *,
        charge_id=CHARGE_ID,
        amount_cents=AMOUNT,
        reference=REFERENCE,
        event_id="evt_1",
    ):
        return order_webhook(
            kind, order_id=charge_id, amount_cents=amount_cents, reference=reference
        )

    def tampered_headers(self, headers):
        ts, digest = headers["x-signature"].split(",")
        return {**headers, "x-signature": f"{ts},v1={'0' * len(digest[3:])}"}

    def stage_charge(self, monkeypatch, *, state, amount_cents=AMOUNT, reference=REFERENCE):
        order = mp_order(
            state, order_id=CHARGE_ID, amount_cents=amount_cents, reference=reference
        )
        _install(monkeypatch, FakeMercadoPagoClient(order=order))

    def stage_http_failure(self, monkeypatch, status):
        errors = {"get_order": MpError(status), "cancel_order": MpError(status)}
        _install(monkeypatch, FakeMercadoPagoClient(errors=errors))

    def stage_cancel(self, monkeypatch, *, outcome):
        errors: dict = {}
        order = mp_order("open", order_id=CHARGE_ID)
        if outcome == "already_gone":
            errors["cancel_order"] = MpError(409, "already_canceled")
            order = mp_order("canceled", order_id=CHARGE_ID)
        if outcome == "fails":
            errors["cancel_order"] = MpError(500)
        _install(monkeypatch, FakeMercadoPagoClient(errors=errors, order=order))


# --------------------------------------------------------------------------
# create_pix_charge
# --------------------------------------------------------------------------


def _request(**overrides) -> ChargeRequest:
    fields = {
        "amount_cents": 6000,
        "external_reference": "dep-1",
        "description": "Sinal - Consulta - Clinica",
        "due_date": NOW.date(),
        "payer_name": "Maria",
        "payer_email": "payer@example.test",
    }
    fields.update(overrides)
    return ChargeRequest(**fields)


def _at(monkeypatch, moment=NOW):
    monkeypatch.setattr(mp_provider, "_now", lambda: moment)


async def test_create_charge_builds_the_documented_pix_order(monkeypatch):
    _at(monkeypatch)
    fake = _install(monkeypatch, FakeMercadoPagoClient(created_id="ORD9"))
    created = await MercadoPagoProvider().create_pix_charge(_account(), _request())

    [(_, body, idempotency_key)] = fake.calls
    assert idempotency_key == "dep-1"
    assert body == {
        "type": "online",
        "total_amount": "60.00",
        "external_reference": "dep-1",
        "processing_mode": "automatic",
        "transactions": {
            "payments": [
                {
                    "amount": "60.00",
                    "payment_method": {"id": "pix", "type": "bank_transfer"},
                    "expiration_time": "PT30M",
                }
            ]
        },
        "payer": {"email": "payer@example.test"},
    }
    assert "description" not in body  # no free text (clinical or not) leaves our system
    assert created.provider_charge_id == "ORD9"
    assert created.copy_paste == "00020126mpcopiaecola6304ABCD"
    assert created.provider_customer_id is None
    assert created.expires_at == NOW + timedelta(minutes=30)


@pytest.mark.parametrize(
    ("hold_minutes", "sent"),
    [(15, "PT30M"), (30, "PT30M"), (45, "PT45M"), (90, "PT90M"), (60 * 24 * 90, "PT43200M")],
)
async def test_a_hold_shorter_than_thirty_minutes_is_sent_as_thirty_and_our_job_voids_it_earlier(
    monkeypatch, hold_minutes, sent
):
    _at(monkeypatch)
    fake = _install(monkeypatch, FakeMercadoPagoClient())
    request = _request(expires_at=NOW + timedelta(minutes=hold_minutes))
    created = await MercadoPagoProvider().create_pix_charge(_account(), request)
    payment = fake.calls[0][1]["transactions"]["payments"][0]
    assert payment["expiration_time"] == sent
    # the provider-side expiry is never earlier than our hold: the F1 expiry job calls
    # `cancel_charge` at the hold's end (spec section 9), that is what actually frees the slot
    assert created.expires_at >= NOW + timedelta(minutes=min(hold_minutes, 43200))


async def test_the_payer_email_is_required_and_a_document_is_forwarded_only_when_given(monkeypatch):
    fake = _install(monkeypatch, FakeMercadoPagoClient())
    with pytest.raises(ProviderError) as missing:
        await MercadoPagoProvider().create_pix_charge(_account(), _request(payer_email=None))
    assert (missing.value.code, missing.value.retryable) == ("payer_email_required", False)
    # a routine question for the patient, not a provider failure: no reason, stage config
    assert (missing.value.reason, missing.value.stage) == (None, "config")
    assert fake.calls == []  # nothing left for the provider

    with_document = _request(payer_document="52998224725")
    await MercadoPagoProvider().create_pix_charge(_account(), with_document)
    assert fake.calls[0][1]["payer"]["identification"]["number"] == "52998224725"
    await MercadoPagoProvider().create_pix_charge(_account(), _request())
    assert fake.calls[1][1]["payer"] == {"email": "payer@example.test"}
    assert all("first_name" not in call[1]["payer"] for call in fake.calls)


async def test_an_amount_that_is_not_positive_is_refused_before_any_call(monkeypatch):
    fake = _install(monkeypatch, FakeMercadoPagoClient())
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().create_pix_charge(_account(), _request(amount_cents=0))
    assert error.value.code == "invalid_amount" and fake.calls == []


async def test_a_missing_qr_keeps_the_charge_and_a_missing_id_is_refused(monkeypatch):
    _install(monkeypatch, FakeMercadoPagoClient(qr=None))
    created = await MercadoPagoProvider().create_pix_charge(_account(), _request())
    assert created.provider_charge_id == "ORDERFAKE1" and created.copy_paste is None

    _install(monkeypatch, FakeMercadoPagoClient(created_id=""))
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().create_pix_charge(_account(), _request())
    assert error.value.code == "charge_missing_id"


async def test_a_creation_failure_is_a_provider_error_and_5xx_is_retryable(monkeypatch):
    _install(monkeypatch, FakeMercadoPagoClient(errors={"create_order": MpError(503)}))
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().create_pix_charge(_account(), _request())
    assert (error.value.code, error.value.retryable) == ("charge_failed", True)


async def test_a_clinic_without_a_token_cannot_call_the_provider():
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().get_charge(_account(access_token=None), "ORD1")
    assert error.value.code == "no_access_token"


@pytest.mark.parametrize(
    ("mode", "base", "expected"),
    [
        (
            "per_order",
            "https://api.example.test",
            "https://api.example.test/webhooks/mercadopago/slug-1",
        ),
        ("per_order", "", None),
        ("app", "https://api.example.test", None),
    ],
)
async def test_the_per_order_notification_url_is_sent_only_in_that_mode(
    monkeypatch, mode, base, expected
):
    monkeypatch.setenv("MERCADOPAGO_ORDER_NOTIFICATION_MODE", mode)
    monkeypatch.setenv("PAYMENTS_WEBHOOK_BASE_URL", base)
    get_settings.cache_clear()
    fake = _install(monkeypatch, FakeMercadoPagoClient())
    await MercadoPagoProvider().create_pix_charge(_account(), _request())
    assert fake.calls[0][1].get("notification_url") == expected


# --------------------------------------------------------------------------
# expired token: renew once, retry once, never loop
# --------------------------------------------------------------------------


def _two_tokens(monkeypatch, *, old_errors=None, new_errors=None):
    old = FakeMercadoPagoClient(errors=old_errors or {})
    new = FakeMercadoPagoClient(order=mp_order("paid", order_id=CHARGE_ID), errors=new_errors or {})
    clients = {TOKEN: old, "FRESH-TOKEN": new}
    monkeypatch.setattr(mp_provider, "client_for", lambda token: clients[token])
    return old, new


async def test_a_401_renews_once_and_retries_once(monkeypatch):
    old, new = _two_tokens(monkeypatch, old_errors={"get_order": MpError(401, "invalid_token")})
    asked = []

    async def refresher(tenant_id, stale):
        asked.append((tenant_id, stale))
        return "FRESH-TOKEN"

    monkeypatch.setattr(mp_provider, "_token_refresher", refresher)
    state = await MercadoPagoProvider().get_charge(_account(), CHARGE_ID)
    assert state.status is PaymentStatus.PAID
    assert asked == [(TENANT, TOKEN)]
    assert (old.called("get_order"), new.called("get_order")) == (1, 1)


async def test_a_second_401_is_a_provider_error_and_never_loops(monkeypatch):
    old, new = _two_tokens(
        monkeypatch,
        old_errors={"create_order": MpError(401)},
        new_errors={"create_order": MpError(401)},
    )
    asked = []

    async def refresher(tenant_id, stale):
        asked.append(stale)
        return "FRESH-TOKEN"

    monkeypatch.setattr(mp_provider, "_token_refresher", refresher)
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().create_pix_charge(_account(), _request())
    assert error.value.code == "mp_unauthorized"
    assert (error.value.status_code, error.value.retryable) == (401, False)
    assert len(asked) == 1
    assert (old.called("create_order"), new.called("create_order")) == (1, 1)


async def test_when_the_renewal_gives_nothing_the_error_is_mp_unauthorized(monkeypatch):
    old, _ = _two_tokens(monkeypatch, old_errors={"get_order": MpError(401)})

    async def refresher(tenant_id, stale):
        return None

    monkeypatch.setattr(mp_provider, "_token_refresher", refresher)
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().get_charge(_account(), CHARGE_ID)
    assert error.value.code == "mp_unauthorized" and old.called("get_order") == 1


async def test_a_renewal_that_is_temporarily_unavailable_propagates_as_retryable(monkeypatch):
    _two_tokens(monkeypatch, old_errors={"get_order": MpError(401)})

    async def refresher(tenant_id, stale):
        raise ProviderError("mp_refresh_unavailable", retryable=True)

    monkeypatch.setattr(mp_provider, "_token_refresher", refresher)
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().get_charge(_account(), CHARGE_ID)
    assert error.value.retryable is True
    # a closed reason, so the booking can go on without the deposit (booking_hold)
    assert (error.value.code, error.value.reason, error.value.stage) == (
        "mp_refresh_unavailable",
        FailureReason.provider_unavailable,
        "get",
    )


# --------------------------------------------------------------------------
# get_charge and the money rules
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "detail", "expected"),
    [
        ("action_required", "waiting_transfer", PaymentStatus.PENDING),
        ("created", "", PaymentStatus.PENDING),
        ("processing", "", PaymentStatus.PENDING),
        ("processed", "accredited", PaymentStatus.PAID),
        ("processed", "partially_refunded", PaymentStatus.REFUNDED),
        ("processed", "something_else", PaymentStatus.OTHER),
        ("canceled", "canceled_transaction", PaymentStatus.EXPIRED),
        ("expired", "expired", PaymentStatus.EXPIRED),
        ("failed", "failed", PaymentStatus.EXPIRED),
        ("refunded", "refunded", PaymentStatus.REFUNDED),
        ("charged_back", "charged_back", PaymentStatus.OTHER),
        ("brand_new_status", "x", PaymentStatus.OTHER),
    ],
)
async def test_get_charge_status_mapping(monkeypatch, status, detail, expected):
    order = {"status": status, "status_detail": detail, "external_reference": "r"}
    _install(monkeypatch, FakeMercadoPagoClient(order=order))
    assert (await MercadoPagoProvider().get_charge(_account(), "ORD1")).status is expected


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        (
            {"total_paid_amount": "59.90", "transactions": {"payments": [{"paid_amount": "1.00"}]}},
            5990,
        ),
        (
            {"transactions": {"payments": [{"paid_amount": "30.00"}, {"paid_amount": "30.00"}]}},
            6000,
        ),
        # zero paid fields (total_paid_amount "0.00", paid_amount "0.00"): a PAID order falls
        # back to total_amount (proof G11 fallback)
        ({"total_paid_amount": "0.00"}, 6000),
    ],
)
async def test_the_paid_amount_prefers_the_provider_fields_and_falls_back_to_the_total(
    monkeypatch, extra, expected
):
    order = {
        "status": "processed",
        "status_detail": "accredited",
        "external_reference": "r",
        "total_amount": "60.00",
        **extra,
    }
    _install(monkeypatch, FakeMercadoPagoClient(order=order))
    state = await MercadoPagoProvider().get_charge(_account(), "ORD1")
    assert state.paid_amount_cents == expected


async def test_an_open_order_reports_no_paid_amount_even_if_a_field_says_so(monkeypatch):
    order = {"status": "action_required", "total_amount": "60.00", "total_paid_amount": "60.00"}
    _install(monkeypatch, FakeMercadoPagoClient(order=order))
    state = await MercadoPagoProvider().get_charge(_account(), "ORD1")
    assert state.status is PaymentStatus.PENDING and state.paid_amount_cents is None


async def test_an_order_id_that_is_not_a_plain_token_is_refused_without_a_request(monkeypatch):
    calls = []

    def client_for(token):
        calls.append(token)
        return MercadoPagoClient(token, transport=None)

    monkeypatch.setattr(mp_provider, "client_for", client_for)
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().get_charge(_account(), "../../users/me")
    assert (error.value.status_code, error.value.retryable) == (400, False)


# --------------------------------------------------------------------------
# cancel
# --------------------------------------------------------------------------


async def test_cancelling_an_order_that_turns_out_paid_never_reports_success(monkeypatch):
    _install(
        monkeypatch,
        FakeMercadoPagoClient(
            errors={"cancel_order": MpError(409, "not_cancelable")},
            order=mp_order("paid", order_id=CHARGE_ID),
        ),
    )
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID)
    assert (error.value.code, error.value.retryable) == ("charge_already_paid", False)


@pytest.mark.parametrize("refusal", [409, 404])
async def test_a_refused_cancel_on_an_order_still_open_is_retryable_never_success(
    monkeypatch, refusal
):
    """409 = not cancellable; 404 on an order that DOES exist = the cancel endpoint is missing
    (proof G7 negative). Either way the order is still payable, so it must not look voided."""
    _install(
        monkeypatch,
        FakeMercadoPagoClient(
            errors={"cancel_order": MpError(refusal)}, order=mp_order("open", order_id=CHARGE_ID)
        ),
    )
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID)
    assert (error.value.code, error.value.retryable) == ("cancel_failed", True)


async def test_an_order_that_does_not_exist_at_all_is_already_gone(monkeypatch):
    errors = {"cancel_order": MpError(404), "get_order": MpError(404)}
    _install(monkeypatch, FakeMercadoPagoClient(errors=errors))
    assert await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID) is None


# --------------------------------------------------------------------------
# webhooks
# --------------------------------------------------------------------------


def test_parse_builds_a_deterministic_event_id_and_reads_the_paid_moment_in_utc():
    headers, body, _ = order_webhook("paid", order_id="ORD1", amount_cents=6000, reference="r-9")
    [event] = MercadoPagoProvider().parse_webhook(body, headers)
    assert event.event_id == "order.processed:ORD1:processed:accredited"
    assert event.event_type == "order.processed"
    assert event.provider_charge_id == "ORD1" and event.external_reference == "r-9"
    assert event.paid_at == datetime(2026, 9, 29, 16, 0, tzinfo=UTC)  # 13:00 at -03:00
    [expired] = MercadoPagoProvider().parse_webhook(order_webhook("expired")[1])
    assert expired.paid_at is None and expired.status is PaymentStatus.EXPIRED


def test_parse_ignores_what_is_not_an_order_event():
    provider = MercadoPagoProvider()
    other_topic = json.dumps({"type": "payment", "data": {"id": "1"}}).encode()
    assert provider.parse_webhook(other_topic) == []
    assert provider.parse_webhook(json.dumps({"type": "order"}).encode()) == []
    assert provider.parse_webhook(json.dumps({"action": "x", "data": {}}).encode()) == []


def test_the_application_secret_from_the_settings_verifies_when_the_account_has_none(monkeypatch):
    monkeypatch.setenv("MERCADOPAGO_WEBHOOK_SECRET", WEBHOOK_SECRET)
    get_settings.cache_clear()
    headers, body, query = order_webhook("paid")
    bare = _account(webhook_secret=None)
    assert MercadoPagoProvider().verify_webhook(bare, headers, body, query) is True


def test_hint_only_mode_does_not_require_a_signature_and_the_default_does(monkeypatch):
    _, body, query = order_webhook("paid", sign_it=False)
    assert MercadoPagoProvider().verify_webhook(_account(), {}, body, query) is False
    monkeypatch.setenv("MERCADOPAGO_SIGNATURE_MODE", "hint_only")
    get_settings.cache_clear()
    assert MercadoPagoProvider().verify_webhook(_account(), {}, body, query) is True


def test_the_replay_tolerance_comes_from_the_settings(monkeypatch):
    ten_minutes_ago = int((NOW.timestamp() - 600) * 1000)
    now_ms = int(NOW.timestamp() * 1000)
    headers = {
        "x-request-id": "req-1",
        "x-signature": sign(
            WEBHOOK_SECRET, data_id="pay_1", request_id="req-1", ts_ms=ten_minutes_ago
        ),
    }
    provider = MercadoPagoProvider()
    monkeypatch.setattr(
        "secretaria.services.payments.mp_signature.time.time", lambda: now_ms / 1000
    )
    body = json.dumps({"type": "order", "data": {"id": "PAY_1"}}).encode()
    assert provider.verify_webhook(_account(), headers, body, {"data.id": "pay_1"}) is False
    monkeypatch.setenv("MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS", "900")
    get_settings.cache_clear()
    assert provider.verify_webhook(_account(), headers, body, {"data.id": "pay_1"}) is True


def test_the_provider_and_client_expose_no_refund_surface():
    for cls in (MercadoPagoProvider, MercadoPagoClient, MercadoPagoOAuthClient):
        assert not any("refund" in name.lower() for name in dir(cls)), cls.__name__
    assert not any("split" in name.lower() for name in dir(MercadoPagoProvider))
    account = replace(_account(), access_token="access-token-secret-0123456789")
    assert "access-token-secret" not in repr(account)


# --------------------------------------------------------------------------
# TASK-074 drift: reason / stage / code_hint on every provider failure (item 1)
# --------------------------------------------------------------------------

R = FailureReason


async def test_no_token_is_no_account_at_the_config_stage():
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().create_pix_charge(_account(access_token=None), _request())
    assert (error.value.code, error.value.reason, error.value.stage) == (
        "no_access_token",
        R.no_account,
        "config",
    )


async def test_a_401_after_one_renewal_is_api_key_invalid(monkeypatch):
    _two_tokens(
        monkeypatch,
        old_errors={"get_order": MpError(401, "invalid_token")},
        new_errors={"get_order": MpError(401, "invalid_token")},
    )

    async def refresher(tenant_id, stale):
        return "FRESH-TOKEN"

    monkeypatch.setattr(mp_provider, "_token_refresher", refresher)
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().get_charge(_account(), CHARGE_ID)
    failure = error.value
    assert (failure.code, failure.reason, failure.stage) == (
        "mp_unauthorized",
        R.api_key_invalid,
        "get",
    )
    assert failure.code_hint == "invalid_token"


@pytest.mark.parametrize(
    ("error", "reason", "retryable", "hint"),
    [
        (MpError(403, "forbidden"), R.permission_denied, False, "forbidden"),
        (MpError(429, "rate_limited", 30.0), R.rate_limited, True, "rate_limited"),
        (MpError(500), R.provider_unavailable, True, None),
        (MpError(0, "connection_error"), R.provider_unavailable, True, "connection_error"),
        (MpError(400, "invalid_parameter"), R.charge_rejected, False, "invalid_parameter"),
    ],
)
async def test_a_creation_failure_is_classified_like_asaas(
    monkeypatch, error, reason, retryable, hint
):
    fake = _install(monkeypatch, FakeMercadoPagoClient(errors={"create_order": error}))
    with pytest.raises(ProviderError) as raised:
        await MercadoPagoProvider().create_pix_charge(_account(), _request())
    failure = raised.value
    assert (failure.code, failure.reason, failure.stage) == ("charge_failed", reason, "charge")
    assert (failure.retryable, failure.code_hint) == (retryable, hint)
    # the client already waited on Retry-After and retried once (R4): no second call here
    assert fake.called("create_order") == 1


async def test_a_429_does_not_make_the_provider_wait(monkeypatch):
    async def never_sleep(_seconds):
        raise AssertionError("the provider must not wait: the client already did")

    monkeypatch.setattr("asyncio.sleep", never_sleep)
    _install(monkeypatch, FakeMercadoPagoClient(errors={"get_order": MpError(429, None, 60.0)}))
    with pytest.raises(ProviderError) as raised:
        await MercadoPagoProvider().get_charge(_account(), CHARGE_ID)
    assert (raised.value.retryable, raised.value.reason, raised.value.stage) == (
        True,
        R.rate_limited,
        "get",
    )


async def test_get_and_cancel_failures_carry_their_stage(monkeypatch):
    _install(monkeypatch, FakeMercadoPagoClient(errors={"get_order": MpError(503)}))
    with pytest.raises(ProviderError) as got:
        await MercadoPagoProvider().get_charge(_account(), CHARGE_ID)
    assert (got.value.reason, got.value.stage) == (R.provider_unavailable, "get")

    _install(monkeypatch, FakeMercadoPagoClient(errors={"cancel_order": MpError(502)}))
    with pytest.raises(ProviderError) as cancelled:
        await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID)
    assert (cancelled.value.reason, cancelled.value.stage) == (R.provider_unavailable, "cancel")


async def test_a_missing_qr_is_left_to_the_caller_as_qr_unavailable(monkeypatch):
    """Like Asaas: the order EXISTS, so the provider returns it with `copy_paste=None` (the id is
    needed to void it); `booking_charge` turns that into `qr_unavailable` at stage `qr`."""
    _install(monkeypatch, FakeMercadoPagoClient(qr=None))
    created = await MercadoPagoProvider().create_pix_charge(_account(), _request())
    assert created.copy_paste is None and created.provider_charge_id

    _install(monkeypatch, FakeMercadoPagoClient(created_id=""))
    with pytest.raises(ProviderError) as missing:
        await MercadoPagoProvider().create_pix_charge(_account(), _request())
    assert (missing.value.reason, missing.value.stage) == (R.unknown, "charge")


async def test_an_invalid_amount_is_a_charge_rejection_before_any_call(monkeypatch):
    fake = _install(monkeypatch, FakeMercadoPagoClient())
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().create_pix_charge(_account(), _request(amount_cents=-1))
    assert (error.value.reason, error.value.stage) == (R.charge_rejected, "charge")
    assert error.value.status_code is None  # Mercado Pago never answered
    assert fake.calls == []


async def test_no_error_carries_the_token_or_the_payer_email(monkeypatch):
    _install(monkeypatch, FakeMercadoPagoClient(errors={"create_order": MpError(400, "bad")}))
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().create_pix_charge(_account(), _request())
    text = f"{error.value} {error.value!r} {vars(error.value)}"
    assert TOKEN not in text and "payer@example.test" not in text


# --------------------------------------------------------------------------
# items 3, 5, R3: notifications flag ignored, idempotency key = deposit id
# --------------------------------------------------------------------------


async def test_notifications_disabled_is_ignored_and_the_key_is_the_reference(monkeypatch):
    fake = _install(monkeypatch, FakeMercadoPagoClient())
    await MercadoPagoProvider().create_pix_charge(_account(), _request())
    await MercadoPagoProvider().create_pix_charge(
        _account(), _request(notifications_disabled=True, external_reference="dep-2")
    )
    (_, plain, key_1), (_, quiet, key_2) = fake.calls
    assert (key_1, key_2) == ("dep-1", "dep-2")
    assert {k: v for k, v in quiet.items() if k != "external_reference"} == {
        k: v for k, v in plain.items() if k != "external_reference"
    }


async def test_the_payer_name_is_never_sent(monkeypatch):
    fake = _install(monkeypatch, FakeMercadoPagoClient())
    await MercadoPagoProvider().create_pix_charge(_account(), _request(payer_name="Maria Silva"))
    payer = fake.calls[0][1]["payer"]
    assert "first_name" not in payer and payer == {"email": "payer@example.test"}
    assert "Maria" not in json.dumps(fake.calls[0][1])


# --------------------------------------------------------------------------
# token refresher seam: a missing module at call time is "no refresher"
# --------------------------------------------------------------------------


async def test_a_broken_refresher_module_is_a_loud_error_never_a_dead_token(monkeypatch):
    """F9: a failing lazy import of `mp_tokens` propagates; it is never read as "no
    refresher" (which would silently turn every 401 into a dead token)."""
    _two_tokens(monkeypatch, old_errors={"get_order": MpError(401)})
    monkeypatch.setattr(mp_provider, "_token_refresher", None)
    # order-independent: once imported, `mp_tokens` stays reachable as an attribute of the
    # package, so block BOTH the module cache and the attribute (the lazy import then fails)
    import secretaria.services.payments as payments_package

    monkeypatch.setitem(sys.modules, "secretaria.services.payments.mp_tokens", None)
    monkeypatch.delattr(payments_package, "mp_tokens", raising=False)
    with pytest.raises(ImportError):
        await MercadoPagoProvider().get_charge(_account(), CHARGE_ID)


async def test_a_refresher_that_returns_nothing_makes_a_401_mp_unauthorized(monkeypatch):
    _two_tokens(monkeypatch, old_errors={"get_order": MpError(401)})

    async def gives_nothing(tenant_id, stale):
        return None

    monkeypatch.setattr(mp_provider, "_token_refresher", gives_nothing)
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().get_charge(_account(), CHARGE_ID)
    assert (error.value.code, error.value.reason) == ("mp_unauthorized", R.api_key_invalid)


async def test_the_default_refresher_is_the_real_mp_tokens_one(monkeypatch):
    """No refresher installed: a 401 goes through the REAL `mp_tokens.refresh_in_new_session`,
    on an in-memory session factory (never the configured database), and the call is retried
    once with the token it stored."""
    from secretaria.models import Tenant
    from secretaria.services import tenant_config as cfg
    from secretaria.services.payments import accounts, mp_tokens
    from secretaria.services.payments.mercadopago import MpError as OAuthError
    from tests.mp_support import ACCESS, REFRESH, FakeMercadoPagoOAuth
    from tests.payments_support import make_sessionmaker

    engine, maker = await make_sessionmaker()
    try:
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
                session, tenant_id=tenant.id, provider="mercadopago"
            )
            cfg.set_payment_account_secrets(row, access_token=ACCESS, refresh_token=REFRESH)
            row.status = "connected"
            row.oauth_access_expires_at = datetime.now(UTC) + timedelta(days=10)
            await session.commit()
            tenant_id = tenant.id

        oauth = FakeMercadoPagoOAuth()
        monkeypatch.setattr(mp_tokens, "async_session_factory", maker)
        monkeypatch.setattr(mp_tokens, "MercadoPagoOAuthClient", lambda: oauth)
        monkeypatch.setattr(mp_provider, "_token_refresher", None)

        stale = FakeMercadoPagoClient(errors={"get_order": OAuthError(401)})
        fresh = FakeMercadoPagoClient(order=mp_order("paid", order_id=CHARGE_ID))
        clients = {ACCESS: stale, f"{ACCESS}-n1": fresh}
        monkeypatch.setattr(mp_provider, "client_for", lambda token: clients[token])

        account = _account(tenant_id=tenant_id, access_token=ACCESS)
        state = await MercadoPagoProvider().get_charge(account, CHARGE_ID)
        assert state.status is PaymentStatus.PAID
        assert oauth.refreshes == 1
        assert (stale.called("get_order"), fresh.called("get_order")) == (1, 1)
    finally:
        await engine.dispose()


def test_set_token_refresher_installs_and_clears(monkeypatch):
    monkeypatch.setattr(mp_provider, "_token_refresher", None)

    async def refresher(tenant_id, stale):
        return None

    mp_provider.set_token_refresher(refresher)
    assert mp_provider._token_refresher is refresher
    mp_provider.set_token_refresher(None)
    assert mp_provider._token_refresher is None


# --------------------------------------------------------------------------
# item 2: refunds only from what the docs show
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "detail", "refunds"),
    [
        ("refunded", "refunded", "some"),
        ("processed", "partially_refunded", "some"),
        ("processed", "accredited", "absent"),
        ("action_required", "waiting_transfer", "absent"),
        ("canceled", "canceled_transaction", "absent"),
    ],
)
async def test_refunds_are_some_only_on_a_refund_detail_else_absent(
    monkeypatch, status, detail, refunds
):
    order = {"status": status, "status_detail": detail, "external_reference": "r"}
    _install(monkeypatch, FakeMercadoPagoClient(order=order))
    assert (await MercadoPagoProvider().get_charge(_account(), "ORD1")).refunds == refunds


async def test_refunds_never_read_none_from_an_undocumented_list(monkeypatch):
    order = {
        "status": "processed",
        "status_detail": "accredited",
        "transactions": {"payments": [], "refunds": []},
    }
    _install(monkeypatch, FakeMercadoPagoClient(order=order))
    assert (await MercadoPagoProvider().get_charge(_account(), "ORD1")).refunds == "absent"


# --------------------------------------------------------------------------
# item 11 / R5: the paid amount is GROSS, never a net or fee field
# --------------------------------------------------------------------------


async def test_the_paid_amount_never_reads_a_net_or_fee_field(monkeypatch):
    order = {
        "status": "processed",
        "status_detail": "accredited",
        "total_amount": "60.00",
        "net_received_amount": "59.41",
        "fee": "0.59",
        "transactions": {"payments": [{"net_received_amount": "59.41", "fee": "0.59"}]},
    }
    _install(monkeypatch, FakeMercadoPagoClient(order=order))
    state = await MercadoPagoProvider().get_charge(_account(), "ORD1")
    assert state.paid_amount_cents == 6000


async def test_a_paid_order_without_any_amount_field_reports_none(monkeypatch):
    order = {"status": "processed", "status_detail": "accredited"}
    _install(monkeypatch, FakeMercadoPagoClient(order=order))
    assert (await MercadoPagoProvider().get_charge(_account(), "ORD1")).paid_amount_cents is None


# --------------------------------------------------------------------------
# cancel: a 2xx answer that says the order is paid is never success
# --------------------------------------------------------------------------


async def test_a_cancel_answer_that_says_paid_is_never_success(monkeypatch):
    class PaidOnCancel(FakeMercadoPagoClient):
        async def cancel_order(self, order_id):
            self.calls.append(("cancel_order", order_id))
            return {"id": order_id, "status": "processed", "status_detail": "accredited"}

    _install(monkeypatch, PaidOnCancel())
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID)
    assert (error.value.code, error.value.stage) == ("charge_already_paid", "cancel")


# --------------------------------------------------------------------------
# verify_webhook: fail closed
# --------------------------------------------------------------------------


def test_an_empty_platform_secret_and_no_account_secret_fails_closed(monkeypatch):
    monkeypatch.setenv("MERCADOPAGO_WEBHOOK_SECRET", "")
    get_settings.cache_clear()
    headers, body, query = order_webhook("paid", secret="")
    bare = _account(webhook_secret=None)
    assert MercadoPagoProvider().verify_webhook(bare, headers, body, query) is False


def test_hint_only_accepts_only_a_body_that_is_an_order_webhook(monkeypatch):
    monkeypatch.setenv("MERCADOPAGO_SIGNATURE_MODE", "hint_only")
    get_settings.cache_clear()
    provider = MercadoPagoProvider()
    assert provider.verify_webhook(_account(), {}, b"not json", {}) is False
    payment_topic = json.dumps({"type": "payment", "data": {"id": "1"}}).encode()
    assert provider.verify_webhook(_account(), {}, payment_topic, {}) is False
    assert provider.verify_webhook(_account(), {}, b"[1]", {}) is False


@pytest.mark.parametrize("state", ["refunded", "charged_back"])
async def test_a_refused_cancel_on_money_that_moved_is_already_paid_never_retryable(
    monkeypatch, state
):
    if state == "charged_back":
        order = {"id": CHARGE_ID, "status": "charged_back", "status_detail": "charged_back"}
    else:
        order = mp_order("refunded", order_id=CHARGE_ID)
    _install(
        monkeypatch,
        FakeMercadoPagoClient(errors={"cancel_order": MpError(409)}, order=order),
    )
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID)
    assert (error.value.code, error.value.retryable) == ("charge_already_paid", False)


# --------------------------------------------------------------------------
# final review F1: the signed query `data.id` is bound to the body `data.id`
# --------------------------------------------------------------------------


def test_a_signed_request_without_the_query_data_id_is_refused():
    headers, body, _ = order_webhook("paid", order_id="ORD1")
    assert MercadoPagoProvider().verify_webhook(_account(), headers, body, {}) is False
    assert MercadoPagoProvider().verify_webhook(_account(), headers, body, None) is False


def test_a_signed_query_id_that_differs_from_the_body_id_is_refused():
    # a valid signature for ORD1 replayed with the body of another order
    headers, _, query = order_webhook("paid", order_id="ORD1")
    _, other_body, _ = order_webhook("paid", order_id="ORD2")
    assert MercadoPagoProvider().verify_webhook(_account(), headers, other_body, query) is False


def test_the_query_and_body_ids_match_case_insensitively():
    headers, body, query = order_webhook("paid", order_id="ORDabc")
    assert query == {"data.id": "ordabc"}
    assert MercadoPagoProvider().verify_webhook(_account(), headers, body, query) is True
    assert MercadoPagoProvider().verify_webhook(_account(), headers, b"not json", query) is False


# --------------------------------------------------------------------------
# final review F10: a 2xx cancel that is neither "gone" nor "paid" is confirmed
# --------------------------------------------------------------------------


def _cancel_answers(status, detail, order):
    class Answers(FakeMercadoPagoClient):
        async def cancel_order(self, order_id):
            self.calls.append(("cancel_order", order_id))
            return {"id": order_id, "status": status, "status_detail": detail}

    return Answers(order=order)


@pytest.mark.parametrize(
    ("order_state", "outcome"),
    [
        ("canceled", None),
        ("expired", None),
        ("paid", "charge_already_paid"),
        ("refunded", "charge_already_paid"),
        ("open", "cancel_failed"),
    ],
)
async def test_an_ambiguous_2xx_cancel_is_confirmed_with_get_charge(
    monkeypatch, order_state, outcome
):
    fake = _install(
        monkeypatch,
        _cancel_answers("processing", "in_process", mp_order(order_state, order_id=CHARGE_ID)),
    )
    if outcome is None:
        assert await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID) is None
    else:
        with pytest.raises(ProviderError) as error:
            await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID)
        assert error.value.code == outcome
        assert error.value.retryable is (outcome == "cancel_failed")
    assert fake.called("get_order") == 1


async def test_a_2xx_cancel_that_says_refunded_is_never_success(monkeypatch):
    fake = _install(monkeypatch, _cancel_answers("refunded", "refunded", mp_order("refunded")))
    with pytest.raises(ProviderError) as error:
        await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID)
    assert error.value.code == "charge_already_paid"
    assert fake.called("get_order") == 0


async def test_a_2xx_cancel_that_says_canceled_needs_no_lookup(monkeypatch):
    fake = _install(monkeypatch, FakeMercadoPagoClient())
    assert await MercadoPagoProvider().cancel_charge(_account(), CHARGE_ID) is None
    assert fake.called("get_order") == 0
