"""Per-appointment billing ledger: write side (TASK-115 Plano 3).

The bot's booking paths call these inside THEIR transaction; nothing here commits. One
`AppointmentCharge` row per appointment booked by the secretary (see
`models/appointment_charge.py`); a worker cron reports pending rows to brain-api.

A row may only be re-pointed or voided while it is untouched: `pending` and `event_id IS
NULL` (the cron freezes `event_id` on the first attempt, after which brain-api may already
hold the event, so the row is no longer ours to change).

Read side (the cron, Task 6): `claim_due_charges` (one short transaction: decide, void,
freeze, lease) -> `usage_events.deliver_usage_event` (HTTP, no session open) ->
`finish_delivery` (a second short transaction guarded by the claim token). No transaction is
ever held across the HTTP call; two workers or overlapping ticks never report a row twice
inside its lease, and every retry sends the identical frozen `event_id` / `occurred_at`.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import Select, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core import database as core_database
from secretaria.core.logging import get_logger
from secretaria.models.appointment import Appointment, AppointmentStatus
from secretaria.models.appointment_charge import (
    CHARGE_SOURCE_AGENT,
    CHARGE_SOURCE_CODE_GATE,
    CHARGE_SOURCE_FLOW,
    CHARGE_SOURCE_PIX_BEFORE,
    CHARGE_SOURCES,
    CHARGE_STATUS_PENDING,
    CHARGE_STATUS_SENT,
    CHARGE_STATUS_VOID,
    AppointmentBillingState,
    AppointmentCharge,
)
from secretaria.services import agenda
from secretaria.services.patient_context import as_utc
from secretaria.services.payments.db_utils import insert_ignore
from secretaria.services.usage_events import UsageDelivery

logger = get_logger(__name__)

SOURCE_AGENT = CHARGE_SOURCE_AGENT
SOURCE_FLOW = CHARGE_SOURCE_FLOW
SOURCE_CODE_GATE = CHARGE_SOURCE_CODE_GATE
SOURCE_PIX_BEFORE = CHARGE_SOURCE_PIX_BEFORE

STATUS_PENDING = CHARGE_STATUS_PENDING
STATUS_SENT = CHARGE_STATUS_SENT
STATUS_VOID = CHARGE_STATUS_VOID

# Why a row was voided (`void_reason`).
VOID_CANCELLED = "cancelled"
VOID_REPLACED = "replaced"
VOID_BLOCK = "block"
VOID_DELETED = "deleted"
VOID_EXCLUDED = "excluded_tenant"
VOID_BILLING_DISABLED = "billing_disabled"
VOID_EXPIRED = "expired"

# The brain-api usage feature this ledger reports.
FEATURE_BOOKED_APPOINTMENTS = "booked_appointments"

# What the cron does with a due row (`decide`).
ACTION_WAIT = "wait"
ACTION_REPORT = "report"
ACTION_VOID = "void"

# How long a claim owns a row: past it, another tick may reclaim the row (same frozen pair).
CLAIM_LEASE = timedelta(minutes=10)
# Stripe accepts usage at most ~35 days back: an older row can never be billed (R1).
STRIPE_PAST_WINDOW = timedelta(days=35)
# brain-api already holds this event_id: the event IS recorded, so the row counts as sent (R1).
HTTP_CONFLICT = "http_409"
# From this attempt on, a retry is logged at ERROR level (someone should look).
RETRY_ERROR_FROM_ATTEMPT = 10
_BACKOFF_BASE = timedelta(minutes=5)
_BACKOFF_CAP = timedelta(hours=6)
# 5 min * 2**7 already exceeds the cap; bounding the exponent keeps timedelta from overflowing.
_BACKOFF_MAX_EXPONENT = 16


def charge_event_id(appointment_id: UUID) -> str:
    """The idempotency key brain-api dedupes on, frozen on the row at the first attempt."""
    return f"appt:{appointment_id}"


async def record_pending_charge(
    session: AsyncSession, appointment: Appointment, *, source: str
) -> None:
    """Write the ledger row for a secretary booking, inside the caller's transaction.

    A no-op when the appointment already has a row (a replayed turn or a retried promotion
    must never double-charge). Flushes first when the appointment has no id yet. Never commits.
    """
    if source not in CHARGE_SOURCES:
        raise ValueError(f"unknown appointment charge source: {source!r}")
    if appointment.id is None:
        await session.flush()
    existing = await session.scalar(
        select(AppointmentCharge.id).where(AppointmentCharge.appointment_id == appointment.id)
    )
    if existing is not None:
        return
    session.add(
        AppointmentCharge(
            tenant_id=appointment.tenant_id,
            appointment_id=appointment.id,
            source=source,
            status=STATUS_PENDING,
            attempts=0,
        )
    )
    await session.flush()


async def move_pending_charge(
    session: AsyncSession, *, from_appointment_id: UUID, to_appointment: Appointment
) -> bool:
    """ "Manter": re-point an untouched pending row to the replacement appointment.

    Only a `pending` row with no `event_id` of the same tenant moves; returns whether one did.
    Never commits.
    """
    if to_appointment.id is None:
        await session.flush()
    result = await session.execute(
        update(AppointmentCharge)
        .where(
            AppointmentCharge.appointment_id == from_appointment_id,
            AppointmentCharge.tenant_id == to_appointment.tenant_id,
            AppointmentCharge.status == STATUS_PENDING,
            AppointmentCharge.event_id.is_(None),
        )
        .values(appointment_id=to_appointment.id)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


async def void_pending_charge(
    session: AsyncSession, appointment_id: UUID, *, reason: str, now: datetime
) -> bool:
    """Void an untouched pending row ("Marcar outra", cancellation); returns whether one was.

    Never commits.
    """
    result = await session.execute(
        update(AppointmentCharge)
        .where(
            AppointmentCharge.appointment_id == appointment_id,
            AppointmentCharge.status == STATUS_PENDING,
            AppointmentCharge.event_id.is_(None),
        )
        .values(status=STATUS_VOID, void_reason=reason, voided_at=now)
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


# Read side: decide, claim, finish (the cron's core) -------------------------------------------


@dataclass(frozen=True)
class ChargeDecision:
    action: str
    reason: str | None = None


@dataclass(frozen=True)
class ClaimedCharge:
    """A leased row, as plain values: nothing here is bound to a session."""

    charge_id: UUID
    claim_token: UUID
    tenant_id: UUID
    event_id: str
    occurred_at: datetime  # always tz-aware UTC


def _report_unless_expired(occurred_at: datetime, *, now: datetime) -> ChargeDecision:
    if as_utc(occurred_at) < now - STRIPE_PAST_WINDOW:
        return ChargeDecision(ACTION_VOID, VOID_EXPIRED)
    return ChargeDecision(ACTION_REPORT)


def decide(
    charge: AppointmentCharge,
    appointment: Appointment | None,
    *,
    now: datetime,
    window_start: datetime,
    excluded_tenants: frozenset[UUID],
) -> ChargeDecision:
    """What the cron does with one pending row; first match wins.

    1. `event_id` frozen (an attempt was made; brain-api may hold it) -> REPORT
    2. appointment deleted -> VOID deleted
    3. no start, or start in the future -> WAIT
    4. excluded (QA) tenant -> VOID excluded_tenant
    5. block -> VOID block
    6. cancelled -> VOID cancelled
    7. started before billing was enabled -> VOID billing_disabled
    8. otherwise (scheduled, confirmed, rescheduled, attended, no-show; a NULL `patient_id`
       after LGPD erasure included) -> REPORT
    Where the outcome would be REPORT (1 and 8), an effective `occurred_at` (the frozen one,
    else the appointment start) older than `STRIPE_PAST_WINDOW` is VOID expired instead.
    DB datetimes may be naive (SQLite) and are read as UTC.
    """
    now = as_utc(now)
    if charge.event_id is not None:
        occurred_at = charge.occurred_at
        if occurred_at is None and appointment is not None:
            occurred_at = appointment.start_at
        if occurred_at is None:
            return ChargeDecision(ACTION_REPORT)
        return _report_unless_expired(occurred_at, now=now)
    if appointment is None:
        return ChargeDecision(ACTION_VOID, VOID_DELETED)
    if appointment.start_at is None:
        return ChargeDecision(ACTION_WAIT)
    start = as_utc(appointment.start_at)
    if start > now:
        return ChargeDecision(ACTION_WAIT)
    if charge.tenant_id in excluded_tenants:
        return ChargeDecision(ACTION_VOID, VOID_EXCLUDED)
    if appointment.appointment_type == agenda.BLOCK_APPOINTMENT_TYPE:
        return ChargeDecision(ACTION_VOID, VOID_BLOCK)
    if appointment.status == AppointmentStatus.CANCELLED:
        return ChargeDecision(ACTION_VOID, VOID_CANCELLED)
    if start < as_utc(window_start):
        return ChargeDecision(ACTION_VOID, VOID_BILLING_DISABLED)
    occurred_at = charge.occurred_at if charge.occurred_at is not None else start
    return _report_unless_expired(occurred_at, now=now)


def backoff(attempts: int) -> timedelta:
    """Wait before retry number `attempts + 1`: 5 min doubling per failure, capped at 6 h."""
    exponent = min(max(attempts - 1, 0), _BACKOFF_MAX_EXPONENT)
    return min(_BACKOFF_BASE * 2**exponent, _BACKOFF_CAP)


async def billing_window_start(
    session: AsyncSession, *, enabled: bool, now: datetime
) -> datetime | None:
    """Track when billing was turned on (the single `appointment_billing_state` row, id 1).

    Creates the row if missing. Enabled: the first enabled tick stamps `enabled_since = now`
    (conditional UPDATE, so a concurrent tick never moves it) and the stored value is returned.
    Disabled: `enabled_since` goes back to NULL and None is returned, so the next enabled tick
    opens a new window and nothing that started while billing was off is ever reported. Runs in
    the caller's transaction; never commits.
    """
    state = AppointmentBillingState
    await insert_ignore(session, state, {"id": 1}, index_elements=["id"])
    if not enabled:
        await session.execute(
            update(state)
            .where(state.id == 1, state.enabled_since.is_not(None))
            .values(enabled_since=None)
            .execution_options(synchronize_session=False)
        )
        return None
    await session.execute(
        update(state)
        .where(state.id == 1, state.enabled_since.is_(None))
        .values(enabled_since=now)
        .execution_options(synchronize_session=False)
    )
    stored = await session.scalar(select(state.enabled_since).where(state.id == 1))
    return as_utc(stored)


def _due_charges_query(*, now: datetime, limit: int) -> Select:
    """Pending rows whose lease and backoff are over, with their appointment (if it exists).

    `FOR UPDATE OF appointment_charges SKIP LOCKED` (Postgres): a row another tick is claiming
    right now is skipped, never waited on; the locked table is the non-nullable side of the
    outer join. SQLite ignores the clause.
    """
    return (
        select(AppointmentCharge, Appointment)
        .outerjoin(Appointment, Appointment.id == AppointmentCharge.appointment_id)
        .where(
            AppointmentCharge.status == STATUS_PENDING,
            or_(AppointmentCharge.claimed_until.is_(None), AppointmentCharge.claimed_until < now),
            or_(
                AppointmentCharge.next_attempt_at.is_(None),
                AppointmentCharge.next_attempt_at <= now,
            ),
            # Only rows `decide` can act on now: a row whose appointment has not started can
            # only WAIT, so it is left out and never fills the batch ahead of due rows.
            or_(
                AppointmentCharge.event_id.is_not(None),
                Appointment.id.is_(None),
                Appointment.start_at <= now,
            ),
        )
        .order_by(AppointmentCharge.created_at, AppointmentCharge.id)
        .limit(limit)
        .with_for_update(skip_locked=True, of=AppointmentCharge)
    )


async def claim_due_charges(
    *,
    now: datetime,
    enabled: bool,
    excluded_tenants: frozenset[UUID] | None,
    limit: int = 200,
) -> list[ClaimedCharge]:
    """Decide every due row and lease the reportable ones, in ONE short transaction.

    Disabled, or `excluded_tenants is None` (the exclusion setting did not parse: fail closed),
    -> only the billing window is updated and nothing is claimed. Otherwise VOID rows are
    closed, REPORT rows get `event_id` / `occurred_at` frozen (first time only), a fresh
    `claim_token` and `claimed_until = now + CLAIM_LEASE`. Returns plain values: the caller
    makes the HTTP call with no session open, then calls `finish_delivery`.
    """
    now = as_utc(now).astimezone(UTC)
    claimed: list[ClaimedCharge] = []
    voided: list[tuple[AppointmentCharge, str | None]] = []
    unreportable: list[AppointmentCharge] = []
    async with core_database.async_session_factory() as session:
        window_start = await billing_window_start(session, enabled=enabled, now=now)
        if window_start is None or excluded_tenants is None:
            await session.commit()
            return []
        rows = (await session.execute(_due_charges_query(now=now, limit=limit))).all()
        for charge, appointment in rows:
            decision = decide(
                charge,
                appointment,
                now=now,
                window_start=window_start,
                excluded_tenants=excluded_tenants,
            )
            if decision.action == ACTION_VOID:
                charge.status = STATUS_VOID
                charge.void_reason = decision.reason
                charge.voided_at = now
                if decision.reason == VOID_EXPIRED:
                    charge.last_error = VOID_EXPIRED
                voided.append((charge, decision.reason))
                continue
            if decision.action != ACTION_REPORT:
                continue
            if charge.event_id is None and appointment is not None:
                charge.event_id = charge_event_id(appointment.id)
                charge.occurred_at = as_utc(appointment.start_at).astimezone(UTC)
            if charge.event_id is None or charge.occurred_at is None:
                # Corrupt row (an event id without its date): never guess one, never crash the
                # tick for every other row.
                unreportable.append(charge)
                continue
            token = uuid4()
            charge.claim_token = token
            charge.claimed_until = now + CLAIM_LEASE
            claimed.append(
                ClaimedCharge(
                    charge_id=charge.id,
                    claim_token=token,
                    tenant_id=charge.tenant_id,
                    event_id=charge.event_id,
                    occurred_at=as_utc(charge.occurred_at).astimezone(UTC),
                )
            )
        await session.commit()
    # Logged after the commit, so a log line never describes a change that was rolled back.
    for charge, reason in voided:
        ids = _log_ids(charge)
        if reason == VOID_EXPIRED:
            logger.error("appointment_charge_expired", **ids)
        else:
            logger.info("appointment_charge_voided", **ids, reason=reason)
    for charge in unreportable:
        logger.error("appointment_charge_unreportable", **_log_ids(charge))
    return claimed


def _log_ids(charge: AppointmentCharge) -> dict:
    return {
        "charge_id": charge.id,
        "tenant_id": charge.tenant_id,
        "appointment_id": charge.appointment_id,
    }


async def finish_delivery(claimed: ClaimedCharge, delivery: UsageDelivery, *, now: datetime) -> str:
    """Record one delivery outcome, in a second short transaction. Returns the outcome.

    Every write is a conditional UPDATE on `id AND claim_token AND status = 'pending'`: a claim
    whose lease expired and was taken over by another tick changes nothing ("lost").
    - delivered (any 2xx), or HTTP 409 (brain-api already holds the event_id) -> `sent`
    - any other failure -> `attempts += 1`, `last_error`, `next_attempt_at = now + backoff`
      ("retry"); the frozen `event_id` / `occurred_at` stay as they are for the next attempt.
    """
    now = as_utc(now).astimezone(UTC)
    guard = (
        AppointmentCharge.id == claimed.charge_id,
        AppointmentCharge.claim_token == claimed.claim_token,
        AppointmentCharge.status == STATUS_PENDING,
    )
    delivered = delivery.ok or delivery.error_code == HTTP_CONFLICT
    attempts = 0
    async with core_database.async_session_factory() as session:
        if delivered:
            values: dict = {
                "status": STATUS_SENT,
                "sent_at": now,
                "claim_token": None,
                "claimed_until": None,
            }
            if not delivery.ok:
                values["last_error"] = delivery.error_code
            result = await session.execute(
                update(AppointmentCharge)
                .where(*guard)
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            owned = result.rowcount == 1
        else:
            current = await session.scalar(
                select(AppointmentCharge.attempts).where(*guard).with_for_update()
            )
            owned = current is not None
            if owned:
                attempts = current + 1
                result = await session.execute(
                    update(AppointmentCharge)
                    .where(*guard)
                    .values(
                        attempts=attempts,
                        last_error=delivery.error_code,
                        next_attempt_at=now + backoff(attempts),
                        claim_token=None,
                        claimed_until=None,
                    )
                    .execution_options(synchronize_session=False)
                )
                owned = result.rowcount == 1
        await session.commit()

    ids = {
        "charge_id": claimed.charge_id,
        "tenant_id": claimed.tenant_id,
        "event_id": claimed.event_id,
    }
    if not owned:
        logger.warning("appointment_charge_lost", **ids)
        return "lost"
    if delivered:
        logger.info("appointment_charge_sent", **ids, error_code=delivery.error_code)
        return "sent"
    log = logger.error if attempts >= RETRY_ERROR_FROM_ATTEMPT else logger.warning
    log("appointment_charge_retry", **ids, attempts=attempts, error_code=delivery.error_code)
    return "retry"
