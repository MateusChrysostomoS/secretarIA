"""The ONE definition of a consultation "em aberto" (TASK-101, owner decisions 2026-11-28).

"Liberar horário" no longer cancels: it sets `appointments.open_until` to the consultation's
start. While that instant is in the future the LIVE row is OPEN:

    open  <=>  status in LIVE_APPOINTMENT_STATUSES
               AND open_until IS NOT NULL AND open_until > now

* The clinic's agenda keeps showing it (`GET /events`, `CalendarService.list_events` - never
  filtered here) with `open_until` so the Portal draws it dashed orange.
* Every availability / conflict read treats it as FREE: its row does not occupy the slot
  (`not_open_clause`, folded into `adjustment_suspension.occupies_slot_clause`) and its calendar
  EVENT is hidden from the busy reads (`hidden_event_ids`, `event_hidden_clause`).
* A booking that overlaps it cancels it in the same transaction (services/open_slot.py).
* `open_until = start` makes the state end on its own when the consultation starts: a past slot
  is never offered, and the row is an ordinary consultation again.

An event is also hidden while its row waits for the follow-up of a taken slot
(`open_taken_at` set: the row is CANCELLED, the event may still be on Google for a minute) - the
slot already belongs to the new booking and the dead event must not block what the new one did
not cover (a partial overlap).

Imports models only, like services/payments/adjustment_suspension.py, so the occupancy readers
(agenda, payments, local calendar) can use it without a cycle.
"""

from collections.abc import Iterable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, exists, or_, select
from sqlalchemy.orm import InstrumentedAttribute
from sqlalchemy.sql.elements import ColumnElement

from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import LIVE_APPOINTMENT_STATUSES, Appointment, is_live_status

# The "not open" half lives in the models-only module the occupancy readers already import (its
# contract: no services imports); re-exported here so every caller has one place to look.
from secretaria.services.payments.adjustment_suspension import not_open_clause  # noqa: E402

logger = get_logger(__name__)


def _now(now: datetime | None) -> datetime:
    return now if now is not None else datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def open_clause(
    now: datetime | None = None,
    *,
    status: InstrumentedAttribute | ColumnElement = Appointment.status,
    open_until: InstrumentedAttribute | ColumnElement = Appointment.open_until,
) -> ColumnElement[bool]:
    """TRUE for a row that is open right now. Pass an alias's columns for an aliased table."""
    return and_(
        status.in_(LIVE_APPOINTMENT_STATUSES),
        open_until.is_not(None),
        open_until > _now(now),
    )


def hides_event_clause(now: datetime | None = None) -> ColumnElement[bool]:
    """TRUE for an appointment row whose calendar EVENT must not count as busy: open, or a taken
    open slot whose follow-up (event removal) is still pending."""
    return or_(open_clause(now), Appointment.open_taken_at.is_not(None))


def is_open(appointment, now: datetime | None = None) -> bool:
    """The same predicate on a loaded row."""
    value = getattr(appointment, "open_until", None)
    return (
        value is not None
        and is_live_status(appointment.status)
        and _as_utc(value) > _now(now)
    )


def open_until_of(appointment, now: datetime | None = None) -> datetime | None:
    """`open_until` as the wire shows it (UTC), or None when the row is not open now. Accepts a
    loaded row or a result row carrying `status` and `open_until`."""
    return _as_utc(appointment.open_until) if is_open(appointment, now) else None


def event_hidden_clause(
    event_id: InstrumentedAttribute | ColumnElement,
    tenant_id: InstrumentedAttribute | ColumnElement,
    professional_id: InstrumentedAttribute | ColumnElement,
    now: datetime | None = None,
) -> ColumnElement[bool]:
    """TRUE when the calendar event `event_id` of `tenant_id` belongs to a row that hides it AND
    whose professional is the event's owner (`professional_id`; NULL = the clinic's own).
    Correlated (for `calendar_events` queries: `event_hidden_clause(CalendarEvent.id,
    CalendarEvent.tenant_id, CalendarEvent.professional_id)`).

    Review finding 1: the owner must match, because a booking only takes the open rows of ITS
    agenda's owner (services/open_slot.py::take_window) - a row hidden from another owner's read
    would be booked over without being cancelled. A row whose professional differs from the
    agenda it sits on (legacy) simply stays busy: its slot is not offered (safe side)."""
    return exists(
        select(Appointment.id).where(
            Appointment.tenant_id == tenant_id,
            Appointment.google_event_id == event_id,
            Appointment.professional_id.is_not_distinct_from(professional_id),
            hides_event_clause(now),
        )
    )


async def hidden_event_ids(
    tenant_id: UUID | None,
    event_ids: Iterable[object],
    now: datetime | None = None,
    *,
    owner_professional_id: UUID | None = None,
) -> set[str]:
    """The ids, among `event_ids`, of events this clinic's open (or just-taken) rows own - rows
    of the reading agenda's owner only (`owner_professional_id`, None = the clinic's own rows;
    see `event_hidden_clause` for why the owner must match).

    Read in its OWN short session (like every calendar read: never the caller's transaction).
    No query at all without a clinic or without ids - the common case costs nothing.
    FAIL-SAFE: a database error hides nothing (the open slot is simply not offered on that read;
    nothing is ever double-booked because of it) and is logged.
    """
    ids = {str(value) for value in event_ids if value}
    if tenant_id is None or not ids:
        return set()
    try:
        async with async_session_factory() as session:
            rows = await session.scalars(
                select(Appointment.google_event_id).where(
                    Appointment.tenant_id == tenant_id,
                    Appointment.google_event_id.in_(ids),
                    Appointment.professional_id.is_not_distinct_from(owner_professional_id),
                    hides_event_clause(now),
                )
            )
            return {str(value) for value in rows if value}
    except Exception as exc:  # noqa: BLE001 - fail-safe: the event keeps blocking its slot
        logger.warning("open_slot_hidden_events_read_failed", error_type=type(exc).__name__)
        return set()


async def without_hidden_events(
    tenant_id: UUID | None,
    items: list[dict],
    now: datetime | None = None,
    *,
    owner_professional_id: UUID | None = None,
) -> list[dict]:
    """`check_availability` items minus the events of the agenda owner's open rows. Bare windows
    (no id, a sibling clinic's busy time) are kept: their rows were filtered where read."""
    hidden = await hidden_event_ids(
        tenant_id,
        (item.get("id") for item in items),
        now,
        owner_professional_id=owner_professional_id,
    )
    if not hidden:
        return items
    return [item for item in items if str(item.get("id") or "") not in hidden]


__all__ = [
    "event_hidden_clause",
    "hidden_event_ids",
    "hides_event_clause",
    "is_open",
    "not_open_clause",
    "open_clause",
    "open_until_of",
    "without_hidden_events",
]
