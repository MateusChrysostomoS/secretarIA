"""The secretarIA's own agenda: `CalendarService`'s interface over `calendar_events`.

Founder's decision 2026-10-20: the agenda works without Google. An agenda no Google
credential covers is this one - chosen in ONE place,
services/calendar.py::CalendarService.from_tenant_config, which every factory point
already goes through (the clinic's agenda, every professional's, the LLM tools', the
hub's, the workers'). Nothing downstream branches on the backend: the flow router, the
LLM tools, the hub and the reminder/deposit paths call the same methods and get the
same shapes back.

A SUBCLASS of `CalendarService`, like workers/shared/flow_simulation.py::SimCalendar:
the opening-hours arithmetic (`list_free_slots`, `list_available_days`,
`is_slot_free`, `has_conflict`, `_windows_for_day`, `_busy_ranges`) is inherited
untouched and runs on this class's `check_availability`, so "free" means exactly the
same thing on both backends. Only the I/O is replaced; `_build_service` refuses, so no
path can reach Google from here by accident.

Semantics mirrored from Google, one by one:

  * reads (`check_availability`, `list_events`) return busy, timed events overlapping
    [start, end) as `{"id", "summary", "start", "end"}` with clinic-local RFC 3339
    strings. A row marked free (`busy=False`, Google's "transparent") is never listed;
    there are no all-day rows to skip. Never truncated: a truncated busy list is how
    free time gets offered where there is none.
  * `create_event` returns a Google-shaped resource: `id` (`loc_<hex>`), `status`,
    `start`/`end` as `{"dateTime", "timeZone"}`, and `htmlLink` None - there is no
    Google page to open, so the doctor's e-mail simply leaves its "Ver no Google
    Agenda" line out.
  * `cancel_event` is idempotent and answers like Google's after the R7 change: True
    when this call cancelled a live event, False for an unknown, already-cancelled or
    already-pushed-to-Google one.
  * `update_event` / `update_event_details` raise `CalendarEventNotFoundError` (which
    `is_event_not_found` recognises) where Google raises a 404.
  * `add_attendee` sends nothing: an invite is a Google feature. The patient still gets
    the "Adicionar à sua agenda" link in the confirmation e-mail
    (plugins/booking_notifications.py), which never depended on the invite.

Events are addressed by (tenant, id) - never by the owner as well. A Google id can live
on several calendars, which is why Google's cancel had to be asked of "the right one";
a `loc_` id is unique, so an action reaches its event even when the owner a caller
resolved has drifted (a clinic going from one active professional to two re-keys the
clinic's agenda, `from_tenant_config`). The owner matters for writes that ADD busy
time (create) and for every read.

Concurrency. Every write takes a per-agenda lock - an `asyncio.Lock` per (event loop,
agenda) inside the process, plus `pg_advisory_xact_lock` on Postgres across the API and
the worker - for the whole transaction. An EXCLUSIVE write (`exclusive=True`, used by
the patient write sites through `create_event_exclusive` & co. below) re-checks for an
overlapping busy event under that lock and raises `CalendarSlotTakenError` instead of
writing, so two patients can never both get one slot. Plain writes stay permissive like
Google's: the clinic may overlap on purpose (an encaixe, a block over a booking), and
the hub's staff edit has its own `allow_overlap` switch for that.

Shared person's agenda (TASK-083, services/agenda.py). When the owner's `professionals` row
shares an `agendas` row with the same person at other clinics, an exclusive write also takes
THAT agenda's lock (in process and on Postgres, same transaction) and its re-check counts the
siblings' busy windows, so two clinics can never both book the person for one window. Reads
get the same windows through `shared_busy_provider` (CalendarService). Without an agenda
nothing of this runs.

Every call commits in its own short session (`async_session_factory`), exactly as a
Google call commits outside the caller's transaction - so every caller's existing
"the event exists, the row failed" compensation keeps meaning the same thing.
"""

