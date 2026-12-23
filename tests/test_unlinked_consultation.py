# ruff: noqa: F811
"""TASK-133: a consultation booked under a typed name, and the patient linked to it later.

Same wiring as test_staff_consultation.py: the real routes on the real secretarIA agenda, only
brain-api's answer about the patient stubbed.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from secretaria.models import Appointment, AppointmentStatus, Conversation, Patient, Tenant
from secretaria.services import reminder_hooks, staff_consultation
from secretaria.services.agenda_visibility import AgendaViewer
from tests._local_agenda import seed_tenant, tomorrow_at
from tests._reminder_fixtures import db  # noqa: F401
from tests.test_hub_calendar_local import CALENDAR, _events, _wire, acting  # noqa: F401
from tests.test_staff_consultation import (  # noqa: F401 - fixtures
    JOANA,
    _count,
    _nothing_written,
    _person,
    _post,
    _world,
    brain,
)

TYPED = "Joana (da recepção)"
GUESS = "talvez@example.test"
UNLINKED = f"{CALENDAR}/consultations/unlinked"


async def _book(client, world, name=TYPED, email=None, **extra):
    body = {
        "contact_name": name,
        "service": "Primeira Consulta",
        "professional_id": str(world.ana.id),
        "start": tomorrow_at(10).isoformat(),
        **extra,
    }
    if email is not None:
        body["contact_email"] = email
    return await client.post(f"{CALENDAR}/consultations", json=body)


async def _booked_id(client, world, *args, **extra) -> UUID:
    resp = await _book(client, world, *args, **extra)
    assert resp.status_code == 201, resp.text
    return UUID(resp.json()["id"])


async def _link(client, appointment_id, ref):
    return await client.post(
        f"{CALENDAR}/consultations/{appointment_id}/link", json={"patient_ref": str(ref)}
    )


async def _contact(client, appointment_id, name, email=None):
    return await client.put(
        f"{CALENDAR}/consultations/{appointment_id}/contact", json={"name": name, "email": email}
    )


async def _row(db, appointment_id) -> Appointment:
    async with db() as session:
        return await session.get(Appointment, appointment_id)


async def _items(client) -> list[dict]:
    resp = await client.get(UNLINKED)
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


@pytest.fixture
def planned(monkeypatch) -> list:
    calls: list = []

    async def _booked(appointment_id):
        calls.append(appointment_id)
        return 1

    monkeypatch.setattr(reminder_hooks, "after_appointment_booked", _booked)
    return calls


async def _reminders_on(db, tenant) -> None:
    async with db() as session:
        (await session.get(Tenant, tenant.id)).reminders_v2_enabled = True
        await session.commit()


# --------------------------------------------------------------------------
# Booking
# --------------------------------------------------------------------------


async def test_a_typed_name_books_and_links_nobody(client, db, acting, brain):
    world = await _world(db, acting)
    appointment_id = await _booked_id(client, world, f"  {TYPED} ", " Talvez@Example.TEST ")

    row = await _row(db, appointment_id)
    assert (row.contact_name, row.contact_email) == (TYPED, GUESS)
    assert (row.patient_id, row.conversation_id, row.phone) == (None, None, None)
    assert row.end_at - row.start_at == timedelta(minutes=50)
    assert await _count(db, Patient) == await _count(db, Conversation) == 0
    assert brain.asked == []  # nobody was looked up: there is nothing to look up by
    [event] = await _events(db, world.tenant)
    assert TYPED in event.summary
    assert GUESS not in f"{event.summary}{event.description}"


@pytest.mark.parametrize(
    "change",
    [
        {"contact_name": None},
        {"contact_name": "   "},
        {"contact_name": "x" * 121},
        {"patient_ref": str(uuid4())},
        {"contact_email": "sem-arroba"},
        {"contact_name": None, "patient_ref": str(uuid4()), "contact_email": GUESS},
    ],
)
async def test_it_is_a_patient_or_a_name_never_both_or_neither(client, db, acting, brain, change):
    world = await _world(db, acting)
    resp = await _book(client, world, **change)
    assert resp.status_code == 422
    await _nothing_written(db)


async def test_the_same_name_at_the_same_time_is_a_double_click(client, db, acting, brain):
    world = await _world(db, acting)
    await _booked_id(client, world)
    again = await _book(client, world, TYPED.upper(), allow_overlap=True)
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "already_booked")
    # Somebody else squeezed into the same time is still the clinic's choice.
    await _booked_id(client, world, "Outra Pessoa", allow_overlap=True)
    assert await _count(db, Appointment) == 2


async def test_the_agenda_shows_the_typed_name_and_an_edit_keeps_it(client, db, acting, brain):
    world = await _world(db, acting)
    appointment_id = await _booked_id(client, world, TYPED, GUESS)
    edited = await client.post(
        f"{CALENDAR}/appointments/{appointment_id}/edit",
        json={"start_at": tomorrow_at(11).isoformat()},
    )
    assert edited.status_code == 200, edited.text
    day = tomorrow_at(0)
    window = {"start": day.isoformat(), "end": (day + timedelta(days=1)).isoformat()}
    [item] = (await client.get(f"{CALENDAR}/events", params=window)).json()
    assert (item["contact_name"], item["contact_email"]) == (TYPED, GUESS)
    assert TYPED in item["summary"]


# --------------------------------------------------------------------------
# The list
# --------------------------------------------------------------------------


async def test_the_list_has_the_next_ones_first_and_drops_the_cancelled(client, db, acting, brain):
    world = await _world(db, acting)
    late = await _booked_id(client, world, "Tarde", start=tomorrow_at(15).isoformat())
    soon = await _booked_id(client, world, "Cedo", GUESS)
    gone = await _booked_id(client, world, "Cancelada", start=tomorrow_at(17).isoformat())
    past = await _booked_id(client, world, "Passada", start=tomorrow_at(13).isoformat())
    await _post(client, world, _person(brain), start=tomorrow_at(8).isoformat())
    async with db() as session:
        (await session.get(Appointment, gone)).status = AppointmentStatus.CANCELLED
        (await session.get(Appointment, past)).start_at = datetime.now(UTC) - timedelta(days=2)
        await session.commit()

    items = await _items(client)
    assert [i["appointment_id"] for i in items] == [str(soon), str(late), str(past)]
    first = items[0]
    assert (first["contact_name"], first["contact_email"]) == ("Cedo", GUESS)
    assert (first["service"], first["professional_name"]) == ("Primeira Consulta", "Dra. Ana")
    assert (await client.get(UNLINKED)).json()["total"] == 3


async def test_a_doctor_restricted_to_their_agenda_still_finds_and_finishes_them(
    client, db, acting, brain, monkeypatch
):
    """The owner's rule: ANY person of the clinic."""
    from secretaria.api.hub.deps import get_agenda_viewer
    from secretaria.main import app

    world = await _world(db, acting)
    appointment_id = await _booked_id(client, world)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_agenda_viewer,
        lambda: AgendaViewer(scope="own", professional_id=world.bruno.id),
    )
    assert [i["appointment_id"] for i in await _items(client)] == [str(appointment_id)]
    assert (await _link(client, appointment_id, _person(brain))).status_code == 200


