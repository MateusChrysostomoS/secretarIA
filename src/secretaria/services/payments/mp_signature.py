"""Mercado Pago webhook signature (`x-signature`), a pure function of its inputs.

Header: `x-signature: ts=<ms>,v1=<hex hmac>`. The signed manifest is
`id:<data.id lower-cased>;request-id:<x-request-id>;ts:<ts>;`, where `data.id` is the QUERY
parameter of the notification URL and any part absent from the request is OMITTED (documented
by Mercado Pago, read 2026-09-29). The docs say nothing about how old a `ts` may be, so the
tolerance is OURS (`Settings.MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS`); `0` disables it.

This is a cheap authenticity FILTER, not the authority: before any money moves the event
processor asks `get_charge` (F1), so a leaked secret alone cannot mark anything paid.
"""

import hashlib
import hmac
import time
from collections.abc import Iterable, Mapping

# 13-digit values are milliseconds; anything below this is read as seconds.
_MS_THRESHOLD = 10**11


def parse_signature_header(value: str | None) -> tuple[str, str] | None:
    """`(ts, v1)` from `ts=<ms>,v1=<hash>`, or None when either part is missing."""
    if not value:
        return None
    ts = v1 = None
    for part in value.split(","):
        key, separator, item = part.strip().partition("=")
        if not separator:
            continue
        if key.strip() == "ts":
            ts = item.strip()
        elif key.strip() == "v1":
            v1 = item.strip()
    if not ts or not v1:
        return None
    return ts, v1


def build_manifest(*, data_id: str | None, request_id: str | None, ts: str) -> str:
    parts = []
    if data_id:
        parts.append(f"id:{data_id.lower()};")
    if request_id:
        parts.append(f"request-id:{request_id};")
    parts.append(f"ts:{ts};")
    return "".join(parts)


def _ts_ms(ts: str) -> int | None:
    try:
        number = int(ts)
    except ValueError:
        return None
    if number <= 0:
        return None
    return number * 1000 if number < _MS_THRESHOLD else number


def verify_signature(
    *,
    secrets: Iterable[str],
    headers: Mapping[str, str],
    query: Mapping[str, str] | None,
    tolerance_seconds: int,
    now_ms: int | None = None,
) -> bool:
    lowered = {str(key).lower(): value for key, value in headers.items()}
    parsed = parse_signature_header(lowered.get("x-signature"))
    if parsed is None:
        return False
    ts, received = parsed
    ts_ms = _ts_ms(ts)
    if ts_ms is None:
        return False
    if tolerance_seconds > 0:
        current = now_ms if now_ms is not None else int(time.time() * 1000)
        if abs(current - ts_ms) > tolerance_seconds * 1000:
            return False
    manifest = build_manifest(
        data_id=(query or {}).get("data.id"), request_id=lowered.get("x-request-id"), ts=ts
    )
    matched = False
    for secret in secrets:
        if not secret:
            continue
        expected = hmac.new(secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256)
        # every candidate is compared (no early return): timing does not say which one matched
        computed = expected.hexdigest().encode("ascii")
        if hmac.compare_digest(computed, received.lower().encode("utf-8")):
            matched = True
    return matched
