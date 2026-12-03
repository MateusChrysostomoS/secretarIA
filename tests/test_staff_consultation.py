# ruff: noqa: F811
"""TASK-112: the agenda's "Nova consulta" books a consultation with everything linked.

Real routes on the real secretarIA agenda (tests/test_hub_calendar_local.py's wiring). Only
brain-api's answer about the patient is stubbed; its client is tested in test_brain_patients.py.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from secretaria.models import (
    Appointment,
    AppointmentStatus,
    ConsentEvent,
    Conversation,
    Patient,
    Professional,
    ProfessionalServiceUnitTerms,
    Service,
    Tenant,
    Unit,
)
from secretaria.models.calendar_event import CalendarEvent
from secretaria.models.insurance import TenantInsurancePlan
from secretaria.models.insurance_acceptance_exception import InsuranceAcceptanceException
from secretaria.models.professional_service_unit import ProfessionalServiceUnit
from secretaria.models.professional_unit import ProfessionalUnit
from secretaria.services import brain_patients, reminder_hooks, staff_consultation
from secretaria.services.agenda_visibility import AgendaViewer
from secretaria.services.brain_patients import RegisteredPatient, RegisteredPatientResult
from tests._local_agenda import agenda, seed_tenant, tomorrow_at
from tests._reminder_fixtures import db  # noqa: F401
from tests.test_hub_calendar_local import (  # noqa: F401 - fixtures
    CALENDAR,
    _clinic,
    _events,
    _wire,
    acting,
)

JOANA = "Joana Prado"


@pytest.fixture
def brain(monkeypatch) -> SimpleNamespace:
    """What brain-api knows: `people[ref]` registered at the clinic; `up=False` = it is down."""
    state = SimpleNamespace(people={}, up=True, asked=[])

    async def _fetch(tenant_id, external_id):
        state.asked.append((tenant_id, external_id))
        if not state.up:
            return RegisteredPatientResult()
        return RegisteredPatientResult(available=True, patient=state.people.get(external_id))

    monkeypatch.setattr(brain_patients, "fetch_registered_patient", _fetch)
    return state


def _person(brain, name: str | None = JOANA) -> UUID:
    ref = uuid4()
    brain.people[ref] = RegisteredPatient(external_id=ref, name=name, email="joana@example.test")
    return ref


async def _world(db, acting) -> SimpleNamespace:
    """Dra. Ana: Primeira Consulta 50 min / R$ 400, Revisão 20 min. Dr. Bruno: only Revisão."""
    tenant = await _clinic(db, acting)
    async with db() as session:
        first, review = (
            Service(id=uuid4(), tenant_id=tenant.id, name=name, normalized_name=key)
            for name, key in (("Primeira Consulta", "primeira consulta"), ("Revisão", "revisao"))
        )
        entry = {
            "service_id": str(first.id),
            "name": "Primeira Consulta",
            "duration_min": 50,
            "price": "R$ 400,00",
            "is_active": True,
        }
        own_review = {
            "service_id": str(review.id),
            "name": "Revisão",
            "duration_min": 20,
            "is_active": True,
        }
        ana = Professional(
            id=uuid4(),
            tenant_id=tenant.id,
            name="Dra. Ana",
            is_active=True,
            appointment_types=[entry, own_review],
        )
        bruno = Professional(
            id=uuid4(),
            tenant_id=tenant.id,
            name="Dr. Bruno",
            is_active=True,
            appointment_types=[{**own_review, "duration_min": 35}],
        )
        session.add_all([first, review, ana, bruno])
        await session.commit()
    return SimpleNamespace(tenant=tenant, ana=ana, bruno=bruno, first=first, review=review)


async def _place(db, world, name, *professionals) -> Unit:
    async with db() as session:
        unit = Unit(
            id=uuid4(), tenant_id=world.tenant.id, name=name, address="Rua A, 10", is_active=True
        )
        session.add(unit)
        await session.flush()
        for professional in professionals:
            session.add(ProfessionalUnit(professional_id=professional.id, unit_id=unit.id))
        await session.commit()
        return unit


async def _plans(db, world, *names, mode="shared") -> dict[str, TenantInsurancePlan]:
    async with db() as session:
        tenant = await session.get(Tenant, world.tenant.id)
        tenant.insurance_mode = mode
        rows = {n: TenantInsurancePlan(tenant_id=tenant.id, custom_name=n) for n in names}
        session.add_all(rows.values())
        await session.commit()
        return rows


def _body(world, ref, **extra) -> dict:
    return {
        "patient_ref": str(ref),
        "service": "Primeira Consulta",
        "professional_id": str(world.ana.id),
        "start": tomorrow_at(10).isoformat(),
        **extra,
    }


async def _post(client, world, ref, **extra):
    return await client.post(f"{CALENDAR}/consultations", json=_body(world, ref, **extra))


async def _terms(client, world, **params):
    return await client.get(
        f"{CALENDAR}/consultation-terms",
        params={"service": "Primeira Consulta", "professional_id": str(world.ana.id), **params},
    )


async def _count(db, model) -> int:
    async with db() as session:
        return await session.scalar(select(func.count()).select_from(model))


async def _nothing_written(db) -> None:
    for model in (Appointment, CalendarEvent, Patient, Conversation, ConsentEvent):
        assert await _count(db, model) == 0, model.__name__


# --------------------------------------------------------------------------
# The consultation is linked
# --------------------------------------------------------------------------


async def test_the_consultation_carries_patient_service_doctor_unit_and_convenio(
    client, db, acting, brain
):
    world = await _world(db, acting)
    centro = await _place(db, world, "Centro", world.ana)
    plans = await _plans(db, world, "Unimed")
    ref = _person(brain)

    resp = await _post(client, world, ref, insurance="unimed", notes="Trazer exames")

    assert resp.status_code == 201, resp.text
    async with db() as session:
        row = await session.get(Appointment, UUID(resp.json()["id"]))
        patient = await session.get(Patient, row.patient_id)
        conversation = await session.get(Conversation, row.conversation_id)
        consent = await session.scalar(select(ConsentEvent))
    assert (patient.channel, patient.external_id) == ("brain_message", str(ref))
    assert (patient.name, patient.email) == (JOANA, "joana@example.test")
    assert conversation.patient_id == patient.id
    assert (consent.kind, consent.wa_id) == ("first_contact_service", str(ref))
    assert (row.appointment_type, row.professional_id) == ("Primeira Consulta", world.ana.id)
    # The only unit where the doctor does it is taken without asking.
    assert row.unit_id == centro.id
    assert (row.insurance, row.insurance_plan_id) == ("Unimed", plans["Unimed"].id)
    assert (row.status, row.google_calendar_source) == (AppointmentStatus.SCHEDULED, "professional")
    # The doctor's own 50 minutes: nobody typed a duration.
    assert row.end_at - row.start_at == timedelta(minutes=50)
    [event] = await _events(db, world.tenant)
    assert event.summary == f"Primeira Consulta - {JOANA}"
    assert "Convênio: Unimed" in event.description
    assert event.description.endswith("Observações: Trazer exames")


async def test_a_patient_who_already_talked_to_the_clinic_keeps_their_row(
    client, db, acting, brain
):
    world = await _world(db, acting)
    ref = _person(brain, "Joana do Cadastro")
    async with db() as session:
        patient = Patient(
            tenant_id=world.tenant.id,
            channel="brain_message",
            external_id=str(ref),
            name="Joana do Chat",
        )
        session.add(patient)
        await session.flush()
        conversation = Conversation(tenant_id=world.tenant.id, patient_id=patient.id)
        session.add(conversation)
        await session.commit()

    resp = await _post(client, world, ref)

    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert (body["patient_id"], body["conversation_id"]) == (str(patient.id), str(conversation.id))
    assert await _count(db, Patient) == 1
    assert await _count(db, ConsentEvent) == 0
    async with db() as session:
        assert (await session.get(Patient, patient.id)).name == "Joana do Chat"


async def test_the_agenda_shows_the_note_and_an_edit_keeps_it(client, db, acting, brain):
    world = await _world(db, acting)
    created = (await _post(client, world, _person(brain), notes="Linha 1\nLinha 2")).json()
    start = tomorrow_at(10)

    async def _note():
        resp = await client.get(
            f"{CALENDAR}/events",
            params={
                "start": (start - timedelta(days=1)).isoformat(),
                "end": (start + timedelta(days=1)).isoformat(),
            },
        )
        [item] = resp.json()
        return item["notes"]

    assert await _note() == "Linha 1\nLinha 2"
    edited = await client.post(
        f"{CALENDAR}/appointments/{created['id']}/edit",
        json={"start_at": tomorrow_at(11).isoformat()},
    )
    assert edited.status_code == 200, edited.text
    assert await _note() == "Linha 1\nLinha 2"
    moved = await client.post(
        f"{CALENDAR}/appointments/{created['id']}/edit",
        json={"professional_id": str(world.bruno.id), "service": "Revisão"},
    )
    assert moved.status_code == 200, moved.text
    assert await _note() == "Linha 1\nLinha 2"


async def test_a_doctor_who_never_chose_takes_the_clinics_plans_even_without_a_mode(
    client, db, acting
):
    """The chat books such a plan with them too: the clinic is never stricter than the patient."""
    world = await _world(db, acting)
    await _plans(db, world, "Unimed", mode=None)
    assert (await _terms(client, world)).json()["insurances"] == ["Unimed"]


async def test_the_availability_read_never_carries_the_note(client, db, acting, brain):
    """That read feeds the AI's tools: what the clinic wrote about a patient stays out."""
    world = await _world(db, acting)
    await _post(client, world, _person(brain), notes="segredo clínico")
    start = tomorrow_at(8)
    items = await agenda(world.tenant.id, world.ana.id).check_availability(
        start, start + timedelta(hours=8)
    )
    assert items and "segredo" not in str(items)


