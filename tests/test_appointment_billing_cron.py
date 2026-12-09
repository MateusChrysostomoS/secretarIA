# ruff: noqa: F811
"""workers/appointment_billing_cron.py (TASK-115 Plano 3, Task 7).

The cron is a thin orchestrator over the Task 6 service: claim (one short transaction), POST to
brain-api with no session open, finish (one short transaction per row). In-memory SQLite with the
session factory patched; brain-api is a `httpx.MockTransport`. The cron reads the real clock, so
appointments are placed relative to `datetime.now(UTC)`.
"""

import contextlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import update

from secretaria.core import database as core_database
from secretaria.models import AppointmentCharge
from secretaria.services.appointment_charges import (
    STATUS_PENDING,
    STATUS_SENT,
    STATUS_VOID,
    VOID_EXPIRED,
    charge_event_id,
)
from secretaria.services.usage_events import UsageDelivery
from secretaria.workers import appointment_billing_cron
from secretaria.workers.appointment_billing_cron import (
    APPOINTMENT_BILLING_MINUTES,
    report_appointment_charges,
)
from secretaria.workers.arq_worker import WorkerSettings
from tests._reminder_fixtures import db, make_appointment, tenant  # noqa: F401
from tests.test_appointment_charges_claim import (
    _charge_for,
    _install_brain_api,
    _open_window,
    _reload,
    _utc,
)

OK = UsageDelivery(ok=True, error_code=None)
# What a cron log line may carry: ids, counts and exception type names - never names or bodies.
LOG_KEYS = {
    "event",
    "log_level",
    "args",
    "charge_id",
    "tenant_id",
    "error_type",
    "claimed",
    "sent",
    "retry",
    "lost",
    "deferred",
}


