"""The clinic's BLOCK: a window nobody is booked in, and a row with no patient (TASK-112).

One block lives on one agenda, because a professional's patients are offered only what HIS agenda
has free. Blocking everyone is therefore one block per professional, all or nothing: a clinic told
"closed" while one agenda stayed open would only find out from the patient at the door.
"""

from dataclasses import dataclass
from datetime import datetime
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

logger = get_logger(__name__)


@dataclass(frozen=True)
class BlockTarget:
    """Whose agenda takes a block, and that agenda. `professional_id` None = the clinic's own."""

    professional_id: UUID | None
    name: str
    calendar: Any


class BlockAllFailed(Exception):
    """One agenda refused, so none is blocked; the refusal itself is `__cause__`."""

    def __init__(self, name: str, *, taken_back: bool) -> None:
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


async def _take_back(written: list[tuple[BlockTarget, dict]]) -> bool:
    """Undo every event already written; True when none was left behind."""
    clean = True
    for target, event in written:
        try:
            await target.calendar.cancel_event(event.get("id", ""))
        except Exception as exc:  # noqa: BLE001 - the first failure is what the caller raises
            clean = False
            logger.error(
                "block_all_event_orphaned",
                professional_id=str(target.professional_id),
                error_type=type(exc).__name__,
            )
    return clean


async def block_all(
    session: AsyncSession,
    tenant_id: UUID,
    targets: list[BlockTarget],
    *,
    start: datetime,
    end: datetime,
    summary: str,
    description: str,
) -> list[Appointment]:
    """The same block on every agenda of `targets`. Commits. Raises with no row written."""
    written: list[tuple[BlockTarget, dict]] = []
    for target in targets:
        try:
            event = await target.calendar.create_event(
                start=start, end=end, summary=summary, description=description
            )
        except Exception as exc:
            logger.warning(
                "block_all_refused",
                professional_id=str(target.professional_id),
                error_type=type(exc).__name__,
            )
            raise BlockAllFailed(target.name, taken_back=await _take_back(written)) from exc
        written.append((target, event))
    rows = [block_row(tenant_id, t.professional_id, event, start, end) for t, event in written]
    session.add_all(rows)
    try:
        await session.commit()
    except Exception:
        await session.rollback()
        await _take_back(written)
        raise
    for row in rows:
        await session.refresh(row)
    return rows