async def test_reminders_are_planned_only_when_the_clinic_uses_them(
    client, db, acting, brain, monkeypatch
):
    planned = []

    async def _booked(appointment_id):
        planned.append(appointment_id)
        return 1

    monkeypatch.setattr(reminder_hooks, "after_appointment_booked", _booked)
    world = await _world(db, acting)
    await _post(client, world, _person(brain))
    assert planned == []
    async with db() as session:
        (await session.get(Tenant, world.tenant.id)).reminders_v2_enabled = True
        await session.commit()
    resp = await _post(client, world, _person(brain), start=tomorrow_at(14).isoformat())
    assert planned == [UUID(resp.json()["id"])]


# --------------------------------------------------------------------------
# The patient
# --------------------------------------------------------------------------


async def test_only_a_patient_registered_at_the_clinic_is_linked(client, db, acting, brain):
    world = await _world(db, acting)

    unknown = await _post(client, world, uuid4())
    assert (unknown.status_code, unknown.json()["detail"]["code"]) == (
        422,
        "patient_not_registered",
    )
    nameless = await _post(client, world, _person(brain, None))
    assert nameless.json()["detail"]["code"] == "patient_name_missing"
    ref = _person(brain)
    brain.up = False
    down = await _post(client, world, ref)
    assert (down.status_code, down.json()["detail"]["code"]) == (503, "patient_lookup_unavailable")
    # The clinic asked about is always the caller's own.
    assert {tenant_id for tenant_id, _ in brain.asked} == {world.tenant.id}
    await _nothing_written(db)