class _Recorder:
    """Stand-in for the module's structlog logger (structlog caches loggers on first use)."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def bind(self, **_kwargs):
        return self

    def of(self, event: str) -> list[dict]:
        return [call for call in self.calls if call["event"] == event]

    def __getattr__(self, level: str):
        def _log(event=None, *args, **kwargs):
            self.calls.append({"event": event, "log_level": level, "args": args, **kwargs})

        return _log


@pytest.fixture
def ledger(db, monkeypatch: pytest.MonkeyPatch):
    """The in-memory engine, installed as the session factory claim/finish open."""
    monkeypatch.setattr(core_database, "async_session_factory", db)
    return db


@pytest.fixture
def logs(monkeypatch: pytest.MonkeyPatch) -> _Recorder:
    recorder = _Recorder()
    monkeypatch.setattr(appointment_billing_cron, "logger", recorder)
    return recorder


@pytest.fixture
def billing_on(monkeypatch: pytest.MonkeyPatch):
    settings = appointment_billing_cron.get_settings()
    monkeypatch.setattr(settings, "APPOINTMENT_BILLING_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS", "", raising=False)
    return settings


async def _due_charge(db_, tenant_, *, started_ago: timedelta = timedelta(hours=1), **fields):
    """A pending row whose appointment started `started_ago` ago, in an already open window."""
    appt = await make_appointment(db_, tenant_, start_at=datetime.now(UTC) - started_ago)
    return appt, await _charge_for(db_, appt, **fields)


def _assert_ids_only(logs: _Recorder) -> None:
    for call in logs.calls:
        assert set(call) <= LOG_KEYS, call
        assert call["args"] == ()


# Reporting -----------------------------------------------------------------------------------


async def test_tick_reports_due_rows_and_marks_them_sent(
    ledger, tenant, billing_on, monkeypatch, logs
):
    await _open_window(ledger, datetime.now(UTC) - timedelta(days=1))
    appt_a, charge_a = await _due_charge(ledger, tenant)
    appt_b, charge_b = await _due_charge(ledger, tenant)
    posted: list[dict] = []

    async def _deliver(**kwargs) -> UsageDelivery:
        posted.append(kwargs)
        return OK

    monkeypatch.setattr(appointment_billing_cron, "deliver_usage_event", _deliver)

    counts = await report_appointment_charges({})

    assert counts == {"claimed": 2, "sent": 2, "retry": 0, "lost": 0, "deferred": 0}
    assert sorted(p["event_id"] for p in posted) == sorted(
        [charge_event_id(appt_a.id), charge_event_id(appt_b.id)]
    )
    for p in posted:
        assert (p["tenant_id"], p["feature"], p["amount"]) == (
            str(tenant.id),
            "booked_appointments",
            1,
        )
        assert p["occurred_at"].utcoffset() == timedelta(0)
    for charge in (charge_a, charge_b):
        row = await _reload(ledger, charge.id)
        assert (row.status, row.claim_token) == (STATUS_SENT, None)
    ticks = logs.of("appointment_billing_tick")
    assert [t["claimed"] for t in ticks] == [2]
    _assert_ids_only(logs)

    # Nothing is due any more: a quiet tick claims nothing and does not log a tick.
    logs.calls.clear()
    assert await report_appointment_charges({}) == {
        "claimed": 0,
        "sent": 0,
        "retry": 0,
        "lost": 0,
        "deferred": 0,
    }
    assert logs.of("appointment_billing_tick") == []


async def test_failed_delivery_is_counted_as_retry_and_keeps_the_row_pending(
    ledger, tenant, billing_on, monkeypatch
):
    await _open_window(ledger, datetime.now(UTC) - timedelta(days=1))
    _, charge = await _due_charge(ledger, tenant)
    _install_brain_api(monkeypatch, lambda request: httpx.Response(503))

    counts = await report_appointment_charges({})

    assert counts == {"claimed": 1, "sent": 0, "retry": 1, "lost": 0, "deferred": 0}
    row = await _reload(ledger, charge.id)
    assert (row.status, row.attempts, row.last_error) == (STATUS_PENDING, 1, "http_503")


async def test_no_transaction_is_open_during_delivery(db, tenant, billing_on, monkeypatch):
    sessions = {"open": 0, "opened": 0}

    @contextlib.asynccontextmanager
    async def _tracked():
        sessions["open"] += 1
        sessions["opened"] += 1
        try:
            async with db() as session:
                yield session
        finally:
            sessions["open"] -= 1

    monkeypatch.setattr(core_database, "async_session_factory", _tracked)
    open_during_delivery: list[int] = []

    async def _deliver(**kwargs) -> UsageDelivery:
        open_during_delivery.append(sessions["open"])
        return OK

    monkeypatch.setattr(appointment_billing_cron, "deliver_usage_event", _deliver)
    await _open_window(db, datetime.now(UTC) - timedelta(days=1))
    await _due_charge(db, tenant)
    await _due_charge(db, tenant)
    sessions["opened"] = 0  # the fixtures above are not the cron's

    counts = await report_appointment_charges({})

    assert counts["sent"] == 2
    assert open_during_delivery == [0, 0]
    assert sessions == {"open": 0, "opened": 3}  # 1 claim + 1 finish per row


async def test_flag_off_sends_nothing(ledger, tenant, monkeypatch):
    settings = appointment_billing_cron.get_settings()
    monkeypatch.setattr(settings, "APPOINTMENT_BILLING_ENABLED", False, raising=False)
    await _open_window(ledger, datetime.now(UTC) - timedelta(days=1))
    _, charge = await _due_charge(ledger, tenant)
    calls: list[dict] = []

    async def _deliver(**kwargs) -> UsageDelivery:
        calls.append(kwargs)
        return OK

    monkeypatch.setattr(appointment_billing_cron, "deliver_usage_event", _deliver)

    counts = await report_appointment_charges({})

    assert counts == {"claimed": 0, "sent": 0, "retry": 0, "lost": 0, "deferred": 0}
    assert calls == []
    assert (await _reload(ledger, charge.id)).status == STATUS_PENDING


async def test_unparseable_exclusion_setting_sends_nothing(ledger, tenant, billing_on, monkeypatch):
    monkeypatch.setattr(
        billing_on, "APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS", "not-a-uuid", raising=False
    )
    await _open_window(ledger, datetime.now(UTC) - timedelta(days=1))
    _, charge = await _due_charge(ledger, tenant)
    monkeypatch.setattr(
        appointment_billing_cron,
        "deliver_usage_event",
        lambda **kwargs: pytest.fail("must not deliver"),
    )

    assert (await report_appointment_charges({}))["claimed"] == 0
    assert (await _reload(ledger, charge.id)).status == STATUS_PENDING


# Error isolation -----------------------------------------------------------------------------


async def test_one_bad_row_does_not_stop_the_batch(ledger, tenant, billing_on, monkeypatch, logs):
    await _open_window(ledger, datetime.now(UTC) - timedelta(days=1))
    _, charge_a = await _due_charge(ledger, tenant)
    _, charge_b = await _due_charge(ledger, tenant)

    async def _deliver(**kwargs) -> UsageDelivery:
        return OK

    real_finish = appointment_billing_cron.finish_delivery

    async def _finish(claimed, delivery, *, now):
        if claimed.charge_id == charge_a.id:
            raise RuntimeError("secret detail that must never reach a log")
        return await real_finish(claimed, delivery, now=now)

    monkeypatch.setattr(appointment_billing_cron, "deliver_usage_event", _deliver)
    monkeypatch.setattr(appointment_billing_cron, "finish_delivery", _finish)

    counts = await report_appointment_charges({})

    assert counts == {"claimed": 2, "sent": 1, "retry": 0, "lost": 0, "deferred": 0}
    assert (await _reload(ledger, charge_b.id)).status == STATUS_SENT
    # Row A keeps its lease: a later tick reclaims it with the same frozen event_id.
    row_a = await _reload(ledger, charge_a.id)
    assert (row_a.status, row_a.claim_token is not None) == (STATUS_PENDING, True)
    failed = logs.of("appointment_billing_row_failed")
    assert [(f["charge_id"], f["error_type"], f["log_level"]) for f in failed] == [
        (charge_a.id, "RuntimeError", "error")
    ]
    assert "secret detail" not in repr(logs.calls)
    _assert_ids_only(logs)


async def test_a_claim_failure_returns_zero_counts(billing_on, monkeypatch, logs):
    async def _boom(**kwargs):
        raise ConnectionError("db down")

    monkeypatch.setattr(appointment_billing_cron, "claim_due_charges", _boom)

    assert await report_appointment_charges({}) == {
        "claimed": 0,
        "sent": 0,
        "retry": 0,
        "lost": 0,
        "deferred": 0,
    }
    assert [c["error_type"] for c in logs.of("appointment_billing_claim_failed")] == [
        "ConnectionError"
    ]
    _assert_ids_only(logs)


# Time budget (R7) ----------------------------------------------------------------------------


async def test_budget_stops_starting_deliveries_and_defers_the_rest(
    ledger, tenant, billing_on, monkeypatch, logs
):
    await _open_window(ledger, datetime.now(UTC) - timedelta(days=1))
    _, charge_a = await _due_charge(ledger, tenant)
    _, charge_b = await _due_charge(ledger, tenant)
    delivered: list[str] = []

    async def _deliver(**kwargs) -> UsageDelivery:
        delivered.append(kwargs["event_id"])
        return OK

    monkeypatch.setattr(appointment_billing_cron, "deliver_usage_event", _deliver)
    monkeypatch.setattr(appointment_billing_cron, "REPORT_BUDGET", timedelta(0))

    counts = await report_appointment_charges({})

    assert counts == {"claimed": 2, "sent": 0, "retry": 0, "lost": 0, "deferred": 2}
    assert delivered == []
    for charge in (charge_a, charge_b):
        row = await _reload(ledger, charge.id)
        assert (row.status, row.attempts) == (STATUS_PENDING, 0)
        assert row.event_id is not None  # frozen at the claim: the later report is identical
    assert [t["deferred"] for t in logs.of("appointment_billing_tick")] == [2]

    # The lease runs out; a later tick (budget back to normal) reclaims and reports both.
    async with ledger() as s:
        await s.execute(
            update(AppointmentCharge).values(claimed_until=datetime.now(UTC) - timedelta(minutes=1))
        )
        await s.commit()
    monkeypatch.setattr(appointment_billing_cron, "REPORT_BUDGET", timedelta(seconds=240))

    counts = await report_appointment_charges({})

    assert counts == {"claimed": 2, "sent": 2, "retry": 0, "lost": 0, "deferred": 0}
    assert len(set(delivered)) == 2


async def test_budget_defers_only_the_rows_not_yet_started(ledger, tenant, billing_on, monkeypatch):
    """A budget that runs out mid-batch: rows already delivered stay sent, the rest wait."""
    await _open_window(ledger, datetime.now(UTC) - timedelta(days=1))
    for _ in range(3):
        await _due_charge(ledger, tenant)
    clock = {"now": 0.0}
    monkeypatch.setattr(
        appointment_billing_cron, "time", SimpleNamespace(monotonic=lambda: clock["now"])
    )
    monkeypatch.setattr(appointment_billing_cron, "REPORT_BUDGET", timedelta(seconds=240))

    async def _deliver(**kwargs) -> UsageDelivery:
        clock["now"] += 150.0  # each call "takes" 150 s: the second one ends past the budget
        return OK

    monkeypatch.setattr(appointment_billing_cron, "deliver_usage_event", _deliver)

    counts = await report_appointment_charges({})

    assert counts == {"claimed": 3, "sent": 2, "retry": 0, "lost": 0, "deferred": 1}


# R1 terminal exceptions, at the cron level ---------------------------------------------------


async def test_brain_api_409_ends_the_row_sent_with_http_409(
    ledger, tenant, billing_on, monkeypatch
):
    await _open_window(ledger, datetime.now(UTC) - timedelta(days=1))
    appt, charge = await _due_charge(ledger, tenant)
    seen: list[httpx.Request] = []

    def _brain_api(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(409, json={"detail": "duplicate"})

    _install_brain_api(monkeypatch, _brain_api)

    counts = await report_appointment_charges({})

    assert counts == {"claimed": 1, "sent": 1, "retry": 0, "lost": 0, "deferred": 0}
    assert len(seen) == 1
    row = await _reload(ledger, charge.id)
    assert (row.status, row.last_error, row.attempts) == (STATUS_SENT, "http_409", 0)
    assert row.event_id == charge_event_id(appt.id)
    assert row.sent_at is not None


async def test_row_older_than_35_days_is_voided_expired_and_nothing_is_posted(
    ledger, tenant, billing_on, monkeypatch
):
    await _open_window(ledger, datetime.now(UTC) - timedelta(days=90))
    _, charge = await _due_charge(ledger, tenant, started_ago=timedelta(days=36))
    seen: list[httpx.Request] = []

    def _brain_api(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"recorded": True})

    _install_brain_api(monkeypatch, _brain_api)

    counts = await report_appointment_charges({})

    assert counts == {"claimed": 0, "sent": 0, "retry": 0, "lost": 0, "deferred": 0}
    assert seen == []
    row = await _reload(ledger, charge.id)
    assert (row.status, row.void_reason, row.last_error) == (STATUS_VOID, VOID_EXPIRED, "expired")
    assert _utc(row.voided_at) is not None


# Registration --------------------------------------------------------------------------------


def test_cron_is_registered_on_its_minutes():
    assert APPOINTMENT_BILLING_MINUTES == {9, 19, 29, 39, 49, 59}
    assert type(APPOINTMENT_BILLING_MINUTES) is set  # arq rejects a frozenset
    registered = [
        job for job in WorkerSettings.cron_jobs if job.coroutine is report_appointment_charges
    ]
    assert len(registered) == 1
    assert registered[0].minute == APPOINTMENT_BILLING_MINUTES
    assert WorkerSettings.cron_jobs[-1] is registered[0]
