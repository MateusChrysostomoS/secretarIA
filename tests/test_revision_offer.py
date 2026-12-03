# ruff: noqa: F811
"""TASK-112: the revisão question of Instituto Gicovate, as the chat's first message.

Whole turns through the real router and worker (tests/_reminders_r3.py), both channels.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from secretaria.ai import graph
from secretaria.models import (
    Appointment,
    AppointmentStatus,
    FlowState,
    Message,
    MessageDirection,
    Patient,
    Professional,
    Service,
    Tenant,
)
from secretaria.models.conversation import HandoverState
from secretaria.models.insurance import TenantInsurancePlan
from secretaria.services import pii_pseudonymization, revision_offer as ro
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.services.flow_router import (
    STEP_AWAITING_INSURANCE,
    main_menu_buttons,
    menu_label,
)
from secretaria.workers import tasks
from secretaria.workers.shared import opening
from secretaria.workers.shared.revision_offer import (
    BOOKING_IN_PROGRESS_TEXT,
    NO_LONGER_AVAILABLE_TEXT,
)
from tests._local_agenda import WEEK_HOURS
from tests._reminder_fixtures import db  # noqa: F401
from tests._reminders_r3 import (
    AGENT_REPLY,
    age_conversation,
    consent,
    get_conversation,
    sent,
    set_conversation,
    turn,
    wire,
)
from tests._reminders_v2 import outbound_messages, seed_world

SP = ZoneInfo("America/Sao_Paulo")
# Two days ago, 14h on the clinic's clock.
VISIT = (
    (datetime.now(SP) - timedelta(days=2))
    .replace(hour=14, minute=0, second=0, microsecond=0)
    .astimezone(UTC)
)
DAY = VISIT.astimezone(SP).strftime("%d/%m/%Y")
QUESTION = (
    f"Olá, reparamos que você fez uma primeira consulta com o Dr. Gustavo no dia {DAY} às 14h."
    " Você quer marcar agora a revisão referente a essa primeira consulta?"
)


@pytest.fixture(autouse=True)
def _wire(monkeypatch, db):
    monkeypatch.setattr(graph, "async_session_factory", db)
    monkeypatch.setattr(pii_pseudonymization, "async_session_factory", db)
    return wire(monkeypatch, db)


def _entries(*names) -> list[dict]:
    return [{"name": name, "duration_min": 30, "is_active": True} for name in names]


async def _world(
    db,
    *,
    clinic="Instituto Gicovate",
    service=ro.FIRST_VISIT_SERVICE,
    doctor_services=(ro.FIRST_VISIT_SERVICE, ro.REVISION_SERVICE),
    colleague=False,
    portal=False,
    **kw,
):
    """A patient whose first visit with Dr. Gustavo was two days ago; silent for 7 hours."""
    kw.setdefault("start_at", VISIT)
    kw.setdefault("last_inbound_at", datetime.now(UTC) - timedelta(hours=7))
    world = await seed_world(
        db,
        professional_name="Dr. Gustavo",
        **({"channel": CHANNEL_BRAIN_MESSAGE} if portal else {}),
        **kw,
    )
    async with db() as session:
        tenant = await session.get(Tenant, world.tenant.id)
        tenant.clinic_name = clinic
        tenant.insurance_mode = "shared"
        session.add(TenantInsurancePlan(tenant_id=tenant.id, custom_name="Unimed"))
        for name, key in (("Primeira Consulta", "primeira consulta"), ("Revisão", "revisao")):
            session.add(Service(tenant_id=tenant.id, name=name, normalized_name=key))
        doctor = await session.get(Professional, world.appointment.professional_id)
        doctor.appointment_types = _entries(*doctor_services)
        doctor.business_hours = WEEK_HOURS
        visit = await session.get(Appointment, world.appointment.id)
        visit.appointment_type = service
        if colleague:
            session.add(
                Professional(
                    tenant_id=tenant.id,
                    name="Dra. Ana",
                    appointment_types=_entries(ro.REVISION_SERVICE),
                    business_hours=WEEK_HOURS,
                )
            )
        await session.commit()
        await session.refresh(tenant)
        world.tenant = tenant
    await consent(db, world)
    return world


async def _add(db, world, service, start_at, **kw) -> Appointment:
    async with db() as session:
        row = Appointment(
            id=uuid4(),
            tenant_id=world.tenant.id,
            patient_id=world.patient.id,
            google_event_id=f"evt-{uuid4()}",
            appointment_type=service,
            start_at=start_at,
            end_at=start_at + timedelta(minutes=30),
            professional_id=world.appointment.professional_id,
            **kw,
        )
        session.add(row)
        await session.commit()
        return row


async def _set(db, model, row_id, **values) -> None:
    async with db() as session:
        await session.execute(update(model).where(model.id == row_id).values(**values))
        await session.commit()


async def _opening(world):
    return await opening.resolve_opening_message(world.conversation.id, world.tenant)


async def _cards(db, world) -> list[Message]:
    return [
        row
        for row in await outbound_messages(db, world.conversation.id)
        if row.body.startswith("Olá, reparamos")
    ]


async def _tap(db, world, action, *, visit: UUID | None = None):
    """The tap as both channels hand it over: the inbound row with the id, then the action."""
    target = visit or world.appointment.id
    async with db() as session:
        session.add(
            Message(
                conversation_id=world.conversation.id,
                direction=MessageDirection.INBOUND,
                sender="patient",
                body="Sim" if action == ro.ACTION_REVISION_YES else "Não",
                interactive_reply_id=f"{action}|{target}",
            )
        )
        await session.commit()
    portal = world.patient.wa_id is None
    reply = tasks._ReplyContext(
        conversation_id=world.conversation.id,
        tenant_id=world.tenant.id,
        channel=CHANNEL_BRAIN_MESSAGE if portal else "whatsapp",
        patient_ref=world.patient.external_id if portal else world.patient.wa_id,
        inbound_body="x",
    )
    await tasks._handle_action_button(reply, action, str(target))


# --- which first message -----------------------------------------------------------------------


async def test_entering_after_the_first_visit_asks_about_the_revisao(db):
    world = await _world(db, portal=True)

    message = await _opening(world)

    assert message.kind is opening.OpeningKind.REVISION
    assert message.body == QUESTION
    assert message.labels == ["Sim", "Não"]


async def test_the_portal_entry_sends_the_card_with_its_own_buttons(db):
    world = await _world(db, portal=True)

    await tasks.process_brain_message_enter({}, str(world.tenant.id), world.patient.external_id)

    [card] = await _cards(db, world)
    assert [(o["id"], o["title"]) for o in card.interactive["options"]] == [
        (f"revyes|{world.appointment.id}", "Sim"),
        (f"revno|{world.appointment.id}", "Não"),
    ]
    assert (await get_conversation(db, world)).flow_state == FlowState.MENU


@pytest.mark.parametrize(
    "world_kw",
    [
        {"clinic": "Instituto Gicovate Filial"},
        {"clinic": "instituto gicovate"},
        {"service": "Consulta"},
        {"doctor_services": (ro.FIRST_VISIT_SERVICE,)},
        {"status": AppointmentStatus.CANCELLED},
        {"status": AppointmentStatus.NO_SHOW},
    ],
    ids=["other-clinic", "other-spelling", "other-service", "no-revisao", "cancelled", "missed"],
)
async def test_no_question_when_the_rule_does_not_apply(db, world_kw):
    world = await _world(db, portal=True, **world_kw)
    assert (await _opening(world)).kind is not opening.OpeningKind.REVISION


async def test_no_question_while_the_visit_is_still_in_progress(db):
    # The clock is read here, not at collection: the full suite takes longer than the visit.
    world = await _world(db, portal=True, start_at=datetime.now(UTC) - timedelta(minutes=10))
    assert (await _opening(world)).kind is not opening.OpeningKind.REVISION


async def test_the_question_has_no_30_day_window_and_does_not_need_compareceu(db):
    world = await _world(db, portal=True, start_at=VISIT - timedelta(days=200))
    assert (await _opening(world)).kind is opening.OpeningKind.REVISION


@pytest.mark.parametrize("days", [-1, 5])
async def test_a_revisao_done_or_booked_after_the_visit_ends_the_question(db, days):
    world = await _world(db, portal=True)
    await _add(db, world, ro.REVISION_SERVICE, datetime.now(UTC) + timedelta(days=days))
    assert (await _opening(world)).kind is not opening.OpeningKind.REVISION


async def test_a_cancelled_revisao_or_someone_elses_does_not_end_it(db):
    world = await _world(db, portal=True)
    later = datetime.now(UTC) + timedelta(days=5)
    await _add(db, world, ro.REVISION_SERVICE, later, status=AppointmentStatus.CANCELLED)
    await _add(
        db, world, ro.REVISION_SERVICE, datetime.now(UTC) - timedelta(days=1), attendee_name="João"
    )
    assert (await _opening(world)).kind is opening.OpeningKind.REVISION


async def test_a_doctor_who_left_is_not_offered(db):
    world = await _world(db, portal=True)
    await _set(db, Professional, world.appointment.professional_id, is_active=False)
    assert (await _opening(world)).kind is not opening.OpeningKind.REVISION


async def test_another_patients_visit_is_never_asked_about(db):
    world = await _world(db, portal=True)
    async with db() as session:
        other = Patient(
            id=uuid4(), tenant_id=world.tenant.id, channel=CHANNEL_BRAIN_MESSAGE,
            external_id=str(uuid4()), name="Outra",
        )
        session.add(other)
        await session.commit()
    await _set(db, Appointment, world.appointment.id, patient_id=other.id)
    assert (await _opening(world)).kind is opening.OpeningKind.MENU


async def test_an_unconfirmed_upcoming_consultation_is_confirmed_first(db):
    world = await _world(db, portal=True)
    upcoming = await _add(db, world, "Consulta", datetime.now(UTC) + timedelta(days=3))

    assert (await _opening(world)).kind is opening.OpeningKind.UPCOMING

    # Answered once: the card is over (TASK-112) and the revisão question takes its place.
    await _set(db, Appointment, upcoming.id, card_confirmation_count=1)
    assert (await _opening(world)).kind is opening.OpeningKind.REVISION


# --- the text ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "doctor, expected",
    [
        ("Dr. Gustavo", "com o Dr. Gustavo no dia"),
        ("Dra. Ana", "com a Dra. Ana no dia"),
        ("Gustavo Lima", "com Gustavo Lima no dia"),
    ],
)
def test_the_doctor_is_named_by_the_stored_title(doctor, expected):
    text = ro.compose_revision_message(
        start_at=datetime(2026, 11, 3, 17, 30, tzinfo=UTC),
        timezone="America/Sao_Paulo",
        doctor_name=doctor,
        attendee_name=None,
    )
    assert f"{expected} 03/11/2026 às 14h30." in text


async def test_a_visit_for_someone_else_says_whose_it_was(db):
    world = await _world(db, portal=True, attendee_name="Helena Prado")
    assert (await _opening(world)).body == (
        "Olá, reparamos que você marcou uma primeira consulta para Helena Prado com o Dr. Gustavo"
        f" no dia {DAY} às 14h. Você quer marcar agora a revisão de Helena Prado referente a essa"
        " primeira consulta?"
    )


async def test_the_ai_never_reads_the_names_of_the_question(db):
    world = await _world(db, portal=True, attendee_name="Helena Prado")
    await tasks.process_brain_message_enter({}, str(world.tenant.id), world.patient.external_id)
    [card] = await _cards(db, world)
    assert "Helena Prado" in card.body

    masker = await pii_pseudonymization.load_pseudonymizer(world.conversation.id)
    masked = masker.scrub(card.body)

    assert "Helena" not in masked and "Prado" not in masked
    assert "primeira consulta para [" in masked


# --- answering ---------------------------------------------------------------------------------


@pytest.mark.parametrize("portal", [False, True])
@pytest.mark.parametrize("colleague", [False, True])
async def test_sim_goes_to_the_convenio_with_revisao_and_doctor_chosen(db, portal, colleague):
    world = await _world(db, portal=portal, colleague=colleague)

    await _tap(db, world, ro.ACTION_REVISION_YES)

    row = await get_conversation(db, world)
    assert (row.flow_state, row.flow_step) == (FlowState.SERVICE_CATALOG, STEP_AWAITING_INSURANCE)
    assert row.flow_selected_type == ro.REVISION_SERVICE
    assert row.flow_selected_professional_id == world.appointment.professional_id
    assert row.flow_attendee_name == ""  # "é pra mim": not asked again


async def test_sim_for_someone_else_keeps_the_person(db):
    world = await _world(db, portal=True, attendee_name="Helena Prado")
    await _tap(db, world, ro.ACTION_REVISION_YES)
    assert (await get_conversation(db, world)).flow_attendee_name == "Helena Prado"


async def test_nao_shows_the_usual_menu(db):
    world = await _world(db)

    await _tap(db, world, ro.ACTION_REVISION_NO)

    [item] = sent()
    assert item[2] == menu_label(world.tenant)
    assert [title for _id, title in item[3]] == main_menu_buttons()
    assert (await get_conversation(db, world)).flow_state == FlowState.MENU


@pytest.mark.parametrize("action", sorted(ro.REVISION_ACTIONS))
async def test_any_answer_ends_the_question(db, action):
    world = await _world(db, portal=True)
    await _tap(db, world, action)
    assert (await _opening(world)).kind is not opening.OpeningKind.REVISION


async def test_an_answer_also_settles_the_older_visits_of_the_same_person(db):
    world = await _world(db, portal=True)
    older = VISIT - timedelta(days=90)
    await _add(db, world, ro.FIRST_VISIT_SERVICE, older)
    await _tap(db, world, ro.ACTION_REVISION_NO)
    assert (await _opening(world)).kind is not opening.OpeningKind.REVISION
    await _add(db, world, ro.FIRST_VISIT_SERVICE, older, attendee_name="João")
    assert (await _opening(world)).kind is opening.OpeningKind.REVISION  # João's was never asked


async def test_a_revisao_waiting_for_a_pix_counts_as_booked(db, monkeypatch):
    world = await _world(db, portal=True)
    booked = await _add(db, world, ro.REVISION_SERVICE, datetime.now(UTC) + timedelta(days=5))
    monkeypatch.setattr(
        ro.adjustment_suspension, "visible_to_patient_clause", lambda: Appointment.id != booked.id
    )
    async with db() as session:
        assert await ro.find_revision_offer(session, world.tenant, world.patient.id) is None


async def test_ignored_it_is_asked_at_every_entry(db):
    world = await _world(db, portal=True)
    for expected in (1, 2, 3, 4):
        await tasks.process_brain_message_enter({}, str(world.tenant.id), world.patient.external_id)
        assert len(await _cards(db, world)) == expected
        await age_conversation(db, world, hours=7)


async def test_sim_on_an_old_card_after_the_revisao_was_booked(db):
    world = await _world(db)
    await _add(db, world, ro.REVISION_SERVICE, datetime.now(UTC) + timedelta(days=5))

    await _tap(db, world, ro.ACTION_REVISION_YES)

    assert [item[2] for item in sent()] == [NO_LONGER_AVAILABLE_TEXT, menu_label(world.tenant)]


async def test_sim_on_another_patients_visit_books_nothing(db):
    world = await _world(db)
    stranger = await _world(db, wa_id="5511900000000", phone_number_id="pnid-2")

    await _tap(db, world, ro.ACTION_REVISION_YES, visit=stranger.appointment.id)

    assert sent()[0][2] == NO_LONGER_AVAILABLE_TEXT
    assert (await get_conversation(db, world)).flow_state == FlowState.MENU


async def test_an_answer_never_costs_a_time_being_paid(db):
    world = await _world(db)
    await set_conversation(db, world, flow_state=FlowState.AWAITING_DEPOSIT)

    await _tap(db, world, ro.ACTION_REVISION_YES)

    assert [item[2] for item in sent()] == [BOOKING_IN_PROGRESS_TEXT]
    assert (await get_conversation(db, world)).flow_state == FlowState.AWAITING_DEPOSIT


# --- writing instead of entering ---------------------------------------------------------------


@pytest.mark.parametrize("portal", [False, True])
async def test_writing_after_a_silence_opens_with_the_question_only(db, portal):
    world = await _world(db, portal=portal)

    await turn(db, world, "oi")

    [card] = await outbound_messages(db, world.conversation.id)
    assert card.body.startswith(QUESTION)


async def test_a_message_right_after_gets_no_second_card(db):
    world = await _world(db)
    await turn(db, world, "oi")
    await turn(db, world, "oi de novo")
    assert [item[2] for item in sent()] == [QUESTION, menu_label(world.tenant)]


async def test_a_question_is_still_answered_after_the_card(db):
    world = await _world(db)
    await set_conversation(db, world, flow_state=FlowState.MENU)
    await turn(db, world, "vocês atendem sábado?")
    assert [item[2] for item in sent()] == [QUESTION, AGENT_REPLY]


async def test_a_booking_in_progress_is_not_interrupted(db):
    world = await _world(db)
    await set_conversation(
        db, world, flow_state=FlowState.SERVICE_CATALOG, flow_step=STEP_AWAITING_INSURANCE
    )
    await turn(db, world, "oi")
    assert await _cards(db, world) == []


@pytest.mark.parametrize("typed", ["sim", "Sim!", "SIM, quero"])
async def test_typing_sim_is_the_same_as_tapping_it(db, typed):
    world = await _world(db)
    await turn(db, world, "oi")

    await turn(db, world, typed)

    assert (await get_conversation(db, world)).flow_selected_type == ro.REVISION_SERVICE
    async with db() as session:
        ids = list(
            await session.scalars(
                select(Message.interactive_reply_id).where(
                    Message.conversation_id == world.conversation.id,
                    Message.interactive_reply_id.is_not(None),
                )
            )
        )
    assert ids == [f"revyes|{world.appointment.id}"]


async def test_typing_nao_is_the_same_as_tapping_it(db):
    world = await _world(db)
    await turn(db, world, "oi")
    await turn(db, world, "não")
    assert sent()[-1][2] == menu_label(world.tenant)
    await age_conversation(db, world, hours=7)
    await turn(db, world, "oi")
    assert len(await _cards(db, world)) == 1


async def test_sim_to_another_message_is_not_an_answer(db):
    world = await _world(db)
    await turn(db, world, "oi")
    await turn(db, world, "oi de novo")  # the menu is now the last thing said

    await turn(db, world, "sim")

    assert (await get_conversation(db, world)).flow_selected_type is None


async def test_sim_typed_to_a_person_of_the_clinic_books_nothing(db):
    world = await _world(db)
    await turn(db, world, "oi")
    await set_conversation(db, world, handover_state=HandoverState.HUMAN_ACTIVE)

    assert await turn(db, world, "sim") is None

    assert (await get_conversation(db, world)).flow_selected_type is None