async def test_the_same_consultation_twice_is_refused_even_as_an_encaixe(client, db, acting, brain):
    world = await _world(db, acting)
    ref = _person(brain)
    assert (await _post(client, world, ref)).status_code == 201
    again = await _post(client, world, ref, allow_overlap=True)
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "already_booked")
    assert await _count(db, Appointment) == 1


async def test_two_clicks_at_once_book_one_consultation(client, db, acting, brain, monkeypatch):
    """Both passed the first check before either wrote: the one under the patient's lock decides."""
    world = await _world(db, acting)
    ref = _person(brain)
    real, calls = staff_consultation._refuse_if_already_booked, []

    async def _blind_at_first(session, *args):
        calls.append(session.in_transaction())
        if len(calls) != 3:  # 1-2: the first click; 3: the second one's early check sees nothing
            await real(session, *args)

    monkeypatch.setattr(staff_consultation, "_refuse_if_already_booked", _blind_at_first)
    assert (await _post(client, world, ref)).status_code == 201
    again = await _post(client, world, ref, allow_overlap=True)
    assert (again.status_code, again.json()["detail"]["code"]) == (409, "already_booked")
    assert len(calls) == 4
    assert await _count(db, Appointment) == 1
    assert sorted(e.status for e in await _events(db, world.tenant)) == ["cancelled", "confirmed"]