import asyncio
import hashlib
import weakref
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, ClassVar
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, and_, delete, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.config import Settings
from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models.calendar_event import (
    EVENT_STATUS_CANCELLED,
    EVENT_STATUS_CONFIRMED,
    EVENT_STATUS_GOOGLE_LEASE,
    CalendarEvent,
)
from secretaria.services.agenda import (
    GOOGLE_WRITE_LEASE,
    agenda_id_of,
    agenda_lock_key,
    agenda_members,
    agenda_write_lock as shared_agenda_write_lock,
    owned_events,
    shared_busy,
)
from secretaria.services.calendar import (
    DEFAULT_MAX_EVENTS,
    HUB_LIST_MAX_EVENTS,
    LOCAL_EVENT_ID_PREFIX,
    CalendarEventNotFoundError,
    CalendarService,
    CalendarSlotTakenError,
)
from secretaria.services.event_notes import notes_item, notes_of, with_notes
from secretaria.services.open_slot_state import event_hidden_clause, without_hidden_events

if TYPE_CHECKING:
    from secretaria.services.tenant_config import TenantRuntimeConfig

logger = get_logger(__name__)


def new_local_event_id() -> str:
    """A fresh `loc_<32 hex>` id. Fits `appointments.google_event_id` (VARCHAR 255)."""
    return f"{LOCAL_EVENT_ID_PREFIX}{uuid4().hex}"


def _aware(value: datetime) -> datetime:
    """UTC-attach a naive timestamp read back from SQLite (Postgres returns it aware)."""
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _now() -> datetime:
    return datetime.now(UTC)


# --------------------------------------------------------------------------
# The per-agenda lock
# --------------------------------------------------------------------------

# One asyncio.Lock per agenda, per event loop: a lock that once waited on one loop
# refuses to be used from another (tests run one loop each; a process runs one).
_PROCESS_LOCKS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


def _agenda_key(tenant_id: UUID, professional_id: UUID | None) -> str:
    return f"{tenant_id}:{professional_id or 'clinic'}"


def _advisory_key(agenda_key: str) -> int:
    """A stable signed 64-bit key for `pg_advisory_xact_lock` (same in every process)."""
    digest = hashlib.blake2b(f"calendar_events:{agenda_key}".encode(), digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)


def _process_lock(agenda_key: str) -> asyncio.Lock:
    locks = _PROCESS_LOCKS.setdefault(asyncio.get_running_loop(), {})
    lock = locks.get(agenda_key)
    if lock is None:
        lock = locks[agenda_key] = asyncio.Lock()
    return lock


async def _advisory_lock(session: AsyncSession, agenda_key: str) -> None:
    """Serialize writers of one agenda across processes until this transaction ends.

    Postgres only: SQLite (the test engine) has one writer at a time anyway, and the
    in-process lock already covers the single process it runs in.
    """
    if session.get_bind().dialect.name != "postgresql":
        return
    await session.execute(
        text("SELECT pg_advisory_xact_lock(:key)"), {"key": _advisory_key(agenda_key)}
    )


# `session.info` key: the shared person's agenda the write holds (None: no shared agenda).
_SHARED_AGENDA = "secretaria.shared_agenda_id"


@asynccontextmanager
async def agenda_write_lock(
    tenant_id: UUID, professional_id: UUID | None, *, shared: bool = False
) -> AsyncIterator[AsyncSession]:
    """A session whose one transaction holds the agenda's write lock; commits on exit.

    `shared=True` (the EXCLUSIVE writes) also takes the lock of the PERSON's agenda when the
    owner has one (TASK-083 spec §7 item 2): the in-process `asyncio.Lock` keyed by
    `services/agenda.py::agenda_lock_key` and its `pg_advisory_xact_lock`, in this same
    transaction - so a writer of the same person at ANOTHER clinic, whatever its backend,
    waits until this one has committed. The agenda is looked up here, under the owner lock,
    not taken from how the calendar object was built: no factory path can skip it.

    Lock order is always owner, then person (the coarser lock last, never the other way
    round), and the person's in-process lock is released only after the commit.
    """
    key = _agenda_key(tenant_id, professional_id)
    async with (
        async_session_factory() as session,
        _process_lock(key),
        AsyncExitStack() as person_lock,
        session.begin(),
    ):
        await _advisory_lock(session, key)
        # The one extra read an exclusive write pays, agenda or not (none for the clinic's own
        # agenda): a PK lookup of `professionals.agenda_id`. Kept on purpose - it makes the
        # guard independent of how the calendar object was built (TASK-083 review ruling).
        agenda_id = await agenda_id_of(session, professional_id) if shared else None
        if agenda_id is not None:
            await person_lock.enter_async_context(_process_lock(agenda_lock_key(agenda_id)))
            await shared_agenda_write_lock(session, agenda_id)
        session.info[_SHARED_AGENDA] = agenda_id
        yield session


