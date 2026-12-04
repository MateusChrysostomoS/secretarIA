# ruff: noqa: F811
"""TASK-101 "horário em aberto": "Liberar horário" leaves the consultation OPEN.

Owner decisions 2026-11-28 (tasks/TASK-101/TASK.md). The hub runs on the secretarIA's own agenda
(no Google credential): the routes build their agendas through the real factories, so "free"
here is exactly what the secretária, the AI and the selectors read. Only the deliveries are faked.
"""

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.hub.deps import get_current_tenant
from secretaria.core.database import get_session
from secretaria.models import (
    Agenda,
    Appointment,
    AppointmentReminder,
    AppointmentStatus,
    CalendarEvent,
    Conversation,
    Message,
    MessageDirection,
    Patient,
    PixDeposit,
    PixDepositStatus,
    Professional,
    Tenant,
)
from secretaria.models.deposit_release_offer import ORIGIN_OPEN_SLOT, DepositReleaseOffer
from secretaria.services import (
    agenda as agenda_service,
    availability,
    clinic_action_notice,
    email as email_service,
    open_slot,
    open_slot_state,
    release_keep,
    release_offer,
    reminder_schedule,
)
from secretaria.services.calendar import CalendarService, CalendarSlotTakenError
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE, CHANNEL_WHATSAPP
from secretaria.services.email import EmailOutcome
from secretaria.services.local_calendar import create_event_exclusive
from secretaria.services.payments.adjustment_suspension import occupies_slot_clause
from secretaria.workers.confirmation_warnings import _appointment_conditions
from secretaria.workers.open_slot_followup import process_open_slot_takeovers
from tests._local_agenda import (
    agenda,
    runtime_config,
    seed_professional,
    seed_tenant,
    tomorrow_at,
    wire_local_agenda,
)
from tests._reminder_fixtures import db  # noqa: F401

CALENDAR = "/tenants/me/calendar"
SRC = Path(__file__).resolve().parents[1] / "src" / "secretaria"


class _Pool:
    """A recording arq pool."""

    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple, dict]] = []

    async def enqueue_job(self, name, *args, **kwargs):
        self.jobs.append((name, args, kwargs))


@pytest.fixture
def acting() -> dict:
    return {"tenant_id": None}


@pytest.fixture
def pool() -> _Pool:
    return _Pool()


@pytest.fixture
def emails(monkeypatch) -> list[tuple[str, str, dict]]:
    sent: list[tuple[str, str, dict]] = []

    async def _send(to, template, variables):
        sent.append((to, template, variables))
        return EmailOutcome.SENT

    monkeypatch.setattr(email_service, "send_transactional_email_result", _send)
    return sent


@pytest.fixture(autouse=True)
def _wire(db, acting, pool, monkeypatch: pytest.MonkeyPatch):
    from types import SimpleNamespace

    from fastapi import Depends

    from secretaria.main import app

    async def _fake_get_session():
        async with db() as session:
            yield session

    async def _fake_get_current_tenant(session: AsyncSession = Depends(get_session)) -> Tenant:
        return await session.get(Tenant, acting["tenant_id"])

    async def _staff_notice(*_args, **_kwargs):
        return SimpleNamespace(code=None, whatsapp_link=None)

    app.dependency_overrides[get_session] = _fake_get_session
    app.dependency_overrides[get_current_tenant] = _fake_get_current_tenant
    wire_local_agenda(monkeypatch, db)
    for name in ("notify_staff_edit", "notify_staff_confirmation", "notify_attended"):
        monkeypatch.setattr(clinic_action_notice, name, _staff_notice)
    app.state.arq_pool = pool
    yield
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_current_tenant, None)
    app.state.arq_pool = None


# --------------------------------------------------------------------------
# Builders
# --------------------------------------------------------------------------


async def _clinic(db, acting) -> Tenant:
    tenant = await seed_tenant(db)
    acting["tenant_id"] = tenant.id
    return tenant