# --------------------------------------------------------------------------
# The contact kept for later
# --------------------------------------------------------------------------


async def test_the_email_is_kept_for_later_and_proves_nothing(client, db, acting, brain, planned):
    world = await _world(db, acting)
    await _reminders_on(db, world.tenant)
    appointment_id = await _booked_id(client, world)

    resp = await _contact(client, appointment_id, "Joana P.", " Talvez@example.test")
    assert resp.status_code == 200, resp.text
    assert (resp.json()["contact_name"], resp.json()["contact_email"]) == ("Joana P.", GUESS)
    row = await _row(db, appointment_id)
    assert (row.contact_email, row.patient_id) == (GUESS, None)
    assert "Joana P." in (await _events(db, world.tenant))[0].summary
    assert await _count(db, Patient) == 0
    assert planned == [] and brain.asked == []

    assert (await _contact(client, appointment_id, "Joana P.")).json()["contact_email"] is None
    assert (await _contact(client, appointment_id, "Joana P.", "ruim")).status_code == 422
    missing = await client.put(
        f"{CALENDAR}/consultations/{appointment_id}/contact", json={"name": "Joana"}
    )
    assert missing.status_code == 422


# --------------------------------------------------------------------------
# Linking
# --------------------------------------------------------------------------


async def test_linking_gives_it_to_the_patient_and_starts_the_reminders(
    client, db, acting, brain, planned
):
    world = await _world(db, acting)
    await _reminders_on(db, world.tenant)
    appointment_id = await _booked_id(client, world, TYPED, GUESS, notes="Trazer exames")
    ref = _person(brain)
    assert planned == [], "nobody to remind yet"

    resp = await _link(client, appointment_id, ref)
    assert resp.status_code == 200, resp.text
    row = await _row(db, appointment_id)
    async with db() as session:
        patient = await session.get(Patient, row.patient_id)
        conversation = await session.get(Conversation, row.conversation_id)
    assert (patient.external_id, patient.name, patient.tenant_id) == (
        str(ref), JOANA, world.tenant.id,
    )
    assert conversation.patient_id == patient.id
    assert (row.contact_name, row.contact_email) == (None, None)
    assert planned == [appointment_id]
    [event] = await _events(db, world.tenant)
    assert JOANA in event.summary and TYPED not in event.summary
    assert "Trazer exames" in event.description
    assert await _items(client) == []

    again = await _link(client, appointment_id, _person(brain, "Outra"))
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "already_linked")
    late = await _contact(client, appointment_id, "Outra")
    assert late.json()["detail"]["code"] == "already_linked"