async def test_the_old_route_never_links_another_clinics_patient(client, db, acting):
    tenant = await _clinic(db, acting)
    other = await seed_tenant(db, name="Outra")
    async with db() as session:
        foreign = Patient(
            tenant_id=other.id, channel="brain_message", external_id=str(uuid4()), name="Alheia"
        )
        session.add(foreign)
        await session.commit()
    start = tomorrow_at(10)
    resp = await client.post(
        f"{CALENDAR}/appointments",
        json={
            "start": start.isoformat(),
            "end": (start + timedelta(minutes=30)).isoformat(),
            "summary": "Consulta",
            "patient_id": str(foreign.id),
        },
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["patient_id"] is None
    assert len(await _events(db, tenant)) == 1


# --------------------------------------------------------------------------
# Service, professional, unit
# --------------------------------------------------------------------------


async def test_the_service_must_be_one_the_professional_offers(client, db, acting, brain):
    world = await _world(db, acting)
    ref = _person(brain)
    for extra, code in (
        ({"professional_id": str(world.bruno.id)}, "service_not_offered"),
        ({"service": "Cirurgia"}, "service_not_offered"),
        ({"professional_id": None}, "professional_required"),
        ({"professional_id": str(uuid4())}, "unknown_professional"),
    ):
        resp = await _post(client, world, ref, **extra)
        assert (resp.status_code, resp.json()["detail"]["code"]) == (422, code), extra
    await _nothing_written(db)


async def test_each_professional_brings_their_own_duration_and_price(client, db, acting):
    world = await _world(db, acting)
    first = (await _terms(client, world)).json()
    assert (first["duration_min"], first["price"]) == (50, "R$ 400,00")
    assert (first["units"], first["unit_required"], first["insurances"]) == ([], False, [])
    ana = (await _terms(client, world, service="revisao")).json()
    bruno = (
        await _terms(client, world, service="Revisão", professional_id=str(world.bruno.id))
    ).json()
    assert (ana["duration_min"], bruno["duration_min"]) == (20, 35)


async def test_with_several_units_one_must_be_chosen_and_its_exception_counts(
    client, db, acting, brain
):
    world = await _world(db, acting)
    await _place(db, world, "Centro", world.ana)
    norte = await _place(db, world, "Norte", world.ana)
    sul = await _place(db, world, "Sul", world.bruno)
    async with db() as session:
        session.add(
            ProfessionalServiceUnitTerms(
                tenant_id=world.tenant.id,
                professional_id=world.ana.id,
                service_id=world.first.id,
                unit_id=norte.id,
                duration_min=70,
                price="R$ 500,00",
            )
        )
        await session.commit()
    terms = (await _terms(client, world)).json()
    assert terms["unit_required"] is True
    assert {u["name"] for u in terms["units"]} == {"Centro", "Norte"}
    at_norte = (await _terms(client, world, unit_id=str(norte.id))).json()
    assert (at_norte["duration_min"], at_norte["price"]) == (70, "R$ 500,00")
    assert at_norte["unit_required"] is False

    ref = _person(brain)
    missing = await _post(client, world, ref)
    assert missing.json()["detail"]["code"] == "unit_required"
    elsewhere = await _post(client, world, ref, unit_id=str(sul.id))
    assert elsewhere.json()["detail"]["code"] == "unit_not_available"
    await _nothing_written(db)

    booked = await _post(client, world, ref, unit_id=str(norte.id))
    assert booked.status_code == 201, booked.text
    async with db() as session:
        row = await session.get(Appointment, UUID(booked.json()["id"]))
    assert (row.unit_id, row.end_at - row.start_at) == (norte.id, timedelta(minutes=70))


async def test_a_unit_where_the_service_is_not_done_is_never_offered(client, db, acting):
    world = await _world(db, acting)
    centro = await _place(db, world, "Centro", world.ana)
    await _place(db, world, "Norte", world.ana)
    async with db() as session:
        session.add(
            ProfessionalServiceUnit(
                professional_id=world.ana.id, service_id=world.first.id, unit_id=centro.id
            )
        )
        await session.commit()
    terms = (await _terms(client, world)).json()
    assert [u["name"] for u in terms["units"]] == ["Centro"]
    assert terms["unit_required"] is False


# --------------------------------------------------------------------------
# Convênio
# --------------------------------------------------------------------------


async def test_the_convenio_is_optional_and_must_be_accepted(client, db, acting, brain):
    world = await _world(db, acting)
    plans = await _plans(db, world, "Unimed", "Amil")
    async with db() as session:
        session.add(
            InsuranceAcceptanceException(
                tenant_id=world.tenant.id,
                service_id=world.first.id,
                tenant_plan_id=plans["Amil"].id,
            )
        )
        await session.commit()
    assert (await _terms(client, world)).json()["insurances"] == ["Unimed"]
    assert set((await _terms(client, world, service="Revisão")).json()["insurances"]) == {
        "Unimed",
        "Amil",
    }

    ref = _person(brain)
    for refused in ("Amil", "Plano Inventado"):
        resp = await _post(client, world, ref, insurance=refused)
        assert resp.json()["detail"]["code"] == "insurance_not_accepted", refused
    await _nothing_written(db)

    for hour, sent, stored in ((9, None, None), (11, "  ", None), (14, "particular", "Particular")):
        resp = await _post(client, world, ref, insurance=sent, start=tomorrow_at(hour).isoformat())
        assert resp.status_code == 201, resp.text
        async with db() as session:
            row = await session.get(Appointment, UUID(resp.json()["id"]))
        assert (row.insurance, row.insurance_plan_id) == (stored, None)


# --------------------------------------------------------------------------
# The time
# --------------------------------------------------------------------------


async def test_a_taken_time_is_refused_until_the_clinic_insists(client, db, acting, brain):
    world = await _world(db, acting)
    assert (await _post(client, world, _person(brain))).status_code == 201
    other = _person(brain, "Rui")
    late = tomorrow_at(10, 40).isoformat()  # inside the first one's 50 minutes

    taken = await _post(client, world, other, start=late)
    assert (taken.status_code, taken.json()["detail"]["code"]) == (409, "slot_unavailable")
    assert await _count(db, Patient) == 1
    forced = await _post(client, world, other, start=late, allow_overlap=True)
    assert forced.status_code == 201, forced.text


@pytest.mark.parametrize("days_ahead", [200, 365, 730])
async def test_the_clinic_books_as_far_ahead_as_the_form_goes(
    client, db, acting, brain, days_ahead
):
    """The patient's own flow looks 180 days ahead; the clinic's form offers two years. A far day
    is booked with the same care: what is already there is still refused."""
    world = await _world(db, acting)
    far = (tomorrow_at(10) + timedelta(days=days_ahead - 1)).isoformat()

    booked = await _post(client, world, _person(brain), start=far)

    assert booked.status_code == 201, booked.text
    taken = await _post(client, world, _person(brain, "Rui"), start=far)
    assert (taken.status_code, taken.json()["detail"]["code"]) == (409, "slot_unavailable")


async def test_the_doctors_hours_are_respected_until_the_clinic_insists(
    client, db, acting, brain
):
    """Seen in the browser: 12:00 was booked over lunch and 9:00 refused (hours read in UTC)."""
    world = await _world(db, acting)
    async with db() as session:
        ana = await session.get(Professional, world.ana.id)
        day = [{"start": "08:00", "end": "12:00"}, {"start": "14:00", "end": "18:00"}]
        ana.business_hours = {
            name: day
            for name in (
                "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"
            )
        }
        await session.commit()
    lunch = tomorrow_at(12).isoformat()
    refused = await _post(client, world, _person(brain), start=lunch)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "slot_unavailable")
    morning = tomorrow_at(9).isoformat()
    assert (await _post(client, world, _person(brain), start=morning)).status_code == 201
    forced = await _post(client, world, _person(brain), start=lunch, allow_overlap=True)
    assert forced.status_code == 201, forced.text


