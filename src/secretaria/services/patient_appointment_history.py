"""A patient's whole appointment history, for the Brain-Message console's context panel (TASK-110).

`GET /tenants/me/conversations/{id}/appointments` (api/hub/conversations.py) answers "what has
this patient booked, ever?": every appointment of the conversation's patient, in EVERY status
(cancelled and missed ones included - the clinic decides what matters), past and upcoming
alike. It is the read behind the panel's appointment history; nothing here writes.

The appointment's own column says who is attended (`Appointment.attendee_name`, see
services/attendee.py): NULL means the patient themself, a name means a booking the patient made
for someone else. The route splits on it; this module only carries the name through.

Scope - NONE by role. Every viewer of the conversation sees the patient's whole history in this
clinic, a colleague's appointments included: a doctor restricted to his own agenda
(services/agenda_visibility.py) is not narrowed here. That is the owner's decision (2026-12-02,
"Ver todas"); the first version of this route cut him to his own professional's rows. The
conversation itself is open to everyone at the clinic, so the history is no wider than the
transcript beside it. The clinic boundary stays: see below.

Tenant isolation: every read is filtered by `tenant_id` - the appointments, the professional and
unit names and the plan names - so an id that points at another clinic (a corrupted or forged
row) resolves to nothing, never to that clinic's name.

Rows without a `start_at` are left out: they cannot be placed on a day. Every writer records one
since migration e1a2b3c4d5e6 (2026-06-09), which added the column nullable without a backfill -
an older row has none and does not appear.

A released slot ("em aberto", TASK-101: still a LIVE status, `open_until` in the future) carries
`open_until`: the clinic has already put it on offer to other patients, so the console must not
present it as a plain confirmed booking.

The same body is served to the patient themself (TASK-113): `GET /internal/brain-message/
consultation-history` (api/internal.py) finds the patient by their Brain-Message `patient_ref`
instead of a conversation id, and both routes shape the answer with `history_read` below, so the
console and the Portal can never drift apart in order, cap or "em aberto".

PII: an appointment is health context and an attendee name is a third party's. This module logs
nothing; the route logs counts only.
"""

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.models.appointment import Appointment, AppointmentStatus
from secretaria.models.professional import Professional
from secretaria.models.unit import Unit
from secretaria.schemas.conversation import (
    ConversationAppointmentRead,
    ConversationAppointmentsRead,
)
from secretaria.services.insurance_catalog import load_appointment_plans
from secretaria.services.open_slot_state import open_until_of
from secretaria.services.patient_context import as_utc

# A patient rarely has more than a few dozen appointments; the cap keeps a pathological row
# count from becoming a pathological response. Read at call time (tests lower it).
HISTORY_LIMIT = 200


@dataclass(frozen=True)
class HistoryEntry:
    """One appointment as the panel needs it: facts only, no payment or reminder state."""

    id: UUID
    status: AppointmentStatus
    service: str | None
    start: datetime
    end: datetime | None
    professional_name: str | None
    unit_name: str | None
    # The clinic's plan name when the booking resolved to one (by id, so a plan renamed later
    # shows its current name), else what the patient typed. None = no answer.
    insurance: str | None
    # Set when the booking was made FOR someone else; None = the patient themself.
    attendee_name: str | None
    # TASK-101 "em aberto": the instant (UTC) until which the clinic has RELEASED this slot
    # without cancelling it - the row is still live, but the slot is on offer to other patients
    # and the booking is cancelled if one takes it. None = an ordinary consultation (the same
    # predicate the agenda uses, services/open_slot_state.py).
    open_until: datetime | None


@dataclass(frozen=True)
class PatientHistory:
    entries: list[HistoryEntry]  # newest start first
    truncated: bool  # older rows exist beyond the cap


def _clean(value: str | None) -> str | None:
    """Trimmed text, or None when blank ("no answer")."""
    return (value or "").strip() or None


async def _names(
    session: AsyncSession,
    model: type[Professional] | type[Unit],
    tenant_id: UUID,
    ids: set[UUID | None],
) -> dict[UUID, str]:
    """id -> name for the rows of THIS clinic among `ids` (one query, none for no ids)."""
    wanted = {item for item in ids if item is not None}
    if not wanted:
        return {}
    rows = await session.execute(
        select(model.id, model.name).where(model.tenant_id == tenant_id, model.id.in_(wanted))
    )
    return {item_id: name.strip() for item_id, name in rows.all() if name and name.strip()}


async def load_patient_history(
    session: AsyncSession,
    tenant_id: UUID,
    patient_id: UUID,
    *,
    limit: int | None = None,
) -> PatientHistory:
    """Every appointment of `patient_id` in this clinic, newest first (no scope by viewer)."""
    cap = HISTORY_LIMIT if limit is None else limit

    stmt = (
        select(Appointment)
        .where(
            Appointment.tenant_id == tenant_id,
            Appointment.patient_id == patient_id,
            Appointment.start_at.is_not(None),
        )
        # `id` only makes the order of two appointments at the same instant deterministic.
        .order_by(Appointment.start_at.desc(), Appointment.id)
        .limit(cap + 1)
    )
    found = list((await session.scalars(stmt)).all())
    truncated = len(found) > cap
    rows = found[:cap]
    if not rows:
        return PatientHistory(entries=[], truncated=False)

    professionals = await _names(
        session, Professional, tenant_id, {row.professional_id for row in rows}
    )
    units = await _names(session, Unit, tenant_id, {row.unit_id for row in rows})
    plans = await load_appointment_plans(
        session,
        tenant_id,
        tenant_plan_ids=[row.insurance_plan_id for row in rows],
        professional_plan_ids=[row.insurance_professional_plan_id for row in rows],
    )

    entries: list[HistoryEntry] = []
    for row in rows:
        plan = plans.resolve(row.insurance_plan_id, row.insurance_professional_plan_id)
        entries.append(
            HistoryEntry(
                id=row.id,
                status=row.status,
                service=_clean(row.appointment_type),
                start=as_utc(row.start_at),
                end=as_utc(row.end_at) if row.end_at is not None else None,
                professional_name=professionals.get(row.professional_id),
                unit_name=units.get(row.unit_id),
                insurance=plan.name if plan is not None else _clean(row.insurance),
                attendee_name=_clean(row.attendee_name),
                open_until=open_until_of(row),
            )
        )
    return PatientHistory(entries=entries, truncated=truncated)


def history_read(history: PatientHistory) -> ConversationAppointmentsRead:
    """The wire body of a history: split into `own` and `for_others`, order and cap kept.

    Shared by the console's route (api/hub/conversations.py) and the patient's own read
    (api/internal.py, TASK-113). `restricted` is always false: nobody's view is narrowed.
    """
    rows = [
        ConversationAppointmentRead(
            id=str(entry.id),
            status=entry.status,
            service=entry.service,
            start=entry.start,
            end=entry.end,
            professional_name=entry.professional_name,
            unit_name=entry.unit_name,
            insurance=entry.insurance,
            attendee_name=entry.attendee_name,
            open_until=entry.open_until,
        )
        for entry in history.entries
    ]
    return ConversationAppointmentsRead(
        own=[row for row in rows if row.attendee_name is None],
        for_others=[row for row in rows if row.attendee_name is not None],
        restricted=False,
        truncated=history.truncated,
    )