async def test_the_name_brain_already_has_replaces_every_other(client, db, acting, brain):
    """The clinic never renames a patient: not with what it typed, not with an older name here."""
    world = await _world(db, acting)
    ref = _person(brain)
    async with db() as session:
        session.add(
            Patient(
                tenant_id=world.tenant.id,
                channel="brain_message",
                external_id=str(ref),
                name="Nome Antigo",
            )
        )
        await session.commit()
    appointment_id = await _booked_id(client, world, TYPED, GUESS)
    assert (await _link(client, appointment_id, ref)).status_code == 200
    row = await _row(db, appointment_id)
    async with db() as session:
        assert (await session.get(Patient, row.patient_id)).name == JOANA
    [event] = await _events(db, world.tenant)
    assert event.summary == f"Primeira Consulta - {JOANA}"


async def test_only_a_registered_patient_can_be_linked(client, db, acting, brain, planned):
    """No code confirmed = brain-api does not know them here = nothing changes."""
    world = await _world(db, acting)
    await _reminders_on(db, world.tenant)
    appointment_id = await _booked_id(client, world)
    unknown = await _link(client, appointment_id, uuid4())
    assert (unknown.status_code, unknown.json()["detail"]["code"]) == (
        422, "patient_not_registered",
    )
    brain.up = False
    assert (await _link(client, appointment_id, uuid4())).status_code == 503
    row = await _row(db, appointment_id)
    assert (row.contact_name, row.patient_id) == (TYPED, None)
    assert planned == []
    assert await _count(db, Patient) == 0
    assert {tenant_id for tenant_id, _ in brain.asked} == {world.tenant.id}


async def test_a_patient_already_booked_at_that_time_is_not_linked_twice(client, db, acting, brain):
    world = await _world(db, acting)
    ref = _person(brain)
    assert (await _post(client, world, ref)).status_code == 201
    appointment_id = await _booked_id(client, world, allow_overlap=True)
    resp = await _link(client, appointment_id, ref)
    assert (resp.status_code, resp.json()["detail"]["code"]) == (409, "already_booked")
    assert (await _row(db, appointment_id)).patient_id is None


async def test_a_cancelled_consultation_is_not_linked(client, db, acting, brain):
    world = await _world(db, acting)
    appointment_id = await _booked_id(client, world)
    cancelled = await client.post(
        f"{CALENDAR}/appointments/{appointment_id}/cancel", json={"confirm": True}
    )
    assert cancelled.status_code in (200, 204), cancelled.text
    resp = await _link(client, appointment_id, _person(brain))
    assert (resp.status_code, resp.json()["detail"]["code"]) == (409, "not_live")


async def test_the_link_survives_an_agenda_that_does_not_answer(
    client, db, acting, brain, planned, monkeypatch
):
    from secretaria.services.local_calendar import LocalCalendarService

    world = await _world(db, acting)
    await _reminders_on(db, world.tenant)
    appointment_id = await _booked_id(client, world)

    async def _down(*_args, **_kwargs):
        raise RuntimeError("agenda down")

    monkeypatch.setattr(LocalCalendarService, "rename_event", _down)
    assert (await _link(client, appointment_id, _person(brain))).status_code == 200
    assert (await _row(db, appointment_id)).patient_id is not None
    assert planned == [appointment_id]


# --------------------------------------------------------------------------
# Two clinics
# --------------------------------------------------------------------------


async def test_another_clinic_never_sees_or_touches_them(client, db, acting, brain):
    world = await _world(db, acting)
    appointment_id = await _booked_id(client, world, TYPED, GUESS)
    other = await seed_tenant(db, name="Outra")
    acting["tenant_id"] = other.id

    body = (await client.get(UNLINKED)).json()
    assert body == {"items": [], "total": 0}
    for resp in (
        await _contact(client, appointment_id, "Invasor"),
        await _link(client, appointment_id, _person(brain)),
    ):
        assert (resp.status_code, resp.json()["detail"]["code"]) == (404, "consultation_not_found")
    row = await _row(db, appointment_id)
    assert (row.contact_name, row.contact_email, row.patient_id) == (TYPED, GUESS, None)
    assert await _count(db, Patient) == 0


