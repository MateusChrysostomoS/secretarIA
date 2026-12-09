# ruff: noqa: F811
"""services/appointment_charges.py claim + finish (TASK-115 Plano 3, Task 6).

The reporting half of the billing ledger: `claim_due_charges` (one short transaction: decide,
void, freeze `event_id`/`occurred_at`, lease) and `finish_delivery` (a second short transaction,
a conditional UPDATE guarded by the claim token). The HTTP call happens between the two, with
no session open. In-memory SQLite: `core_database.async_session_factory` is patched to the test
engine, as the worker tests do.
"""

import contextlib
import dataclasses
import json
from datetime import datetime, timedelta
from uuid import UUID

import httpx
import pytest
from sqlalchemy import delete, update
from sqlalchemy.dialects import postgresql

from secretaria.core import database as core_database
from secretaria.models import (
    Appointment,
    AppointmentBillingState,
    AppointmentCharge,
    AppointmentStatus,
)
from secretaria.services import appointment_charges, usage_events
from secretaria.services.agenda import BLOCK_APPOINTMENT_TYPE
from secretaria.services.appointment_charges import (
    CLAIM_LEASE,
    FEATURE_BOOKED_APPOINTMENTS,
    SOURCE_FLOW,
    STATUS_PENDING,
    STATUS_SENT,
    STATUS_VOID,
    VOID_BILLING_DISABLED,
    VOID_BLOCK,
    VOID_CANCELLED,
    VOID_DELETED,
    VOID_EXCLUDED,
    VOID_EXPIRED,
    ClaimedCharge,
    backoff,
    billing_window_start,
    charge_event_id,
    claim_due_charges,
    finish_delivery,
)
from secretaria.services.patient_context import as_utc
from secretaria.services.usage_events import UsageDelivery, deliver_usage_event
from tests._reminder_fixtures import NOW, db, make_appointment, other_tenant, tenant  # noqa: F401

