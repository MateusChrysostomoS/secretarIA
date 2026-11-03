"""Mercado Pago SANDBOX proof for TASK-074 (Part 0). Run from the OWNER's terminal, never in CI.

AUTOMATIC-OR-SKIP: it never blocks and never prompts unless the owner asked for the interactive
level. Without MERCADOPAGO_TEST_ACCESS_TOKEN every check prints a `skipped` line with a reason and
the exit code is 0. Level 1 (access token + MP_TEST_PAYER_EMAIL) runs G1/G11/G7 unattended. Level 2
(MP_TEST_INTERACTIVE=1 plus the variables below) adds OAuth, G5, G6, G12, G2, G3, G4 and G10.

Test accounts: only a test SELLER account is needed (Pix and OAuth). A test Buyer account is NOT
needed for Pix. MP_TEST_PAYER_EMAIL may be ANY e-mail address; what approves a test Pix is the
payer first name "APRO" (`payer.first_name`), which the script sets on the orders it wants paid.

Reads ONLY from the process environment (MERCADOPAGO_TEST_ACCESS_TOKEN, MP_TEST_INTERACTIVE,
MP_TEST_CLIENT_ID, MP_TEST_CLIENT_SECRET,
MP_TEST_REDIRECT_URI, MP_TEST_PAYER_EMAIL, MP_TEST_APP_WEBHOOK_SECRET, MP_TEST_CAPTURE_FILE and
optionally MP_TEST_NOTIFICATION_URL / MP_TEST_AUTH_URL / MP_TEST_TOKEN_MODE) and prints one JSON
line per check: a status code, symbolic booleans/ints and a few short words. It never prints a
token, an authorization code, a header, a response body or the webhook secret. The redirected
URL (which carries the code) is read with getpass, so it does not echo.
"""

import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

API = "https://api.mercadopago.com"
AUTH_URL = os.environ.get("MP_TEST_AUTH_URL", "https://auth.mercadopago.com/authorization")
_ALLOWED_EXTRA_TEXT = {"order_status", "order_status_detail", "verdict", "reason"}
LEVEL_1_CHECKS = ("G1_create_order", "G11_get_order", "G7_cancel")
# G12 (authorization host / redirect_uri) is proven by G5_state and G6_exchange; G4 by G3_signature.
LEVEL_2_CHECKS = (
    "G5_state",
    "G6_exchange",
    "G2_per_order_notification",
    "G3_signature",
    "G10_retry",
)
ALL_CHECKS = LEVEL_1_CHECKS + LEVEL_2_CHECKS
LEVEL_2_VARIABLES = (
    "MP_TEST_CLIENT_ID",
    "MP_TEST_CLIENT_SECRET",
    "MP_TEST_REDIRECT_URI",
    "MP_TEST_APP_WEBHOOK_SECRET",
    "MP_TEST_CAPTURE_FILE",
)


def emit(check: str, status: int | None = None, **extra: object) -> None:
    line: dict[str, object] = {"check": check}
    if status is not None:
        line["status"] = status
    for key, value in extra.items():
        is_short_word = isinstance(value, str) and " " not in value and len(value) <= 40
        if isinstance(value, (bool, int, type(None))) or (
            key in _ALLOWED_EXTRA_TEXT and is_short_word
        ):
            line[key] = value
        else:
            raise ValueError(f"extra field {key!r} may not carry free text")
    print(json.dumps(line))


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise SystemExit(f"missing environment variable {name}")
    return value


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)  # 64 chars, inside the documented 43-128
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def manifest_for(entry: dict) -> tuple[str, str, str] | None:
    """(manifest, ts, v1) of a captured notification, or None when it carries no signature."""
    headers = {key.lower(): value for key, value in (entry.get("headers") or {}).items()}
    parts: dict[str, str] = {}
    for piece in (headers.get("x-signature") or "").split(","):
        key, _, value = piece.strip().partition("=")
        parts[key] = value
    ts, v1 = parts.get("ts"), parts.get("v1")
    if not ts or not v1:
        return None
    data_id = (entry.get("query") or {}).get("data.id")
    request_id = headers.get("x-request-id")
    manifest = ""
    if data_id:
        manifest += f"id:{str(data_id).lower()};"
    if request_id:
        manifest += f"request-id:{request_id};"
    manifest += f"ts:{ts};"
    return manifest, ts, v1