async def test_a_past_consultation_can_still_be_recorded_on_purpose(client, db, acting, brain):
    """The clinic registers a "Primeira Consulta" that already happened."""
    world = await _world(db, acting)
    ref = _person(brain)
    yesterday = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    refused = await _post(client, world, ref, start=yesterday)
    assert refused.status_code == 409
    assert refused.json()["detail"]["message"] == "Este horário já passou."
    assert (await _post(client, world, ref, start=yesterday, allow_overlap=True)).status_code == 201


async def test_a_time_somebody_is_paying_for_is_never_taken(client, db, acting, brain, monkeypatch):
    from secretaria.services import booking_hold

    asked = []

    async def _held(_session, _tenant_id, start, end, *, professional_id):
        asked.append((end - start, professional_id))
        return True

    monkeypatch.setattr(booking_hold, "live_hold_overlaps", _held)
    world = await _world(db, acting)
    resp = await _post(client, world, _person(brain), allow_overlap=True)
    assert (resp.status_code, resp.json()["detail"]["code"]) == (409, "slot_held_awaiting_payment")
    assert asked == [(timedelta(minutes=50), world.ana.id)]
    await _nothing_written(db)


async def test_when_the_rows_fail_the_event_leaves_the_agenda(
    client, db, acting, brain, monkeypatch
):
    async def _boom(*_args, **_kwargs):
        raise RuntimeError("database")

    monkeypatch.setattr(staff_consultation, "patient_conversation", _boom)
    world = await _world(db, acting)
    with pytest.raises(RuntimeError):
        await _post(client, world, _person(brain))
    [event] = await _events(db, world.tenant)
    assert event.status == "cancelled"
    assert await _count(db, Appointment) == 0


# --------------------------------------------------------------------------
# Who is booking
# --------------------------------------------------------------------------


async def test_a_doctor_restricted_to_their_agenda_books_only_there(
    client, db, acting, brain, monkeypatch
):
    from secretaria.api.hub.deps import get_agenda_viewer
    from secretaria.main import app

    world = await _world(db, acting)
    monkeypatch.setitem(
        app.dependency_overrides,
        get_agenda_viewer,
        lambda: AgendaViewer(scope="own", professional_id=world.ana.id),
    )
    ref = _person(brain)
    other = await _post(client, world, ref, professional_id=str(world.bruno.id), service="Revisão")
    assert (other.status_code, other.json()["detail"]["code"]) == (403, "professional_not_allowed")
    peek = await _terms(client, world, professional_id=str(world.bruno.id), service="Revisão")
    assert peek.status_code == 403
    own = await _post(client, world, ref, professional_id=None)
    assert own.status_code == 201, own.text
    async with db() as session:
        row = await session.get(Appointment, UUID(own.json()["id"]))
    assert row.professional_id == world.ana.id