async def _booking(
    db,
    tenant,
    start,
    *,
    minutes: int = 30,
    channel: str = CHANNEL_WHATSAPP,
    email: str | None = None,
    professional_id: UUID | None = None,
    confirmation_count: int = 0,
) -> Appointment:
    """A patient's booking, made the way the secretária makes it (event + row)."""
    end = start + timedelta(minutes=minutes)
    event = await agenda(tenant.id, professional_id).create_event(start, end, "Consulta")
    async with db() as session:
        if channel == CHANNEL_BRAIN_MESSAGE:
            patient = Patient(
                id=uuid4(), tenant_id=tenant.id, wa_id=None, channel=CHANNEL_BRAIN_MESSAGE,
                external_id=str(uuid4()), name="Rui", email=email,
            )
        else:
            patient = Patient(
                id=uuid4(), tenant_id=tenant.id, wa_id=f"55119{uuid4().int % 10**8:08d}",
                name="Rui", channel=CHANNEL_WHATSAPP, email=email,
            )
        session.add(patient)
        await session.flush()
        conversation = Conversation(id=uuid4(), tenant_id=tenant.id, patient_id=patient.id)
        session.add(conversation)
        await session.flush()
        appointment = Appointment(
            tenant_id=tenant.id,
            patient_id=patient.id,
            conversation_id=conversation.id,
            google_event_id=event["id"],
            appointment_type="Consulta",
            start_at=start,
            end_at=end,
            phone=patient.wa_id,
            professional_id=professional_id,
            status=AppointmentStatus.SCHEDULED,
            confirmation_count=confirmation_count,
        )
        session.add(appointment)
        await session.commit()
        await session.refresh(appointment)
        return appointment


async def _row(db, appointment_id) -> Appointment:
    async with db() as session:
        return await session.get(Appointment, appointment_id)


async def _event_status(db, event_id: str) -> str:
    async with db() as session:
        return (await session.get(CalendarEvent, event_id)).status


async def _release(client, appointment_id, **body):
    return await client.post(f"{CALENDAR}/appointments/{appointment_id}/release", json=body)


async def _create(client, start, minutes: int = 30, **extra):
    body = {
        "start": start.isoformat(),
        "end": (start + timedelta(minutes=minutes)).isoformat(),
        "summary": "Consulta - Joana",
        "phone": "5511999990000",
        **extra,
    }
    return await client.post(f"{CALENDAR}/appointments", json=body)


async def _labels(tenant, start, professional_id=None) -> list[str]:
    cal = agenda(tenant.id, professional_id)
    day = start.astimezone(cal.tzinfo).replace(hour=0, minute=0)
    return [slot["label"] for slot in await cal.list_free_slots(day, max_slots=40)]


def _label(start) -> str:
    return start.astimezone(agenda(uuid4()).tzinfo).strftime("%H:%M")


async def _pay(db, appointment) -> None:
    async with db() as session:
        session.add(
            PixDeposit(
                id=uuid4(), tenant_id=appointment.tenant_id, appointment_id=appointment.id,
                patient_id=appointment.patient_id, asaas_payment_id=f"pay-{uuid4()}",
                amount_cents=10000, percent_applied=30, status=PixDepositStatus.PAID,
            )
        )
        await session.commit()


async def _outbound(db, conversation_id) -> list[Message]:
    async with db() as session:
        return list(
            await session.scalars(
                select(Message).where(
                    Message.conversation_id == conversation_id,
                    Message.direction == MessageDirection.OUTBOUND,
                )
            )
        )


# --------------------------------------------------------------------------
# Release: nothing cancelled, nothing sent; the slot is free and still on the agenda
# --------------------------------------------------------------------------


async def test_release_does_not_cancel_and_sends_nothing(client: AsyncClient, db, acting, pool):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    async with db() as session:
        session.add(
            AppointmentReminder(
                id=uuid4(), tenant_id=tenant.id, appointment_id=appt.id,
                patient_id=appt.patient_id, kind="day", appointment_start_at=start,
                due_at=start - timedelta(days=1), status="pending", channel="whatsapp",
            )
        )
        await session.commit()

    resp = await _release(client, appt.id, notify_outside_window=True, justification="x")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "scheduled"
    assert datetime.fromisoformat(body["open_until"]) == start
    assert body["patient_notice"] == "not_attempted"
    row = await _row(db, appt.id)
    assert row.status == AppointmentStatus.SCHEDULED and row.open_taken_at is None
    assert await _event_status(db, appt.google_event_id) == "confirmed"  # event untouched
    assert pool.jobs == []  # no notice queued
    assert await _outbound(db, appt.conversation_id) == []
    async with db() as session:
        reminders = list(await session.scalars(select(AppointmentReminder.status)))
    assert reminders == ["pending"]  # the patient keeps her reminders