def check_capture(entry: dict, secret: str) -> dict:
    found = manifest_for(entry)
    if found is None:
        return {"signed": False, "signature_match": False, "ts_skew_seconds": None}
    manifest, ts, v1 = found
    expected = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    ts_int = int(ts) if ts.isdigit() else 0
    received_ms = int(entry.get("received_ms") or 0)
    skew = (received_ms - ts_int) // 1000 if ts_int and received_ms else None
    return {
        "signed": True,
        "signature_match": hmac.compare_digest(expected, v1.lower()),
        "ts_skew_seconds": skew,
    }


def compare_retry(first: dict, second: dict) -> dict:
    one, two = manifest_for(first), manifest_for(second)
    if one is None or two is None:
        return {"retry_same_ts": None, "retry_same_v1": None, "retry_same_request_id": None}
    first_headers = {k.lower(): v for k, v in (first.get("headers") or {}).items()}
    second_headers = {k.lower(): v for k, v in (second.get("headers") or {}).items()}
    return {
        "retry_same_ts": one[1] == two[1],
        "retry_same_v1": one[2] == two[2],
        "retry_same_request_id": first_headers.get("x-request-id")
        == second_headers.get("x-request-id"),
    }


def parse_expires_days(value: object) -> tuple[int, bool]:
    """(days, parsable): an unparsable `expires_in` counts as 0 days instead of raising."""
    if value in (None, ""):
        return 0, True
    try:
        return int(value) // 86400, True
    except (TypeError, ValueError):
        return 0, False


def call(method, path, token=None, body=None, idem=None) -> httpx.Response:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if idem:
        headers["X-Idempotency-Key"] = idem
    with httpx.Client(timeout=20.0) as client:
        return client.request(method, f"{API}{path}", headers=headers, json=body)