@asynccontextmanager
async def person_agenda_write_lock(
    professional_id: UUID,
) -> AsyncIterator[tuple[AsyncSession, UUID | None]]:
    """A session whose transaction holds ONLY the person's agenda lock (TASK-083 §7 item 3).

    For a GOOGLE agenda's reservation (`reserve_person_window`): no `calendar_events` agenda
    of its own to lock, but the same person's lock a sibling's local exclusive write takes
    (`agenda_write_lock(shared=True)`), so the two backends serialize on one key. Yields
    `(session, agenda_id)`; `agenda_id` None (no agenda) takes no lock at all. Commits on exit,
    then releases the in-process lock, then closes - the same exit order as
    `agenda_write_lock`. Keep it SHORT: no network call may run inside.

    Never call a local exclusive write while holding this: it takes owner THEN person, and
    the in-process lock is not re-entrant.
    """
    async with (
        async_session_factory() as session,
        AsyncExitStack() as person_lock,
        session.begin(),
    ):
        agenda_id = await agenda_id_of(session, professional_id)
        if agenda_id is not None:
            await person_lock.enter_async_context(_process_lock(agenda_lock_key(agenda_id)))
            await shared_agenda_write_lock(session, agenda_id)
        yield session, agenda_id


# `reserve_person_window`'s answer when the professional has no agenda (any more).
NO_AGENDA = object()


def _fresh_lease(now: datetime) -> ColumnElement[bool]:
    return and_(
        CalendarEvent.status == EVENT_STATUS_GOOGLE_LEASE,
        CalendarEvent.created_at > now - GOOGLE_WRITE_LEASE,
    )


async def reserve_person_window(
    tenant_id: UUID,
    professional_id: UUID,
    start_utc: datetime,
    end_utc: datetime,
    *,
    google_event_id: str | None = None,
):
    """Step 2 of a Google exclusive write: reserve [start, end) on the person's agenda.

    One short transaction under the person's lock, no network I/O: sweep the agenda's
    expired leases (every owner on it), refuse when a sibling is busy (`shared_busy`, which
    counts their leases) or when a fresh lease of THIS professional overlaps (two writers of
    one agenda exclude each other; a lease of `google_event_id` itself - the event being
    moved, a retried deterministic id - does not count), else insert the lease and commit.

    Returns the lease id; None when the window is taken; `NO_AGENDA` when the professional
    has no agenda (the caller writes plainly).
    """
    async with person_agenda_write_lock(professional_id) as (session, agenda_id):
        if agenda_id is None:
            return NO_AGENDA
        now = _now()
        # Final wave M2: by (tenant_id, professional_id), the calendar_events index's prefix.
        members = await agenda_members(session, agenda_id)
        if members:
            await session.execute(
                delete(CalendarEvent)
                .where(
                    CalendarEvent.status == EVENT_STATUS_GOOGLE_LEASE,
                    CalendarEvent.created_at <= now - GOOGLE_WRITE_LEASE,
                    owned_events(members),
                )
                .execution_options(synchronize_session=False)
            )
        own = select(CalendarEvent.id).where(
            CalendarEvent.tenant_id == tenant_id,
            CalendarEvent.professional_id == professional_id,
            _fresh_lease(now),
            _overlapping(start_utc, end_utc),
        )
        if google_event_id is not None:
            own = own.where(
                or_(
                    CalendarEvent.google_event_id.is_(None),
                    CalendarEvent.google_event_id != google_event_id,
                )
            )
        if (await session.scalar(own.limit(1))) is not None or await shared_busy(
            session, professional_id, start_utc, end_utc
        ):
            return None
        lease_id = f"lease_{uuid4().hex}"
        session.add(
            CalendarEvent(
                id=lease_id,
                tenant_id=tenant_id,
                professional_id=professional_id,
                summary=None,
                description=None,
                start_at=start_utc,
                end_at=end_utc,
                busy=True,
                status=EVENT_STATUS_GOOGLE_LEASE,
                google_event_id=google_event_id[:255] if google_event_id else None,
                created_at=now,
                updated_at=now,
            )
        )
        return lease_id


