"""services/appointment_charges.py::decide (TASK-115 Plano 3, Task 6).

Pure decision rule over plain rows (`SimpleNamespace` stand-ins): first match wins.
  1. event_id frozen (an attempt was made)        -> REPORT
  2. appointment deleted                          -> VOID deleted
  3. no start / start in the future               -> WAIT
  4. excluded (QA) tenant                         -> VOID excluded_tenant
  5. block                                        -> VOID block
  6. cancelled                                    -> VOID cancelled
  7. started before billing was enabled           -> VOID billing_disabled
  8. otherwise                                    -> REPORT
Controller ruling R1: where the outcome would be REPORT (rules 1 and 8), an occurred_at older
than Stripe's past window (35 days) is VOID expired instead.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from secretaria.models import AppointmentStatus
from secretaria.services.agenda import BLOCK_APPOINTMENT_TYPE
from secretaria.services.appointment_charges import (
    ACTION_REPORT,
    ACTION_VOID,
    ACTION_WAIT,
    STRIPE_PAST_WINDOW,
    VOID_BILLING_DISABLED,
    VOID_BLOCK,
    VOID_CANCELLED,
    VOID_DELETED,
    VOID_EXCLUDED,
    VOID_EXPIRED,
    ChargeDecision,
    decide,
)

NOW = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)
WINDOW_START = NOW - timedelta(days=30)
TENANT_ID = uuid4()

REPORT = ChargeDecision(ACTION_REPORT)
WAIT = ChargeDecision(ACTION_WAIT)


def _charge(**fields) -> SimpleNamespace:
    values = {"tenant_id": TENANT_ID, "event_id": None, "occurred_at": None}
    values.update(fields)
    return SimpleNamespace(**values)


def _frozen(occurred_at: datetime = NOW - timedelta(hours=1)) -> SimpleNamespace:
    return _charge(event_id=f"appt:{uuid4()}", occurred_at=occurred_at)


def _appt(**fields) -> SimpleNamespace:
    values = {
        "id": uuid4(),
        "start_at": NOW - timedelta(hours=1),
        "status": AppointmentStatus.SCHEDULED,
        "appointment_type": "Consulta",
        "patient_id": uuid4(),
    }
    values.update(fields)
    return SimpleNamespace(**values)


def _decide(charge, appointment, *, excluded=frozenset(), window_start=WINDOW_START):
    return decide(
        charge, appointment, now=NOW, window_start=window_start, excluded_tenants=excluded
    )


def test_decision_defaults_to_no_reason():
    assert ChargeDecision(ACTION_WAIT).reason is None
    assert {ACTION_WAIT, ACTION_REPORT, ACTION_VOID} == {"wait", "report", "void"}
    assert VOID_EXPIRED == "expired"
    assert timedelta(days=35) == STRIPE_PAST_WINDOW


# Rule 1 -------------------------------------------------------------------------------------


def test_rule1_frozen_row_is_reported_even_without_its_appointment():
    assert _decide(_frozen(), None) == REPORT


def test_frozen_row_is_reported_even_if_cancelled_later():
    """Review Focus 1: after a first attempt brain-api may already hold the event."""
    cancelled = _appt(status=AppointmentStatus.CANCELLED)
    assert _decide(_frozen(), cancelled) == REPORT


def test_rule1_frozen_row_beats_every_other_rule():
    future = _appt(start_at=NOW + timedelta(days=3))
    block = _appt(appointment_type=BLOCK_APPOINTMENT_TYPE)
    early = _appt(start_at=WINDOW_START - timedelta(days=1))
    assert _decide(_frozen(), future) == REPORT
    assert _decide(_frozen(), block) == REPORT
    assert _decide(_frozen(), early) == REPORT
    assert _decide(_frozen(), _appt(), excluded=frozenset({TENANT_ID})) == REPORT


# Rule 2 -------------------------------------------------------------------------------------


def test_rule2_deleted_appointment_is_voided():
    assert _decide(_charge(), None) == ChargeDecision(ACTION_VOID, VOID_DELETED)


# Rule 3 -------------------------------------------------------------------------------------


def test_rule3_no_start_waits():
    assert _decide(_charge(), _appt(start_at=None)) == WAIT


def test_rule3_future_start_waits_even_when_it_would_be_voided_later():
    future = NOW + timedelta(minutes=1)
    assert _decide(_charge(), _appt(start_at=future)) == WAIT
    cancelled_future = _appt(start_at=future, status=AppointmentStatus.CANCELLED)
    assert _decide(_charge(), cancelled_future) == WAIT


def test_rescheduled_into_the_future_waits():
    """Review Focus 2: staff moved the booking past now - nothing is reported at the old date."""
    moved = _appt(start_at=NOW + timedelta(days=2), status=AppointmentStatus.RESCHEDULED)
    assert _decide(_charge(), moved) == WAIT


def test_rule3_start_exactly_now_is_due():
    assert _decide(_charge(), _appt(start_at=NOW)) == REPORT


# Rules 4-7 ----------------------------------------------------------------------------------


def test_rule4_excluded_tenant_is_voided():
    decision = _decide(_charge(), _appt(), excluded=frozenset({TENANT_ID}))
    assert decision == ChargeDecision(ACTION_VOID, VOID_EXCLUDED)


def test_rule4_other_excluded_tenants_do_not_matter():
    assert _decide(_charge(), _appt(), excluded=frozenset({uuid4()})) == REPORT


def test_rule5_block_is_voided():
    block = _appt(appointment_type=BLOCK_APPOINTMENT_TYPE, patient_id=None)
    assert _decide(_charge(), block) == ChargeDecision(ACTION_VOID, VOID_BLOCK)


def test_rule6_cancelled_is_voided():
    cancelled = _appt(status=AppointmentStatus.CANCELLED)
    assert _decide(_charge(), cancelled) == ChargeDecision(ACTION_VOID, VOID_CANCELLED)


def test_rule6_cancelled_as_a_plain_string_is_voided():
    cancelled = _appt(status="cancelled")
    assert _decide(_charge(), cancelled) == ChargeDecision(ACTION_VOID, VOID_CANCELLED)


def test_rule7_started_before_the_billing_window_is_voided():
    early = _appt(start_at=WINDOW_START - timedelta(seconds=1))
    assert _decide(_charge(), early) == ChargeDecision(ACTION_VOID, VOID_BILLING_DISABLED)


def test_rule7_start_exactly_at_the_window_is_reported():
    assert _decide(_charge(), _appt(start_at=WINDOW_START)) == REPORT


# Rule 8 -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status",
    [
        AppointmentStatus.SCHEDULED,
        AppointmentStatus.CONFIRMED,
        AppointmentStatus.RESCHEDULED,
        AppointmentStatus.ATTENDED,
        AppointmentStatus.NO_SHOW,
    ],
)
def test_rule8_every_live_or_finished_status_is_reported(status):
    assert _decide(_charge(), _appt(status=status)) == REPORT


def test_erased_patient_is_still_reported():
    """Review Focus 3: LGPD erasure nulls patient_id; a missing patient is not a block."""
    erased = _appt(patient_id=None, status=AppointmentStatus.SCHEDULED)
    assert _decide(_charge(), erased) == REPORT


def test_naive_sqlite_datetimes_are_read_as_utc():
    naive_past = (NOW - timedelta(hours=1)).replace(tzinfo=None)
    naive_future = (NOW + timedelta(hours=1)).replace(tzinfo=None)
    assert _decide(_charge(), _appt(start_at=naive_past)) == REPORT
    assert _decide(_charge(), _appt(start_at=naive_future)) == WAIT
    naive_window = WINDOW_START.replace(tzinfo=None)
    assert _decide(_charge(), _appt(), window_start=naive_window) == REPORT


# R1: expiry (Stripe accepts at most ~35 days back) -----------------------------------------


def test_frozen_row_past_the_stripe_window_is_expired():
    stale = _frozen(occurred_at=NOW - STRIPE_PAST_WINDOW - timedelta(seconds=1))
    assert _decide(stale, _appt()) == ChargeDecision(ACTION_VOID, VOID_EXPIRED)
    assert _decide(stale, None) == ChargeDecision(ACTION_VOID, VOID_EXPIRED)


def test_frozen_row_uses_its_frozen_date_not_the_appointment_start():
    # The appointment was moved after the first attempt; the FROZEN date decides expiry.
    stale = _frozen(occurred_at=NOW - timedelta(days=40))
    assert _decide(stale, _appt(start_at=NOW - timedelta(days=1))) == ChargeDecision(
        ACTION_VOID, VOID_EXPIRED
    )
    fresh = _frozen(occurred_at=NOW - timedelta(days=1))
    assert _decide(fresh, _appt(start_at=NOW - timedelta(days=40))) == REPORT


def test_standing_row_past_the_stripe_window_is_expired():
    old_start = NOW - timedelta(days=36)
    decision = _decide(_charge(), _appt(start_at=old_start), window_start=NOW - timedelta(days=90))
    assert decision == ChargeDecision(ACTION_VOID, VOID_EXPIRED)


def test_exactly_35_days_old_is_still_reported():
    on_the_edge = NOW - STRIPE_PAST_WINDOW
    assert _decide(_frozen(occurred_at=on_the_edge), None) == REPORT
    window = NOW - timedelta(days=90)
    assert _decide(_charge(), _appt(start_at=on_the_edge), window_start=window) == REPORT


def test_other_void_reasons_win_over_expiry():
    old = NOW - timedelta(days=40)
    window = NOW - timedelta(days=90)
    cancelled = _appt(start_at=old, status=AppointmentStatus.CANCELLED)
    assert _decide(_charge(), cancelled, window_start=window).reason == VOID_CANCELLED
    block = _appt(start_at=old, appointment_type=BLOCK_APPOINTMENT_TYPE)
    assert _decide(_charge(), block, window_start=window).reason == VOID_BLOCK
    excluded = frozenset({TENANT_ID})
    assert (
        _decide(_charge(), _appt(start_at=old), excluded=excluded, window_start=window).reason
        == VOID_EXCLUDED
    )
    assert _decide(_charge(), _appt(start_at=old)).reason == VOID_BILLING_DISABLED
    assert _decide(_charge(), None).reason == VOID_DELETED


def test_frozen_row_without_its_date_falls_back_to_the_appointment_start():
    """Defensive: `event_id` and `occurred_at` are frozen together, but a row missing the date
    is judged by the appointment start (and still reported when nothing says otherwise)."""
    no_date = _charge(event_id=f"appt:{uuid4()}", occurred_at=None)
    old_appt = _appt(start_at=NOW - timedelta(days=40))
    assert _decide(no_date, old_appt) == ChargeDecision(ACTION_VOID, VOID_EXPIRED)
    assert _decide(no_date, _appt()) == REPORT
    assert _decide(no_date, None) == REPORT
