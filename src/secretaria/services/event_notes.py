"""The clinic's own note on a consultation, kept inside the event's description (TASK-112).

"Observação" of the agenda's "Nova consulta" has no column: it lives where the doctor already
reads it, the last labelled part of the event's description ("Observações: ..."). This module is
the only place that writes and reads that part, so:

* the console's agenda shows it back (`notes_item`, in the clinic-only `list_events` reads);
* a change that rebuilds the description, or puts the consultation on a new event (another
  doctor's agenda, a slot released and booked again), keeps it (`with_notes` + `carried_notes` /
  `notes_of`). A cancelled event still answers with its description.

It may hold clinical or personal text: staff only. No patient message, no AI read and no log
carries it.
"""

from typing import Any

from secretaria.core.logging import get_logger

logger = get_logger(__name__)

NOTES_LABEL = "Observações:"
NOTES_MAX_LENGTH = 1000


def notes_of(description: Any) -> str | None:
    """The note inside `description`: everything after the label that starts a line, or None."""
    if not isinstance(description, str):
        return None
    lines = description.split("\n")
    for index, line in enumerate(lines):
        if line.startswith(NOTES_LABEL):
            text = "\n".join([line[len(NOTES_LABEL) :], *lines[index + 1 :]]).strip()
            return text or None
    return None


def with_notes(description: str, notes: str | None) -> str:
    """`description` carrying `notes` as its last part; unchanged without one, or when it already
    carries its own."""
    text = (notes or "").strip()
    if not text or notes_of(description) is not None:
        return description
    return f"{description}\n{NOTES_LABEL} {text}" if description else f"{NOTES_LABEL} {text}"


def notes_item(description: Any) -> dict[str, str]:
    """The agenda item's `notes` key, only when the event has a note."""
    notes = notes_of(description)
    return {"notes": notes} if notes else {}


async def carried_notes(calendar: Any | None, event_id: str | None) -> str | None:
    """The note the event has now, for a description about to be rebuilt. `calendar` is the
    agenda that holds (or held) the event.

    Best effort: the change the person asked for matters more than the note, so a failed read is
    logged (type only) and answers None. An agenda that is down fails the write itself next.
    """
    if calendar is None or not event_id:
        return None
    try:
        event = await calendar.get_event(event_id)
    except Exception as exc:  # noqa: BLE001 - see the docstring
        logger.warning("event_notes_read_failed", error_type=type(exc).__name__)
        return None
    return notes_of(event.get("description")) if isinstance(event, dict) else None