async def release_person_window(lease_id: str) -> None:
    """Drop a reservation whose Google write did not happen. Best effort, its own short
    transaction; a failure is logged and the lease simply expires (`GOOGLE_WRITE_LEASE`)."""
    try:
        async with async_session_factory() as session, session.begin():
            await session.execute(
                delete(CalendarEvent)
                .where(
                    CalendarEvent.id == lease_id,
                    CalendarEvent.status == EVENT_STATUS_GOOGLE_LEASE,
                )
                .execution_options(synchronize_session=False)
            )
    except Exception as exc:  # noqa: BLE001 - the expiry is the backstop
        logger.warning("agenda_lease_release_failed", error_type=type(exc).__name__)


async def stamp_person_window(lease_id: str, google_event_id: str) -> None:
    """Record the Google id a reservation became, so a move of that very event does not
    collide with its own lease. Best effort, like `release_person_window`."""
    try:
        async with async_session_factory() as session, session.begin():
            await session.execute(
                update(CalendarEvent)
                .where(
                    CalendarEvent.id == lease_id,
                    CalendarEvent.status == EVENT_STATUS_GOOGLE_LEASE,
                )
                .values(google_event_id=google_event_id[:255])
                .execution_options(synchronize_session=False)
            )
    except Exception as exc:  # noqa: BLE001 - only a later self-move could be refused
        logger.warning("agenda_lease_stamp_failed", error_type=type(exc).__name__)


# --------------------------------------------------------------------------
# Queries
# --------------------------------------------------------------------------


def _owner_is(professional_id: UUID | None) -> ColumnElement[bool]:
    if professional_id is None:
        return CalendarEvent.professional_id.is_(None)
    return CalendarEvent.professional_id == professional_id


def _counts_as_busy() -> ColumnElement[bool]:
    """Live, busy, and not handed over to Google (whose copy is the one that counts)."""
    return and_(
        CalendarEvent.status == EVENT_STATUS_CONFIRMED,
        CalendarEvent.busy.is_(True),
        CalendarEvent.google_event_id.is_(None),
    )


def _overlapping(start_utc: datetime, end_utc: datetime) -> ColumnElement[bool]:
    """Google's events.list window: the event ends after `start` and starts before `end`."""
    return and_(CalendarEvent.start_at < end_utc, CalendarEvent.end_at > start_utc)


async def _overlap_exists(
    session: AsyncSession,
    tenant_id: UUID,
    professional_id: UUID | None,
    start_utc: datetime,
    end_utc: datetime,
    *,
    except_id: str | None = None,
) -> bool:
    stmt = select(CalendarEvent.id).where(
        CalendarEvent.tenant_id == tenant_id,
        _owner_is(professional_id),
        _counts_as_busy(),
        _overlapping(start_utc, end_utc),
        # TASK-101: an open consultation's event never refuses the write that takes its slot.
        ~event_hidden_clause(
            CalendarEvent.id, CalendarEvent.tenant_id, CalendarEvent.professional_id
        ),
    )
    if except_id is not None:
        stmt = stmt.where(CalendarEvent.id != except_id)
    if (await session.scalar(stmt.limit(1))) is not None:
        return True
    # The same person at another clinic (spec §7 item 2): read on THIS locked transaction, so
    # the answer cannot go stale before the write. Only when the write holds a shared agenda.
    if session.info.get(_SHARED_AGENDA) is None:
        return False
    return bool(await shared_busy(session, professional_id, start_utc, end_utc))


async def google_copy_id(tenant_id: UUID, event_id: str) -> str | None:
    """The Google id a local event was pushed to (services/calendar_sync.py), or None."""
    async with async_session_factory() as session:
        return await session.scalar(
            select(CalendarEvent.google_event_id).where(
                CalendarEvent.tenant_id == tenant_id, CalendarEvent.id == event_id
            )
        )


def _read_item(row: CalendarEvent, tz: ZoneInfo) -> dict:
    """The `check_availability` / `list_events` item shape (Google's `_events_page`)."""
    return {
        "id": row.id,
        "summary": row.summary,
        "start": _aware(row.start_at).astimezone(tz).isoformat(),
        "end": _aware(row.end_at).astimezone(tz).isoformat(),
        # TASK-083: the unit the event was booked at, only when it has one (the hub names it).
        **({"unit_id": str(row.unit_id)} if getattr(row, "unit_id", None) else {}),
    }


