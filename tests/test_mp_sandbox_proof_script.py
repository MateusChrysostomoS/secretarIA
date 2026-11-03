"""The Mercado Pago sandbox scripts must be incapable of echoing a token, a code or a body."""

import importlib.util
import io
import json
import pathlib
from contextlib import redirect_stdout

import pytest

from tests.mp_support import WEBHOOK_SECRET, sign

_SCRIPTS = pathlib.Path(__file__).resolve().parent.parent / "scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _entry(*, secret=WEBHOOK_SECRET, ts_ms=1_700_000_000_000, received_ms=1_700_000_002_000):
    return {
        "received_ms": received_ms,
        "path": "/app",
        "query": {"data.id": "ord01abc"},
        "headers": {
            "x-signature": sign(secret, data_id="ORD01ABC", request_id="req-9", ts_ms=ts_ms),
            "x-request-id": "req-9",
        },
        "body": {"user_id": 42, "data": {"id": "ORD01ABC"}},
    }


def test_emit_prints_only_status_and_symbolic_fields():
    proof = _load("mp_sandbox_proof")
    out = io.StringIO()
    with redirect_stdout(out):
        proof.emit("G6_exchange", 200, has_refresh_token=True, expires_in_days=180)
    assert json.loads(out.getvalue()) == {
        "check": "G6_exchange",
        "status": 200,
        "has_refresh_token": True,
        "expires_in_days": 180,
    }


def test_emit_rejects_free_text():
    proof = _load("mp_sandbox_proof")
    with pytest.raises(ValueError):
        proof.emit("X", 200, note="a sentence with spaces")
    with pytest.raises(ValueError):
        proof.emit("X", 200, access_token="APP_USR-secret")  # not an allowed text field


def _no_prompts(proof, monkeypatch):
    monkeypatch.setattr("builtins.input", lambda *a: pytest.fail("the script prompted"))
    monkeypatch.setattr(proof.getpass, "getpass", lambda *a: pytest.fail("the script prompted"))
    monkeypatch.setattr("sys.argv", ["mp_sandbox_proof.py"])


def test_without_the_test_access_token_every_check_is_skipped_with_a_reason_and_nothing_prompts(
    monkeypatch, capsys
):
    proof = _load("mp_sandbox_proof")
    for name in ("MERCADOPAGO_TEST_ACCESS_TOKEN", "MP_TEST_PAYER_EMAIL", "MP_TEST_INTERACTIVE"):
        monkeypatch.delenv(name, raising=False)
    _no_prompts(proof, monkeypatch)
    proof.main()  # must return normally (exit code 0), never raise SystemExit
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [line["check"] for line in lines] == list(proof.ALL_CHECKS)
    assert {(line["verdict"], line["reason"]) for line in lines} == {
        ("skipped", "no_test_access_token")
    }


def test_with_a_token_but_without_the_interactive_flag_level_one_runs_and_level_two_is_skipped(
    monkeypatch, capsys
):
    proof = _load("mp_sandbox_proof")
    monkeypatch.setenv("MERCADOPAGO_TEST_ACCESS_TOKEN", "not-a-real-token-for-the-test")
    monkeypatch.setenv("MP_TEST_PAYER_EMAIL", "buyer@example.test")
    monkeypatch.delenv("MP_TEST_INTERACTIVE", raising=False)
    ran: list[tuple[str, str]] = []
    monkeypatch.setattr(proof, "run_level_one", lambda access, email: ran.append((access, email)))
    _no_prompts(proof, monkeypatch)
    proof.main()
    out = capsys.readouterr().out
    lines = [json.loads(line) for line in out.splitlines()]
    assert ran == [("not-a-real-token-for-the-test", "buyer@example.test")]
    assert [line["check"] for line in lines] == list(proof.LEVEL_2_CHECKS)
    assert {line["reason"] for line in lines} == {"interactive_not_requested"}
    assert "not-a-real-token" not in out


def test_pkce_pair_is_s256_and_within_the_documented_length():
    import base64
    import hashlib

    proof = _load("mp_sandbox_proof")
    verifier, challenge = proof.pkce_pair()
    assert 43 <= len(verifier) <= 128
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    assert challenge == expected.rstrip(b"=").decode()
    assert "=" not in challenge


def test_check_capture_agrees_with_the_independent_signing_oracle():
    proof = _load("mp_sandbox_proof")
    good = proof.check_capture(_entry(), WEBHOOK_SECRET)
    assert good["signed"] is True and good["signature_match"] is True
    assert good["ts_skew_seconds"] == 2
    assert proof.check_capture(_entry(secret="other-secret"), WEBHOOK_SECRET)[
        "signature_match"
    ] is False
    assert proof.check_capture({"headers": {}, "query": {}}, WEBHOOK_SECRET)["signed"] is False


def test_compare_retry_reports_whether_a_retry_is_re_signed():
    proof = _load("mp_sandbox_proof")
    first = _entry(ts_ms=1_700_000_000_000)
    same = _entry(ts_ms=1_700_000_000_000)
    fresh = _entry(ts_ms=1_700_000_900_000)
    assert proof.compare_retry(first, same)["retry_same_ts"] is True
    assert proof.compare_retry(first, fresh)["retry_same_ts"] is False


def test_capture_server_keeps_only_the_proof_headers_and_never_an_authorization():
    server = _load("mp_capture_server")
    entry = server.record_entry(
        "/app?data.id=ORD1",
        {"x-signature": "ts=1,v1=a", "x-request-id": "r", "authorization": "Bearer SECRET"},
        b'{"data": {"id": "ORD1"}}',
        1234,
    )
    assert entry["query"] == {"data.id": "ORD1"}
    assert set(entry["headers"]) == {"x-signature", "x-request-id"}
    assert "SECRET" not in json.dumps(entry)
    assert server.record_entry("/app", {}, b"not json", 1)["body"] is None


def test_expires_in_that_is_not_numeric_does_not_crash_the_proof():
    proof = _load("mp_sandbox_proof")
    assert proof.parse_expires_days(15552000) == (180, True)
    assert proof.parse_expires_days("15552000") == (180, True)
    assert proof.parse_expires_days(None) == (0, True)
    assert proof.parse_expires_days("soon") == (0, False)
    assert proof.parse_expires_days({"x": 1}) == (0, False)
