"""services/usage_events.py::deliver_usage_event (TASK-115 Plano 3, Task 6).

The billing ledger's delivery client: posts exactly the brain-api contract body, classifies
the outcome into a short code and NEVER raises. Every request goes through an
`httpx.MockTransport` (the module's `httpx.AsyncClient` is swapped for a factory that injects
it), so headers, JSON serialization and status handling run for real against a fake wire.
"""

import json
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import httpx
import pytest

from secretaria.services import usage_events
from secretaria.services.usage_events import UsageDelivery, deliver_usage_event

BASE_URL = "https://brain-api.test"
KEY = "internal-key-value-never-logged"
TENANT_ID = str(uuid4())
EVENT_ID = f"appt:{uuid4()}"
# 10:00 in São Paulo = 13:00 UTC: the body must carry the UTC instant.
START = datetime(2026, 12, 10, 10, 0, tzinfo=ZoneInfo("America/Sao_Paulo"))
# Captured once: a second `_install` in the same test must not wrap the first fake.
_REAL_ASYNC_CLIENT = httpx.AsyncClient


class _Recorder:
    """Stand-in for the module's structlog logger (structlog caches loggers on first use)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def bind(self, **_kwargs):
        return self

    def __getattr__(self, level: str):
        def _log(event=None, *args, **kwargs):
            self.calls.append({"event": event, "log_level": level, "args": args, **kwargs})

        return _log


@pytest.fixture
def configured(monkeypatch: pytest.MonkeyPatch):
    settings = usage_events.get_settings()
    monkeypatch.setattr(settings, "BRAIN_API_BASE_URL", BASE_URL, raising=False)
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", KEY, raising=False)
    return settings


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    recorder = _Recorder()
    monkeypatch.setattr(usage_events, "logger", recorder)
    return recorder


def _install(monkeypatch: pytest.MonkeyPatch, handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    transport = httpx.MockTransport(_wrapped)

    def _factory(*args, **kwargs):
        kwargs["transport"] = transport
        return _REAL_ASYNC_CLIENT(*args, **kwargs)

    monkeypatch.setattr(usage_events.httpx, "AsyncClient", _factory)
    return seen


async def _deliver() -> UsageDelivery:
    return await deliver_usage_event(
        tenant_id=TENANT_ID,
        feature="booked_appointments",
        amount=1,
        event_id=EVENT_ID,
        occurred_at=START,
    )


async def test_posts_the_exact_contract_body(configured, monkeypatch):
    seen = _install(monkeypatch, lambda request: httpx.Response(200, json={"recorded": True}))

    result = await _deliver()

    assert result == UsageDelivery(ok=True, error_code=None)
    assert len(seen) == 1
    request = seen[0]
    assert request.method == "POST"
    assert str(request.url) == f"{BASE_URL}/internal/usage-events"
    assert request.headers["X-Internal-Api-Key"] == KEY
    assert json.loads(request.content) == {
        "tenant_id": TENANT_ID,
        "feature": "booked_appointments",
        "amount": 1,
        "event_id": EVENT_ID,
        "occurred_at": "2026-12-10T13:00:00+00:00",
    }


@pytest.mark.parametrize("status", [200, 201, 202, 204])
async def test_any_2xx_is_ok(configured, monkeypatch, status):
    # The body is never parsed: an empty or non-JSON 2xx is still a delivery.
    _install(monkeypatch, lambda request: httpx.Response(status, text="not json"))

    assert await _deliver() == UsageDelivery(ok=True, error_code=None)


@pytest.mark.parametrize(
    ("status", "code"),
    [(301, "http_301"), (409, "http_409"), (422, "http_422"), (500, "http_500"), (503, "http_503")],
)
async def test_failures_are_classified_never_raised(configured, monkeypatch, status, code):
    _install(monkeypatch, lambda request: httpx.Response(status, json={"detail": "x"}))

    assert await _deliver() == UsageDelivery(ok=False, error_code=code)


@pytest.mark.parametrize(
    "exc_type", [httpx.ConnectTimeout, httpx.ReadTimeout, httpx.ConnectError, RuntimeError]
)
async def test_network_failures_are_classified_never_raised(configured, monkeypatch, exc_type):
    def _raise(request: httpx.Request) -> httpx.Response:
        if issubclass(exc_type, httpx.RequestError):
            raise exc_type("no route", request=request)
        raise exc_type("unexpected")

    _install(monkeypatch, _raise)

    assert await _deliver() == UsageDelivery(ok=False, error_code="network")


@pytest.mark.parametrize(("field", "value"), [("BRAIN_API_BASE_URL", ""), ("INTERNAL_API_KEY", "")])
async def test_unconfigured_sends_nothing(configured, monkeypatch, field, value):
    seen = _install(monkeypatch, lambda request: httpx.Response(200))
    monkeypatch.setattr(configured, field, value, raising=False)

    assert await _deliver() == UsageDelivery(ok=False, error_code="unconfigured")
    assert seen == []


async def test_nothing_secret_or_body_in_logs(configured, monkeypatch, logs):
    body_marker = "RESPONSE-BODY-MARKER"

    _install(monkeypatch, lambda request: httpx.Response(500, text=body_marker))
    assert (await _deliver()).error_code == "http_500"

    def _timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout(f"cannot reach {BASE_URL} with {KEY}", request=request)

    _install(monkeypatch, _timeout)
    assert (await _deliver()).error_code == "network"

    # Not vacuous: both failures were logged, with the status code / exception TYPE only.
    events = [call["event"] for call in logs.calls]
    assert events == ["usage_delivery_failed", "usage_delivery_failed"]
    assert logs.calls[0]["status_code"] == 500
    assert logs.calls[1]["error_type"] == "ConnectTimeout"
    dumped = repr(logs.calls)
    assert KEY not in dumped
    assert BASE_URL not in dumped
    assert "brain-api.test" not in dumped
    assert body_marker not in dumped
    assert "cannot reach" not in dumped