async def test_an_old_consultation_without_a_name_is_not_one_of_these(client, db, acting, brain):
    world = await _world(db, acting)
    async with db() as session:
        legacy = Appointment(
            tenant_id=world.tenant.id, google_event_id="legacy", start_at=tomorrow_at(9)
        )
        session.add(legacy)
        await session.commit()
    assert await _items(client) == []
    assert (await _link(client, legacy.id, _person(brain))).status_code == 404


async def test_no_log_line_carries_the_name_or_the_email(client, db, acting, brain, monkeypatch):
    from secretaria.services import unlinked_consultation

    lines: list[str] = []

    class _Log:
        def __getattr__(self, _level):
            return lambda *args, **kwargs: lines.append(f"{args}{kwargs}")

    monkeypatch.setattr(staff_consultation, "logger", _Log())
    monkeypatch.setattr(unlinked_consultation, "logger", _Log())
    world = await _world(db, acting)
    appointment_id = await _booked_id(client, world, TYPED, GUESS)
    await _contact(client, appointment_id, "Joana P.", GUESS)
    await _link(client, appointment_id, _person(brain))
    assert len(lines) >= 3
    assert not any("Joana" in line or "@" in line for line in lines)
    async with db() as session:
        assert (await session.scalar(select(Patient))).name == JOANA


# --------------------------------------------------------------------------
# Two people at the same moment (security review, 2026-12-23)
# --------------------------------------------------------------------------


async def test_renaming_never_moves_the_event_back(client, db, acting, brain):
    """The title is all that is written: the event's own time is whatever it is by then."""
    world = await _world(db, acting)
    appointment_id = await _booked_id(client, world)
    moved_to = tomorrow_at(14)
    [event] = await _events(db, world.tenant)
    async with db() as session:
        row = await session.get(type(event), event.id)
        row.start_at, row.end_at = moved_to, moved_to + timedelta(minutes=50)
        await session.commit()
    assert (await _contact(client, appointment_id, "Nome Corrigido")).status_code == 200
    [event] = await _events(db, world.tenant)
    assert event.summary == "Primeira Consulta - Nome Corrigido"
    assert event.start_at.replace(tzinfo=UTC) == moved_to


async def test_a_link_in_the_middle_of_an_edit_wins(client, db, acting, brain, monkeypatch):
    from secretaria.services import staff_appointment_edit

    world = await _world(db, acting)
    appointment_id = await _booked_id(client, world)
    ref = _person(brain)
    move = staff_appointment_edit._move_event

    async def _linked_meanwhile(*args, **kwargs):
        moved = await move(*args, **kwargs)
        assert (await _link(client, appointment_id, ref)).status_code == 200
        return moved

    monkeypatch.setattr(staff_appointment_edit, "_move_event", _linked_meanwhile)
    resp = await client.post(
        f"{CALENDAR}/appointments/{appointment_id}/edit",
        json={"start_at": tomorrow_at(15).isoformat()},
    )
    assert (resp.status_code, resp.json()["detail"]["code"]) == (409, "appointment_changed")
    [event] = await _events(db, world.tenant)
    assert TYPED not in event.summary and event.start_at.replace(tzinfo=UTC) == tomorrow_at(10)


async def test_two_requests_past_the_first_check_book_once(client, db, acting, brain, monkeypatch):
    world = await _world(db, acting)
    write = staff_consultation._write_event
    raced = []

    async def _other_first(*args, **kwargs):
        if not raced:
            raced.append(True)
            assert (await _book(client, world, allow_overlap=True)).status_code == 201
        return await write(*args, **kwargs)

    monkeypatch.setattr(staff_consultation, "_write_event", _other_first)
    late = await _book(client, world, allow_overlap=True)
    assert (late.status_code, late.json()["detail"]["code"]) == (409, "already_booked")
    assert await _count(db, Appointment) == 1


async def test_the_assistant_never_reads_the_typed_name_off_the_title(
    client, db, acting, brain, monkeypatch
):
    from secretaria.ai import tools
    from secretaria.core import database

    world = await _world(db, acting)
    appointment_id = await _booked_id(client, world)
    assert (await _link(client, appointment_id, _person(brain))).status_code == 200
    row = await _row(db, appointment_id)
    monkeypatch.setattr(database, "async_session_factory", db)
    tenant_token = tools._tenant_id_ctx.set(world.tenant.id)
    talk_token = tools._conversation_id_ctx.set(row.conversation_id)
    try:
        stale = {"id": row.google_event_id, "summary": f"Primeira Consulta - {TYPED}"}
        [seen] = await tools._busy_without_foreign_details([stale])
    finally:
        tools._conversation_id_ctx.reset(talk_token)
        tools._tenant_id_ctx.reset(tenant_token)
    assert seen["do_paciente"] is True and seen["summary"] == "Primeira Consulta"
