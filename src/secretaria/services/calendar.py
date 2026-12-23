"""Google Calendar integration for the clinic - and the agenda-backend selection point.

Fase A (single tenant): credentials come from the environment
(GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET / GOOGLE_REFRESH_TOKEN, scope
calendar.events). Multi-tenant (Phase 5): the refresh token moves to an
encrypted column on `tenants` and `CalendarService` takes a `Tenant` row.

Native agenda (founder's decision 2026-10-20): an agenda no Google credential covers
is the secretarIA's own (services/local_calendar.py::LocalCalendarService, a subclass
with this same interface over the `calendar_events` table). `from_tenant_config` -
which every factory point goes through - is where that choice is made; see its
docstring. Event ids of that agenda start with `loc_` (`is_local_event_id`).

The googleapiclient library is blocking, so every public method offloads to
a worker thread with asyncio.to_thread to keep the event loop responsive.
"""

import asyncio
import copy
from collections.abc import Awaitable, Callable, Collection
from dataclasses import replace
from datetime import UTC, datetime, timedelta, tzinfo
from typing import TYPE_CHECKING, Any, ClassVar
from urllib.parse import quote, urlencode
from uuid import UUID
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from secretaria.services.agenda import SharedBusyProvider
    from secretaria.services.local_calendar import LocalCalendarService
    from secretaria.services.tenant_config import TenantRuntimeConfig

from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from httplib2 import ServerNotFoundError

from secretaria.config import Settings, get_settings
from secretaria.core.logging import get_logger
from secretaria.services.event_notes import carried_notes, notes_item, with_notes
from secretaria.services.open_slot_state import without_hidden_events

logger = get_logger(__name__)

# What the clinic's own calendar shows the owner: a popup a day and an hour
# before, and an e-mail a day before. The PATIENT is not the owner of this
# calendar — they get the Google invite (Task 7) and their own reminder defaults.
DEFAULT_EVENT_REMINDERS: list[dict] = [
    {"method": "popup", "minutes": 24 * 60},
    {"method": "popup", "minutes": 60},
    {"method": "email", "minutes": 24 * 60},
]

_CHANNEL_LABELS = {"brain_message": "Portal", "whatsapp": "WhatsApp"}


_WEEKDAY_NAMES_PT = (
    "segunda-feira",
    "terça-feira",
    "quarta-feira",
    "quinta-feira",
    "sexta-feira",
    "sábado",
    "domingo",
)


def _one_line(value: object) -> str:
    """`value` as one trimmed line: a stray newline cannot forge another labelled line."""
    return " ".join(str(value or "").split())


def format_event_when(start: datetime, tz: tzinfo | None = None) -> str:
    """ "terça-feira, 17/11/2026 às 14:00" on the clinic's clock. Pure.

    An aware `start` is shown in `tz` when given; a naive one is already the clinic's local time.
    """
    if tz is not None and start.tzinfo is not None:
        start = start.astimezone(tz)
    return f"{_WEEKDAY_NAMES_PT[start.weekday()]}, {start.strftime('%d/%m/%Y às %H:%M')}"


def build_event_description(
    *,
    service: str | None,
    insurance: str | None,
    channel: str | None = None,
    attendee_name: str | None = None,
    unit_name: str | None = None,
    unit_address: str | None = None,
    professional: str | None = None,
    when: str | None = None,
) -> str:
    """The event's description: what a doctor needs to recognise the booking.

    The convênio is ALWAYS stated (or "não informado"): the clinic asked for it to
    be explicit in the event. No phone, no e-mail, no clinical text — the summary
    already carries the name, and this lands on a calendar other people may see.

    TASK-083 follow-up (owner, 2026-11-13): WHERE and WITH WHOM - `professional`
    ("Profissional: ..."), `when` (already-formatted local date/time, see
    `format_event_when`), `unit_name` / `unit_address` ("Unidade: ..." / "Endereço: ...").
    All optional: without them the text is byte for byte what it always was. The same
    builder fills the PATIENT's add-to-calendar link (`build_patient_link_details`).
    """
    lines: list[str] = []
    if service:
        lines.append(f"Serviço: {service}")
    for label, value in (
        ("Profissional", professional),
        ("Data e horário", when),
        ("Unidade", unit_name),
        ("Endereço", unit_address),
    ):
        text = _one_line(value)
        if text:
            lines.append(f"{label}: {text}")
    lines.append(f"Convênio: {insurance}" if insurance else "Convênio: não informado")
    if attendee_name:
        lines.append(f"Consulta para: {attendee_name}")
    label = _CHANNEL_LABELS.get(channel or "")
    if label:
        lines.append(f"Agendado pelo: {label}")
    return "\n".join(lines)


def build_patient_link_details(
    *,
    service: str | None,
    insurance: str | None,
    start: datetime,
    tz: tzinfo | None = None,
    attendee_name: str | None = None,
    professional: str | None = None,
    unit_name: str | None = None,
    unit_address: str | None = None,
) -> str:
    """The "Detalhes" of the event the PATIENT adds by tapping `build_patient_calendar_link`.

    The event description's builder with the date line, the doctor whenever known and the unit
    (name and address) whenever the booking has one. Never the channel, and - like the event -
    no phone, no e-mail, no clinical text.
    """
    return build_event_description(
        service=service,
        insurance=insurance,
        attendee_name=attendee_name,
        professional=professional,
        when=format_event_when(start, tz),
        unit_name=unit_name,
        unit_address=unit_address,
    )

SCOPES = [
    "https://www.googleapis.com/auth/calendar.events",
    # Covers calendars.insert AND full CRUD on events in calendars the app
    # itself created (shared_account mode — create_secondary_calendar below).
    # calendar.events (above) remains required for calendars the app did NOT
    # create: the clinic's own primary, and professionals' own accounts.
    "https://www.googleapis.com/auth/calendar.app.created",
]
TOKEN_URI = "https://oauth2.googleapis.com/token"

# Weekday index (date.weekday(): Mon=0) -> business_hours JSON key.
_WEEKDAY_KEYS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)

# Network / transport failures that mean Google Calendar is unreachable right
# now (not a logic error). OSError covers socket.timeout, ConnectionError and
# TimeoutError; ServerNotFoundError (httplib2) and TransportError (google-auth)
# are separate hierarchies. All are surfaced as CalendarUnavailableError.
_NETWORK_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    TransportError,
    ServerNotFoundError,
)

# HTTP statuses that mean the calendar is unavailable rather than the request
# being wrong: auth expired/revoked (401/403) and Google-side outages (5xx).
_UNAVAILABLE_HTTP_STATUSES = frozenset({401, 403, 500, 502, 503, 504})

# events.list page size for a single-day question (the unchanged default) vs
# the multi-week scan `list_available_days` runs. 50 is plenty for one day and
# keeps every existing caller's payload small; a 20-day window at a busy clinic
# easily exceeds it, and a truncated busy list would advertise days that are
# actually full. 2500 is the Calendar API's own per-page maximum.
DEFAULT_MAX_EVENTS = 50
DAY_SCAN_MAX_EVENTS = 2500

# The hub agenda (`list_events`, GET /tenants/me/calendar/events) shows a whole
# month of one agenda, so it pages through events.list instead of trusting one
# page - the 50 above silently hid every event after the 50th. The cap keeps a
# runaway calendar from turning one screen into an unbounded read; the page
# guard stops a misbehaving `nextPageToken` chain.
HUB_LIST_MAX_EVENTS = 2500
HUB_LIST_PAGE_SIZE = 250
_HUB_LIST_MAX_PAGES = 50


class CalendarUnavailableError(Exception):
    """Raised when Google Calendar cannot be reached or refused our credentials.

    Distinct from a programming/logic error so the agent layer can degrade
    gracefully (hand the conversation to a human) instead of returning the
    generic retry fallback. Triggered by an expired/revoked refresh token
    (401/403 or RefreshError), a Google-side 5xx, or a network failure.
    """


def _raise_if_unavailable(exc: HttpError) -> None:
    """Translate an outage/auth HttpError into CalendarUnavailableError.

    Returns normally for client errors (404, 409, 400, ...) so the caller can
    handle or re-raise them as before.
    """
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status in _UNAVAILABLE_HTTP_STATUSES:
        raise CalendarUnavailableError(f"Google Calendar returned HTTP {status}") from exc


# Google's answer for an event id the calendar ASKED does not hold: 404 when it
# never lived there, 410 when it was deleted from it.
_EVENT_GONE_HTTP_STATUSES = frozenset({404, 410})


# Ids of events on the secretarIA's own agenda (services/local_calendar.py). Never a
# valid Google id ("_" is outside Google's base32hex alphabet), so the two can share
# `appointments.google_event_id` without ever being confused.
LOCAL_EVENT_ID_PREFIX = "loc_"


