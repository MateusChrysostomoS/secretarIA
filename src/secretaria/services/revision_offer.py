"""The revisão offer: "você fez uma primeira consulta... quer marcar agora a revisão?" (TASK-112).

Owner, 2026-12-03, for Instituto Gicovate only: once the scheduled time of a patient's "Primeira
Consulta" has passed, the next time they enter or write they are asked about the "Revisão", with
Sim / Não, until they ANSWER. The rule and the copy live here; sending the card and acting on the
answer are in workers/shared/revision_offer.py.

Nothing is stored for it (the module rule of services/patient_context.py: appointment state is
derived at message time). The answer is already in the conversation: the inbound message that
carries one of this offer's button ids, tapped or typed (`typed_answer_id`).

The message names people (the doctor, the third party the consultation was for). The AI never reads
the patient's or an attendee's name: `pii_pseudonymization.load_pseudonymizer` registers them all
and masks them in the history it is given.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.whatsapp_limits import MAX_INTERACTIVE_BODY_CHARS, truncate_plain
from secretaria.models import (
    Appointment,
    AppointmentStatus,
    Conversation,
    FlowState,
    Message,
    MessageDirection,
    Professional,
    Tenant,
)
from secretaria.services.booking_scope import canonical_service_name
from secretaria.services.flow_router import _norm, reactivation_gap_minutes
from secretaria.services.patient_context import as_utc
from secretaria.services.payments import adjustment_suspension
from secretaria.services.professional_units import patient_hidden_professional_ids
from secretaria.services.service_catalog import load_service_catalog
from secretaria.services.tenant_config import (
    list_active_professionals,
    professional_appointment_types,
)

# Compared with the name stored for the clinic, exactly as the owner wrote it.
REVISION_CLINIC_NAME = "Instituto Gicovate"
FIRST_VISIT_SERVICE = "Primeira Consulta"
REVISION_SERVICE = "Revisão"

ACTION_REVISION_YES = "revyes"
ACTION_REVISION_NO = "revno"
REVISION_ACTIONS = frozenset({ACTION_REVISION_YES, ACTION_REVISION_NO})
LABEL_YES = "Sim"
LABEL_NO = "Não"

# A consultation that did not happen earns no revisão, and a revisão that did not happen does not
# count as already done.
_DID_NOT_HAPPEN = (AppointmentStatus.CANCELLED, AppointmentStatus.NO_SHOW)
_TYPED_YES = frozenset({"sim", "s", "sim quero", "quero", "quero sim", "sim por favor"})
_TYPED_NO = frozenset(
    {"não", "nao", "n", "não quero", "nao quero", "não obrigado", "não obrigada", "agora não"}
)


@dataclass(frozen=True)
class RevisionOffer:
    """The first visit the question is about, read while the session was open."""

    appointment_id: UUID
    professional_id: UUID
    attendee_name: str | None
    body: str


def revision_offer_enabled(tenant: Tenant) -> bool:
    return (tenant.clinic_name or "").strip() == REVISION_CLINIC_NAME


def revision_buttons(appointment_id: UUID) -> list[tuple[str, str]]:
    return [
        (f"{ACTION_REVISION_YES}|{appointment_id}", LABEL_YES),
        (f"{ACTION_REVISION_NO}|{appointment_id}", LABEL_NO),
    ]


def _with_doctor(name: str) -> str:
    """com o Dr. X / com a Dra. X, by the stored title; just "com X" without one."""
    title = name.split()[0].casefold().rstrip(".") if name else ""
    article = {"dr": "o ", "dra": "a "}.get(title, "")
    return f"com {article}{name}"


def _clock(moment: datetime) -> str:
    return f"{moment.hour}h{moment.minute:02d}" if moment.minute else f"{moment.hour}h"


def compose_revision_message(
    *, start_at: datetime, timezone: str | None, doctor_name: str, attendee_name: str | None
) -> str:
    """The question, as the owner wrote it; for a third party it says who the visit was for."""
    local = as_utc(start_at).astimezone(ZoneInfo(timezone or "America/Sao_Paulo"))
    when = f"no dia {local.strftime('%d/%m/%Y')} às {_clock(local)}"
    doctor = _with_doctor(doctor_name.strip())
    attendee = (attendee_name or "").strip()
    if attendee:
        text = (
            f"Olá, reparamos que você marcou uma primeira consulta para {attendee} {doctor} {when}."
            f" Você quer marcar agora a revisão de {attendee} referente a essa primeira consulta?"
        )
    else:
        text = (
            f"Olá, reparamos que você fez uma primeira consulta {doctor} {when}."
            " Você quer marcar agora a revisão referente a essa primeira consulta?"
        )
    return truncate_plain(text, MAX_INTERACTIVE_BODY_CHARS)


def _is_service(stored: str | None, service: str) -> bool:
    return canonical_service_name([{"name": service}], stored) is not None


def _attendee_key(appointment: Appointment) -> str:
    return " ".join((appointment.attendee_name or "").split()).casefold()


async def _answered(session: AsyncSession, tenant_id: UUID, patient_id: UUID) -> set[UUID]:
    """The first visits whose question this patient already answered."""
    ids = await session.scalars(
        select(Message.interactive_reply_id)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Conversation.tenant_id == tenant_id,
            Conversation.patient_id == patient_id,
            Message.direction == MessageDirection.INBOUND,
            or_(
                *(Message.interactive_reply_id.like(f"{action}|%") for action in REVISION_ACTIONS)
            ),
        )
    )
    answered: set[UUID] = set()
    for raw in ids:
        try:
            answered.add(UUID((raw or "").partition("|")[2]))
        except ValueError:
            continue
    return answered


async def _doctors_with_revision(session: AsyncSession, tenant: Tenant) -> dict[UUID, Professional]:
    """The doctors a patient may book the "Revisão" with, by id."""
    roster = await list_active_professionals(session, tenant.id)
    hidden = await patient_hidden_professional_ids(session, tenant.id, [d.id for d in roster])
    catalog = await load_service_catalog(session, tenant.id)
    return {
        doctor.id: doctor
        for doctor in roster
        if doctor.id not in hidden
        and not getattr(doctor, "booking_blocked", False)
        and canonical_service_name(
            professional_appointment_types(doctor, tenant, catalog), REVISION_SERVICE
        )
        is not None
    }


async def find_revision_offer(
    session: AsyncSession,
    tenant: Tenant,
    patient_id: UUID,
    *,
    now: datetime | None = None,
    appointment_id: UUID | None = None,
) -> RevisionOffer | None:
    """The most recent first visit still owed the question, or None. Read-only.

    Owed = its end has passed, it was not cancelled or missed, the same attendee has no live or
    done "Revisão" after it, the doctor still offers one, and the patient has not answered about
    this visit or a later one of the same attendee.
    `appointment_id` asks about that visit only and ignores the answer: the tap being handled IS
    the answer (workers/shared/revision_offer.py checks the rest again before booking).
    """
    if not revision_offer_enabled(tenant):
        return None
    now = now or datetime.now(UTC)
    found = (
        await session.execute(
            select(Appointment, adjustment_suspension.visible_to_patient_clause())
            .where(
                Appointment.tenant_id == tenant.id,
                Appointment.patient_id == patient_id,
                Appointment.status.not_in(_DID_NOT_HAPPEN),
                Appointment.start_at.is_not(None),
            )
            .order_by(Appointment.start_at.desc())
        )
    ).all()
    visits = [
        row
        for row, visible in found
        if visible
        and _is_service(row.appointment_type, FIRST_VISIT_SERVICE)
        and as_utc(row.end_at or row.start_at) <= now
        and row.professional_id is not None
        and (appointment_id is None or row.id == appointment_id)
    ]
    if not visits:
        return None
    # A revisão whose change waits for a Pix is hidden from the patient, but it is booked.
    revisions = [row for row, _ in found if _is_service(row.appointment_type, REVISION_SERVICE)]
    answered = (
        set() if appointment_id is not None else await _answered(session, tenant.id, patient_id)
    )
    doctors = await _doctors_with_revision(session, tenant)
    settled: set[str] = set()  # who already answered about a later visit: not asked of older ones
    for visit in visits:
        if visit.id in answered:
            settled.add(_attendee_key(visit))
        doctor = doctors.get(visit.professional_id)
        if (
            doctor is None
            or _attendee_key(visit) in settled
            or any(
                as_utc(row.start_at) > as_utc(visit.start_at)
                and _attendee_key(row) == _attendee_key(visit)
                for row in revisions
            )
        ):
            continue
        return RevisionOffer(
            appointment_id=visit.id,
            professional_id=doctor.id,
            attendee_name=visit.attendee_name or None,
            body=compose_revision_message(
                start_at=visit.start_at,
                timezone=tenant.timezone,
                doctor_name=doctor.name,
                attendee_name=visit.attendee_name,
            ),
        )
    return None


async def opening_visit_id(
    session: AsyncSession,
    tenant: Tenant,
    conversation: Conversation,
    *,
    last_activity_at: datetime | None,
    first_greeting: bool,
    now: datetime | None = None,
) -> UUID | None:
    """The visit to ask about before answering a message the patient WROTE, or None.

    On the first greeting, or after the same silence the reminder card waits for. Never in the
    middle of something (a booking, a change, a chat with the AI): that is resumed first.
    """
    if not revision_offer_enabled(tenant) or conversation.patient_id is None:
        return None
    if conversation.flow_state not in (None, FlowState.IDLE, FlowState.MENU):
        return None
    now = now or datetime.now(UTC)
    gap = timedelta(minutes=reactivation_gap_minutes(tenant))
    if not first_greeting and (
        last_activity_at is None or now - as_utc(last_activity_at) < gap
    ):
        return None
    offer = await find_revision_offer(session, tenant, conversation.patient_id, now=now)
    return offer.appointment_id if offer is not None else None


def _card_options(interactive: object) -> dict[str, str]:
    """action -> id of a revisão card's buttons; {} when the message is not that card."""
    options = interactive.get("options") if isinstance(interactive, dict) else None
    found: dict[str, str] = {}
    for option in options or []:
        raw = option.get("id") if isinstance(option, dict) else None
        action = raw.partition("|")[0] if isinstance(raw, str) else ""
        if action in REVISION_ACTIONS:
            found[action] = raw
    return found


async def typed_answer_id(
    session: AsyncSession, tenant: Tenant, conversation_id: UUID, body: str | None
) -> str | None:
    """The button id a typed "sim" / "não" stands for, when the card is the last thing we said."""
    if not revision_offer_enabled(tenant):
        return None
    words = " ".join("".join(c if c.isalnum() else " " for c in _norm(body)).split())
    if words in _TYPED_YES:
        action = ACTION_REVISION_YES
    elif words in _TYPED_NO:
        action = ACTION_REVISION_NO
    else:
        return None
    last_sent = (
        select(func.max(Message.created_at))
        .where(
            Message.conversation_id == conversation_id,
            Message.direction == MessageDirection.OUTBOUND,
        )
        .scalar_subquery()
    )
    newest = list(
        await session.scalars(
            select(Message.interactive).where(
                Message.conversation_id == conversation_id,
                Message.direction == MessageDirection.OUTBOUND,
                Message.created_at == last_sent,
            )
        )
    )
    # Something else went out at the same instant: what the "sim" answers is a guess, so not ours.
    return _card_options(newest[0]).get(action) if len(newest) == 1 else None