def jget(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def authorize(bind: str, client_id: str, redirect_uri: str) -> tuple[str, str, str]:
    verifier, challenge = pkce_pair()
    token = secrets.token_urlsafe(16)
    params = {
        "client_id": client_id,
        "response_type": "code",
        "platform_id": "mp",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if bind == "state":
        params["state"] = token
        params["redirect_uri"] = redirect_uri
    else:
        separator = "&" if "?" in redirect_uri else "?"
        params["redirect_uri"] = f"{redirect_uri}{separator}f={token}"
    print("Abra no navegador, logado como o VENDEDOR de teste, e autorize:")
    print(f"{AUTH_URL}?{urlencode(params)}")
    final = getpass.getpass("Cole a URL final (tem ?code=...; não aparece na tela): ")
    query = parse_qs(urlparse(final).query)
    returned = (query.get("state") or [None])[0]
    kept = (query.get("f") or [None])[0]
    emit(
        "G5_state",
        state_returned=returned is not None,
        state_intact=returned == token,
        redirect_query_kept=kept == token,
        code_present="code" in query,
    )
    code = (query.get("code") or [None])[0]
    if not code:
        raise SystemExit("no code in the pasted URL")
    return code, verifier, params["redirect_uri"]


def exchange(client_id, client_secret, code, verifier, redirect_used) -> dict:
    body = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_used,
        "code_verifier": verifier,
    }
    if os.environ.get("MP_TEST_TOKEN_MODE", "1") == "1":
        body["test_token"] = True
    response = call("POST", "/oauth/token", body=body)
    data = jget(response)
    expires_days, parsable = parse_expires_days(data.get("expires_in"))
    emit(
        "G6_exchange",
        response.status_code,
        has_access_token=bool(data.get("access_token")),
        has_refresh_token=bool(data.get("refresh_token")),
        has_user_id=data.get("user_id") is not None,
        scope_has_offline_access="offline_access" in str(data.get("scope", "")),
        expires_in_days=expires_days,
        expires_in_parsable=parsable,
    )
    return data


def rotation(client_id, client_secret, refresh_token) -> dict:
    body = {
        "client_id": client_id,
        "client_secret": client_secret,
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    }
    first = call("POST", "/oauth/token", body=body)
    data = jget(first)
    new_refresh = data.get("refresh_token")
    emit(
        "G6_refresh",
        first.status_code,
        rotated=bool(new_refresh) and new_refresh != refresh_token,
        has_access_token=bool(data.get("access_token")),
    )
    again = call("POST", "/oauth/token", body=body)  # the OLD refresh token, a second time
    emit("G6_old_refresh_reused", again.status_code)  # 200 = old token still valid; 4xx = not
    return data


def create_order(token, email, *, approve, notification_url=None, check) -> str | None:
    reference = f"proof-{uuid.uuid4()}"
    body: dict = {
        "type": "online",
        "total_amount": "5.00",
        "external_reference": reference,
        "processing_mode": "automatic",
        "transactions": {
            "payments": [
                {
                    "amount": "5.00",
                    "payment_method": {"id": "pix", "type": "bank_transfer"},
                    "expiration_time": "PT45M",
                }
            ]
        },
        "payer": {"email": email, **({"first_name": "APRO"} if approve else {})},
    }
    if notification_url:
        body["notification_url"] = notification_url
    response = call("POST", "/v1/orders", token, body, idem=str(uuid.uuid4()))
    data = jget(response)
    payments = (data.get("transactions") or {}).get("payments") or [{}]
    method = payments[0].get("payment_method") or {}
    emit(
        check,
        response.status_code,
        has_id=bool(data.get("id")),
        has_qr_code=bool(method.get("qr_code")),
        external_reference_echoed=data.get("external_reference") == reference,
    )
    return data.get("id")


def get_order(token, order_id, *, check="G11_get_order", wait_processed=False) -> None:
    for _ in range(12 if wait_processed else 1):
        response = call("GET", f"/v1/orders/{order_id}", token)
        data = jget(response)
        if not wait_processed or data.get("status") == "processed":
            break
        time.sleep(5)
    payments = (data.get("transactions") or {}).get("payments") or []
    emit(
        check,
        response.status_code,
        order_status=str(data.get("status")),
        order_status_detail=str(data.get("status_detail")),
        has_total_paid_amount="total_paid_amount" in data,
        has_payments_paid_amount=any("paid_amount" in p for p in payments if isinstance(p, dict)),
    )


def cancel(token, order_id) -> None:
    first = call("POST", f"/v1/orders/{order_id}/cancel", token, idem=f"{order_id}:cancel")
    emit("G7_cancel", first.status_code)
    second = call("POST", f"/v1/orders/{order_id}/cancel", token, idem=f"{order_id}:cancel-2")
    emit("G7_cancel_again", second.status_code)
    get_order(token, order_id, check="G7_after_cancel")


def read_captures(path: str) -> list[dict]:
    try:
        with open(path, encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]
    except FileNotFoundError:
        return []


def verify_captures(path: str, secret: str, seller_user_id: object) -> None:
    entries = read_captures(path)
    per_order = [e for e in entries if str(e.get("path", "")).startswith("/per-order")]
    app_level = [e for e in entries if str(e.get("path", "")).startswith("/app")]
    emit("G2_per_order_delivered", delivered=len(per_order) > 0)
    emit("G2_app_level_delivered", delivered=len(app_level) > 0)
    for entry in entries:
        result = check_capture(entry, secret)
        body = entry.get("body") or {}
        emit(
            "G3_signature",
            signed=result["signed"],
            signature_match=result["signature_match"],
            ts_skew_seconds=result["ts_skew_seconds"],
            body_user_id_equals_seller=str(body.get("user_id")) == str(seller_user_id),
        )
    by_id: dict[str, list[dict]] = {}
    for entry in entries:
        by_id.setdefault(str((entry.get("query") or {}).get("data.id")), []).append(entry)
    for group in by_id.values():
        if len(group) >= 2:
            emit("G10_retry", **compare_retry(group[0], group[1]))
            break


def skip(checks: tuple[str, ...], reason: str) -> None:
    for check in checks:
        emit(check, verdict="skipped", reason=reason)


def run_level_one(access: str, email: str) -> None:
    """Unattended: G1 (Pix order), G11 (paid order read) and G7 (cancel an open order)."""
    paid = create_order(access, email, approve=True, check="G1_create_order")
    if paid:
        get_order(access, paid, wait_processed=True)
    open_order = create_order(access, email, approve=False, check="G7_create_open_order")
    if open_order:
        cancel(access, open_order)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Mercado Pago sandbox proof. Only a test SELLER account is needed; "
            "MP_TEST_PAYER_EMAIL can be any e-mail, payer.first_name='APRO' approves a test Pix."
        )
    )
    parser.add_argument("--bind", choices=("state", "redirect_query"), default="state")
    args = parser.parse_args()
    access_token = os.environ.get("MERCADOPAGO_TEST_ACCESS_TOKEN")
    email = os.environ.get("MP_TEST_PAYER_EMAIL")
    if not access_token:
        skip(ALL_CHECKS, "no_test_access_token")  # the test account may not exist yet: not an error
        return
    if not email:
        skip(ALL_CHECKS, "no_payer_email")
        return
    run_level_one(access_token, email)
    if os.environ.get("MP_TEST_INTERACTIVE") != "1":
        skip(LEVEL_2_CHECKS, "interactive_not_requested")
        return
    if any(not os.environ.get(name) for name in LEVEL_2_VARIABLES):
        skip(LEVEL_2_CHECKS, "missing_interactive_variables")
        return
    client_id = require_env("MP_TEST_CLIENT_ID")
    client_secret = require_env("MP_TEST_CLIENT_SECRET")
    redirect_uri = require_env("MP_TEST_REDIRECT_URI")
    webhook_secret = require_env("MP_TEST_APP_WEBHOOK_SECRET")
    capture = require_env("MP_TEST_CAPTURE_FILE")

    # Level 2 repeats G1/G11/G7 with the token of the seller connected BY OAUTH (the real case).
    code, verifier, redirect_used = authorize(args.bind, client_id, redirect_uri)
    tokens = exchange(client_id, client_secret, code, verifier, redirect_used)
    if not tokens.get("refresh_token"):
        # G6 verdict: offline_access is off; nothing more to run
        emit("G6_exchange", has_refresh_token=False)
        return
    rotated = rotation(client_id, client_secret, tokens["refresh_token"])
    access = rotated.get("access_token") or tokens["access_token"]

    paid = create_order(access, email, approve=True, check="G1_create_order")
    if paid:
        # G11 after the APRO order is processed
        get_order(access, paid, wait_processed=True)
    notification = os.environ.get("MP_TEST_NOTIFICATION_URL")
    if notification:
        create_order(
            access,
            email,
            approve=False,
            notification_url=f"{notification}/per-order",
            check="G2_per_order_notification",
        )
    open_order = create_order(access, email, approve=False, check="G7_create_open_order")
    if open_order:
        cancel(access, open_order)
    # ~17 min fixed wait covers the G10 retry; no keypress, so it can run unattended
    wait_seconds = int(os.environ.get("MP_TEST_WAIT_SECONDS", "1020"))
    time.sleep(wait_seconds)
    verify_captures(capture, webhook_secret, tokens.get("user_id"))


if __name__ == "__main__":
    main()