def is_local_event_id(event_id: object) -> bool:
    """Whether `event_id` names an event on the secretarIA's own agenda. Pure."""
    return isinstance(event_id, str) and event_id.startswith(LOCAL_EVENT_ID_PREFIX)


class CalendarEventNotFoundError(LookupError):
    """The secretarIA agenda holds no live event with this id - its 404/410.

    `is_event_not_found` answers True for it, so every caller that already treats a
    Google 404 as "not on this agenda" treats this one the same way.
    """


class CalendarSlotTakenError(Exception):
    """An EXCLUSIVE write was refused: something busy already overlaps [start, end).

    Raised by the secretarIA's own agenda, which can make "create this booking unless
    the time is taken" one atomic step (services/local_calendar.py), and - TASK-083 -
    by a Google agenda whose owner shares a person's agenda with another clinic
    (`CalendarService.exclusive_write`). Any other Google agenda cannot, so there the
    caller's `slot_taken_at_confirm` re-check stays the whole protection, as before.
    NOT a `CalendarUnavailableError`: nothing is down, somebody else just got the time
    first - every patient write site answers it with the same "esse horário acabou de
    ser ocupado" branch as that re-check.
    """


def is_event_not_found(exc: BaseException) -> bool:
    """Whether `exc` is Google saying "no such event on THIS calendar".

    Not an outage, and not proof the event is gone everywhere: with one agenda per
    professional the same id may live on another calendar (api/hub/calendar.py's
    legacy fallback to the clinic's agenda). The secretarIA agenda's own "not found"
    (`CalendarEventNotFoundError`) counts too.
    """
    if isinstance(exc, CalendarEventNotFoundError):
        return True
    status = getattr(getattr(exc, "resp", None), "status", None)
    return isinstance(exc, HttpError) and status in _EVENT_GONE_HTTP_STATUSES


class GoogleTokenRevokedError(CalendarUnavailableError):
    """Google refused the stored refresh token itself (`invalid_grant`).

    A SUBCLASS of `CalendarUnavailableError` on purpose: every existing
    `except CalendarUnavailableError` — the flow router's `calendar_unavailable`
    answer, the worker's handover + clinic alert — keeps working unchanged.

    What the subclass adds is the one distinction those callers never needed
    and the hub does: this is not an outage that passes. Google has expired or
    revoked the grant (an OAuth consent screen still in "Testing" expires
    refresh tokens after ~7 days; the account owner can also revoke access), so
    nothing reaches the calendar again until someone reconnects the Google
    account. Waiting does not fix it and retrying does not fix it — a Google
    5xx is fixed by both. The hub maps it to `google_reconnect_required`
    (api/hub/professionals.py) and reports it live on the configuration screen
    (services/tenant_config.py::calendar_credential_health).
    """


#: What the hub's agenda answers when a calendar action meets `GoogleTokenRevokedError`
#: (api/hub/calendar.py, services/staff_appointment_edit.py): the same code as
#: api/hub/professionals.py — the console branches on it and sends the clinic to the
#: screen where the Google account is reconnected — and the agenda's own sentence.
GOOGLE_RECONNECT_CODE = "google_reconnect_required"
GOOGLE_RECONNECT_AGENDA_MESSAGE = (
    "A conexão da clínica com o Google Agenda expirou. Reconecte em Contexto → Google."
)


def _is_invalid_grant(exc: RefreshError) -> bool:
    """Whether a refresh failure is Google's `invalid_grant`.

    google-auth raises `RefreshError(message, response_body)` — observed in
    production as `('invalid_grant: Token has been expired or revoked.',
    {'error': 'invalid_grant', ...})`. The structured body is checked first;
    the message is the fallback for shapes that carry only a string. Every
    other refresh failure (e.g. `invalid_client`, the PLATFORM's OAuth client
    being misconfigured) is not something reconnecting a clinic's account
    would fix, so it stays a plain `CalendarUnavailableError`.
    """
    for arg in exc.args:
        if isinstance(arg, dict) and arg.get("error") == "invalid_grant":
            return True
    return "invalid_grant" in str(exc)


class GoogleScopeInsufficientError(Exception):
    """A 403 caused by a token that predates a scope this call needs.

    Raised by `create_secondary_calendar` when a stored refresh token was
    granted before the `calendar.app.created` scope existed for this tenant
    (any clinic that connected before this feature shipped). Deliberately
    DISTINCT from `CalendarUnavailableError`: the fix here is not "wait and
    retry" or "hand off to a human" — it is "the doctor must reconnect the
    clinic's Google account" (the OAuth consent screen re-issues a token with
    the new scope). See api/hub/professionals.py's mapping to the hub's
    `google_reconnect_required` error code.
    """


# Marker substrings Google has been observed to use for a scope-insufficient
# 403, checked case-insensitively against the HttpError's reason/details/raw
# content. Several are matched (rather than one exact shape) because the
# Calendar API's classic `errors[].reason` error body and the newer
# `status`/`message`-only body both occur in practice, and we cannot probe
# the real API from this dev/test environment to pin down which one a given
# Google backend revision returns — see docs/CHECKPOINT_google_calendar_modes.md.
_SCOPE_INSUFFICIENT_MARKERS = (
    "insufficientpermissions",
    "access_token_scope_insufficient",
    "insufficient authentication scopes",
)


def _raise_if_scope_insufficient(exc: HttpError) -> None:
    """Translate a scope-insufficient 403 into GoogleScopeInsufficientError.

    MUST be checked before `_raise_if_unavailable`: a plain 403 is normally
    treated as a generic outage (token revoked, access denied), but a 403
    caused specifically by a missing OAuth scope needs the more specific
    "reconnect" signal instead — see `create_secondary_calendar`. Returns
    normally (no raise) for anything that isn't a scope-insufficient 403, so
    the caller falls through to its existing `_raise_if_unavailable` handling.
    """
    status = getattr(getattr(exc, "resp", None), "status", None)
    if status != 403:
        return
    content = exc.content
    content_text = (
        content.decode("utf-8", errors="ignore") if isinstance(content, bytes) else str(content)
    )
    haystack = f"{exc.reason} {exc.error_details} {content_text}".lower()
    if any(marker in haystack for marker in _SCOPE_INSUFFICIENT_MARKERS):
        raise GoogleScopeInsufficientError(
            "Google rejected the request: insufficient OAuth scope"
        ) from exc


# Google Calendar's PUBLIC "create event" screen. It names no existing event:
# the appointment travels in the querystring and the page opens pre-filled on
# whatever Google account taps it. See `build_patient_calendar_link`.
PATIENT_CALENDAR_TEMPLATE_URL = "https://calendar.google.com/calendar/render"

# That URL's own datetime dialect: basic ISO 8601 (no separators), UTC.
_PATIENT_LINK_STAMP_FORMAT = "%Y%m%dT%H%M%SZ"


def _patient_link_stamp(value: datetime, tz: ZoneInfo | None) -> str:
    """One half of the `dates=` pair, e.g. `20260529T170000Z`."""
    if value.tzinfo is None:
        if tz is None:
            raise ValueError(
                "build_patient_calendar_link: a naive datetime has no knowable "
                "instant — pass tz=<the clinic's CalendarService.tzinfo>"
            )
        value = value.replace(tzinfo=tz)
    return value.astimezone(UTC).strftime(_PATIENT_LINK_STAMP_FORMAT)


def build_patient_calendar_link(
    start: datetime,
    end: datetime,
    summary: str,
    description: str = "",
    *,
    tz: ZoneInfo | None = None,
    location: str | None = None,
) -> str:
    """The "adicionar à minha agenda" link to send the PATIENT. Pure, no I/O.

    NOT `event["htmlLink"]`, which is the event ON THE CLINIC'S CALENDAR and
    only opens for an account that already has access to it. A patient tapping
    that one gets a permission error — the exact bug this replaces. Both links
    now exist side by side and are not interchangeable: `htmlLink` stays the
    right one for whoever owns the agenda (it is what `Appointment.
    google_event_link` stores, what the doctor's hub opens, and what the
    booking email shows the professional), and THIS one is the right one for
    the patient.

    Costs nothing: no attendee, no invite, no patient email address, and no
    second Google API call — the appointment is already in `start`/`end`/
    `summary`, so this is string formatting. Adding the patient as a real
    `attendees` entry was the alternative and is worse: SecretarIA holds a
    WhatsApp number, not an email, and inviting anyone would turn a private
    clinic calendar into a shared one.

    Times go out in UTC (`...Z`), never clinic-local plus `&ctz=`. Google
    accepts both, but the local form is only correct while `ctz` is honoured —
    drop or ignore that one parameter and the same digits are read in the
    VIEWER's timezone, silently moving the appointment by whole hours for any
    patient whose Google account is not set to the clinic's zone. A `Z`
    instant cannot be misread; Google still renders it in the viewer's own
    timezone, which is what a calendar is for.

    `tz` localizes NAIVE `start`/`end` (pass the clinic's
    `CalendarService.tzinfo`); already-aware values ignore it and are simply
    converted. Naive with no `tz` raises rather than assuming UTC and shipping
    a link that is off by the clinic's offset.

    `location` only for a booking AT A UNIT (TASK-083 final wave F3): the unit's
    "name — address" (`unit_booking.unit_location`), the one place the booking
    really happens. Never the clinic's address: it is not on
    `TenantRuntimeConfig`, and a plausible-but-wrong address sitting in the
    patient's own calendar is worse than none. Without it (None or "") the link
    is byte-identical to what it always was.
    """
    params = {
        "action": "TEMPLATE",
        "text": summary,
        "dates": f"{_patient_link_stamp(start, tz)}/{_patient_link_stamp(end, tz)}",
    }
    if description:
        params["details"] = description
    if location:
        params["location"] = location
    # quote (not the default quote_plus) so spaces are %20 and the `/` joining
    # the two stamps stays literal — the form Google's own docs show.
    query = urlencode(params, quote_via=quote, safe="/")
    return f"{PATIENT_CALENDAR_TEMPLATE_URL}?{query}"


