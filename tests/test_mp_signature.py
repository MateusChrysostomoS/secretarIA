"""x-signature verification (spec section 8.1): documented manifest, constant-time compare and OUR
replay tolerance. `sign` is an independent oracle (tests/mp_support.py)."""

import pytest

from secretaria.services.payments import mp_signature
from secretaria.services.payments.mp_signature import (
    build_manifest,
    parse_signature_header,
    verify_signature,
)
from tests.mp_support import WEBHOOK_SECRET, sign

NOW = 1_700_000_000_000


def _request(*, data_id="ORD01ABC", request_id="req-1", ts_ms=NOW, secret=WEBHOOK_SECRET):
    headers = {"x-signature": sign(secret, data_id=data_id, request_id=request_id, ts_ms=ts_ms)}
    if request_id:
        headers["x-request-id"] = request_id
    query = {"data.id": data_id} if data_id else {}
    return headers, query


def _verify(headers, query, **overrides):
    args = {"secrets": [WEBHOOK_SECRET], "tolerance_seconds": 300, "now_ms": NOW}
    args.update(overrides)
    return verify_signature(headers=headers, query=query, **args)


def test_an_authentic_request_verifies():
    headers, query = _request()
    assert _verify(headers, query) is True


def test_header_names_are_case_insensitive():
    headers, query = _request()
    upper = {"X-Signature": headers["x-signature"], "X-Request-Id": headers["x-request-id"]}
    assert _verify(upper, query) is True


def test_the_manifest_omits_absent_parts_and_lowercases_the_data_id():
    full = build_manifest(data_id="ORD01ABC", request_id="r", ts="1")
    assert full == "id:ord01abc;request-id:r;ts:1;"
    assert build_manifest(data_id=None, request_id=None, ts="1") == "ts:1;"
    assert build_manifest(data_id="X", request_id=None, ts="1") == "id:x;ts:1;"
    # the notification URL may carry the id in upper case; the signature was made on lower case
    headers, _ = _request(data_id="ORD01ABC")
    assert _verify(headers, {"data.id": "ORD01ABC"}) is True
    # signed without a request id, sent without one
    headers, query = _request(request_id=None)
    assert _verify(headers, query) is True
    # signed WITH a request id, but the request lost that header: the manifest differs
    headers, query = _request(request_id="req-1")
    headers.pop("x-request-id")
    assert _verify(headers, query) is False


def test_a_forged_hash_is_rejected():
    headers, query = _request()
    ts, digest = parse_signature_header(headers["x-signature"])
    flipped = "0" if digest[-1] != "0" else "1"
    assert _verify({**headers, "x-signature": f"ts={ts},v1={digest[:-1]}{flipped}"}, query) is False
    assert _verify(headers, query, secrets=["another-secret"]) is False
    other_id_headers, _ = _request(data_id="ORD01ABC")
    assert _verify(other_id_headers, {"data.id": "ORD01ZZZ"}) is False  # data.id is part of it
    assert _verify({**headers, "x-request-id": "req-2"}, query) is False  # so is request-id


def test_a_replayed_old_timestamp_is_rejected():
    old, query = _request(ts_ms=NOW - 301_000)
    assert _verify(old, query) is False
    recent, query = _request(ts_ms=NOW - 299_000)
    assert _verify(recent, query) is True
    future, query = _request(ts_ms=NOW + 301_000)
    assert _verify(future, query) is False


def test_tolerance_zero_disables_the_age_check_and_seconds_are_read_as_seconds():
    old, query = _request(ts_ms=NOW - 86_400_000)
    assert _verify(old, query, tolerance_seconds=0) is True
    in_seconds, query = _request(ts_ms=NOW // 1000)
    assert _verify(in_seconds, query) is True


@pytest.mark.parametrize(
    "value",
    [None, "", "ts=1", "v1=abc", "ts=abc,v1=deadbeef", "garbage", "ts=,v1=", "ts=-5,v1=aa"],
)
def test_malformed_signature_headers_never_verify(value):
    headers, query = _request()
    headers = {**headers, "x-signature": value} if value is not None else {"x-request-id": "req-1"}
    assert _verify(headers, query) is False


def test_any_of_several_secrets_may_match_and_empty_secrets_never_do():
    headers, query = _request()
    assert _verify(headers, query, secrets=["nope", WEBHOOK_SECRET]) is True
    assert _verify(headers, query, secrets=[]) is False
    assert _verify(headers, query, secrets=["", ""]) is False


def test_the_hash_is_compared_in_constant_time(monkeypatch):
    calls = []
    real = mp_signature.hmac.compare_digest
    monkeypatch.setattr(
        mp_signature.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b)
    )
    headers, query = _request()
    assert _verify(headers, query) is True
    assert calls