async def list_unpushed_events(
    session: AsyncSession,
    tenant_id: UUID,
    owners: set[UUID | None],
    start: datetime,
    end: datetime,
    tz: ZoneInfo,
) -> list[dict]:
    """Busy local events of `owners` never pushed to Google, as `list_events` items.

    For the hub agenda of a clinic whose agendas are Google now: the appointments it
    booked on the secretarIA agenda before connecting stay here (only FUTURE ones are
    pushed, services/calendar_sync.py), and so does any future one a push could not
    reach yet. Without this read they would vanish from the console. Runs on the
    caller's session (a read, no lock).
    """
    if not owners:
        return []
    start_utc = (start if start.tzinfo else start.replace(tzinfo=tz)).astimezone(UTC)
    end_utc = (end if end.tzinfo else end.replace(tzinfo=tz)).astimezone(UTC)
    clauses = []
    ids = [owner for owner in owners if owner is not None]
    if ids:
        clauses.append(CalendarEvent.professional_id.in_(ids))
    if None in owners:
        clauses.append(CalendarEvent.professional_id.is_(None))
    rows = await session.scalars(
        select(CalendarEvent)
        .where(
            CalendarEvent.tenant_id == tenant_id,
            or_(*clauses),
            _counts_as_busy(),
            _overlapping(start_utc, end_utc),
        )
        .order_by(CalendarEvent.start_at)
    )
    return [{**_read_item(row, tz), **notes_item(row.description)} for row in rows]


# --------------------------------------------------------------------------
# The service
# --------------------------------------------------------------------------