class CalendarService:
    """Async wrapper around the (sync) Google Calendar v3 API."""

    # Which backend answers: "google" here, "local" on LocalCalendarService. Read by the
    # hub (CalendarEventRead.calendar_backend) and the connect-time sync.
    backend: ClassVar[str] = "google"
    # TASK-083 spec §8: the unit a booking on this agenda happens at (`with_unit`). Class-level
    # None so every agenda built without one - and every copy - reads "no unit".
    _unit_id: UUID | None = None
    _location: str | None = None
    # TASK-087 spec §5.2: weekdays (business_hours keys) a patient may not book the service on
    # (`with_blocked_weekdays`). Class-level empty so every agenda - and copy - blocks nothing.
    _blocked_weekdays: frozenset[str] = frozenset()

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        self._tz = ZoneInfo(self._settings.CLINIC_TIMEZONE)
        self._calendar_id = self._settings.GOOGLE_CALENDAR_ID
        self._refresh_token_override: str | None = None
        self._service: Any | None = None
        # The exclusive path's client with a socket timeout (`_timed_copy`), built on demand.
        self._timed_service: Any | None = None
        # Per-tenant availability config. Empty business_hours => the legacy
        # fixed 08-18 window is used by list_free_slots (dev/Fase A fallback).
        self._business_hours: dict = {}
        self._default_slot_minutes: int = 30
        # Whose agenda this is, set by `from_tenant_config`: the tenant, and the
        # professional (None = the clinic's own). Lets a Google agenda still act on an
        # event the clinic booked on the secretarIA agenda before connecting
        # (`_local_event_target`). None on the bare env-token service (dev scripts).
        self._tenant_id: UUID | None = None
        self._owner_professional_id: UUID | None = None
        # TASK-083 spec §7 item 1: the busy windows of the owner's SIBLINGS (the same person's
        # rows at other clinics, services/agenda.py). Set by `from_tenant_config` only when the
        # owner has an agenda WITH a sibling; None everywhere else, which keeps every read
        # exactly as before - same results, no extra query.
        self._shared_busy_provider: SharedBusyProvider | None = None

    @property
    def shared_busy_provider(self) -> "SharedBusyProvider | None":
        """The sibling-busy read seam, or None (no shared agenda: nothing extra is read)."""
        return getattr(self, "_shared_busy_provider", None)

    # ---- TASK-083 spec §7 items 3-4: exclusive writes and the staff's own view ----------

    @property
    def supports_exclusive_write(self) -> bool:
        """Whether `create_event`/`update_event`/`update_event_details` honour `exclusive=True`.

        The patient write sites ask this (services/local_calendar.py::create_event_exclusive
        & co.) instead of the backend's class. A Google agenda can do it only for a
        professional who shares a person's agenda with another clinic (the read seam is
        attached exactly then): there it is `exclusive_write`. Every other Google agenda
        answers False and its writes stay the plain calls they always were. The
        secretarIA's own agenda always answers True.

        Known limit (TASK-083 review, Minor 1): this follows the read seam attached at build
        time, unlike the local write, which discovers the agenda itself. An INACTIVE doctor
        reached through the AI tools' `calendar_factory` (whose config lists active doctors
        only) therefore gets the plain Google write. Rare: an inactive doctor is not offered.
        """
        return (
            getattr(self, "_tenant_id", None) is not None
            and getattr(self, "_owner_professional_id", None) is not None
            and self.shared_busy_provider is not None
        )

    def own_agenda_view(self) -> "CalendarService":
        """This agenda WITHOUT the person's other clinics: the staff's own-only checks.

        Spec §7.4: the hub may squeeze a booking over the doctor's time at another clinic
        (it is told, `conflicts_other_agenda`, never refused), but its own agenda still
        blocks as before. The view reads no sibling window and writes exclusively over
        its own agenda only. Without a shared agenda it is this very object - nothing
        changes, not even identity.
        """
        if self.shared_busy_provider is None:
            return self
        view = copy.copy(self)
        view._shared_busy_provider = None
        # Read by LocalCalendarService: an exclusive write of the view skips the person's
        # agenda (lock and siblings) and checks this agenda's own events only.
        view._shared_writes = False
        return view

    def with_unit(
        self, unit_id: UUID | None, location: str | None, *, business_hours: dict | None = None
    ) -> "CalendarService":
        """This agenda as seen from one unit (TASK-083 spec §8) - a copy, never this object.

        `business_hours` (when given) replaces the offered hours: the days and times listed are
        the unit's. The BUSY time is untouched - the same person's whole agenda (and siblings).
        A write through the copy records the unit: its id on a secretarIA event, its `location`
        on a Google event.
        """
        scoped = copy.copy(self)
        scoped._unit_id = unit_id
        scoped._location = location
        if business_hours is not None:
            scoped._business_hours = business_hours
        return scoped

    def with_blocked_weekdays(self, blocked: Collection[str]) -> "CalendarService":
        """This agenda for ONE service a patient books (TASK-087 spec §5.2) - a copy.

        `blocked` (weekday keys, `monday`...`sunday`) replaces any earlier set: on those days the
        copy offers no window at all - no day in the day list, no slot, `is_slot_free` False -
        even when the hours are empty and would fall back to 08-18 (R6). Busy time, unit and
        writes are untouched. Patient paths only (D3): the staff's agenda never calls it.
        """
        scoped = copy.copy(self)
        scoped._blocked_weekdays = frozenset(blocked or ())
        return scoped

    @property
    def unit_id(self) -> UUID | None:
        """The unit this agenda object was scoped to (`with_unit`), or None."""
        return getattr(self, "_unit_id", None)

    async def consultation_windows(
        self, start: datetime, end: datetime, *, ignore_event_id: str | None = None
    ) -> list[tuple[datetime, datetime]]:
        """The windows of this agenda's CONSULTATIONS overlapping [start, end) (TASK-088 §B).

        The read seam of the buffer between consultations (services/availability.py): what a
        consultation is - and what is not (blocks, all-day events, events with no appointment
        row) - is defined by services/agenda.py::consultation_windows, siblings' included.
        Bare aware windows only. `ignore_event_id` is the booking being moved. An agenda
        that is not a clinic's (the bare env-token service, `_tenant_id` None) has none.
        """
        tenant_id = getattr(self, "_tenant_id", None)
        if tenant_id is None:
            return []
        # Imported here: services/agenda.py pulls the models and booking_hold in.
        from secretaria.services.agenda import read_consultation_windows

        return await read_consultation_windows(
            tenant_id,
            getattr(self, "_owner_professional_id", None),
            self._ensure_tz(start),
            self._ensure_tz(end),
            ignore_event_id=ignore_event_id,
        )

    async def overlaps_shared_busy(self, start: datetime, end: datetime) -> bool:
        """Whether [start, end) overlaps the person's busy time at ANOTHER clinic.

        Only a yes/no leaves here (nothing about the other clinic). No read at all
        without a shared agenda.
        """
        return bool(await self._shared_busy_items(start, end))

    async def exclusive_write(
        self,
        start: datetime,
        end: datetime,
        write: Callable[["CalendarService"], Awaitable[dict]],
        *,
        ignore_event_id: str | None = None,
    ) -> dict:
        """Run the Google `write` only if [start, end) is free on the person's WHOLE agenda.

        RESERVE FIRST, WRITE OUTSIDE THE LOCK - no network call ever runs while a database
        transaction or a lock is held:

        1. The Google client (token refresh included) is built first, with an explicit socket
           timeout (`Settings.GOOGLE_CALENDAR_EXCLUSIVE_TIMEOUT_SECONDS`), outside everything.
        2. A short locked transaction (services/local_calendar.py::reserve_person_window: the
           person's in-process + advisory locks, the same a sibling's local exclusive write
           takes) checks the siblings' busy time and every fresh LEASE of the person - his
           own included, so two writers of this very agenda exclude each other too - inserts
           this write's lease (models/calendar_event.py::EVENT_STATUS_GOOGLE_LEASE) and commits.
        3. Outside: this Google calendar is re-read (`ignore_event_id` is the event being moved
           or a retried deterministic id) and `write(calendar)` runs on the timed client.
        4. Taken on Google, or the write failed: the lease is dropped (best effort; its
           `GOOGLE_WRITE_LEASE` expiry is the backstop) and `CalendarSlotTakenError` / the
           original error is raised. On success the lease stays until it expires - the
           appointment row the caller writes is what keeps the window busy after that.

        `write` receives the calendar to write through (the timed one). It must never be a
        local exclusive write.
        """
        # Imported here: local_calendar subclasses this class.
        from secretaria.services import local_calendar

        owner = self._owner_professional_id
        start_dt, end_dt = self._ensure_tz(start), self._ensure_tz(end)
        timed = await self._timed_copy()
        reservation = await local_calendar.reserve_person_window(
            self._tenant_id,
            owner,
            start_dt.astimezone(UTC),
            end_dt.astimezone(UTC),
            google_event_id=ignore_event_id,
        )
        if reservation is local_calendar.NO_AGENDA:
            # The agenda was dissolved after this object was built: today's plain write.
            return await write(self)
        if reservation is None:
            self._log_slot_taken()
            raise CalendarSlotTakenError("The slot is already taken on this person's agenda.")
        try:
            if await timed._own_overlap(start_dt, end_dt, ignore_event_id):
                self._log_slot_taken()
                raise CalendarSlotTakenError("The slot is already taken on this agenda.")
            event = await write(timed)
        except BaseException:
            await local_calendar.release_person_window(reservation)
            raise
        if ignore_event_id is None and event.get("id"):
            # Lets a later move of this very event pass its own lease (best effort).
            await local_calendar.stamp_person_window(reservation, str(event["id"]))
        return event

    def _log_slot_taken(self) -> None:
        # This clinic's own ids only: nothing of the other clinic is ever logged.
        logger.info(
            "calendar_slot_taken",
            tenant_id=str(self._tenant_id),
            professional_id=str(self._owner_professional_id),
        )

    async def _timed_copy(self) -> "CalendarService":
        """This agenda over a Google client whose calls time out (the exclusive path only).

        Built - credential refresh included - in a worker thread, before any lock is taken.
        The plain client and every non-exclusive call are left exactly as they were.
        """
        timeout = float(
            getattr(self._settings, "GOOGLE_CALENDAR_EXCLUSIVE_TIMEOUT_SECONDS", 20.0) or 20.0
        )
        if getattr(self, "_timed_service", None) is None:
            self._timed_service = await asyncio.to_thread(self._build_service, timeout=timeout)
        timed = copy.copy(self)
        timed._service = self._timed_service
        timed._shared_busy_provider = None
        return timed

    async def _own_overlap(
        self, start: datetime, end: datetime, ignore_event_id: str | None
    ) -> bool:
        """THIS Google calendar's own busy events over [start, end) - no sibling window."""
        start_iso, end_iso = start.isoformat(), end.isoformat()
        items = await asyncio.to_thread(
            lambda: self._events_page(start_iso, end_iso, DEFAULT_MAX_EVENTS)[0]
        )
        # TASK-101: an open consultation never blocks an exclusive write (the writer takes it).
        items = await without_hidden_events(
            getattr(self, "_tenant_id", None),
            items,
            owner_professional_id=getattr(self, "_owner_professional_id", None),
        )
        busy = self._busy_ranges(
            [ev for ev in items if ignore_event_id is None or ev.get("id") != ignore_event_id]
        )
        return any(bs < end and be > start for bs, be in busy)

    def _attach_shared_busy(self, config: "TenantRuntimeConfig", owner: UUID | None) -> None:
        """Give this agenda its siblings' busy time when its owner shares a person's agenda.

        `config.shared_agenda_professional_ids` is resolved by tenant_config.py (one grouped
        read, and none at all for a clinic without agendas), so this stays synchronous and
        builds nothing for everybody else.
        """
        if owner is None or owner not in config.shared_agenda_professional_ids:
            return
        # Imported here: services/agenda.py pulls the models and booking_hold in.
        from secretaria.services.agenda import shared_busy_provider

        self._shared_busy_provider = shared_busy_provider(owner)

    async def _shared_busy_items(self, start: datetime, end: datetime) -> list[dict]:
        """The siblings' busy windows as `check_availability` items - and nothing else.

        `id` and `summary` are None on purpose: only the window crosses clinics (spec §7.6).
        A caller that compares ids against its own event (booking_promotion, release_keep)
        therefore counts these as somebody else's, which they are.
        """
        provider = self.shared_busy_provider
        if provider is None:
            return []
        # UTC bounds: a naive value means clinic time (`_ensure_tz`), and the query must not
        # depend on the caller's zone (SQLite compares wall clocks).
        windows = await provider(
            self._ensure_tz(start).astimezone(UTC), self._ensure_tz(end).astimezone(UTC)
        )
        return [
            {
                "id": None,
                "summary": None,
                "start": window.start.astimezone(self._tz).isoformat(),
                "end": window.end.astimezone(self._tz).isoformat(),
            }
            for window in windows
        ]

    def references_same_calendar(self, other: object) -> bool:
        """Identify the physical agenda without exporting credentials.

        Named calendar ids are global. The alias 'primary' refers to the connected
        account, so matching aliases alone must never merge two doctors' calendars.
        """
        if not isinstance(other, CalendarService) or self._calendar_id != other._calendar_id:
            return False
        if self._calendar_id != "primary":
            return True
        own = self._refresh_token_override or self._settings.GOOGLE_REFRESH_TOKEN
        theirs = other._refresh_token_override or other._settings.GOOGLE_REFRESH_TOKEN
        return bool(own and own == theirs)

    @classmethod
    def from_tenant_config(
        cls, config: "TenantRuntimeConfig", *, professional_id: UUID | None = None
    ) -> "CalendarService":
        """THE agenda-backend selection point: Google when a credential covers it, else local.

        Every factory point builds through here - the clinic's agenda directly, every
        professional's through `for_professional` (services/tenant_config.py::
        resolve_professional_calendar, ai/tools.py::_calendar_for_professional) - so the
        rule below has exactly one spelling:

          - `config.google_refresh_token` set -> Google Calendar, as before. That token
            is already the right one: the clinic's for its own agenda and in
            shared_account mode, the professional's own in per_professional mode
            (tenant_config.py::_professional_credential). A token Google has revoked or
            expired is still a token: the agenda stays Google and raises
            `GoogleTokenRevokedError` on use. Switching it to the local agenda instead
            would split one clinic's bookings across two agendas and double-book.
          - no token -> the secretarIA's own agenda (`LocalCalendarService`), keyed by
            tenant + owner. Never the env-var dev token: that fallback is only reached
            by a bare `CalendarService()` (dev scripts).

        The owner is `professional_id`, else `config.professional_id` - set by
        `load_tenant_config` for a clinic with exactly ONE active professional, whose
        agenda the clinic's then IS (the same resolution Google mode does through his
        calendar id and credential); None is the clinic's own agenda.

        The OAuth app (client_id / client_secret) belongs to the platform and
        is read from settings. Only the refresh_token and calendar_id come from
        the tenant row.
        """
        owner = professional_id if professional_id is not None else config.professional_id
        if not config.google_refresh_token:
            # Imported here: local_calendar subclasses this class.
            from secretaria.services.local_calendar import LocalCalendarService

            return LocalCalendarService.for_config(config, professional_id=owner)
        instance = cls()
        instance._tz = ZoneInfo(config.timezone)
        instance._calendar_id = config.google_calendar_id
        instance._refresh_token_override = config.google_refresh_token
        instance._business_hours = config.business_hours or {}
        instance._default_slot_minutes = config.appointment_duration_min or 30
        instance._tenant_id = config.tenant_id
        instance._owner_professional_id = owner
        instance._attach_shared_busy(config, owner)
        return instance

    @classmethod
    def for_professional(
        cls,
        tenant_config: "TenantRuntimeConfig",
        *,
        google_calendar_id: str | None = None,
        google_refresh_token: str | None = None,
        business_hours: dict | None = None,
        appointment_duration_min: int | None = None,
        professional_id: UUID | None = None,
    ) -> "CalendarService":
        """CalendarService for professional X under tenant config Y (contract v1 §10).

        Every keyword arg is an ALREADY-RESOLVED override (professional's own
        value, or None to keep the tenant's) — this performs pure
        substitution onto `tenant_config`, no fallback/decision logic of its
        own. The professional -> tenant -> env resolution chain lives in the
        caller: `services/tenant_config.py`'s per-professional helpers
        resolve the JSON config (business_hours/appointment_types), and its
        `get_professional_google_refresh_token` resolves the credential; the
        env fallback (`GOOGLE_REFRESH_TOKEN`) is still handled by
        `_build_service` itself when the resolved token is falsy, exactly
        like `from_tenant_config`.

        `google_calendar_id`/`google_refresh_token` falsy -> keep the
        tenant's own value.

        `business_hours` is the one argument where `None` and `{}` mean
        DIFFERENT things, and conflating them was a real bug:
          - `None` -> "no opinion", keep the tenant's own hours. That is what
            the caller passes when there is no tenant row to resolve against.
          - `{}`   -> the professional resolved to genuinely NO hours (their own
            override is empty, or closes every weekday). Honoured verbatim:
            substituting the clinic's hours here would resurrect exactly the
            legacy config the clinic deliberately emptied, on the
            patient-facing slot path. See the NULL-versus-EMPTY note in
            services/tenant_config.py.

        `professional_id` is WHOSE agenda this is. Google needs no such key (the
        calendar id and credential already name one), the secretarIA agenda does: it
        keys each doctor's own agenda by it (`from_tenant_config`). Every caller passes
        it; None keeps the tenant config's owner.
        """
        resolved = replace(
            tenant_config,
            google_calendar_id=google_calendar_id or tenant_config.google_calendar_id,
            google_refresh_token=google_refresh_token or tenant_config.google_refresh_token,
            business_hours=(
                tenant_config.business_hours if business_hours is None else business_hours
            ),
            appointment_duration_min=(
                appointment_duration_min or tenant_config.appointment_duration_min
            ),
        )
        return cls.from_tenant_config(resolved, professional_id=professional_id)

    def _build_service(self, *, timeout: float | None = None) -> Any:
        """The Google client. `timeout` (seconds, exclusive writes only - `_timed_copy`) gives
        its HTTP calls an explicit socket timeout; None keeps the library default, as always."""
        s = self._settings
        refresh_token = self._refresh_token_override or s.GOOGLE_REFRESH_TOKEN
        if not (s.GOOGLE_CLIENT_ID and s.GOOGLE_CLIENT_SECRET and refresh_token):
            raise RuntimeError(
                "Google Calendar credentials missing. Set GOOGLE_CLIENT_ID, "
                "GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN in .env first."
            )
        creds = Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=TOKEN_URI,
            client_id=s.GOOGLE_CLIENT_ID,
            client_secret=s.GOOGLE_CLIENT_SECRET,
            scopes=SCOPES,
        )
        # Force a refresh now so a bad/expired refresh_token fails here rather
        # than on the first real API call. A revoked/expired token raises
        # RefreshError; a network blip raises a transport error. Both mean the
        # calendar is unavailable, not that the caller did something wrong.
        try:
            creds.refresh(GoogleRequest())
        except RefreshError as exc:
            logger.error("calendar_token_refresh_failed", error=str(exc))
            if _is_invalid_grant(exc):
                # Expired or revoked: only a new OAuth consent brings it back.
                raise GoogleTokenRevokedError("Google Calendar refresh token rejected") from exc
            raise CalendarUnavailableError("Google Calendar refresh token rejected") from exc
        except _NETWORK_ERRORS as exc:
            logger.error("calendar_token_refresh_network_error", error=str(exc))
            raise CalendarUnavailableError("Google Calendar unreachable during auth") from exc
        if timeout is None:
            return build("calendar", "v3", credentials=creds, cache_discovery=False)
        import google_auth_httplib2
        import httplib2

        http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=timeout))
        return build("calendar", "v3", http=http, cache_discovery=False)

    def _client(self) -> Any:
        if self._service is None:
            self._service = self._build_service()
        return self._service

    @property
    def tzinfo(self) -> ZoneInfo:
        """The clinic-local timezone this service interprets naive times in."""
        return self._tz

    @property
    def default_slot_minutes(self) -> int:
        """The slot length this agenda walks when no service is named.

        The tenant's default, or - for a professional's agenda - the first active service's
        duration (`for_professional`). The AI availability tool reads it when the model names
        no service (ai/availability_tool.py).
        """
        return self._default_slot_minutes

    def _ensure_tz(self, dt: datetime) -> datetime:
        return dt if dt.tzinfo else dt.replace(tzinfo=self._tz)

    async def check_availability(
        self, start: datetime, end: datetime, max_results: int = DEFAULT_MAX_EVENTS
    ) -> list[dict]:
        """Return events overlapping [start, end) on the clinic calendar.

        Each item: {"id", "summary", "start", "end"} with RFC3339 strings.
        Empty list = window is free.

        Why events.list instead of freebusy.query: the calendar.events OAuth
        scope grants the events.* methods but NOT freebusy.query (which needs
        calendar.readonly / calendar / calendar.events.freebusy). Sticking to
        events.list keeps the grant narrow AND surfaces real summaries to the
        LLM, which it can quote back to the patient.

        `max_results` sizes the single events.list page. The default suits a
        one-day question; a multi-day window must raise it (see
        `list_available_days`) or the busy list silently truncates and free
        time gets reported where there is none.

        With a shared agenda (`shared_busy_provider`) the siblings' busy windows
        are appended as bare items (no id, no summary), so every reader built on
        this one - the slot walk, `has_conflict`/`is_slot_free`, the confirm
        re-check, the AI tool, hold/Pix promotion - sees them unchanged.
        """
        start_iso = self._ensure_tz(start).isoformat()
        end_iso = self._ensure_tz(end).isoformat()

        def _list() -> list[dict]:
            return self._events_page(start_iso, end_iso, max_results)[0]

        items = await asyncio.to_thread(_list)
        # TASK-101: an OPEN consultation's event leaves the busy list (its slot is offered to
        # others); `list_events` - the clinic's agenda - keeps it.
        items = await without_hidden_events(
            getattr(self, "_tenant_id", None),
            items,
            owner_professional_id=getattr(self, "_owner_professional_id", None),
        )
        return items + await self._shared_busy_items(start, end)

    async def list_events(
        self, start: datetime, end: datetime, max_events: int = HUB_LIST_MAX_EVENTS
    ) -> list[dict]:
        """Every event overlapping [start, end) - the hub agenda's read.

        Same items and filtering as `check_availability`, but paged through
        `nextPageToken` until the window is exhausted or `max_events` is reached
        (logged as `calendar_events_list_truncated`). Slot availability keeps the
        single page above; only the agenda screen needs the whole window.
        """
        start_iso = self._ensure_tz(start).isoformat()
        end_iso = self._ensure_tz(end).isoformat()

        def _list_all() -> list[dict]:
            out: list[dict] = []
            token: str | None = None
            for _ in range(_HUB_LIST_MAX_PAGES):
                page_size = min(HUB_LIST_PAGE_SIZE, max_events - len(out))
                items, token = self._events_page(
                    start_iso, end_iso, page_size, token, with_notes=True
                )
                out.extend(items)
                if not token or len(out) >= max_events:
                    break
            if token:
                logger.warning(
                    "calendar_events_list_truncated", events=len(out), max_events=max_events
                )
            return out[:max_events]

        return await asyncio.to_thread(_list_all)

    def _events_page(
        self,
        start_iso: str,
        end_iso: str,
        max_results: int,
        page_token: str | None = None,
        *,
        with_notes: bool = False,
    ) -> tuple[list[dict], str | None]:
        """One events.list page (blocking): the timed, busy events and the next page's token.

        `with_notes`: the clinic's own agenda screen only (TASK-112). The availability read
        never carries what the clinic wrote about a patient.
        """
        calendar_id = self._calendar_id
        params: dict[str, Any] = {
            "calendarId": calendar_id,
            "timeMin": start_iso,
            "timeMax": end_iso,
            "singleEvents": True,
            "orderBy": "startTime",
            "maxResults": max_results,
        }
        if page_token:
            params["pageToken"] = page_token
        try:
            resp = self._client().events().list(**params).execute()
        except HttpError as exc:
            logger.error("calendar_events_list_http_error", error=str(exc))
            _raise_if_unavailable(exc)
            raise
        except _NETWORK_ERRORS as exc:
            logger.error("calendar_events_list_network_error", error=str(exc))
            raise CalendarUnavailableError("Google Calendar unreachable") from exc
        out: list[dict] = []
        for ev in resp.get("items", []):
            # transparency=="transparent" means the owner marked the event
            # as "free" - does not block time, do not report as conflict.
            if ev.get("transparency") == "transparent":
                continue
            # All-day events expose `date` only; skip them so personal
            # all-day reminders (birthdays etc.) on a primary calendar
            # don't block clinic-hour scheduling.
            ev_start = ev.get("start", {}).get("dateTime")
            ev_end = ev.get("end", {}).get("dateTime")
            if not (ev_start and ev_end):
                continue
            out.append(
                {
                    "id": ev.get("id"),
                    "summary": ev.get("summary"),
                    "start": ev_start,
                    "end": ev_end,
                    **(notes_item(ev.get("description")) if with_notes else {}),
                }
            )
        return out, resp.get("nextPageToken") or None

    def _windows_for_day(
        self, day_local: datetime, open_hour: int, close_hour: int
    ) -> list[tuple[datetime, datetime]]:
        """Resolve the availability windows for `day_local` (clinic-local).

        Uses the tenant's per-weekday business_hours when configured; otherwise
        falls back to a single [open_hour, close_hour) window (Fase A / dev).
        Returns an empty list for a closed day, and for a weekday the service is blocked on
        (`with_blocked_weekdays`) - checked first, so the 08-18 fallback never reopens it.
        """
        weekday_key = _WEEKDAY_KEYS[day_local.weekday()]
        if weekday_key in self._blocked_weekdays:
            return []
        configured = self._business_hours.get(weekday_key) if self._business_hours else None
        windows: list[tuple[datetime, datetime]] = []
        if configured:
            for w in configured:
                try:
                    sh, sm = (int(x) for x in str(w["start"]).split(":"))
                    eh, em = (int(x) for x in str(w["end"]).split(":"))
                except (KeyError, ValueError, TypeError):
                    continue
                start = day_local.replace(hour=sh, minute=sm, second=0, microsecond=0)
                end = day_local.replace(hour=eh, minute=em, second=0, microsecond=0)
                if start < end:
                    windows.append((start, end))
        elif self._business_hours:
            # business_hours is configured but this weekday has no windows ->
            # the clinic is closed that day. Do not fall back to 08-18.
            return []
        else:
            start = day_local.replace(hour=open_hour, minute=0, second=0, microsecond=0)
            end = day_local.replace(hour=close_hour, minute=0, second=0, microsecond=0)
            if start < end:
                windows.append((start, end))
        return sorted(windows)

    def _busy_ranges(self, events: list[dict]) -> list[tuple[datetime, datetime]]:
        """Turn `check_availability` items into clinic-local [start, end) pairs."""
        ranges: list[tuple[datetime, datetime]] = []
        for ev in events:
            try:
                bs = datetime.fromisoformat(ev["start"])
                be = datetime.fromisoformat(ev["end"])
            except (KeyError, ValueError):
                continue
            ranges.append((self._ensure_tz(bs), self._ensure_tz(be)))
        return ranges

    def _ensure_ranges(
        self, ranges: list[tuple[datetime, datetime]] | None
    ) -> list[tuple[datetime, datetime]]:
        """Clinic-local, tz-aware copies of externally supplied busy windows."""
        return [(self._ensure_tz(start), self._ensure_tz(end)) for start, end in ranges or []]

    def _walk_free_slots(
        self,
        windows: list[tuple[datetime, datetime]],
        busy_ranges: list[tuple[datetime, datetime]],
        delta: timedelta,
        now: datetime,
        max_slots: int,
        snap_after_busy: bool = False,
    ) -> list[dict]:
        """Free slots inside `windows`, given an already-fetched busy list.

        Pure (no I/O) so the same walk answers both "which times are free on
        this day?" (`list_free_slots`) and "does this day have ANY free time?"
        (`list_available_days`, with max_slots=1) off ONE calendar read.

        `snap_after_busy` (TASK-089, the doctor's buffer between consultations): a slot that
        overlaps taken time makes the walk JUMP to the end of that taken time instead of
        advancing one slot, so the first time after a consultation (plus its buffer) is
        offered exactly there (08:00-08:30 + 5 min => 08:35), not at the next point of a grid
        that starts at opening time. No free start is ever skipped: a slot starting between
        the blocked one and the end of the taken time would overlap that time as well. Off
        (the default) the walk is the fixed grid it always was.
        """
        slots: list[dict] = []
        for window_start, window_end in windows:
            cursor = window_start
            while cursor + delta <= window_end and len(slots) < max_slots:
                slot_end = cursor + delta
                if cursor < now:
                    cursor = slot_end
                    continue
                blockers = [be for bs, be in busy_ranges if bs < slot_end and be > cursor]
                overlaps = bool(blockers)
                if overlaps and snap_after_busy:
                    # Back to the walk's own zone: an agenda row's window may come in UTC and the
                    # slot's label/ISO are the cursor's wall clock.
                    cursor = max(blockers).astimezone(cursor.tzinfo)
                    continue
                if not overlaps:
                    slots.append(
                        {
                            # Naive ISO (no tz) so it round-trips through the LLM
                            # exactly like check_availability / create_event inputs.
                            "start": cursor.replace(tzinfo=None).isoformat(timespec="minutes"),
                            "end": slot_end.replace(tzinfo=None).isoformat(timespec="minutes"),
                            "label": cursor.strftime("%H:%M"),
                        }
                    )
                cursor = slot_end
            if len(slots) >= max_slots:
                break
        return slots

    async def list_free_slots(
        self,
        day: datetime,
        slot_minutes: int | None = None,
        open_hour: int = 8,
        close_hour: int = 18,
        max_slots: int = 6,
        extra_busy: list[tuple[datetime, datetime]] | None = None,
        snap_after_busy: bool = False,
    ) -> list[dict]:
        """Return free [start, end) slots on `day` within business hours.

        Walks each availability window for the weekday (per-tenant
        business_hours when set, else a fixed 08-18 fallback) in `slot_minutes`
        increments and keeps slots that do not overlap with any busy event on
        the calendar. Returns up to `max_slots` slots so the UI list message
        stays under WhatsApp's 10-row cap. `slot_minutes` defaults to the
        tenant's configured appointment duration.

        `extra_busy` is time that is taken but Google does not know about - the slots other
        conversations HOLD while they wait for a code or a Pix (`services/booking_hold.py`).
        It joins the busy list BEFORE the walk, so `max_slots` counts only really free slots
        (filtering afterwards could leave the list empty while later slots are free).
        """
        day_local = self._ensure_tz(day)
        windows = self._windows_for_day(day_local, open_hour, close_hour)
        if not windows:
            return []

        busy = await self.check_availability(windows[0][0], windows[-1][1])
        return self._walk_free_slots(
            windows,
            self._busy_ranges(busy) + self._ensure_ranges(extra_busy),
            timedelta(minutes=slot_minutes or self._default_slot_minutes),
            # Never offer a slot that has already started (matters for "hoje").
            datetime.now(self._tz),
            max_slots,
            snap_after_busy=snap_after_busy,
        )

    async def list_available_days(
        self,
        start_day: datetime,
        days: int,
        slot_minutes: int | None = None,
        open_hour: int = 8,
        close_hour: int = 18,
        extra_busy: list[tuple[datetime, datetime]] | None = None,
        snap_after_busy: bool = False,
    ) -> list[datetime]:
        """Days in [start_day, start_day + `days`) with at least one free slot.

        `snap_after_busy` is `list_free_slots`'s (TASK-089): the same walk, so the day list and
        the day's time list agree.

        Returns clinic-local midnight datetimes, in chronological order, ready
        to hand straight back to `list_free_slots(day=...)`. Days the clinic is
        closed on, and days whose every slot is taken or already past, are
        absent — which is exactly what makes a tappable day list honest.

        Costs ONE events.list call for the WHOLE window (`DAY_SCAN_MAX_EVENTS`
        page size), never one per day: the per-day walk afterwards is pure
        arithmetic on that single busy list. A day-at-a-time implementation
        would turn one patient turn into ~20 Google round-trips.
        """
        delta = timedelta(minutes=slot_minutes or self._default_slot_minutes)
        first = self._ensure_tz(start_day).replace(hour=0, minute=0, second=0, microsecond=0)
        day_windows: list[tuple[datetime, list[tuple[datetime, datetime]]]] = []
        for offset in range(max(days, 0)):
            day_local = first + timedelta(days=offset)
            windows = self._windows_for_day(day_local, open_hour, close_hour)
            if windows:
                day_windows.append((day_local, windows))
        if not day_windows:
            return []

        busy = await self.check_availability(
            day_windows[0][1][0][0],
            day_windows[-1][1][-1][1],
            max_results=DAY_SCAN_MAX_EVENTS,
        )
        busy_ranges = self._busy_ranges(busy) + self._ensure_ranges(extra_busy)
        now = datetime.now(self._tz)
        return [
            day_local
            for day_local, windows in day_windows
            if self._walk_free_slots(
                windows, busy_ranges, delta, now, max_slots=1, snap_after_busy=snap_after_busy
            )
        ]

    async def list_free_slots_by_day(
        self,
        start_day: datetime,
        days: int,
        slot_minutes: int | None = None,
        open_hour: int = 8,
        close_hour: int = 18,
        max_slots_per_day: int = 96,
        extra_busy: list[tuple[datetime, datetime]] | None = None,
        snap_after_busy: bool = False,
    ) -> list[tuple[datetime, list[dict]]]:
        """Every free slot of every day in [start_day, start_day + `days`), off ONE read.

        `list_available_days` and `list_free_slots` in a single answer: (clinic-local midnight,
        that day's slot dicts) for each day with at least one free slot, in order. What the
        Portal's calendar shows under a day the moment the patient taps it, with no second
        question to the server.

        Same single events.list call as `list_available_days`. The walk of each day only looks
        at the busy time that touches that day, so the cost does not grow with the product of
        slots and events.
        """
        delta = timedelta(minutes=slot_minutes or self._default_slot_minutes)
        first = self._ensure_tz(start_day).replace(hour=0, minute=0, second=0, microsecond=0)
        day_windows: list[tuple[datetime, list[tuple[datetime, datetime]]]] = []
        for offset in range(max(days, 0)):
            day_local = first + timedelta(days=offset)
            windows = self._windows_for_day(day_local, open_hour, close_hour)
            if windows:
                day_windows.append((day_local, windows))
        if not day_windows:
            return []

        busy = await self.check_availability(
            day_windows[0][1][0][0],
            day_windows[-1][1][-1][1],
            max_results=DAY_SCAN_MAX_EVENTS,
        )
        busy_ranges = self._busy_ranges(busy) + self._ensure_ranges(extra_busy)
        now = datetime.now(self._tz)
        out: list[tuple[datetime, list[dict]]] = []
        for day_local, windows in day_windows:
            opens, closes = windows[0][0], windows[-1][1]
            day_busy = [(bs, be) for bs, be in busy_ranges if bs < closes and be > opens]
            slots = self._walk_free_slots(
                windows,
                day_busy,
                delta,
                now,
                max_slots=max_slots_per_day,
                snap_after_busy=snap_after_busy,
            )
            if slots:
                out.append((day_local, slots))
        return out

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
        """Create an event on the clinic's calendar. Returns the inserted event.

        `event_id` makes the insert IDEMPOTENT: Google accepts an id chosen by the client
        (lowercase base32hex, 5-1024 chars) and answers 409 when it already exists, so a retry
        of the same promotion finds the event it created instead of duplicating it. A 409 is
        therefore success: the existing event is fetched and returned. Without `event_id` the
        behaviour is exactly what it always was.
        The connect-time sync also uses this id to avoid copying a local event twice.

        `exclusive=True` goes through `exclusive_write` when this agenda
        `supports_exclusive_write` (a shared person's agenda), and is ignored otherwise.
        """
        if exclusive and self.supports_exclusive_write:
            return await self.exclusive_write(
                start,
                end,
                lambda calendar: calendar.create_event(
                    start, end, summary, description, reminders, event_id=event_id
                ),
                ignore_event_id=event_id,
            )
        start_dt = self._ensure_tz(start)
        end_dt = self._ensure_tz(end)
        tz_name = str(self._tz)
        body = {
            "summary": summary,
            "description": description,
            "reminders": {
                "useDefault": False,
                "overrides": DEFAULT_EVENT_REMINDERS if reminders is None else reminders,
            },
            "start": {"dateTime": start_dt.isoformat(), "timeZone": tz_name},
            "end": {"dateTime": end_dt.isoformat(), "timeZone": tz_name},
        }
        if event_id is not None:
            body["id"] = event_id
        location = getattr(self, "_location", None)
        if location:
            # TASK-083: where the visit happens, on an agenda scoped to a unit (`with_unit`).
            body["location"] = location
        calendar_id = self._calendar_id

        def _insert() -> dict:
            try:
                return (
                    self._client()
                    .events()
                    .insert(calendarId=calendar_id, body=body)
                    .execute()
                )
            except HttpError as exc:
                if event_id and getattr(getattr(exc, "resp", None), "status", None) == 409:
                    logger.info("calendar_event_id_already_exists", event_id=event_id)
                    existing = (
                        self._client()
                        .events()
                        .get(calendarId=calendar_id, eventId=event_id)
                        .execute()
                    )
                    if existing.get("status") == "cancelled":
                        # The id belongs to an event somebody deleted: Google never frees it,
                        # and handing it back would point an appointment at a dead event.
                        raise CalendarUnavailableError("event id is taken") from exc
                    return existing
                logger.error("calendar_insert_http_error", error=str(exc))
                _raise_if_unavailable(exc)
                raise
            except _NETWORK_ERRORS as exc:
                logger.error("calendar_insert_network_error", error=str(exc))
                raise CalendarUnavailableError("Google Calendar unreachable") from exc

        event = await asyncio.to_thread(_insert)
        logger.info("calendar_event_created", event_id=event.get("id"))
        return event

    async def update_event(
        self,
        event_id: str,
        start: datetime,
        end: datetime,
        *,
        exclusive: bool = False,
    ) -> dict:
        """Move an existing event to a new [start, end) window. Returns the updated event.

        `exclusive=True`: see `create_event` (the event itself never blocks its own move).
        """
        exclusive = exclusive and self.supports_exclusive_write
        if self._handles_local_ids(event_id):
            event_id, local = await self._local_event_target(event_id)
            if local is not None:
                # Exclusive THERE, outside any lock of ours (see `exclusive_write`).
                if exclusive:
                    return await local.update_event(event_id, start, end, exclusive=True)
                return await local.update_event(event_id, start, end)
        body = self._window_body(start, end)
        if exclusive:
            return await self.exclusive_write(
                start,
                end,
                lambda calendar: calendar._patch_event(event_id, body),
                ignore_event_id=event_id,
            )
        return await self._patch_event(event_id, body)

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
        """Move an event AND rewrite its title and description (TASK-032 R6, "Alterar Dados").

        The same single patch `update_event` does, plus the two fields that carry the
        service, the convênio and the attendee - so editing any of them leaves the doctor's
        agenda telling the truth. `exclusive=True`: see `update_event`.
        """
        exclusive = exclusive and self.supports_exclusive_write
        if self._handles_local_ids(event_id):
            event_id, local = await self._local_event_target(event_id)
            if local is not None:
                if exclusive:
                    return await local.update_event_details(
                        event_id, start, end, summary, description, exclusive=True
                    )
                return await local.update_event_details(event_id, start, end, summary, description)
        # TASK-112: the rebuilt description knows nothing of the clinic's note; carry it over.
        description = with_notes(description, await carried_notes(self, event_id))
        body = self._window_body(start, end)
        body["summary"] = summary
        body["description"] = description
        if exclusive:
            return await self.exclusive_write(
                start,
                end,
                lambda calendar: calendar._patch_event(event_id, body),
                ignore_event_id=event_id,
            )
        return await self._patch_event(event_id, body)

    async def rename_event(self, event_id: str, summary: str) -> dict:
        """Change the title only. The time is never sent: whoever just moved the event keeps
        their move (TASK-133)."""
        if self._handles_local_ids(event_id):
            event_id, local = await self._local_event_target(event_id)
            if local is not None:
                return await local.rename_event(event_id, summary)
        return await self._patch_event(event_id, {"summary": summary})

    def _window_body(self, start: datetime, end: datetime) -> dict:
        tz_name = str(self._tz)
        return {
            "start": {"dateTime": self._ensure_tz(start).isoformat(), "timeZone": tz_name},
            "end": {"dateTime": self._ensure_tz(end).isoformat(), "timeZone": tz_name},
        }

    async def _patch_event(self, event_id: str, body: dict) -> dict:
        calendar_id = self._calendar_id

        def _patch() -> dict:
            try:
                return (
                    self._client()
                    .events()
                    .patch(calendarId=calendar_id, eventId=event_id, body=body)
                    .execute()
                )
            except HttpError as exc:
                logger.error("calendar_patch_http_error", error=str(exc))
                _raise_if_unavailable(exc)
                raise
            except _NETWORK_ERRORS as exc:
                logger.error("calendar_patch_network_error", error=str(exc))
                raise CalendarUnavailableError("Google Calendar unreachable") from exc

        event = await asyncio.to_thread(_patch)
        logger.info("calendar_event_updated", event_id=event_id)
        return event

    async def is_slot_free(
        self, start: datetime, end: datetime, *, ignore_event_id: str | None = None
    ) -> bool:
        """Whether [start, end) is bookable: in the future, inside the hours, nothing overlapping.

        Unlike `list_free_slots` this does NOT require `start` to sit on the service-length
        grid: an existing appointment keeps its time when only its doctor or service changes,
        and that time may be off the new grid. `ignore_event_id` names the event being
        edited, so an appointment never "conflicts" with itself. Raises
        `CalendarUnavailableError` like the other reads.
        """
        # On the clinic's clock: the hours are read off it, and the console's times arrive in UTC.
        start_dt = self._ensure_tz(start).astimezone(self._tz)
        end_dt = self._ensure_tz(end).astimezone(self._tz)
        if start_dt <= datetime.now(self._tz):
            return False
        windows = self._windows_for_day(start_dt, 8, 18)
        if not any(
            window_start <= start_dt and end_dt <= window_end
            for window_start, window_end in windows
        ):
            return False
        return not await self.has_conflict(start_dt, end_dt, ignore_event_id=ignore_event_id)

    async def has_conflict(
        self, start: datetime, end: datetime, *, ignore_event_id: str | None = None
    ) -> bool:
        """Whether anything on THIS agenda already overlaps [start, end).

        Only the busy half of `is_slot_free`: no business-hours or "already started" test,
        because the question is asked about a time the slot list ITSELF offered a moment
        ago - the one thing that can have changed since is somebody else's event. Same read
        (`check_availability`) and the same busy parsing (`_busy_ranges`) the slot walk
        uses, so "taken" here means exactly what "not listed" means there.
        `ignore_event_id` is the patient's own event when it is the one being moved. Raises
        `CalendarUnavailableError` like the other reads.
        """
        start_dt, end_dt = self._ensure_tz(start), self._ensure_tz(end)
        events = await self.check_availability(start_dt, end_dt)
        # A sibling's window has no id: it must never match "no event to ignore" (None).
        busy = self._busy_ranges(
            [ev for ev in events if ignore_event_id is None or ev.get("id") != ignore_event_id]
        )
        return any(busy_start < end_dt and busy_end > start_dt for busy_start, busy_end in busy)

    async def add_attendee(self, event_id: str, email: str) -> dict:
        """Invite `email` to an existing event; Google notifies them. Idempotent.

        Reads the current attendee list first (a PATCH replaces the list, so
        sending only the new one would drop anyone already invited) and does
        nothing when the address is already there.
        """
        if self._handles_local_ids(event_id):
            event_id, local = await self._local_event_target(event_id)
            if local is not None:
                return await local.add_attendee(event_id, email)
        calendar_id = self._calendar_id

        def _patch() -> dict:
            try:
                client = self._client()
                current = (
                    client.events().get(calendarId=calendar_id, eventId=event_id).execute()
                )
                attendees = list(current.get("attendees") or [])
                if any((a.get("email") or "").lower() == email.lower() for a in attendees):
                    return current
                attendees.append({"email": email})
                return (
                    client.events()
                    .patch(
                        calendarId=calendar_id,
                        eventId=event_id,
                        body={"attendees": attendees},
                        sendUpdates="all",
                    )
                    .execute()
                )
            except HttpError as exc:
                logger.error("calendar_add_attendee_http_error", error_type=type(exc).__name__)
                _raise_if_unavailable(exc)
                raise
            except _NETWORK_ERRORS as exc:
                logger.error("calendar_add_attendee_network_error", error_type=type(exc).__name__)
                raise CalendarUnavailableError("Google Calendar unreachable") from exc

        return await asyncio.to_thread(_patch)

    async def cancel_event(self, event_id: str) -> bool:
        """Delete an event by id. 404/410 are treated as success (idempotent).

        Returns True when THIS calendar held the event and deleted it, False when it
        answered 404/410. Callers that only need the idempotent success ignore the
        value; the hub's cancel/release need it, because "not on this calendar" is not
        "gone" once a clinic has one agenda per professional (api/hub/calendar.py).
        """
        if self._handles_local_ids(event_id):
            event_id, local = await self._local_event_target(event_id)
            if local is not None:
                return await local.cancel_event(event_id)
        calendar_id = self._calendar_id

        def _delete() -> bool:
            try:
                self._client().events().delete(
                    calendarId=calendar_id, eventId=event_id
                ).execute()
            except HttpError as exc:
                if exc.resp.status in _EVENT_GONE_HTTP_STATUSES:
                    logger.info("calendar_event_already_gone", event_id=event_id)
                    return False
                logger.error("calendar_delete_http_error", error=str(exc))
                _raise_if_unavailable(exc)
                raise
            except _NETWORK_ERRORS as exc:
                logger.error("calendar_delete_network_error", error=str(exc))
                raise CalendarUnavailableError("Google Calendar unreachable") from exc
            return True

        deleted = await asyncio.to_thread(_delete)
        logger.info("calendar_event_cancelled", event_id=event_id)
        return deleted

    async def get_event(self, event_id: str) -> dict | None:
        """The event as Google holds it, or None when THIS calendar has no such id (404/410).

        Read by the connect-time sync to recover a push whose id Google already holds.
        Raises `CalendarUnavailableError` like the other reads.
        """
        if self._handles_local_ids(event_id):
            event_id, local = await self._local_event_target(event_id)
            if local is not None:
                return await local.get_event(event_id)
        calendar_id = self._calendar_id

        def _get() -> dict | None:
            try:
                return (
                    self._client().events().get(calendarId=calendar_id, eventId=event_id).execute()
                )
            except HttpError as exc:
                if exc.resp.status in _EVENT_GONE_HTTP_STATUSES:
                    return None
                logger.error("calendar_get_http_error", error=str(exc))
                _raise_if_unavailable(exc)
                raise
            except _NETWORK_ERRORS as exc:
                logger.error("calendar_get_network_error", error=str(exc))
                raise CalendarUnavailableError("Google Calendar unreachable") from exc

        return await asyncio.to_thread(_get)

    def _handles_local_ids(self, event_id: object) -> bool:
        """Whether `event_id` is a secretarIA-agenda id THIS Google agenda must route."""
        return self._tenant_id is not None and is_local_event_id(event_id)

    async def _local_event_target(
        self, event_id: str
    ) -> tuple[str, "LocalCalendarService | None"]:
        """Where a `loc_` event lives now that this agenda is Google's.

        A clinic that booked on the secretarIA agenda and then connected Google keeps
        appointments whose `google_event_id` is a `loc_` id: the past ones (never
        pushed), and any future one the connect-time sync could not push yet. Google
        does not know that id - asking it would answer 400 and fail a cancel the
        clinic is entitled to. So: an event already pushed is acted on through its
        Google copy (the id is swapped, Google answers); one never pushed is acted on
        where it is, the secretarIA agenda (the local service is returned).
        """
        from secretaria.services.local_calendar import LocalCalendarService, google_copy_id

        copy_id = await google_copy_id(self._tenant_id, event_id)
        if copy_id:
            return copy_id, None
        return event_id, LocalCalendarService.mirroring(self)

    async def create_secondary_calendar(self, summary: str) -> dict:
        """Create a NEW secondary Google Calendar via `calendars.insert`.

        shared_account mode (docs/CHECKPOINT_google_calendar_modes.md): the
        caller builds this CalendarService with the CLINIC's own credentials
        (`services/tenant_config.py::ensure_professional_secondary_calendar`)
        so the new calendar is created inside the clinic's connected Google
        account, where it shows up in that account's calendar sidebar. This
        method itself does no tenant/professional resolution or persistence —
        it is a pure Google API call, same layering as every other method
        here; the orchestration (idempotency check, persisting the returned
        id onto `Professional.google_calendar_id`) lives in
        `services/tenant_config.py`.

        Returns the inserted calendar resource (its `"id"` is the calendarId
        to persist). Requires the `calendar.app.created` OAuth scope — a
        token that predates it raises `GoogleScopeInsufficientError` (checked
        BEFORE the generic outage mapping), never `CalendarUnavailableError`
        nor an unhandled 500.
        """
        body = {"summary": summary, "timeZone": str(self._tz)}

        def _insert() -> dict:
            try:
                return self._client().calendars().insert(body=body).execute()
            except HttpError as exc:
                logger.error("calendar_secondary_insert_http_error", error=str(exc))
                _raise_if_scope_insufficient(exc)
                _raise_if_unavailable(exc)
                raise
            except _NETWORK_ERRORS as exc:
                logger.error("calendar_secondary_insert_network_error", error=str(exc))
                raise CalendarUnavailableError("Google Calendar unreachable") from exc

        calendar = await asyncio.to_thread(_insert)
        logger.info("calendar_secondary_created", calendar_id=calendar.get("id"), summary=summary)
        return calendar


# --------------------------------------------------------------------------
# TASK-083 spec §7.4: the staff's view of a shared person's agenda
# --------------------------------------------------------------------------


def own_agenda_view(calendar: Any) -> Any:
    """`calendar.own_agenda_view()` for a real agenda; anything else (a test double) as is."""
    return calendar.own_agenda_view() if isinstance(calendar, CalendarService) else calendar


async def overlaps_other_agenda(calendar: Any, start: datetime, end: datetime) -> bool:
    """Whether [start, end) overlaps the doctor's busy time at ANOTHER clinic sharing his
    agenda - the hub's warning, never a refusal. False (and no read) without one."""
    if not isinstance(calendar, CalendarService):
        return False
    return await calendar.overlaps_shared_busy(start, end)