async def test_the_released_slot_is_free_for_the_secretary_and_stays_on_the_agenda(
    client: AsyncClient, db, acting
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    end = start + timedelta(minutes=30)
    cal = agenda(tenant.id)
    assert _label(start) not in await _labels(tenant, start)

    assert (await _release(client, appt.id)).status_code == 200

    assert _label(start) in await _labels(tenant, start)  # list_free_slots
    assert not await cal.has_conflict(start, end)
    assert await cal.is_slot_free(start, end)
    day = start.astimezone(cal.tzinfo).replace(hour=0, minute=0)
    assert day in await cal.list_available_days(day, 1)
    assert await cal.check_availability(start, end) == []
    assert not await availability.slot_taken_at_confirm(cal, start, end, source="test")
    # ... and the clinic's agenda still shows it, marked open.
    assert [e["id"] for e in await cal.list_events(start, end)] == [appt.google_event_id]
    events = await client.get(
        f"{CALENDAR}/events",
        params={"start": (start - timedelta(hours=1)).isoformat(),
                "end": (end + timedelta(hours=1)).isoformat()},
    )
    assert events.status_code == 200, events.text
    [item] = events.json()
    assert item["appointment_id"] == str(appt.id) and item["status"] == "scheduled"
    assert datetime.fromisoformat(item["open_until"]) == start


async def test_an_ordinary_consultation_reads_open_until_null(client: AsyncClient, db, acting):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    await _booking(db, tenant, start)
    events = await client.get(
        f"{CALENDAR}/events",
        params={"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat()},
    )
    [item] = events.json()
    assert item["open_until"] is None


async def test_release_guards(client: AsyncClient, db, acting):
    tenant = await _clinic(db, acting)
    appt = await _booking(db, tenant, tomorrow_at(10))
    assert (await _release(client, appt.id)).status_code == 200

    again = await _release(client, appt.id)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "already_open"

    confirmed = await _booking(db, tenant, tomorrow_at(11), confirmation_count=1)
    refused = await _release(client, confirmed.id)
    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "already_confirmed"
    assert (await _release(client, confirmed.id, release_confirmed=True)).status_code == 200

    past = await _booking(db, tenant, datetime.now(UTC) - timedelta(hours=1))
    started = await _release(client, past.id)
    assert started.status_code == 409 and started.json()["detail"]["code"] == "already_started"

    cancelled = await _booking(db, tenant, tomorrow_at(12))
    async with db() as session:
        await session.execute(
            update(Appointment)
            .where(Appointment.id == cancelled.id)
            .values(status=AppointmentStatus.CANCELLED)
        )
        await session.commit()
    dead = await _release(client, cancelled.id)
    assert dead.status_code == 409 and dead.json()["detail"]["code"] == "not_live"


async def test_a_paid_sinal_needs_the_acknowledgement_with_the_new_text(
    client: AsyncClient, db, acting
):
    tenant = await _clinic(db, acting)
    appt = await _booking(db, tenant, tomorrow_at(10))
    await _pay(db, appt)

    refused = await _release(client, appt.id)

    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["code"] == "retention_ack_required"
    assert "fica em aberto" in detail["message"] and "Manter" not in detail["message"]
    assert (await _release(client, appt.id, acknowledge_retention=True)).status_code == 200
    async with db() as session:  # nothing about the money happened at the release
        assert (await session.scalar(select(func.count()).select_from(DepositReleaseOffer))) == 0


# --------------------------------------------------------------------------
# Back to normal: undo, confirmation, reschedule, the start passing
# --------------------------------------------------------------------------


async def test_undo_returns_it_to_normal_and_a_second_undo_is_not_open(
    client: AsyncClient, db, acting
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _release(client, appt.id)

    undone = await client.post(f"{CALENDAR}/appointments/{appt.id}/release/undo")

    assert undone.status_code == 200, undone.text
    assert undone.json()["open_until"] is None and undone.json()["status"] == "scheduled"
    assert (await _row(db, appt.id)).open_until is None
    assert _label(start) not in await _labels(tenant, start)
    again = await client.post(f"{CALENDAR}/appointments/{appt.id}/release/undo")
    assert again.status_code == 409 and again.json()["detail"]["code"] == "not_open"


async def test_a_confirmation_closes_the_open_state_and_the_slot_is_no_longer_offered(
    client: AsyncClient, db, acting
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _release(client, appt.id)
    assert _label(start) in await _labels(tenant, start)

    async with db() as session:
        row = await session.get(Appointment, appt.id)
        await reminder_schedule.register_confirmation(
            session, appointment=row, reminder_id=None,
            source=reminder_schedule.CONFIRMATION_SOURCE_STAFF, now=datetime.now(UTC),
        )
        await session.commit()

    row = await _row(db, appt.id)
    assert row.open_until is None and row.status == AppointmentStatus.CONFIRMED
    assert _label(start) not in await _labels(tenant, start)


async def test_a_reschedule_clears_the_open_state(client: AsyncClient, db, acting):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _release(client, appt.id)
    new_start = start + timedelta(hours=4)

    resp = await client.post(
        f"{CALENDAR}/appointments/{appt.id}/reschedule",
        json={"new_start": new_start.isoformat(),
              "new_end": (new_start + timedelta(minutes=30)).isoformat()},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["open_until"] is None
    assert (await _row(db, appt.id)).open_until is None


def test_reset_confirmation_also_ends_the_open_state():
    row = Appointment(open_until=datetime.now(UTC) + timedelta(days=1), confirmation_count=1)
    reminder_schedule.reset_confirmation(row)
    assert row.open_until is None and row.confirmation_count == 0


async def test_a_past_open_slot_is_not_offered(db, acting):
    """The open state ends at the start: the row blocks again and no past slot is offered."""
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    end = start + timedelta(minutes=30)
    async with db() as session:
        await session.execute(
            update(Appointment)
            .where(Appointment.id == appt.id)
            .values(open_until=datetime.now(UTC) - timedelta(minutes=1))
        )
        await session.commit()

    assert not open_slot_state.is_open(await _row(db, appt.id))
    assert await agenda(tenant.id).has_conflict(start, end)
    later = datetime.now(UTC) + timedelta(days=2)
    assert not open_slot_state.is_open(await _row(db, appt.id), later)


# --------------------------------------------------------------------------
# Another booking takes the slot
# --------------------------------------------------------------------------


async def test_a_clinic_booking_on_the_open_slot_cancels_it_and_the_whatsapp_patient_is_told(
    client: AsyncClient, db, acting, pool
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _release(client, appt.id)

    created = await _create(client, start)

    assert created.status_code == 201, created.text
    new = await _row(db, UUID(created.json()["id"]))
    assert new.status == AppointmentStatus.SCHEDULED
    old = await _row(db, appt.id)
    assert old.status == AppointmentStatus.CANCELLED and old.open_taken_at is not None
    async with db() as session:  # one live consultation in the slot
        live = await session.scalar(
            select(func.count()).select_from(Appointment).where(
                Appointment.tenant_id == tenant.id,
                Appointment.status == AppointmentStatus.SCHEDULED,
            )
        )
    assert live == 1

    counts = await process_open_slot_takeovers({"redis": pool})

    assert counts[open_slot.FOLLOWUP_DONE] == 1
    assert await _event_status(db, appt.google_event_id) == "cancelled"
    assert (await _row(db, appt.id)).open_taken_at is None
    [(name, args, kwargs)] = pool.jobs
    assert name == "send_cancellation_notice" and args[1] == str(appt.id)
    assert kwargs["body_override"].startswith("Sua consulta de ")
    assert kwargs["body_override"].endswith("foi cancelada.")
    assert args[2] is None and args[3] is None and args[4] is None  # no doctor, no reason
    # Idempotent: a second tick has nothing to do and never notifies twice.
    await process_open_slot_takeovers({"redis": pool})
    assert await open_slot.finish_takeover(appt.id, arq_pool=pool) == open_slot.FOLLOWUP_NOTHING
    assert len(pool.jobs) == 1


async def test_a_partial_overlap_also_cancels_it(client: AsyncClient, db, acting):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _release(client, appt.id)

    assert (await _create(client, start + timedelta(minutes=15))).status_code == 201

    assert (await _row(db, appt.id)).status == AppointmentStatus.CANCELLED


async def test_a_booking_next_to_it_leaves_it_open(client: AsyncClient, db, acting):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _release(client, appt.id)

    assert (await _create(client, start + timedelta(minutes=30))).status_code == 201

    row = await _row(db, appt.id)
    assert row.status == AppointmentStatus.SCHEDULED and open_slot_state.is_open(row)


async def test_another_doctors_booking_never_takes_it(db, acting):
    tenant = await _clinic(db, acting)
    doctor = await seed_professional(db, tenant, "Dra. Lia")
    other = await seed_professional(db, tenant, "Dr. Rui")
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start, professional_id=doctor.id)
    async with db() as session:
        open_slot.release(await session.get(Appointment, appt.id))
        await session.commit()

    async with db() as session:
        taken = await open_slot.take_window(
            session, tenant_id=tenant.id, professional_id=other.id,
            start=start, end=start + timedelta(minutes=30),
        )
        await session.commit()

    assert taken == []
    assert open_slot_state.is_open(await _row(db, appt.id))


async def test_a_portal_patient_gets_the_chat_message_and_the_email_with_the_link(
    client: AsyncClient, db, acting, pool, emails
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start, channel=CHANNEL_BRAIN_MESSAGE, email="rui@x.test")
    await _release(client, appt.id)
    assert (await _create(client, start)).status_code == 201

    await process_open_slot_takeovers({"redis": pool})

    [message] = await _outbound(db, appt.conversation_id)
    assert message.body.startswith("Sua consulta de ") and "foi cancelada." in message.body
    assert "Quer remarcar?" in message.body
    assert pool.jobs == []  # no WhatsApp job for a Portal patient
    [(to, template, variables)] = emails
    assert to == "rui@x.test" and template == "open_slot_taken_patient"
    assert variables["when"] and variables["clinic_name"] == tenant.clinic_name
    rendered = email_service._TEMPLATES[template].body.format(**variables)
    assert "foi cancelada" in rendered and "Quer remarcar?" in rendered


async def test_a_paid_sinal_gets_the_offer_without_manter(
    client: AsyncClient, db, acting, pool, emails
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _pay(db, appt)
    assert (await _release(client, appt.id, acknowledge_retention=True)).status_code == 200

    assert (await _create(client, start)).status_code == 201

    async with db() as session:
        offer = await session.scalar(select(DepositReleaseOffer))
    assert offer.origin == ORIGIN_OPEN_SLOT and offer.deposit_paid
    assert not release_offer.keep_allowed(offer)
    buttons = release_offer.offer_buttons_for(offer)
    assert [bid.split("|")[0] for bid, _ in buttons] == ["relresched", "relcancel"]
    assert [label for _, label in buttons] == ["Remarcar", "Receber o sinal"]
    async with db() as session:  # an old "Manter" tap is refused
        offer = await session.get(DepositReleaseOffer, offer.id)
        outcome = await release_offer.request_keep(session, offer=offer)
        await session.commit()
    assert outcome == release_offer.KEEP_DECLINED_BEFORE
    async with db() as session:
        assert (await session.get(DepositReleaseOffer, offer.id)).decision == "none"

    await process_open_slot_takeovers({"redis": pool})

    [(_name, args, kwargs)] = pool.jobs
    offer_text = args[4]
    assert offer_text.startswith("Sua consulta de ") and "Receber o sinal" in offer_text
    assert "Manter" not in offer_text and "não confirmação" not in offer_text
    assert kwargs["body_override"].endswith("foi cancelada.")


async def test_a_portal_patient_with_a_paid_sinal_gets_the_card_and_the_paid_email(
    client: AsyncClient, db, acting, pool, emails
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start, channel=CHANNEL_BRAIN_MESSAGE, email="rui@x.test")
    await _pay(db, appt)
    await _release(client, appt.id, acknowledge_retention=True)
    assert (await _create(client, start)).status_code == 201

    await process_open_slot_takeovers({"redis": pool})

    [card] = await _outbound(db, appt.conversation_id)
    assert "relkeep" not in str(card.interactive) and "relresched" in str(card.interactive)
    [(_to, template, _vars)] = emails
    assert template == "open_slot_taken_paid_patient"


async def test_two_bookings_race_for_the_open_slot_one_wins_and_it_is_cancelled_once(
    db, acting
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    end = start + timedelta(minutes=30)
    appt = await _booking(db, tenant, start)
    async with db() as session:
        open_slot.release(await session.get(Appointment, appt.id))
        await session.commit()

    cal = agenda(tenant.id)
    first = await create_event_exclusive(cal, start=start, end=end, summary="A")
    with pytest.raises(CalendarSlotTakenError):
        await create_event_exclusive(cal, start=start, end=end, summary="B")

    async with db() as one:
        taken_one = await open_slot.take_window(
            one, tenant_id=tenant.id, professional_id=None, start=start, end=end
        )
        await one.commit()
    async with db() as two:
        taken_two = await open_slot.take_window(
            two, tenant_id=tenant.id, professional_id=None, start=start, end=end
        )
        await two.commit()

    assert first["id"] and taken_one == [appt.id] and taken_two == []
    assert (await _row(db, appt.id)).status == AppointmentStatus.CANCELLED


async def test_a_reschedule_onto_an_open_slot_takes_it(client: AsyncClient, db, acting):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _release(client, appt.id)
    other = await _booking(db, tenant, start + timedelta(hours=2))

    resp = await client.post(
        f"{CALENDAR}/appointments/{other.id}/reschedule",
        json={"new_start": start.isoformat(),
              "new_end": (start + timedelta(minutes=30)).isoformat()},
    )

    assert resp.status_code == 200, resp.text
    assert (await _row(db, appt.id)).status == AppointmentStatus.CANCELLED
    assert (await _row(db, other.id)).status == AppointmentStatus.RESCHEDULED


# --------------------------------------------------------------------------
# Every availability / conflict read treats an open consultation as free
# --------------------------------------------------------------------------


async def _open_row(db, tenant, start, professional_id=None) -> Appointment:
    appt = await _booking(db, tenant, start, professional_id=professional_id)
    async with db() as session:
        open_slot.release(await session.get(Appointment, appt.id))
        await session.commit()
    return await _row(db, appt.id)


async def test_path_local_exclusive_write_is_not_refused_by_an_open_slot(db, acting):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    await _open_row(db, tenant, start)
    event = await create_event_exclusive(
        agenda(tenant.id), start=start, end=start + timedelta(minutes=30), summary="Nova"
    )
    assert event["id"]


async def test_path_google_reads_hide_the_open_event_but_list_events_keeps_it(db, acting):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    end = start + timedelta(minutes=30)
    appt = await _open_row(db, tenant, start)
    page = [{"id": appt.google_event_id, "summary": "Consulta", "start": start.isoformat(),
             "end": end.isoformat()}]
    cal = CalendarService.from_tenant_config(runtime_config(tenant.id, token="tok"))
    cal._events_page = lambda *_a, **_k: (list(page), None)

    assert await cal.check_availability(start, end) == []
    assert not await cal.has_conflict(start, end)
    assert not await cal._own_overlap(start, end, None)
    assert [e["id"] for e in await cal.list_events(start, end)] == [appt.google_event_id]


async def test_path_consultation_windows_buffer_ignores_an_open_consultation(db, acting):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    await _open_row(db, tenant, start)
    async with db() as session:
        windows = await agenda_service.consultation_windows(
            session, tenant.id, None, start - timedelta(hours=1), start + timedelta(hours=1)
        )
    assert windows == []


async def test_path_sibling_clinic_busy_ignores_an_open_consultation(db, acting):
    tenant_p = await seed_tenant(db, name="Clínica P")
    tenant_c = await seed_tenant(db, name="Clínica C")
    x_p = await seed_professional(db, tenant_p, "Dr. X")
    x_c = await seed_professional(db, tenant_c, "Dr. X")
    async with db() as session:
        shared = Agenda(person_key="acct-x")
        session.add(shared)
        await session.flush()
        (await session.get(Professional, x_p.id)).agenda_id = shared.id
        (await session.get(Professional, x_c.id)).agenda_id = shared.id
        await session.commit()
    start = tomorrow_at(10)
    end = start + timedelta(minutes=30)
    await _open_row(db, tenant_c, start, professional_id=x_c.id)

    async with db() as session:
        assert await agenda_service.shared_busy(session, x_p.id, start, end) == []
        # ... and a booking at P takes the sibling's open slot (one person, one place).
        taken = await open_slot.take_window(
            session, tenant_id=tenant_p.id, professional_id=x_p.id, start=start, end=end
        )
        await session.commit()
    assert len(taken) == 1


async def test_path_occupancy_clause_used_by_keep_and_payments(db, acting):
    """`occupies_slot_clause` is what release_keep, service_change._window_fits, old_slot and the
    agenda reads add: an open row does not occupy its slot."""
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _open_row(db, tenant, start)
    async with db() as session:
        occupying = await session.scalar(
            select(func.count()).select_from(Appointment).where(
                Appointment.id == appt.id, occupies_slot_clause()
            )
        )
        other = Appointment(
            id=uuid4(), tenant_id=tenant.id, google_event_id="x", start_at=start,
            end_at=start + timedelta(minutes=30), status=AppointmentStatus.CANCELLED,
        )
        overlaps = await release_keep._consultation_overlaps(
            session, other, start, start + timedelta(minutes=30)
        )
    assert occupying == 0 and not overlaps


async def test_path_the_clinic_is_not_warned_about_an_open_consultation(db, acting):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _open_row(db, tenant, start)
    now = datetime.now(UTC)
    async with db() as session:
        found = await session.scalar(
            select(func.count()).select_from(Appointment).where(
                Appointment.id == appt.id, *_appointment_conditions(now)
            )
        )
    assert found == 0


# --------------------------------------------------------------------------
# Invariant: every write site that creates or moves a consultation takes the slot
# --------------------------------------------------------------------------

# Appointment(...) constructions that are NOT a consultation on a slot.
_NOT_A_BOOKING = {("services/clinic_blocks.py", "block_row")}


def _constructions() -> list[tuple[str, str]]:
    found = []
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            for node in ast.walk(fn):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "Appointment"
                ):
                    found.append((path.relative_to(SRC).as_posix(), fn.name))
    return found


def test_every_appointment_construction_site_takes_the_open_slot():
    sites = {site for site in _constructions() if site not in _NOT_A_BOOKING}
    assert sites, "no construction site found - the scan is broken"
    for module, function in sorted(sites):
        source = (SRC / module).read_text(encoding="utf-8")
        tree = ast.parse(source)
        body = next(
            ast.get_source_segment(source, fn)
            for fn in ast.walk(tree)
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and fn.name == function
        )
        assert "open_slot.take_slot(" in body, f"{module}::{function} never takes the open slot"


def test_every_move_writer_takes_the_open_slot():
    """The places that move a consultation's window (mapa TASK-101) call `take_slot`."""
    for module in (
        "services/appointment_edit_write.py",  # patient "Alterar Dados", staff edit, payments
        "workers/shared/flow_runner.py",  # the deterministic reschedule (+ "Outro horário")
        "api/hub/calendar.py",  # hub reschedule and the rebook of a lost slot
    ):
        assert "open_slot.take_slot(" in (SRC / module).read_text(encoding="utf-8"), module


async def test_the_shared_edit_writer_moving_onto_an_open_slot_takes_it(db, acting):
    """services/appointment_edit_write.py is the one writer of the patient's "Alterar Dados", the
    clinic's edit and a paid change: moving a consultation onto an open slot cancels the open one
    in the caller's transaction; an edit that keeps the window takes nothing."""
    from secretaria.services.appointment_edit_write import write_appointment_edit

    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    opened = await _open_row(db, tenant, start)
    mover = await _booking(db, tenant, start + timedelta(hours=3))

    def _edit(new_start):
        return {
            "appointment_type": "Consulta", "professional_id": None, "insurance": None,
            "attendee_name": None, "google_event_id": mover.google_event_id,
            "doctor_changed": False, "time_changed": new_start is not None,
            "start_at": new_start or mover.start_at,
            "end_at": (new_start or mover.start_at) + timedelta(minutes=30),
        }

    async with db() as session:
        row = await session.get(Appointment, mover.id)
        await write_appointment_edit(
            session, row, tenant_id=tenant.id, timezone=tenant.timezone,
            edit=_edit(None), source="flow", idempotency_key="k0",
        )
        await session.commit()
    assert open_slot_state.is_open(await _row(db, opened.id))

    async with db() as session:
        row = await session.get(Appointment, mover.id)
        await write_appointment_edit(
            session, row, tenant_id=tenant.id, timezone=tenant.timezone,
            edit=_edit(start), source="flow", idempotency_key="k1",
        )
        await session.commit()
    assert (await _row(db, opened.id)).status == AppointmentStatus.CANCELLED
    assert (await _row(db, mover.id)).status == AppointmentStatus.RESCHEDULED


# --------------------------------------------------------------------------
# Review round (findings 1, 4, 5 and the test gaps)
# --------------------------------------------------------------------------


async def test_review1_another_owners_read_of_a_shared_calendar_keeps_the_open_event_busy(
    db, acting
):
    """A doctor without his own Google calendar reads the clinic's: Dr. X's open consultation
    there is NOT hidden from Dr. Y's read (Y's booking could not take it)."""
    tenant = await _clinic(db, acting)
    x = await seed_professional(db, tenant, "Dr. X")
    y = await seed_professional(db, tenant, "Dr. Y")
    start = tomorrow_at(10)
    end = start + timedelta(minutes=30)
    appt = await _open_row(db, tenant, start, professional_id=x.id)
    page = [{"id": appt.google_event_id, "summary": "Consulta", "start": start.isoformat(),
             "end": end.isoformat()}]

    def _google(owner):
        cal = CalendarService.from_tenant_config(
            runtime_config(tenant.id, token="tok"), professional_id=owner
        )
        cal._events_page = lambda *_a, **_k: (list(page), None)
        return cal

    assert await _google(y.id).has_conflict(start, end)  # Y: busy
    assert not await _google(x.id).has_conflict(start, end)  # X, the owner: free


async def test_review5_marcar_outra_never_takes_the_patients_own_replaced_consultation(
    db, acting
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    replaced = await _open_row(db, tenant, start)
    async with db() as session:
        new = Appointment(
            id=uuid4(), tenant_id=tenant.id, google_event_id="loc_x", start_at=start,
            end_at=start + timedelta(minutes=30), status=AppointmentStatus.SCHEDULED,
        )
        session.add(new)
        await session.flush()
        taken = await open_slot.take_slot(session, new, exclude_ids=[replaced.id])
        await session.commit()
    assert taken == [] and open_slot_state.is_open(await _row(db, replaced.id))


async def test_review4_a_failed_delivery_is_retried_and_sent_once(
    client: AsyncClient, db, acting, pool
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _release(client, appt.id)
    assert (await _create(client, start)).status_code == 201

    first = await open_slot.finish_takeover(appt.id, arq_pool=None)  # no queue: not delivered

    assert first == open_slot.FOLLOWUP_RETRY
    assert (await _row(db, appt.id)).open_taken_at is not None
    assert await open_slot.finish_takeover(appt.id, arq_pool=pool) == open_slot.FOLLOWUP_DONE
    assert await open_slot.finish_takeover(appt.id, arq_pool=pool) == open_slot.FOLLOWUP_NOTHING
    assert len(pool.jobs) == 1


async def test_review_an_event_that_cannot_be_removed_is_retried_then_given_up(
    client: AsyncClient, db, acting, pool, monkeypatch
):
    tenant = await _clinic(db, acting)
    start = tomorrow_at(10)
    appt = await _booking(db, tenant, start)
    await _release(client, appt.id)
    assert (await _create(client, start)).status_code == 201

    async def _stuck(*_args, **_kwargs):
        return False

    monkeypatch.setattr(open_slot, "_remove_event", _stuck)
    assert await open_slot.finish_takeover(appt.id, arq_pool=pool) == open_slot.FOLLOWUP_RETRY
    assert await open_slot.finish_takeover(appt.id, arq_pool=pool) == open_slot.FOLLOWUP_RETRY
    assert len(pool.jobs) == 1  # the patient is told once, whatever the event does
    # The taken row's lingering event never blocks the slot meanwhile.
    assert not await agenda(tenant.id).has_conflict(
        start - timedelta(minutes=30), start
    )

    later = datetime.now(UTC) + open_slot.EVENT_REMOVAL_GIVE_UP + timedelta(minutes=1)
    assert (
        await open_slot.finish_takeover(appt.id, arq_pool=pool, now=later)
        == open_slot.FOLLOWUP_DONE
    )
    assert (await _row(db, appt.id)).open_taken_at is None and len(pool.jobs) == 1


async def test_undo_from_another_clinic_is_a_404(client: AsyncClient, db, acting):
    mine = await seed_tenant(db, name="Minha")
    appt = await _open_row(db, mine, tomorrow_at(10))
    await _clinic(db, acting)  # the caller is another clinic's staff

    response = await client.post(f"{CALENDAR}/appointments/{appt.id}/release/undo")

    assert response.status_code == 404
    assert open_slot_state.is_open(await _row(db, appt.id))