class LocalCalendarService(CalendarService):
    """One secretarIA agenda: the clinic's (`professional_id=None`) or one doctor's."""

    backend: ClassVar[str] = "local"

    def __init__(
        self,
        tenant_id: UUID,
        professional_id: UUID | None = None,
        *,
        settings: Settings | None = None,
    ) -> None:
        super().__init__(settings)
        self._tenant_id = tenant_id
        self._owner_professional_id = professional_id
        # Informational only (nothing here sends it anywhere): names the agenda in logs.
        self._calendar_id = f"secretaria:{professional_id or 'clinic'}"
        self._refresh_token_override = None
        # TASK-083: an exclusive write also guards the person's agenda at other clinics.
        # False only on `own_agenda_view()` (the hub's own-only checks, spec §7.4).
        self._shared_writes = True

    @property
    def supports_exclusive_write(self) -> bool:
        """Always: `exclusive=True` is atomic here (see `agenda_write_lock`)."""
        return True

    async def exclusive_write(self, start, end, write, *, ignore_event_id=None) -> dict:
        """Not here: the local writes take `exclusive=True` themselves, under their own lock.
        Wrapping one in another exclusive write would wait on its own lock forever."""
        raise TypeError("Use create_event/update_event(exclusive=True) on the local agenda.")

    @classmethod
    def for_config(
        cls, config: "TenantRuntimeConfig", *, professional_id: UUID | None
    ) -> "LocalCalendarService":
        """The agenda of `professional_id` (None = the clinic's) with `config`'s hours."""
        instance = cls(config.tenant_id, professional_id)
        instance._tz = ZoneInfo(config.timezone)
        instance._business_hours = config.business_hours or {}
        instance._default_slot_minutes = config.appointment_duration_min or 30
        instance._attach_shared_busy(config, professional_id)
        return instance

    @classmethod
    def from_tenant_config(
        cls, config: "TenantRuntimeConfig", *, professional_id: UUID | None = None
    ) -> "LocalCalendarService":
        """Always local: asked of this class, the credential no longer chooses."""
        owner = professional_id if professional_id is not None else config.professional_id
        return cls.for_config(config, professional_id=owner)

    @classmethod
    def mirroring(cls, calendar: CalendarService) -> "LocalCalendarService":
        """The secretarIA agenda of the same tenant/owner, hours and zone as `calendar`."""
        local = cls(calendar._tenant_id, calendar._owner_professional_id)
        local._tz = calendar._tz
        local._business_hours = calendar._business_hours
        local._default_slot_minutes = calendar._default_slot_minutes
        local._shared_busy_provider = calendar.shared_busy_provider
        local._unit_id = getattr(calendar, "_unit_id", None)
        local._location = getattr(calendar, "_location", None)
        # TASK-087: a service's blocked weekdays travel with the agenda they filter.
        local._blocked_weekdays = getattr(calendar, "_blocked_weekdays", frozenset())
        return local

    @property
    def tenant_id(self) -> UUID:
        return self._tenant_id

    @property
    def professional_id(self) -> UUID | None:
        """Whose agenda: a professional's id, or None for the clinic's own."""
        return self._owner_professional_id

    def _build_service(self):
        raise RuntimeError("The secretarIA agenda has no Google client.")

    def references_same_calendar(self, other: object) -> bool:
        """Same tenant and same owner. Never the same as any Google agenda."""
        return (
            isinstance(other, LocalCalendarService)
            and other._tenant_id == self._tenant_id
            and other._owner_professional_id == self._owner_professional_id
        )

    def _utc(self, value: datetime) -> datetime:
        return self._ensure_tz(value).astimezone(UTC)

    def _window(self, start: datetime, end: datetime) -> tuple[datetime, datetime]:
        start_utc, end_utc = self._utc(start), self._utc(end)
        if end_utc < start_utc:
            # Google answers 400 timeRangeEmpty; the hub turned that into an error too.
            raise ValueError("The event ends before it starts.")
        return start_utc, end_utc

    def _resource(self, row: CalendarEvent) -> dict:
        """The Google-shaped event resource every write returns."""
        tz_name = str(self._tz)
        return {
            "id": row.id,
            "status": row.status,
            "htmlLink": None,
            "summary": row.summary,
            "description": row.description,
            "transparency": "opaque" if row.busy else "transparent",
            "start": {
                "dateTime": _aware(row.start_at).astimezone(self._tz).isoformat(),
                "timeZone": tz_name,
            },
            "end": {
                "dateTime": _aware(row.end_at).astimezone(self._tz).isoformat(),
                "timeZone": tz_name,
            },
        }

    async def _busy_rows(self, start: datetime, end: datetime) -> list[CalendarEvent]:
        start_utc, end_utc = self._utc(start), self._utc(end)
        async with async_session_factory() as session:
            rows = await session.scalars(
                select(CalendarEvent)
                .where(
                    CalendarEvent.tenant_id == self._tenant_id,
                    _owner_is(self._owner_professional_id),
                    _counts_as_busy(),
                    _overlapping(start_utc, end_utc),
                )
                .order_by(CalendarEvent.start_at)
            )
            return list(rows)

    # ---- reads -------------------------------------------------------------

    async def check_availability(
        self, start: datetime, end: datetime, max_results: int = DEFAULT_MAX_EVENTS
    ) -> list[dict]:
        """Busy events overlapping [start, end). `max_results` is accepted, not applied.

        Plus, with a shared agenda, the siblings' bare windows (CalendarService.
        _shared_busy_items). `list_events` - the hub's own listing - never includes them.
        """
        own = [_read_item(row, self._tz) for row in await self._busy_rows(start, end)]
        # TASK-101: an OPEN consultation's event leaves the busy list; `list_events` keeps it.
        own = await without_hidden_events(
            self._tenant_id, own, owner_professional_id=self._owner_professional_id
        )
        return own + await self._shared_busy_items(start, end)

    async def list_events(
        self, start: datetime, end: datetime, max_events: int = HUB_LIST_MAX_EVENTS
    ) -> list[dict]:
        """The hub agenda's read: same items, capped at `max_events` like Google's paging."""
        items = [
            {**_read_item(row, self._tz), **notes_item(row.description)}
            for row in await self._busy_rows(start, end)
        ]
        if len(items) > max_events:
            logger.warning(
                "local_calendar_events_list_truncated", events=len(items), max_events=max_events
            )
        return items[:max_events]

    async def get_event(self, event_id: str) -> dict | None:
        """The event (cancelled ones too, like Google), or None for an unknown id."""
        async with async_session_factory() as session:
            row = await session.scalar(
                select(CalendarEvent).where(
                    CalendarEvent.tenant_id == self._tenant_id, CalendarEvent.id == event_id
                )
            )
            return self._resource(row) if row is not None else None

    # ---- writes ------------------------------------------------------------

    async def create_event(
        self,
        start: datetime,
        end: datetime,
        summary: str,
        description: str = "",
        reminders: list[dict] | None = None,
        *,
        exclusive: bool = False,
        event_id: str | None = None,
    ) -> dict:
        """Add a busy event to THIS agenda. `reminders` is Google's popups: ignored here.

        `exclusive=True` refuses with `CalendarSlotTakenError` when a busy event of this
        agenda already overlaps - checked and written under the agenda's lock, so the
        answer cannot go stale between the check and the write.
        """
        start_utc, end_utc = self._window(start, end)
        owner = self._owner_professional_id
        async with agenda_write_lock(
            self._tenant_id, owner, shared=exclusive and self._shared_writes
        ) as session:
            if event_id is not None:
                if not event_id.startswith(LOCAL_EVENT_ID_PREFIX):
                    raise ValueError("Native agenda event ids must have the local prefix.")
                existing = await session.get(CalendarEvent, event_id)
                if existing is not None:
                    if existing.tenant_id != self._tenant_id or existing.professional_id != owner:
                        raise CalendarEventNotFoundError("Event not found on this agenda.")
                    # A payment retry must recover its event before the exclusive overlap check.
                    return self._resource(existing)
            if exclusive and await _overlap_exists(
                session, self._tenant_id, owner, start_utc, end_utc
            ):
                logger.info("local_calendar_slot_taken", action="create", **self._log_ids())
                raise CalendarSlotTakenError("The slot is already taken on this agenda.")
            now = _now()
            row = CalendarEvent(
                id=event_id if event_id is not None else new_local_event_id(),
                tenant_id=self._tenant_id,
                professional_id=owner,
                summary=summary,
                description=description,
                start_at=start_utc,
                end_at=end_utc,
                busy=True,
                status=EVENT_STATUS_CONFIRMED,
                created_at=now,
                updated_at=now,
                # TASK-083: the unit of an agenda scoped to one (`with_unit`); None otherwise.
                unit_id=getattr(self, "_unit_id", None),
            )
            session.add(row)
            # Built before the commit: every field was set here, nothing to reload.
            event = self._resource(row)
        logger.info("local_calendar_event_created", event_id=event["id"], **self._log_ids())
        return event

    async def update_event(
        self, event_id: str, start: datetime, end: datetime, *, exclusive: bool = False
    ) -> dict:
        """Move a live event to [start, end). Raises `CalendarEventNotFoundError` like a 404."""
        return await self._patch(event_id, start, end, exclusive=exclusive, details=None)

    async def update_event_details(
        self,
        event_id: str,
        start: datetime,
        end: datetime,
        summary: str,
        description: str = "",
        *,
        exclusive: bool = False,
    ) -> dict:
        """Move an event AND rewrite its title and description (the R6 "Alterar Dados")."""
        return await self._patch(
            event_id, start, end, exclusive=exclusive, details=(summary, description)
        )

    async def rename_event(self, event_id: str, summary: str) -> dict:
        """Change the title only; the time and the description stay (TASK-133)."""
        async with async_session_factory() as session, session.begin():
            row = await session.scalar(
                select(CalendarEvent)
                .where(CalendarEvent.tenant_id == self._tenant_id, CalendarEvent.id == event_id)
                .with_for_update()
            )
            if (
                row is None
                or row.status != EVENT_STATUS_CONFIRMED
                or row.google_event_id is not None
            ):
                raise CalendarEventNotFoundError(event_id)
            row.summary, row.updated_at = summary, _now()
            event = self._resource(row)
        logger.info("local_calendar_event_renamed", event_id=event_id, **self._log_ids())
        return event

    async def _patch(
        self,
        event_id: str,
        start: datetime,
        end: datetime,
        *,
        exclusive: bool,
        details: tuple[str, str] | None,
    ) -> dict:
        start_utc, end_utc = self._window(start, end)
        # The lock is the EVENT's agenda, whichever agenda object was asked (see the
        # module docstring); an event never changes owner, so reading it first is safe.
        async with async_session_factory() as session:
            found = (
                await session.execute(
                    select(CalendarEvent.professional_id).where(
                        CalendarEvent.tenant_id == self._tenant_id, CalendarEvent.id == event_id
                    )
                )
            ).first()
        if found is None:
            raise CalendarEventNotFoundError(event_id)
        owner = found[0]
        async with agenda_write_lock(
            self._tenant_id, owner, shared=exclusive and self._shared_writes
        ) as session:
            row = await session.scalar(
                select(CalendarEvent)
                .where(CalendarEvent.tenant_id == self._tenant_id, CalendarEvent.id == event_id)
                .with_for_update()
            )
            if (
                row is None
                or row.status != EVENT_STATUS_CONFIRMED
                or row.google_event_id is not None
            ):
                raise CalendarEventNotFoundError(event_id)
            if exclusive and await _overlap_exists(
                session, self._tenant_id, owner, start_utc, end_utc, except_id=event_id
            ):
                logger.info("local_calendar_slot_taken", action="move", **self._log_ids())
                raise CalendarSlotTakenError("The slot is already taken on this agenda.")
            row.start_at, row.end_at = start_utc, end_utc
            if details is not None:
                # TASK-112: the clinic's note survives a rebuilt description.
                kept = notes_of(row.description)
                row.summary, row.description = details[0], with_notes(details[1], kept)
            row.updated_at = _now()
            event = self._resource(row)
        logger.info("local_calendar_event_updated", event_id=event_id, **self._log_ids())
        return event

    async def cancel_event(self, event_id: str) -> bool:
        """Cancel a live event. Idempotent: False when there was nothing live to cancel.

        A row already pushed to Google answers False as well: its Google copy is the
        event, and a caller acting on the old id must not "succeed" on a dead row
        while the copy keeps the slot (a Google agenda routes such an id to the copy -
        services/calendar.py::CalendarService._local_event_target).
        """
        async with async_session_factory() as session, session.begin():
            result = await session.execute(
                update(CalendarEvent)
                .where(
                    CalendarEvent.tenant_id == self._tenant_id,
                    CalendarEvent.id == event_id,
                    CalendarEvent.status == EVENT_STATUS_CONFIRMED,
                    CalendarEvent.google_event_id.is_(None),
                )
                .values(status=EVENT_STATUS_CANCELLED, updated_at=_now())
                .execution_options(synchronize_session=False)
            )
        cancelled = result.rowcount == 1
        logger.info(
            "local_calendar_event_cancelled" if cancelled else "local_calendar_event_already_gone",
            event_id=event_id,
            **self._log_ids(),
        )
        return cancelled

    async def add_attendee(self, event_id: str, email: str) -> dict:
        """No invite here: an invite is a Google feature. Never logs `email`."""
        logger.info("local_calendar_attendee_skipped", event_id=event_id, **self._log_ids())
        return {"id": event_id}

    async def create_secondary_calendar(self, summary: str) -> dict:
        raise RuntimeError("Secondary calendars exist only on a connected Google account.")

    def _log_ids(self) -> dict:
        return {
            "tenant_id": str(self._tenant_id),
            "professional_id": str(self._owner_professional_id)
            if self._owner_professional_id
            else None,
        }


