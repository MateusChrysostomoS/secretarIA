"""The clinic's BLOCK: a window nobody is booked in, and a row with no patient (TASK-112).

One block lives on one agenda, because a professional's patients are offered only what HIS agenda
has free. Blocking everyone, or several days, is therefore one block per professional and day, all
or nothing: a clinic told "closed" while one agenda or day stayed open would only find out from the
patient at the door.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.logging import get_logger
from secretaria.models import Appointment, AppointmentStatus
from secretaria.services.agenda import BLOCK_APPOINTMENT_TYPE
from secretaria.services.appointment_calendar_origin import (
    CALENDAR_SOURCE_CLINIC,
    CALENDAR_SOURCE_PROFESSIONAL,
)
from secretaria.services.appointment_status import SOURCE_HUB, log_status_transition

logger = get_logger(__name__)

Window = tuple[datetime, datetime]


@dataclass(frozen=True)
class BlockTarget:
    """Whose agenda takes a block, and that agenda. `professional_id` None = the clinic's own."""

    professional_id: UUID | None
    name: str | None
    calendar: Any


class BlockAllFailed(Exception):
    """One agenda refused, so none is blocked; the refusal itself is `__cause__`."""

    def __init__(self, name: str | None, *, taken_back: bool) -> None:
        super().__init__("block_all_failed")
        self.name = name
        # False: an agenda that had already taken the block would not give it back.
        self.taken_back = taken_back


def block_row(
    tenant_id: UUID, professional_id: UUID | None, event: dict, start: datetime, end: datetime
) -> Appointment:
    return Appointment(
        tenant_id=tenant_id,
        professional_id=professional_id,
        google_calendar_source=(
            CALENDAR_SOURCE_PROFESSIONAL if professional_id is not None else CALENDAR_SOURCE_CLINIC
        ),
        patient_id=None,
        google_event_id=event.get("id", ""),
        google_event_link=event.get("htmlLink"),
        appointment_type=BLOCK_APPOINTMENT_TYPE,
        start_at=start,
        end_at=end,
        phone=None,
        status=AppointmentStatus.SCHEDULED,
    )


@dataclass
class _Written:
    """What one agenda took, in the order of the windows asked for."""

    target: BlockTarget
    events: list[tuple[Window, dict]] = field(default_factory=list)
    refusal: Exception | None = None


async def _take_back(written: _Written) -> bool:
    """Undo every event already written on one agenda; True when none was left behind."""
    clean = True
    for _, event in written.events:
        try:
            await written.target.calendar.cancel_event(event.get("id", ""))
        except Exception as exc:  # noqa: BLE001 - the first failure is what the caller raises
            clean = False
            logger.error(
                "block_all_event_orphaned",
                professional_id=str(written.target.professional_id),
                error_type=type(exc).__name__,
            )
    return clean


async def _take_all_back(agendas: list[_Written]) -> bool:
    return all(await asyncio.gather(*(_take_back(w) for w in agendas)))


async def block_all(
    session: AsyncSession,
    tenant_id: UUID,
    targets: list[BlockTarget],
    windows: list[Window],
    *,
    summary: str,
    description: str,
) -> list[Appointment]:
    """Every window of `windows` on every agenda of `targets`, or nothing. Commits.

    The agendas are written side by side, each one window at a time: a month for a whole clinic
    would otherwise outlast the request.
    """
    agendas = [_Written(target) for target in targets]

    async def _write(written: _Written) -> None:
        for start, end in windows:
            if any(w.refusal for w in agendas):
                return  # all of it is going to be undone
            try:
                event = await written.target.calendar.create_event(
                    start=start, end=end, summary=summary, description=description
                )
            except Exception as exc:  # noqa: BLE001 - raised below, once every agenda has stopped
                logger.warning(
                    "block_all_refused",
                    professional_id=str(written.target.professional_id),
                    error_type=type(exc).__name__,
                )
                written.refusal = exc
                return
            written.events.append(((start, end), event))

    await asyncio.gather(*(_write(w) for w in agendas))
    refused = next((w for w in agendas if w.refusal), None)
    if refused is not None:
        taken_back = await _take_all_back(agendas)
        raise BlockAllFailed(refused.target.name, taken_back=taken_back) from refused.refusal
    rows = [
        block_row(tenant_id, w.target.professional_id, event, start, end)
        for w in agendas
        for (start, end), event in w.events
    ]
    session.add_all(rows)
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        await _take_all_back(agendas)
        raise
    for row in rows:
        await session.refresh(row)
    return rows


def is_block(appt: Appointment) -> bool:
    """A window the clinic closed: never a consultation, which has a patient to warn."""
    return appt.appointment_type == BLOCK_APPOINTMENT_TYPE and appt.patient_id is None


async def remove_blocks(
    session: AsyncSession,
    rows: list[Appointment],
    delete_event: Callable[[Appointment], Awaitable[None]],
) -> list[tuple[Appointment, Exception]]:
    """Free the agenda of each block of `rows`; returns the ones that would not be freed.

    Commits one by one, unlike `block_all`: an agenda that was freed stays freed and its row says
    so, and asking again (the removed rows are skipped) only touches what is left.
    """
    failed: list[tuple[Appointment, Exception]] = []
    for row in rows:
        if row.status == AppointmentStatus.CANCELLED:
            continue
        try:
            if row.google_event_id:
                await delete_event(row)
        except Exception as exc:  # noqa: BLE001 - every other agenda still gets its turn
            logger.warning(
                "block_remove_refused",
                appointment_id=str(row.id),
                error_type=type(exc).__name__,
            )
            failed.append((row, exc))
            continue
        previous = row.status
        row.status = AppointmentStatus.CANCELLED
        row.updated_at = datetime.now(UTC)
        log_status_transition(
            appointment_id=row.id,
            tenant_id=row.tenant_id,
            old_status=previous,
            new_status=AppointmentStatus.CANCELLED,
            source=SOURCE_HUB,
            idempotency_key=f"block_remove:{row.id}",
        )
        await session.commit()
    return failed