T0 = NOW
NO_EXCLUSIONS: frozenset[UUID] = frozenset()
OK = UsageDelivery(ok=True, error_code=None)
# What a ledger log line may carry: ids, enums, counts and codes - never names or bodies.
LOG_KEYS = {
    "event",
    "log_level",
    "args",
    "charge_id",
    "tenant_id",
    "appointment_id",
    "event_id",
    "attempts",
    "error_code",
    "reason",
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
    monkeypatch.setattr(appointment_charges, "logger", recorder)
    return recorder


def _assert_ids_only(logs: _Recorder) -> None:
    for call in logs.calls:
        assert set(call) <= LOG_KEYS, call
        assert call["args"] == ()


def _install_brain_api(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    settings = usage_events.get_settings()
    monkeypatch.setattr(settings, "BRAIN_API_BASE_URL", "https://brain-api.test", raising=False)
    monkeypatch.setattr(settings, "INTERNAL_API_KEY", "internal-key", raising=False)
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(usage_events.httpx, "AsyncClient", _factory)


async def _deliver(claimed: ClaimedCharge) -> UsageDelivery:
    return await deliver_usage_event(
        tenant_id=str(claimed.tenant_id),
        feature=FEATURE_BOOKED_APPOINTMENTS,
        amount=1,
        event_id=claimed.event_id,
        occurred_at=claimed.occurred_at,
    )


async def _open_window(db, since: datetime) -> None:
    async with db() as s:
        s.add(AppointmentBillingState(id=1, enabled_since=since))
        await s.commit()


async def _enabled_since(db) -> datetime | None:
    async with db() as s:
        state = await s.get(AppointmentBillingState, 1)
        if state is None or state.enabled_since is None:
            return None
        return as_utc(state.enabled_since)


async def _charge_for(db, appt: Appointment, **fields) -> AppointmentCharge:
    async with db() as s:
        values = {"source": SOURCE_FLOW, "status": STATUS_PENDING, "attempts": 0, **fields}
        row = AppointmentCharge(tenant_id=appt.tenant_id, appointment_id=appt.id, **values)
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row


async def _reload(db, charge_id: UUID) -> AppointmentCharge:
    async with db() as s:
        return await s.get(AppointmentCharge, charge_id)


async def _set_appointment(db, appointment_id: UUID, **values) -> None:
    async with db() as s:
        await s.execute(
            update(Appointment).where(Appointment.id == appointment_id).values(**values)
        )
        await s.commit()


def _utc(value: datetime | None) -> datetime | None:
    return None if value is None else as_utc(value)


async def _claim(now: datetime, *, enabled: bool = True, excluded=NO_EXCLUSIONS, limit: int = 200):
    return await claim_due_charges(now=now, enabled=enabled, excluded_tenants=excluded, limit=limit)


# Billing window ------------------------------------------------------------------------------


async def test_billing_window_start_creates_the_row_and_keeps_the_first_enabled_tick(ledger):
    async with ledger() as s:
        assert await billing_window_start(s, enabled=True, now=T0) == T0
        await s.commit()
    async with ledger() as s:
        assert await billing_window_start(s, enabled=True, now=T0 + timedelta(hours=1)) == T0
        await s.commit()
    async with ledger() as s:
        assert await billing_window_start(s, enabled=False, now=T0 + timedelta(hours=2)) is None
        await s.commit()
    assert await _enabled_since(ledger) is None
    async with ledger() as s:
        reopened = T0 + timedelta(hours=3)
        assert await billing_window_start(s, enabled=True, now=reopened) == reopened
        await s.commit()
    assert await _enabled_since(ledger) == reopened


async def test_disabled_claims_nothing_and_clears_window(ledger, tenant):
    await _open_window(ledger, T0 - timedelta(days=1))
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    charge = await _charge_for(ledger, appt)

    assert await _claim(T0, enabled=False) == []

    assert await _enabled_since(ledger) is None
    row = await _reload(ledger, charge.id)
    assert (row.status, row.event_id, row.claim_token, row.void_reason) == (
        STATUS_PENDING,
        None,
        None,
        None,
    )


async def test_rows_due_while_disabled_are_voided_after_enabling(ledger, tenant):
    assert await _claim(T0, enabled=False) == []
    during_off = await make_appointment(ledger, tenant, start_at=T0 + timedelta(hours=1))
    after_on = await make_appointment(ledger, tenant, start_at=T0 + timedelta(hours=3))
    charge_off = await _charge_for(ledger, during_off)
    charge_on = await _charge_for(ledger, after_on)

    enabled_at = T0 + timedelta(hours=2)
    assert await _claim(enabled_at) == []

    assert await _enabled_since(ledger) == enabled_at
    off = await _reload(ledger, charge_off.id)
    assert (off.status, off.void_reason, _utc(off.voided_at)) == (
        STATUS_VOID,
        VOID_BILLING_DISABLED,
        enabled_at,
    )
    assert off.event_id is None
    assert (await _reload(ledger, charge_on.id)).status == STATUS_PENDING

    claimed = await _claim(T0 + timedelta(hours=4))
    assert [c.charge_id for c in claimed] == [charge_on.id]
    assert await _enabled_since(ledger) == enabled_at


# Claim ---------------------------------------------------------------------------------------


async def test_claim_freezes_event_id_and_occurred_at(ledger, tenant):
    await _open_window(ledger, T0 - timedelta(days=1))
    start = T0 - timedelta(hours=1)
    appt = await make_appointment(ledger, tenant, start_at=start)
    charge = await _charge_for(ledger, appt)

    claimed = await _claim(T0)

    assert len(claimed) == 1
    claim = claimed[0]
    assert claim == ClaimedCharge(
        charge_id=charge.id,
        claim_token=claim.claim_token,
        tenant_id=tenant.id,
        event_id=f"appt:{appt.id}",
        occurred_at=start,
    )
    assert isinstance(claim.claim_token, UUID)
    assert claim.occurred_at.utcoffset() == timedelta(0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        claim.event_id = "other"  # type: ignore[misc]

    row = await _reload(ledger, charge.id)
    assert row.event_id == charge_event_id(appt.id)
    assert _utc(row.occurred_at) == start
    assert row.claim_token == claim.claim_token
    assert _utc(row.claimed_until) == T0 + CLAIM_LEASE
    assert CLAIM_LEASE == timedelta(minutes=10)
    assert (row.status, row.attempts, row.sent_at) == (STATUS_PENDING, 0, None)


async def test_erased_patient_is_claimed(ledger, tenant):
    """Review Focus 3 at the claim level: a real consultation with no patient is reported."""
    await _open_window(ledger, T0 - timedelta(days=1))
    appt = await make_appointment(
        ledger, tenant, start_at=T0 - timedelta(hours=1), with_patient=False
    )
    charge = await _charge_for(ledger, appt)

    assert [c.charge_id for c in await _claim(T0)] == [charge.id]


async def test_two_overlapping_ticks_claim_a_row_once(ledger, tenant):
    await _open_window(ledger, T0 - timedelta(days=1))
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    charge = await _charge_for(ledger, appt)

    first = await _claim(T0)
    assert [c.charge_id for c in first] == [charge.id]
    assert await _claim(T0) == []
    assert await _claim(T0 + CLAIM_LEASE) == []

    assert (await _reload(ledger, charge.id)).claim_token == first[0].claim_token


async def test_expired_lease_is_reclaimed_and_old_finish_is_lost(ledger, tenant, logs):
    await _open_window(ledger, T0 - timedelta(days=1))
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    charge = await _charge_for(ledger, appt)

    [old] = await _claim(T0)
    later = T0 + CLAIM_LEASE + timedelta(seconds=1)
    [new] = await _claim(later)
    assert new.claim_token != old.claim_token
    assert (new.event_id, new.occurred_at) == (old.event_id, old.occurred_at)

    def _state(row: AppointmentCharge) -> tuple:
        return (
            row.status,
            row.attempts,
            row.last_error,
            row.sent_at,
            row.next_attempt_at,
            row.claim_token,
            row.claimed_until,
        )

    before = _state(await _reload(ledger, charge.id))
    assert await finish_delivery(old, OK, now=later) == "lost"
    failed = UsageDelivery(ok=False, error_code="http_503")
    assert await finish_delivery(old, failed, now=later) == "lost"
    assert _state(await _reload(ledger, charge.id)) == before
    assert before[5] == new.claim_token
    assert len(logs.of("appointment_charge_lost")) == 2

    assert await finish_delivery(new, OK, now=later) == "sent"
    _assert_ids_only(logs)


async def test_success_marks_sent_and_clears_claim(ledger, tenant, logs):
    await _open_window(ledger, T0 - timedelta(days=1))
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    charge = await _charge_for(ledger, appt)
    [claim] = await _claim(T0)
    done_at = T0 + timedelta(seconds=2)

    assert await finish_delivery(claim, OK, now=done_at) == "sent"

    row = await _reload(ledger, charge.id)
    assert (row.status, _utc(row.sent_at), row.claim_token, row.claimed_until) == (
        STATUS_SENT,
        done_at,
        None,
        None,
    )
    assert (row.attempts, row.last_error) == (0, None)
    assert await _claim(done_at + CLAIM_LEASE + timedelta(minutes=1)) == []
    [sent] = logs.of("appointment_charge_sent")
    assert sent["log_level"] == "info"
    assert (sent["charge_id"], sent["tenant_id"], sent["event_id"], sent["error_code"]) == (
        charge.id,
        tenant.id,
        charge_event_id(appt.id),
        None,
    )
    _assert_ids_only(logs)


async def test_http_409_counts_as_delivered(ledger, tenant, logs):
    """R1: brain-api already holds this event_id - the row is sent, not retried."""
    await _open_window(ledger, T0 - timedelta(days=1))
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    charge = await _charge_for(ledger, appt)
    [claim] = await _claim(T0)

    conflict = UsageDelivery(ok=False, error_code="http_409")
    assert await finish_delivery(claim, conflict, now=T0) == "sent"

    row = await _reload(ledger, charge.id)
    assert (row.status, row.last_error, _utc(row.sent_at)) == (STATUS_SENT, "http_409", T0)
    assert (row.claim_token, row.claimed_until, row.next_attempt_at) == (None, None, None)
    assert row.attempts == 0
    [sent] = logs.of("appointment_charge_sent")
    assert sent["error_code"] == "http_409"
    assert logs.of("appointment_charge_retry") == []


async def test_failure_backs_off_and_retries_with_same_values(ledger, tenant, monkeypatch, logs):
    """Review Focus 5: brain-api not upgraded yet (422) - backoff, identical frozen pair."""
    bodies: list[dict] = []

    def _old_brain_api(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(422, json={"detail": "unknown feature"})

    _install_brain_api(monkeypatch, _old_brain_api)
    await _open_window(ledger, T0 - timedelta(days=1))
    start = T0 - timedelta(hours=1)
    appt = await make_appointment(ledger, tenant, start_at=start)
    charge = await _charge_for(ledger, appt)

    [first] = await _claim(T0)
    delivery = await _deliver(first)
    assert delivery == UsageDelivery(ok=False, error_code="http_422")
    assert await finish_delivery(first, delivery, now=T0) == "retry"

    row = await _reload(ledger, charge.id)
    assert (row.status, row.attempts, row.last_error) == (STATUS_PENDING, 1, "http_422")
    assert _utc(row.next_attempt_at) == T0 + timedelta(minutes=5)
    assert (row.claim_token, row.claimed_until) == (None, None)

    # Staff reschedules after the first attempt: the frozen pair does not move.
    await _set_appointment(
        ledger,
        appt.id,
        start_at=T0 + timedelta(days=2),
        status=AppointmentStatus.RESCHEDULED,
    )
    assert await _claim(T0 + timedelta(minutes=4)) == []

    second_at = T0 + timedelta(minutes=5)
    [second] = await _claim(second_at)
    assert (second.event_id, second.occurred_at) == (first.event_id, first.occurred_at)
    assert await finish_delivery(second, await _deliver(second), now=second_at) == "retry"

    row = await _reload(ledger, charge.id)
    assert row.attempts == 2
    assert _utc(row.next_attempt_at) == second_at + timedelta(minutes=10)
    assert len(bodies) == 2
    assert bodies[0] == bodies[1]
    assert bodies[0]["event_id"] == charge_event_id(appt.id)
    assert bodies[0]["occurred_at"] == start.isoformat()
    retries = logs.of("appointment_charge_retry")
    assert [(r["attempts"], r["error_code"]) for r in retries] == [(1, "http_422"), (2, "http_422")]
    _assert_ids_only(logs)


async def test_retry_is_logged_as_error_from_the_tenth_attempt(ledger, tenant, logs):
    await _open_window(ledger, T0 - timedelta(days=1))
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    await _charge_for(ledger, appt, attempts=8)
    failed = UsageDelivery(ok=False, error_code="http_503")

    [claim] = await _claim(T0)
    assert await finish_delivery(claim, failed, now=T0) == "retry"
    again_at = T0 + backoff(9)
    [claim] = await _claim(again_at)
    assert await finish_delivery(claim, failed, now=again_at) == "retry"

    retries = logs.of("appointment_charge_retry")
    assert [(r["attempts"], r["log_level"]) for r in retries] == [(9, "warning"), (10, "error")]


def test_backoff_doubles_from_five_minutes_and_caps_at_six_hours():
    minutes = [int(backoff(n).total_seconds() // 60) for n in range(1, 10)]
    assert minutes == [5, 10, 20, 40, 80, 160, 320, 360, 360]
    assert backoff(1000) == timedelta(hours=6)


# Decision outcomes at the claim level --------------------------------------------------------


async def test_cancelled_before_first_attempt_is_voided(ledger, tenant):
    """Review Focus 1: staff cancels after the start time, before the cron's first tick."""
    await _open_window(ledger, T0 - timedelta(days=1))
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    charge = await _charge_for(ledger, appt)
    await _set_appointment(ledger, appt.id, status=AppointmentStatus.CANCELLED)

    assert await _claim(T0) == []

    row = await _reload(ledger, charge.id)
    assert (row.status, row.void_reason, _utc(row.voided_at)) == (STATUS_VOID, VOID_CANCELLED, T0)
    assert (row.event_id, row.claim_token) == (None, None)


async def test_cancelled_after_the_first_attempt_is_still_reported(ledger, tenant):
    """Review Focus 1: after a first attempt brain-api may already hold the event."""
    await _open_window(ledger, T0 - timedelta(days=1))
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    charge = await _charge_for(ledger, appt)
    [first] = await _claim(T0)
    timeout = UsageDelivery(ok=False, error_code="network")
    assert await finish_delivery(first, timeout, now=T0) == "retry"

    await _set_appointment(ledger, appt.id, status=AppointmentStatus.CANCELLED)

    [again] = await _claim(T0 + timedelta(minutes=5))
    assert (again.charge_id, again.event_id) == (charge.id, first.event_id)


async def test_reschedule_reports_once_at_the_new_date(ledger, tenant):
    """Review Focus 2: nothing at the old date, one report at the new one."""
    await _open_window(ledger, T0 - timedelta(days=1))
    old_start = T0 + timedelta(hours=1)
    appt = await make_appointment(ledger, tenant, start_at=old_start)
    charge = await _charge_for(ledger, appt)
    new_start = T0 + timedelta(days=1)
    await _set_appointment(
        ledger, appt.id, start_at=new_start, status=AppointmentStatus.RESCHEDULED
    )

    assert await _claim(old_start + timedelta(minutes=1)) == []
    row = await _reload(ledger, charge.id)
    assert (row.status, row.event_id, row.occurred_at) == (STATUS_PENDING, None, None)

    reported_at = new_start + timedelta(minutes=1)
    [claim] = await _claim(reported_at)
    assert (claim.event_id, claim.occurred_at) == (charge_event_id(appt.id), new_start)
    assert await finish_delivery(claim, OK, now=reported_at) == "sent"

    assert await _claim(reported_at + CLAIM_LEASE + timedelta(minutes=1)) == []
    row = await _reload(ledger, charge.id)
    assert (row.status, _utc(row.sent_at)) == (STATUS_SENT, reported_at)


async def test_excluded_tenant_and_block_and_deleted_are_voided(ledger, tenant, other_tenant, logs):
    await _open_window(ledger, T0 - timedelta(days=1))
    start = T0 - timedelta(hours=1)
    qa_clinic = await make_appointment(ledger, other_tenant, start_at=start)
    charge_qa = await _charge_for(ledger, qa_clinic)
    block = await make_appointment(ledger, tenant, start_at=start, with_patient=False)
    await _set_appointment(ledger, block.id, appointment_type=BLOCK_APPOINTMENT_TYPE)
    charge_block = await _charge_for(ledger, block)
    gone = await make_appointment(ledger, tenant, start_at=start)
    charge_gone = await _charge_for(ledger, gone)
    async with ledger() as s:
        await s.execute(delete(Appointment).where(Appointment.id == gone.id))
        # What ON DELETE SET NULL does on Postgres (SQLite here does not enforce the FK).
        await s.execute(
            update(AppointmentCharge)
            .where(AppointmentCharge.id == charge_gone.id)
            .values(appointment_id=None)
        )
        await s.commit()
    kept = await make_appointment(ledger, tenant, start_at=start)
    charge_kept = await _charge_for(ledger, kept)

    claimed = await _claim(T0, excluded=frozenset({other_tenant.id}))

    assert [c.charge_id for c in claimed] == [charge_kept.id]
    for charge_id, reason in [
        (charge_qa.id, VOID_EXCLUDED),
        (charge_block.id, VOID_BLOCK),
        (charge_gone.id, VOID_DELETED),
    ]:
        row = await _reload(ledger, charge_id)
        assert (row.status, row.void_reason, _utc(row.voided_at)) == (STATUS_VOID, reason, T0)
        assert (row.event_id, row.claim_token) == (None, None)
    voided = logs.of("appointment_charge_voided")
    assert sorted(v["reason"] for v in voided) == sorted([VOID_EXCLUDED, VOID_BLOCK, VOID_DELETED])
    _assert_ids_only(logs)


async def test_bad_exclusion_setting_claims_nothing(ledger, tenant):
    """`excluded_tenants is None` = the env list did not parse: fail closed for this tick."""
    since = T0 - timedelta(days=1)
    await _open_window(ledger, since)
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    charge = await _charge_for(ledger, appt)

    assert await _claim(T0, excluded=None) == []

    row = await _reload(ledger, charge.id)
    assert (row.status, row.event_id, row.claim_token, row.void_reason) == (
        STATUS_PENDING,
        None,
        None,
        None,
    )
    # Billing itself is still on: the window is kept, so nothing is lost once it is fixed.
    assert await _enabled_since(ledger) == since


async def test_row_past_the_stripe_window_is_expired_with_an_error_log(ledger, tenant, logs):
    """R1: Stripe accepts at most ~35 days back - void + last_error "expired", ERROR log."""
    await _open_window(ledger, T0 - timedelta(days=90))
    standing_appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(days=36))
    standing = await _charge_for(ledger, standing_appt)
    frozen_appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(days=1))
    frozen = await _charge_for(
        ledger,
        frozen_appt,
        event_id=charge_event_id(frozen_appt.id),
        occurred_at=T0 - timedelta(days=40),
        attempts=7,
        last_error="http_503",
        next_attempt_at=T0 - timedelta(minutes=1),
    )

    assert await _claim(T0) == []

    for charge_id in (standing.id, frozen.id):
        row = await _reload(ledger, charge_id)
        assert (row.status, row.void_reason, row.last_error, _utc(row.voided_at)) == (
            STATUS_VOID,
            VOID_EXPIRED,
            "expired",
            T0,
        )
        assert row.claim_token is None
    expired = logs.of("appointment_charge_expired")
    assert sorted(e["charge_id"] for e in expired) == sorted([standing.id, frozen.id])
    assert {e["log_level"] for e in expired} == {"error"}
    _assert_ids_only(logs)


async def test_corrupt_frozen_row_is_skipped_without_blocking_the_tick(ledger, tenant, logs):
    """An event id without its date (never written by the code) is left alone and logged at
    ERROR; it never guesses a date and never aborts the tick for the other rows."""
    await _open_window(ledger, T0 - timedelta(days=1))
    orphan = await _charge_for(
        ledger, await make_appointment(ledger, tenant, start_at=T0), event_id="appt:x"
    )
    async with ledger() as s:
        await s.execute(
            update(AppointmentCharge)
            .where(AppointmentCharge.id == orphan.id)
            .values(appointment_id=None)
        )
        await s.commit()
    appt = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    healthy = await _charge_for(ledger, appt)

    claimed = await _claim(T0)

    assert [c.charge_id for c in claimed] == [healthy.id]
    row = await _reload(ledger, orphan.id)
    assert (row.status, row.claim_token, row.occurred_at) == (STATUS_PENDING, None, None)
    [corrupt] = logs.of("appointment_charge_unreportable")
    assert (corrupt["charge_id"], corrupt["log_level"]) == (orphan.id, "error")
    _assert_ids_only(logs)


async def test_future_rows_do_not_starve_due_ones(ledger, tenant):
    """Rows that can only WAIT are not selected, so they never fill the batch."""
    await _open_window(ledger, T0 - timedelta(days=1))
    future = await make_appointment(ledger, tenant, start_at=T0 + timedelta(days=7))
    await _charge_for(ledger, future, created_at=T0 - timedelta(days=2))
    due = await make_appointment(ledger, tenant, start_at=T0 - timedelta(hours=1))
    charge_due = await _charge_for(ledger, due, created_at=T0 - timedelta(days=1))

    claimed = await _claim(T0, limit=1)

    assert [c.charge_id for c in claimed] == [charge_due.id]


# Concurrency / transaction shape -------------------------------------------------------------


def test_claim_query_locks_only_the_charge_rows_and_skips_locked_ones():
    """Postgres-only behaviour SQLite cannot exercise: FOR UPDATE OF the non-nullable side."""
    query = appointment_charges._due_charges_query(now=T0, limit=200)
    sql = str(query.compile(dialect=postgresql.dialect()))
    assert "LEFT OUTER JOIN appointments" in sql
    assert sql.rstrip().endswith("FOR UPDATE OF appointment_charges SKIP LOCKED")


async def test_no_session_is_open_while_delivering(db, tenant, monkeypatch):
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
    open_during_http: list[int] = []

    def _brain_api(request: httpx.Request) -> httpx.Response:
        open_during_http.append(sessions["open"])
        return httpx.Response(200, json={"recorded": True})

    _install_brain_api(monkeypatch, _brain_api)
    await _open_window(db, T0 - timedelta(days=1))
    appt = await make_appointment(db, tenant, start_at=T0 - timedelta(hours=1))
    await _charge_for(db, appt)

    claimed = await _claim(T0)
    assert sessions == {"open": 0, "opened": 1}
    for claim in claimed:
        assert await finish_delivery(claim, await _deliver(claim), now=T0) == "sent"

    assert open_during_http == [0]
    assert sessions == {"open": 0, "opened": 2}