# --------------------------------------------------------------------------
# The patient write sites' exclusive writes
# --------------------------------------------------------------------------
#
# A patient's own booking or move must never land on a time somebody else holds. Each
# patient write site already re-reads the agenda right before writing
# (services/availability.py::slot_taken_at_confirm); these make the write itself refuse
# where that can be atomic and raise `CalendarSlotTakenError`, which each site answers
# exactly like a taken re-check. Where is decided by the calendar's own capability,
# `supports_exclusive_write` (TASK-083 spec §7 item 3), not by its class: always on the
# secretarIA agenda, and on a Google agenda whose owner shares a person's agenda with
# another clinic (services/calendar.py::CalendarService.exclusive_write). On any other
# calendar (a plain Google agenda, a test double) they are the plain call, byte for byte
# as before.


def _writes_exclusively(calendar) -> bool:
    """`is True`, not truthiness: a Mock's auto-attribute must read as "no"."""
    return getattr(calendar, "supports_exclusive_write", False) is True


async def create_event_exclusive(
    calendar, *, start: datetime, end: datetime, summary: str, description: str = "",
    event_id: str | None = None,
) -> dict:
    # Only payment/release retries choose an id; preserve other callers' exact arguments.
    identity = {"event_id": event_id} if event_id is not None else {}
    if _writes_exclusively(calendar):
        return await calendar.create_event(
            start=start, end=end, summary=summary, description=description, exclusive=True,
            **identity,
        )
    return await calendar.create_event(
        start=start, end=end, summary=summary, description=description, **identity,
    )


async def update_event_exclusive(
    calendar, event_id: str, *, start: datetime, end: datetime
) -> dict:
    if _writes_exclusively(calendar):
        return await calendar.update_event(event_id, start=start, end=end, exclusive=True)
    return await calendar.update_event(event_id, start=start, end=end)


async def update_event_details_exclusive(
    calendar, event_id: str, start: datetime, end: datetime, summary: str, description: str = ""
) -> dict:
    if _writes_exclusively(calendar):
        return await calendar.update_event_details(
            event_id, start, end, summary, description, exclusive=True
        )
    return await calendar.update_event_details(event_id, start, end, summary, description)
