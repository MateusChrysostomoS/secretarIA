"""TASK-124 TESTER (secretarIA) - the patient side of "a switched-off doctor is never offered".

When a clinic's staff portal revokes a doctor's access (or removes the doctor), brain-api calls
`PUT /internal/tenants/{id}/professionals/{id}/active` and the doctor's agenda registration
(`Professional.is_active`) goes OFF. This file audits, BY BEHAVIOR, every place a patient is
SHOWN a doctor, or a doctor is PICKED for a patient, and checks the same thing everywhere:

    clinic with doctors A and B, both active -> switch B off -> what the patient gets contains A
    and never B; switch B back on -> B returns.

Plus the two promises that are not about hiding:

    * a patient who already has a FUTURE consultation with the switched-off B keeps it (nothing is
      cancelled or deleted) and still sees it;
    * a clinic whose ONLY doctor is switched off does not crash (what the patient gets is
      described, not judged, in the matching tests).

Everything runs on an in-memory sqlite database with the REAL worker turn
(`_persist_inbound_message` + `_send_bot_reply`) where the path is a conversation, and on the
real query/roster functions where it is not. No network, no WhatsApp, no brain-api, no Google.
Names and ids are invented.

The audit table (path -> how it is covered, or why it is not) lives in
tasks/TASK-124/results/tester-secretaria.md.
"""

import os

from tests._patching import workers_ns

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("ENCRYPTION_KEY", "gBSpATEZoI21UX0_59nHvxdUDJ4drCttg2RAEaPJc1w=")
os.environ["INTERNAL_API_KEY"] = "test-internal-key"

from contextlib import contextmanager  # noqa: E402
from datetime import UTC, datetime, timedelta  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from uuid import UUID, uuid4  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool  # noqa: E402

from secretaria.ai import graph  # noqa: E402
from secretaria.config import Settings  # noqa: E402
from secretaria.core import database as core_database  # noqa: E402
from secretaria.core.database import Base  # noqa: E402
from secretaria.models import (  # noqa: E402
    Appointment,
    AppointmentStatus,
    BookingHold,
    Conversation,
    FlowState,
    HandoverState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    Professional,
    Tenant,
    Unit,
)
from secretaria.models.calendar_event import CalendarEvent  # noqa: E402
from secretaria.models.insurance import ProfessionalInsurancePlan  # noqa: E402
from secretaria.models.professional_unit import ProfessionalUnit  # noqa: E402
from secretaria.services import (  # noqa: E402
    booking_hold as holds,
    flow_router as fr,
    flow_units,
    pii_pseudonymization as pii_store,
    provisioning,
    release_carry_check,
)
from secretaria.services.booking_scope import (  # noqa: E402
    BOOKING_TOPOLOGY_MULTI,
    booking_topology,
    everyone_of,
)
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE  # noqa: E402
from secretaria.services.entitlements_client import EntitlementSummary  # noqa: E402
from secretaria.workers import tasks  # noqa: E402
from secretaria.workers.shared import unit_gate  # noqa: E402
from tests._local_agenda import wire_local_agenda  # noqa: E402

# The REAL "usable unit" rule (the suite default treats every unit as usable and never silences a
# clinic): a clinic here is served only when it really has a complete Sede.
pytestmark = pytest.mark.real_unit_gate

PHONE_NUMBER_ID = "1234567890"
WA_ID = "5511966665555"
PORTAL_ID = "bm-tester-visit-1"
KEY = {"X-Internal-Api-Key": "test-internal-key"}
WEEK = {
    d: [{"start": "08:00", "end": "18:00"}]
    for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
}
RETINA = [{"name": "Retina", "duration_min": 30, "is_active": True}]
CLINIC_LIST = [{"name": "Consulta Clinica", "duration_min": 30, "is_active": True}]
SERVICE_ROW = ("Consulta Clinica", "svc|Consulta Clinica")
COMPLETE = {
    "cep": "13010100",
    "street": "Rua Exemplo",
    "number": "100",
    "city": "Campinas",
    "state": "SP",
}


# --------------------------------------------------------------------------------------------
# Plumbing: real sqlite + the real worker turn with a fake WhatsApp wire (no network)
# --------------------------------------------------------------------------------------------


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield maker
    await engine.dispose()


class _WireClient:
    """Everything the bot would send to WhatsApp, recorded instead of sent."""

    sends: list[tuple] = []

    @classmethod
    def for_tenant(cls, tenant, waba_token):
        return cls()

    async def send_text_message(self, to, body):
        _WireClient.sends.append(("text", body, None))
        return {"messages": [{"id": f"wamid.out.{len(_WireClient.sends)}"}]}

    async def send_buttons(self, to, body, buttons):
        _WireClient.sends.append(("buttons", body, [label for _id, label in buttons]))
        return {"messages": [{"id": f"wamid.out.{len(_WireClient.sends)}"}]}

    async def send_list(self, to, body, button_label, rows, section_title="Opções"):
        _WireClient.sends.append(("list", body, list(rows)))
        return {"messages": [{"id": f"wamid.out.{len(_WireClient.sends)}"}]}


@pytest.fixture(autouse=True)
def wired(monkeypatch: pytest.MonkeyPatch, db):
    monkeypatch.setattr(workers_ns, "async_session_factory", db)
    monkeypatch.setattr(core_database, "async_session_factory", db)
    monkeypatch.setattr(graph, "async_session_factory", db)
    monkeypatch.setattr(pii_store, "async_session_factory", db)
    monkeypatch.setattr(holds, "async_session_factory", db)
    monkeypatch.setattr(unit_gate, "async_session_factory", db)
    # every booking asks whether a released deposit can be carried over; the module binds the
    # session factory at import, so without this it would try the default Postgres of Settings
    monkeypatch.setattr(release_carry_check, "async_session_factory", db)
    wire_local_agenda(monkeypatch, db)
    monkeypatch.setattr(workers_ns, "get_settings", lambda: Settings(BOT_ALLOWLIST_WA_IDS=""))
    _WireClient.sends = []
    monkeypatch.setattr(workers_ns, "WhatsAppClient", _WireClient)

    async def _none(*_a, **_k):
        return None

    async def _token(session, tenant_id):
        return "decrypted-waba-token"

    async def _entitlements(tenant_id, redis):
        return EntitlementSummary(
            tenant_id=str(tenant_id),
            status="active",
            active=True,
            secretaria_enabled=True,
            plan="bronze",
            secretaria_tier="basico",
            addons={},
            limits={},
        )

    monkeypatch.setattr(workers_ns, "resolve_patient_opening_state", _none)
    monkeypatch.setattr(workers_ns, "get_waba_token", _token)
    monkeypatch.setattr(workers_ns, "get_entitlements", _entitlements)
    monkeypatch.setattr(workers_ns, "enqueue_post_booking_hooks", _none)
    return db


_seq = iter(range(1, 1_000_000))


async def _turn(body: str, reply_id: str | None = None, *, wa_id: str = WA_ID):
    """One inbound patient message through the real worker; what the bot sent lands in the wire."""
    reply = await tasks._persist_inbound_message(
        phone_number_id=PHONE_NUMBER_ID,
        wa_id=wa_id,
        patient_name="Maria Tester",
        wam_id=f"wamid.in.{next(_seq)}",
        body=body,
        interactive_reply_id=reply_id,
    )
    assert reply is not None
    await tasks._send_bot_reply(reply, redis=None)


async def _conversation(db, conversation_id) -> Conversation:
    async with db() as session:
        return await session.get(Conversation, conversation_id)


def _ids(rows) -> list[str]:
    return [row[0] for row in rows]


def _everything_sent() -> str:
    """All text the patient received so far, flattened (bodies, button labels, list rows)."""
    return " || ".join(repr(send) for send in _WireClient.sends)


async def _switch(db, tenant_id, professional_id, active: bool) -> None:
    """What the brain-api call does, without the HTTP hop (the endpoint is tested elsewhere)."""
    async with db() as session:
        result = await provisioning.set_professional_active(
            session, tenant_id=tenant_id, professional_id=professional_id, active=active
        )
        assert result is not None and result.professional.is_active is active
        await session.commit()


class World(SimpleNamespace):
    """Ids and rows of one seeded clinic (plain values; sessions are never reused)."""


async def _world(
    db,
    *,
    with_c: bool = False,
    only_a: bool = False,
    a_inherits: bool = False,
    clinic_list: bool = True,
    clinic_name: str = "Clinica Tester",
    flow_state: FlowState | None = None,
    tenant_config: dict | None = None,
    portal: bool = False,
) -> World:
    """Clinic "Clinica Tester" with a complete Sede and doctors A (Dra. Ana Tester) and B (Dr.
    Bruno Tester), both active, both offering "Retina" and both attending the Sede; optionally C
    (Dr. Caio Tester) too. Patient "Maria Tester" has accepted the LGPD notice and her
    conversation waits on the clinic service list. `portal`: she is a Portal (Brain-Message)
    visitor instead of a WhatsApp number."""
    async with db() as session:
        tenant = Tenant(
            id=uuid4(),
            clinic_name=clinic_name,
            phone_number_id=PHONE_NUMBER_ID,
            is_active=True,
            timezone="America/Sao_Paulo",
            business_hours=WEEK,
            initial_flows={},
            appointment_types=list(CLINIC_LIST) if clinic_list else [],
            **(tenant_config or {}),
        )
        session.add(tenant)
        await session.flush()
        names = {"a": "Dra. Ana Tester", "b": "Dr. Bruno Tester", "c": "Dr. Caio Tester"}
        doctors = {}
        keys = ("a",) if only_a else (("a", "b", "c") if with_c else ("a", "b"))
        for key in keys:
            inherits = a_inherits and key == "a"
            doctors[key] = Professional(
                id=uuid4(),
                tenant_id=tenant.id,
                name=names[key],
                specialty="Oftalmologia",
                is_active=True,
                # NULL = "inherit the clinic's list / hours" (how a clinic's first doctor is born)
                appointment_types=None if inherits else list(RETINA),
                business_hours=None if inherits else WEEK,
            )
        sede = Unit(id=uuid4(), tenant_id=tenant.id, name="Sede", **COMPLETE)
        session.add_all([*doctors.values(), sede])
        await session.flush()
        for doctor in doctors.values():
            session.add(
                ProfessionalUnit(
                    professional_id=doctor.id, unit_id=sede.id, business_hours=WEEK, sort_order=0
                )
            )
        identity = (
            {"channel": CHANNEL_BRAIN_MESSAGE, "external_id": PORTAL_ID}
            if portal
            else {"wa_id": WA_ID}
        )
        patient = Patient(
            id=uuid4(),
            tenant_id=tenant.id,
            name="Maria Tester",
            lgpd_accepted_at=datetime.now(UTC),
            **identity,
        )
        session.add(patient)
        await session.flush()
        conversation = Conversation(
            id=uuid4(),
            tenant_id=tenant.id,
            patient_id=patient.id,
            flow_state=flow_state or FlowState.SERVICE_CATALOG,
            flow_step=None if flow_state is not None else fr.STEP_AWAITING_CATALOG_SERVICE,
            flow_attendee_name="",
        )
        session.add(conversation)
        await session.flush()
        session.add(
            Message(
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="Qual servico voce gostaria de agendar?",
            )
        )
        await session.commit()
        return World(
            tenant_id=tenant.id,
            a=doctors["a"].id,
            b=doctors["b"].id if "b" in doctors else None,
            c=doctors["c"].id if "c" in doctors else None,
            sede=sede.id,
            patient=patient.id,
            conversation=conversation.id,
        )


async def _future_consultation(db, world: World, doctor_id, *, days: int = 5) -> UUID:
    """A SCHEDULED consultation of the patient with `doctor_id`, plus the event on that doctor's
    own agenda (what a real booking leaves behind). Returns the appointment id."""
    start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(days=days)
    event_id = f"loc_{uuid4().hex}"
    async with db() as session:
        appointment = Appointment(
            tenant_id=world.tenant_id,
            patient_id=world.patient,
            professional_id=doctor_id,
            unit_id=world.sede,
            google_event_id=event_id,
            appointment_type="Retina",
            start_at=start,
            end_at=start + timedelta(minutes=30),
            status=AppointmentStatus.SCHEDULED,
        )
        session.add(appointment)
        session.add(
            CalendarEvent(
                id=event_id,
                tenant_id=world.tenant_id,
                professional_id=doctor_id,
                summary="Retina - Maria Tester",
                start_at=start,
                end_at=start + timedelta(minutes=30),
            )
        )
        await session.commit()
        return appointment.id


# --------------------------------------------------------------------------------------------
# 1. The two central queries every patient-facing roster is built from
# --------------------------------------------------------------------------------------------


async def test_the_central_roster_queries_follow_the_switch(db):
    """`list_active_professionals` (everything a patient is shown) and `list_bookable_professionals`
    (where the patient CHOOSES): B off -> only A; B on -> both again, in name order."""
    from secretaria.services.professional_readiness import list_bookable_professionals
    from secretaria.services.tenant_config import list_active_professionals

    world = await _world(db, with_c=True)

    async def _names() -> tuple[list[str], list[str]]:
        async with db() as session:
            active = await list_active_professionals(session, world.tenant_id)
            bookable = await list_bookable_professionals(session, world.tenant_id)
        return [p.name for p in active], [p.name for p in bookable]

    everyone = ["Dr. Bruno Tester", "Dr. Caio Tester", "Dra. Ana Tester"]
    assert await _names() == (everyone, everyone)

    await _switch(db, world.tenant_id, world.b, False)
    assert await _names() == (
        ["Dr. Caio Tester", "Dra. Ana Tester"],
        ["Dr. Caio Tester", "Dra. Ana Tester"],
    )

    await _switch(db, world.tenant_id, world.b, True)
    assert await _names() == (everyone, everyone)


async def test_the_patient_roster_offers_and_counts_only_active_doctors(db):
    """`build_patient_roster` is what the worker offers from: the offered list AND `everyone` (the
    topology and the owner of an existing consultation) both lose B; a plain copy keeps that."""
    from secretaria.services.tenant_config import list_active_professionals
    from secretaria.workers.shared.patient_roster import build_patient_roster

    world = await _world(db, with_c=True)

    async def _roster():
        async with db() as session:
            tenant = await session.get(Tenant, world.tenant_id)
            rows = await list_active_professionals(session, world.tenant_id)
            return await build_patient_roster(session, tenant, rows, None)

    roster = await _roster()
    assert {p.id for p in roster} == {world.a, world.b, world.c}

    await _switch(db, world.tenant_id, world.b, False)
    roster = await _roster()
    for view in (roster, list(roster), roster[:], [p for p in roster]):
        assert {p.id for p in view} == {world.a, world.c}
        assert {p.id for p in everyone_of(view)} == {world.a, world.c}
        assert booking_topology(view) == BOOKING_TOPOLOGY_MULTI  # two doctors left: still a choice
    # B is not even findable by id as someone to BOOK with
    assert fr._find_professional_by_id(roster, world.b) is None

    await _switch(db, world.tenant_id, world.b, True)
    assert {p.id for p in await _roster()} == {world.a, world.b, world.c}


# --------------------------------------------------------------------------------------------
# Helpers for the real worker turns
# --------------------------------------------------------------------------------------------


class _Agent:
    """Stands in for the AI agent: records what reached it and answers a fixed text. A message the
    guided flow does not take lands here - in the tests that is how "the flow let go" shows."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    async def __call__(self, message, context, **_kwargs):
        self.messages.append(message)
        return "AGENT-REPLY"


def _fake_agent(monkeypatch: pytest.MonkeyPatch) -> _Agent:
    agent = _Agent()
    monkeypatch.setattr(workers_ns, "run_agent", agent)
    return agent


async def _back_to_the_clinic_list(db, conversation_id) -> None:
    """Put the conversation back on the clinic's service list, as if the patient started over."""
    async with db() as session, session.begin():
        row = await session.get(Conversation, conversation_id)
        row.flow_state = FlowState.SERVICE_CATALOG
        row.flow_step = fr.STEP_AWAITING_CATALOG_SERVICE
        row.flow_selected_type = None
        row.flow_selected_professional_id = None
        row.flow_selected_day = None
        row.flow_selected_slot = None


async def _selected(db, world: World) -> str | None:
    """Which doctor the conversation has selected: 'a' / 'b' / 'c' / None (anyone else: 'other')."""
    row = await _conversation(db, world.conversation)
    chosen = row.flow_selected_professional_id
    if chosen is None:
        return None
    for key in ("a", "b", "c"):
        if chosen == getattr(world, key):
            return key
    return "other"


async def _is_on(db, doctor_id) -> bool:
    async with db() as session:
        return (await session.get(Professional, doctor_id)).is_active


async def _appointments(db) -> list[Appointment]:
    async with db() as session:
        return list(await session.scalars(select(Appointment).order_by(Appointment.created_at)))


async def _events(db) -> list[CalendarEvent]:
    async with db() as session:
        return list(await session.scalars(select(CalendarEvent)))


async def _finish_booking(db, world: World, *, service: tuple[str, str] | None = None) -> None:
    """Answer whatever the guided booking asks next until it confirms (conversation back to IDLE).

    Always takes the first day that has a free time and the first time of that day; "for me";
    the only unit. `service` = (typed text, row id) answers a service question on the way."""
    from secretaria.services.attendee import LABEL_ATTENDEE_SELF

    for _ in range(14):
        row = await _conversation(db, world.conversation)
        if row.flow_state == FlowState.IDLE:
            return
        _kind, _body, rows = _WireClient.sends[-1]
        step = row.flow_step
        if step == fr.STEP_AWAITING_ATTENDEE_CHOICE:
            await _turn(LABEL_ATTENDEE_SELF)
        elif step in (fr.STEP_AWAITING_SERVICE, fr.STEP_AWAITING_CATALOG_SERVICE):
            assert service is not None, f"unexpected service question: {_body!r}"
            await _turn(*service)
        elif step == flow_units.STEP_AWAITING_UNIT:
            await _turn("Sede", f"unit|{world.sede}")
        elif step == fr.STEP_AWAITING_DAY:
            for day in [r for r in _ids(rows) if r.startswith("day|")][:8]:
                await _turn("dia", day)
                if (await _conversation(db, world.conversation)).flow_step != fr.STEP_AWAITING_DAY:
                    break
        elif step == fr.STEP_AWAITING_SLOT:
            await _turn("hora", next(r for r in _ids(rows) if r.startswith("slot|")))
        elif step == fr.STEP_AWAITING_CONFIRMATION:
            await _turn(fr.LABEL_CONFIRM)
        else:
            pytest.fail(f"unexpected step {step!r}: {_body!r}")
    pytest.fail(f"the booking did not finish: {_WireClient.sends[-1]!r}")


# --------------------------------------------------------------------------------------------
# 2. The WhatsApp / Portal guided flow (the real worker turn): the doctor list and the booking
# --------------------------------------------------------------------------------------------


async def test_the_doctor_list_follows_the_switch_and_never_leaks_the_name(db):
    """Three doctors offer "Retina". B off: the list the patient receives has A and C, and nothing
    the bot sent anywhere names B. B back on: the list has B again."""
    world = await _world(db, with_c=True)

    await _turn("Retina")
    _kind, _body, rows = _WireClient.sends[-1]
    assert _kind == "list"
    assert {f"prof|{world.a}", f"prof|{world.b}", f"prof|{world.c}"} <= set(_ids(rows))

    await _switch(db, world.tenant_id, world.b, False)
    await _back_to_the_clinic_list(db, world.conversation)
    _WireClient.sends = []
    await _turn("Retina")
    kind, body, rows = _WireClient.sends[-1]
    assert kind == "list" and body == "Quem você prefere para Retina?"
    offered = [r for r in _ids(rows) if r.startswith("prof|")]
    assert set(offered) == {f"prof|{world.a}", f"prof|{world.c}"}
    assert "Bruno" not in _everything_sent()

    await _switch(db, world.tenant_id, world.b, True)
    await _back_to_the_clinic_list(db, world.conversation)
    _WireClient.sends = []
    await _turn("Retina")
    _kind, _body, rows = _WireClient.sends[-1]
    assert f"prof|{world.b}" in _ids(rows)


async def test_typing_the_switched_off_doctors_name_never_selects_him(db, monkeypatch):
    """At the doctor list a patient may type a name instead of tapping. With B on, his full name
    picks him; with B off it must not (and nothing in the reply names him)."""
    agent = _fake_agent(monkeypatch)
    world = await _world(db, with_c=True)

    await _turn("Retina")
    await _turn("Dr. Bruno Tester")
    assert await _selected(db, world) == "b"  # control: the typed name works while he is on

    await _back_to_the_clinic_list(db, world.conversation)
    await _turn("Retina")
    await _switch(db, world.tenant_id, world.b, False)
    _WireClient.sends = []
    for typed in ("Dr. Bruno Tester", "dr bruno", "quero marcar com o Dr. Bruno Tester"):
        await _turn(typed)
        assert await _selected(db, world) != "b", typed
    assert await _appointments(db) == []
    assert "Bruno" not in _everything_sent()
    assert agent.messages  # (the guided flow let go of the text; the AI agent answered)


async def test_a_stale_tap_on_the_switched_off_doctors_row_never_selects_him(db, monkeypatch):
    """The doctor list stays in the chat. If B is switched off while the list is on screen and the
    patient taps B's row anyway: B is not selected and not booked, and the next tap on A works."""
    _fake_agent(monkeypatch)
    world = await _world(db, with_c=True)
    await _turn("Retina")
    _kind, _body, rows = _WireClient.sends[-1]
    assert f"prof|{world.b}" in _ids(rows)

    await _switch(db, world.tenant_id, world.b, False)
    _WireClient.sends = []
    await _turn("Dr. Bruno Tester", f"prof|{world.b}")
    assert await _selected(db, world) != "b"
    assert await _appointments(db) == []

    _WireClient.sends = []
    await _turn("Dra. Ana Tester", f"prof|{world.a}")
    assert await _selected(db, world) == "a"
    kind, body, rows = _WireClient.sends[-1]
    assert kind == "list" and "dia" in body.lower()  # the day list: the guided booking goes on
    assert "Bruno" not in _everything_sent()


async def test_with_one_doctor_left_for_the_service_the_flow_books_her_on_her_agenda(db):
    """A and B both offer "Retina". B off: no doctor list is needed (A is the only one), and the
    booking that follows is A's - appointment, calendar event and the confirmation text."""
    world = await _world(db)
    await _switch(db, world.tenant_id, world.b, False)

    await _turn("Retina")
    await _finish_booking(db, world)

    [appointment] = await _appointments(db)
    [event] = await _events(db)
    assert appointment.professional_id == world.a
    assert appointment.unit_id == world.sede
    assert appointment.appointment_type == "Retina"
    assert event.professional_id == world.a  # her agenda, not the clinic's and not B's
    sent = _everything_sent()
    assert "Dra. Ana Tester" in sent
    assert "Bruno" not in sent


async def test_with_two_doctors_left_a_booking_is_always_one_of_them(db):
    world = await _world(db, with_c=True)
    await _switch(db, world.tenant_id, world.b, False)
    await _turn("Retina")
    await _turn("Dr. Caio Tester", f"prof|{world.c}")
    await _finish_booking(db, world)
    [appointment] = await _appointments(db)
    assert appointment.professional_id == world.c
    assert "Bruno" not in _everything_sent()


async def test_after_the_switch_back_on_the_doctor_can_be_booked_again(db):
    world = await _world(db)
    await _switch(db, world.tenant_id, world.b, False)
    await _switch(db, world.tenant_id, world.b, True)
    await _turn("Retina")
    await _turn("Dr. Bruno Tester", f"prof|{world.b}")
    await _finish_booking(db, world)
    [appointment] = await _appointments(db)
    assert appointment.professional_id == world.b


async def test_an_ai_draft_that_names_the_switched_off_doctor_is_dropped(db, monkeypatch):
    """The AI may carry a doctor id it resolved earlier. After the switch the draft's doctor is not
    in the roster: the guided flow drops it and asks among the doctors that are left."""
    from secretaria.ai.graph import BOOKING_DRAFT_SENTINEL_PREFIX
    from secretaria.services.booking_draft import BookingDraft

    world = await _world(db, with_c=True, flow_state=FlowState.LLM)

    async def _run_agent(message, context, **kwargs):
        draft = BookingDraft(service="Retina", professional_id=world.b, attendee="self")
        return BOOKING_DRAFT_SENTINEL_PREFIX + draft.to_payload()

    monkeypatch.setattr(workers_ns, "run_agent", _run_agent)
    # control: with B on, the same draft takes the patient straight to B's day list
    await _turn("quero marcar retina com o dr bruno")
    assert await _selected(db, world) == "b"
    assert (await _conversation(db, world.conversation)).flow_step == fr.STEP_AWAITING_DAY

    async with db() as session, session.begin():
        row = await session.get(Conversation, world.conversation)
        row.flow_state = FlowState.LLM
        row.flow_step = None
        row.flow_selected_type = None
        row.flow_selected_professional_id = None
        row.flow_draft = None
    await _switch(db, world.tenant_id, world.b, False)
    _WireClient.sends = []
    await _turn("quero marcar retina com o dr bruno")

    assert await _selected(db, world) != "b"
    kind, _body, rows = _WireClient.sends[-1]
    assert kind == "list"
    assert set(r for r in _ids(rows) if r.startswith("prof|")) == {
        f"prof|{world.a}",
        f"prof|{world.c}",
    }
    assert "Bruno" not in _everything_sent()
    assert await _appointments(db) == []


async def test_observation_a_booking_already_started_with_him_is_not_resumed(db, monkeypatch):
    """OBSERVATION (LOW), not a wrong booking: the patient already PICKED B and is looking at the
    day list when B is switched off. Their next taps are not taken by the guided flow (the selected
    doctor is no longer in the roster, and - unlike a doctor hidden by his units - his selection is
    not cleared): every message falls through to the AI agent, B is never booked, and only the
    word "menu" brings the guided menu back.

    docs/CHECKPOINT_profissional_oculto.md says this patient "segue pela consulta por id"; what
    actually happens is the fall-through below (the same as when the Hub deactivates a doctor)."""
    agent = _fake_agent(monkeypatch)
    world = await _world(db)
    await _turn("Retina")
    await _turn("Dr. Bruno Tester", f"prof|{world.b}")
    assert await _selected(db, world) == "b"
    row = await _conversation(db, world.conversation)
    assert row.flow_step == fr.STEP_AWAITING_DAY
    days = [r for r in _ids(_WireClient.sends[-1][2]) if r.startswith("day|")]

    await _switch(db, world.tenant_id, world.b, False)
    _WireClient.sends = []
    await _turn("dia", days[0])
    await _turn("dia", days[1])
    await _turn("quero amanha de manha")

    # Safety: nothing was booked, with B or anybody; every message got an answer.
    assert await _appointments(db) == []
    assert await _events(db) == []
    assert [send[1] for send in _WireClient.sends] == ["AGENT-REPLY"] * 3
    # The fall-through itself (what an owner should know about):
    assert len(agent.messages) == 3 and agent.messages[-1] == "quero amanha de manha"
    assert await _selected(db, world) == "b"  # still pointing at the switched-off doctor

    _WireClient.sends = []
    await _turn("menu")
    assert (await _conversation(db, world.conversation)).flow_state == FlowState.MENU
    assert await _selected(db, world) is None


# --------------------------------------------------------------------------------------------
# 3. A patient who already has a future consultation with the switched-off doctor
# --------------------------------------------------------------------------------------------


async def test_a_future_consultation_of_the_switched_off_doctor_stays_and_the_patient_can_cancel(
    db,
):
    """Nothing is cancelled or deleted by the switch; the patient still sees the consultation in
    "Gerenciar consulta" and can cancel it with the same two taps as before."""
    world = await _world(db, flow_state=FlowState.IDLE)
    appointment_id = await _future_consultation(db, world, world.b)
    await _switch(db, world.tenant_id, world.b, False)
    assert await _is_on(db, world.b) is False

    async with db() as session:
        row = await session.get(Appointment, appointment_id)
        assert row is not None and row.status == AppointmentStatus.SCHEDULED
        assert row.professional_id == world.b
        [event] = list(await session.scalars(select(CalendarEvent)))
        assert event.status == "confirmed" and event.professional_id == world.b

    await _turn("Oi")
    kind, _body, labels = _WireClient.sends[-1]
    assert kind == "buttons" and fr.LABEL_MANAGE_APPOINTMENT in labels

    _WireClient.sends = []
    await _turn(fr.LABEL_MANAGE_APPOINTMENT)
    _kind, body, labels = _WireClient.sends[-1]
    assert "Retina" in body  # the consultation is listed ...
    assert fr.LABEL_CANCEL_APPT in labels and fr.LABEL_RESCHEDULE in labels

    await _turn(fr.LABEL_CANCEL_APPT)
    await _turn(fr.LABEL_YES)
    assert "foi cancelada" in _WireClient.sends[-1][1]
    async with db() as session:
        cancelled = await session.get(Appointment, appointment_id)
        assert cancelled.status == AppointmentStatus.CANCELLED
        [event] = list(await session.scalars(select(CalendarEvent)))
        assert event.status == "cancelled"


async def test_observation_the_patient_can_still_move_the_consultation_on_his_agenda(db):
    """OBSERVATION (owner decision): "Remarcar" of a consultation of a switched-off doctor works
    and puts the NEW time on that doctor's own agenda (he stays the consultation's doctor). Nothing
    is offered as a choice - the doctor is not picked, he is the consultation's owner - but the
    clinic ends up with a new future time for a person who no longer has access. The same applies
    today to a doctor deactivated in the Hub."""
    world = await _world(db, flow_state=FlowState.IDLE)
    appointment_id = await _future_consultation(db, world, world.b)
    await _switch(db, world.tenant_id, world.b, False)
    assert await _is_on(db, world.b) is False

    for body in ("Oi", fr.LABEL_MANAGE_APPOINTMENT, fr.LABEL_RESCHEDULE):
        await _turn(body)
    days = [r for r in _ids(_WireClient.sends[-1][2]) if r.startswith("day|")]
    for day in days[:8]:
        await _turn("dia", day)
        if (await _conversation(db, world.conversation)).flow_step == fr.STEP_MANAGE_SLOT:
            break
    slots = [r for r in _ids(_WireClient.sends[-1][2]) if r.startswith("slot|")]
    await _turn("hora", slots[0])
    await _turn(fr.LABEL_CONFIRM)

    assert "remarcada" in _WireClient.sends[-1][1]
    async with db() as session:
        row = await session.get(Appointment, appointment_id)
        [event] = list(await session.scalars(select(CalendarEvent)))
    assert row.professional_id == world.b
    assert event.professional_id == world.b and event.status == "confirmed"


async def test_the_reminder_of_the_consultation_still_names_the_switched_off_doctor(db):
    """A reminder is about an existing consultation: it looks the doctor up by id and keeps saying
    who the consultation is with (nothing about the switch reaches the patient)."""
    from secretaria.services.reminder_text import build_reminder_body, load_reminder_content

    world = await _world(db, flow_state=FlowState.IDLE)
    appointment_id = await _future_consultation(db, world, world.b)
    await _switch(db, world.tenant_id, world.b, False)
    assert await _is_on(db, world.b) is False

    async with db() as session:
        tenant = await session.get(Tenant, world.tenant_id)
        appointment = await session.get(Appointment, appointment_id)
        content = await load_reminder_content(session, tenant, appointment)
    body = build_reminder_body(content)
    assert "Dr. Bruno Tester" in body
    assert "Retina" in body


def _reply_context(world: World):
    return tasks._ReplyContext(
        conversation_id=world.conversation, patient_ref=WA_ID, inbound_body=""
    )


async def _reset_conversation(db, world: World, state: FlowState) -> None:
    async with db() as session, session.begin():
        row = await session.get(Conversation, world.conversation)
        row.flow_state = state
        row.flow_step = None
        row.flow_selected_type = None
        row.flow_selected_professional_id = None
        row.flow_managing_appointment_id = None
        row.handover_state = HandoverState.BOT_ACTIVE


async def _appointment_status(db, appointment_id) -> AppointmentStatus:
    async with db() as session:
        return (await session.get(Appointment, appointment_id)).status


async def test_the_confirm_and_cancel_buttons_work_on_a_switched_off_doctors_consultation(db):
    """The appointment-scoped buttons (the reminder's "Confirmar" / "Cancelar") look the doctor of
    an EXISTING consultation up by id, active or not: both work, and the cancel clears the event
    from the doctor's own agenda."""
    world = await _world(db, flow_state=FlowState.IDLE)
    appointment_id = await _future_consultation(db, world, world.b)
    await _switch(db, world.tenant_id, world.b, False)
    assert await _is_on(db, world.b) is False
    ctx = _reply_context(world)

    await tasks._handle_action_button(ctx, "apptconfirm", str(appointment_id))
    assert "Presença confirmada" in _WireClient.sends[-1][1]
    assert await _appointment_status(db, appointment_id) == AppointmentStatus.CONFIRMED

    await tasks._handle_action_button(ctx, "apptcancel", str(appointment_id))
    assert _WireClient.sends[-1][1].startswith("Consulta cancelada")
    assert await _appointment_status(db, appointment_id) == AppointmentStatus.CANCELLED
    [event] = await _events(db)
    assert event.status == "cancelled" and event.professional_id == world.b


async def test_observation_rescheduling_by_button_or_by_the_ai_goes_to_a_person_when_he_is_off(
    db, monkeypatch
):
    """OBSERVATION (owner decision; LOW, nothing is booked or lost): the SAME wish - "remarcar" -
    has three different results for a consultation of a switched-off doctor.

      * "Gerenciar consulta -> Remarcar" in the guided menu works and moves the consultation on
        that doctor's own agenda (see the test above that covers it);
      * the reminder's "Reagendar" button, and the AI's manage hand-back, look the doctor's agenda
        up in the ACTIVE roster (`llm_context._appointment_calendar_target`: "its professional_id
        no longer resolves - do NOT guess an agenda"), find none, and hand the conversation to a
        person with the fixed "dificuldade técnica para acessar a agenda" text.

    The cancel of the same consultation works through both. Fails closed: the consultation stays
    exactly as it was. Same as when the Hub deactivates a doctor; TASK-124 makes it much more
    common."""
    from secretaria.ai.graph import MANAGE_APPOINTMENT_SENTINEL_PREFIX

    world = await _world(db, flow_state=FlowState.IDLE)
    appointment_id = await _future_consultation(db, world, world.b)
    ctx = _reply_context(world)
    action = {"value": "reschedule"}

    async def _run_agent(message, context, **kwargs):
        return MANAGE_APPOINTMENT_SENTINEL_PREFIX + action["value"]

    monkeypatch.setattr(workers_ns, "run_agent", _run_agent)

    async def _by_button() -> Conversation:
        await _reset_conversation(db, world, FlowState.IDLE)
        _WireClient.sends = []
        await tasks._handle_action_button(ctx, "apptresched", str(appointment_id))
        return await _conversation(db, world.conversation)

    async def _by_the_ai(which: str) -> Conversation:
        action["value"] = which
        await _reset_conversation(db, world, FlowState.LLM)
        _WireClient.sends = []
        await _turn("preciso mudar o horario da minha consulta")
        return await _conversation(db, world.conversation)

    # control: the doctor is on -> the day picker, nobody is called
    row = await _by_button()
    assert row.flow_step == fr.STEP_MANAGE_DAY and row.handover_state == HandoverState.BOT_ACTIVE
    assert _WireClient.sends[-1][0] == "list"
    row = await _by_the_ai("reschedule")
    assert row.flow_step == fr.STEP_MANAGE_DAY and row.handover_state == HandoverState.BOT_ACTIVE
    row = await _by_the_ai("cancel")
    assert row.flow_step == fr.STEP_MANAGE_CANCEL_CONFIRM

    await _switch(db, world.tenant_id, world.b, False)
    assert await _is_on(db, world.b) is False

    row = await _by_button()
    assert row.handover_state == HandoverState.HUMAN_ACTIVE
    assert "dificuldade técnica" in _WireClient.sends[-1][1]
    row = await _by_the_ai("reschedule")
    assert row.handover_state == HandoverState.HUMAN_ACTIVE
    assert "dificuldade técnica" in _WireClient.sends[-1][1]
    # ... while the AI's "cancelar" still reaches the same confirmation card as before
    row = await _by_the_ai("cancel")
    assert row.flow_step == fr.STEP_MANAGE_CANCEL_CONFIRM
    assert row.handover_state == HandoverState.BOT_ACTIVE
    kind, body = _WireClient.sends[-1][0], _WireClient.sends[-1][1]
    assert kind == "buttons" and "Confirmar o cancelamento" in body

    # nothing about the consultation moved
    assert await _appointment_status(db, appointment_id) == AppointmentStatus.SCHEDULED
    [event] = await _events(db)
    assert event.status == "confirmed" and event.professional_id == world.b


@pytest.mark.parametrize("switched_off", [False, True], ids=["control_doctor_on", "doctor_off"])
async def test_observation_a_code_gated_booking_when_the_doctor_goes_off_meanwhile_goes_to_a_person(
    db, monkeypatch, switched_off
):
    """OBSERVATION (owner decision; LOW, fails closed). A Portal visitor picked a slot with B, the
    clinic asks for the e-mail code, and B is switched off while the patient types it.

    Control (B on): the code books the consultation with B on his agenda and the hold is gone.
    B off: nothing is booked with a switched-off doctor - but not by a graceful re-offer either:
    `_promote_booking_hold` looks B up in the ACTIVE roster, finds no agenda, logs
    `booking_hold_promote_no_calendar`, hands the chat to a person and says "nao consegui fechar o
    agendamento" (the identity code itself is accepted). The hold row is kept for the person who
    rescues it. A window of minutes; the same family as the mid-booking observation above."""
    from secretaria.services.pending_identity import VerifyOutcome, VerifyResult

    async def _verified(tenant_id, external_id, code):
        return VerifyResult(VerifyOutcome.VERIFIED)

    monkeypatch.setattr(workers_ns, "verify_code", _verified)
    _fake_agent(monkeypatch)
    world = await _world(db, portal=True, flow_state=FlowState.AWAITING_EMAIL_CODE)
    start = datetime.now(UTC).replace(hour=16, minute=0, second=0, microsecond=0) + timedelta(
        days=2
    )
    held = await holds.place_hold(
        tenant_id=world.tenant_id,
        conversation_id=world.conversation,
        patient_id=world.patient,
        professional_id=world.b,
        appointment_type="Retina",
        insurance=None,
        start_at=start,
        end_at=start + timedelta(minutes=30),
        unit_id=world.sede,
    )
    assert held is not None
    if switched_off:
        await _switch(db, world.tenant_id, world.b, False)
        assert await _is_on(db, world.b) is False

    sent = await _portal_turn(db, world, "123456")

    booked = [a for a in await _appointments(db) if a.status != AppointmentStatus.CANCELLED]
    async with db() as session:
        holds_left = len(list(await session.scalars(select(BookingHold))))
    row = await _conversation(db, world.conversation)
    text = _portal_everything(sent)
    if not switched_off:
        assert [a.professional_id for a in booked] == [world.b]
        assert "Profissional: Dr. Bruno Tester" in text
        assert holds_left == 0 and row.handover_state == HandoverState.BOT_ACTIVE
        return
    assert booked == [] and await _events(db) == []
    assert "não consegui fechar o agendamento" in text and "Bruno" not in text
    assert row.handover_state == HandoverState.HUMAN_ACTIVE
    assert holds_left == 1


# --------------------------------------------------------------------------------------------
# 4. A clinic whose ONLY doctor is switched off
# --------------------------------------------------------------------------------------------


async def test_only_doctor_off_and_no_clinic_services_the_patient_is_told_nothing_is_available(db):
    """Nothing crashes. A clinic whose services all live on its one (now switched-off) doctor has
    nothing left to offer: the patient gets the menu, and "Agendar" answers that there are no
    services; nothing is booked."""
    world = await _world(db, only_a=True, clinic_list=False, flow_state=FlowState.IDLE)
    await _switch(db, world.tenant_id, world.a, False)

    await _turn("Oi")
    assert _WireClient.sends[-1][0] == "buttons"
    _WireClient.sends = []
    await _turn("🗓️ Agendar")

    kind, body, _rows = _WireClient.sends[-1]
    assert kind == "text" and "não há serviços" in body
    assert (await _conversation(db, world.conversation)).flow_state == FlowState.IDLE
    assert await _appointments(db) == []
    assert "Ana" not in _everything_sent()


async def test_observation_only_doctor_off_with_clinic_services_the_patient_still_books_with_nobody(
    db,
):
    """OBSERVATION (MEDIUM, contradicts SPEC section 11): the clinic's first doctor is born
    "inheriting" the clinic's own service list and hours (new_professional_fields). Switch that
    only doctor off and the clinic is not "unserved": with ZERO active doctors the secretária falls
    back to the clinic-level agenda (professional_units.clinic_servable: `if not roster: return
    True`). The patient books normally; the confirmation names no doctor; the appointment and its
    calendar event have professional_id NULL (the clinic's own agenda).

    SPEC section 11 tells the manager the opposite ("ninguém conseguirá agendar até haver outro").
    Whether that is right is the owner's call: either the zero-doctor clinic must go silent like a
    clinic whose every doctor is unit-hidden, or the dialog text must change."""
    world = await _world(
        db, only_a=True, a_inherits=True, clinic_list=True, flow_state=FlowState.IDLE
    )
    await _switch(db, world.tenant_id, world.a, False)

    await _turn("Oi")
    await _turn("🗓️ Agendar")
    await _finish_booking(db, world, service=SERVICE_ROW)

    [appointment] = await _appointments(db)
    [event] = await _events(db)
    assert appointment.professional_id is None
    assert event.professional_id is None
    confirmation = _WireClient.sends[-1][1]
    assert "agendamento está confirmado" in confirmation
    assert "Ana" not in _everything_sent()


async def test_only_doctor_on_the_same_clinic_books_with_the_doctor(db):
    """Control for the observation above: the same clinic with its doctor ON books with him."""
    world = await _world(
        db, only_a=True, a_inherits=True, clinic_list=True, flow_state=FlowState.IDLE
    )
    await _turn("Oi")
    await _turn("🗓️ Agendar")
    await _finish_booking(db, world, service=SERVICE_ROW)
    [appointment] = await _appointments(db)
    [event] = await _events(db)
    assert appointment.professional_id == world.a and event.professional_id == world.a
    assert "Profissional: Dra. Ana Tester" in _WireClient.sends[-1][1]


async def test_only_doctor_switched_off_and_on_again_returns_to_booking_with_him(db):
    world = await _world(
        db, only_a=True, a_inherits=True, clinic_list=True, flow_state=FlowState.IDLE
    )
    await _switch(db, world.tenant_id, world.a, False)
    await _switch(db, world.tenant_id, world.a, True)
    await _turn("Oi")
    await _turn("🗓️ Agendar")
    await _finish_booking(db, world, service=SERVICE_ROW)
    [appointment] = await _appointments(db)
    assert appointment.professional_id == world.a


async def test_only_doctor_off_a_first_contact_does_not_crash_and_names_nobody(db):
    """A brand-new patient writing to a clinic with no active doctor gets the greeting frame (no
    "assistant of Dr. X" line), never an error."""
    world = await _world(db, only_a=True, clinic_list=True, flow_state=FlowState.IDLE)
    await _switch(db, world.tenant_id, world.a, False)
    await _turn("Oi", wa_id="5511955554444")
    assert _WireClient.sends, "a first contact must be answered"
    sent = _everything_sent()
    assert "Ana" not in sent
    assert "instabilidade" not in sent  # the bot's generic "something broke" apology


# --------------------------------------------------------------------------------------------
# 5. The Portal (Brain-Message) channel: the same doctor cards, plus the "more options" route
# --------------------------------------------------------------------------------------------


@pytest_asyncio.fixture
async def client(db):
    from httpx import ASGITransport, AsyncClient

    from secretaria.config import get_settings
    from secretaria.core.database import get_session

    get_settings.cache_clear()
    from secretaria.main import app

    async def _override_session():
        async with db() as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        yield ac
    app.dependency_overrides.pop(get_session, None)


async def _portal_outbound(db, conversation_id) -> dict:
    async with db() as session:
        rows = await session.scalars(
            select(Message).where(
                Message.conversation_id == conversation_id,
                Message.direction == MessageDirection.OUTBOUND,
            )
        )
        return {row.id: row for row in rows}


async def _portal_turn(db, world: World, body: str, reply_id: str | None = None) -> list[Message]:
    """One Portal turn through the real arq entry point; returns the messages it sent."""
    before = set(await _portal_outbound(db, world.conversation))
    await tasks.process_brain_message_inbound(
        {}, str(world.tenant_id), PORTAL_ID, text=body, interactive_reply_id=reply_id
    )
    after = await _portal_outbound(db, world.conversation)
    return [row for row_id, row in after.items() if row_id not in before]


def _doctor_card(messages: list[Message]) -> Message | None:
    for message in messages:
        options = (message.interactive or {}).get("options") or []
        if any(option["id"].startswith("prof|") for option in options):
            return message
    return None


def _card_doctor_ids(card: Message) -> set[str]:
    return {o["id"] for o in card.interactive["options"] if o["id"].startswith("prof|")}


def _portal_everything(messages: list[Message]) -> str:
    return " || ".join(repr((m.body, m.interactive)) for m in messages)


async def _ask_options(client, message_id, tenant_id, **body) -> dict:
    response = await client.post(
        f"/internal/brain-message/messages/{message_id}/options",
        json={"tenant_id": str(tenant_id), "external_id": PORTAL_ID, **body},
        headers=KEY,
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_the_portal_doctor_card_follows_the_switch(db, monkeypatch):
    """Same promise as the WhatsApp list, on the Portal's own card (stored with the message)."""
    _fake_agent(monkeypatch)
    world = await _world(db, with_c=True, portal=True)
    everyone = {f"prof|{world.a}", f"prof|{world.b}", f"prof|{world.c}"}

    card = _doctor_card(await _portal_turn(db, world, "Retina"))
    assert card is not None and _card_doctor_ids(card) == everyone

    await _switch(db, world.tenant_id, world.b, False)
    await _back_to_the_clinic_list(db, world.conversation)
    new = await _portal_turn(db, world, "Retina")
    card = _doctor_card(new)
    assert card is not None
    assert _card_doctor_ids(card) == {f"prof|{world.a}", f"prof|{world.c}"}
    assert "Bruno" not in _portal_everything(new)

    await _switch(db, world.tenant_id, world.b, True)
    await _back_to_the_clinic_list(db, world.conversation)
    card = _doctor_card(await _portal_turn(db, world, "Retina"))
    assert card is not None and _card_doctor_ids(card) == everyone


async def test_a_portal_card_left_on_screen_cannot_page_search_or_pick_him(db, client, monkeypatch):
    """The Portal keeps every card in the chat. B is switched off while a card listing him is on
    screen: (1) the route that serves the rest of the list rebuilds it NOW without him, (2) a
    search for his name finds nobody, (3) tapping his (stale) row selects nobody and books
    nothing. Only the page-1 snapshot stored in the card still names him - that is history, not an
    offer.

    OBSERVATION (LOW): the Portal's tap check accepts the id because the card's stored page-1
    snapshot still lists it (`workers/portal/inbound.py::_validated_brain_message_reply_id`); the
    router then refuses it (the doctor is not in the roster), so the turn falls to the AI agent."""
    agent = _fake_agent(monkeypatch)
    world = await _world(db, with_c=True, portal=True)
    card = _doctor_card(await _portal_turn(db, world, "Retina"))
    assert card is not None and f"prof|{world.b}" in _card_doctor_ids(card)

    await _switch(db, world.tenant_id, world.b, False)

    page = await _ask_options(client, card.id, world.tenant_id)
    assert {item["id"] for item in page["items"]} == {f"prof|{world.a}", f"prof|{world.c}"}
    assert page["total"] == 2
    assert "Bruno" not in repr(page)
    found = await _ask_options(client, card.id, world.tenant_id, q="bruno")
    assert found["items"] == [] and found["total"] == 0

    new = await _portal_turn(db, world, "Dr. Bruno Tester", f"prof|{world.b}")
    assert await _selected(db, world) != "b"
    assert await _appointments(db) == []
    assert agent.messages  # the router let go of the tap; the (fake) agent answered
    assert "Bruno" not in _portal_everything(new)

    # B comes back: the same stale card works again (nothing was deleted anywhere)
    await _switch(db, world.tenant_id, world.b, True)
    again = await _ask_options(client, card.id, world.tenant_id, q="bruno")
    assert [item["id"] for item in again["items"]] == [f"prof|{world.b}"]


async def test_the_portal_option_lists_resolve_against_the_roster_of_now(db):
    """`list_options` rebuilds a card's list from the stored scope AND the current roster: a
    "pool" card (the rebooking's "Outro médico") that stored B's id keeps listing nobody who is
    off, and `contains` (the tap check of a row beyond page 1) refuses his id."""
    from secretaria.services import list_options as lo
    from secretaria.workers.shared.flow_simulation_input import load_simulation_inputs

    world = await _world(db, with_c=True)
    pool = {"insurance": None, "only_ids": [str(world.a), str(world.b), str(world.c)]}
    whole = {"insurance": None}

    async def _inputs():
        async with db() as session:
            return await load_simulation_inputs(session, await session.get(Tenant, world.tenant_id))

    def _listed(inputs, scope, **kw) -> list[str]:
        page = lo.options_page(
            lo.KIND_PROFESSIONAL, scope, inputs.tenant, inputs.professionals, **kw
        )
        return [item["id"] for item in page.items]

    def _accepts(inputs, scope, doctor) -> bool:
        return lo.contains(
            lo.KIND_PROFESSIONAL, scope, inputs.tenant, inputs.professionals, f"prof|{doctor}"
        )

    inputs = await _inputs()
    assert set(_listed(inputs, pool)) == {f"prof|{d}" for d in (world.a, world.b, world.c)}
    assert _accepts(inputs, pool, world.b) and _accepts(inputs, whole, world.b)

    await _switch(db, world.tenant_id, world.b, False)
    inputs = await _inputs()
    # what the flow OFFERS and what it COUNTS (topology / owner of an old consultation) agree
    assert {p.id for p in inputs.professionals} == {world.a, world.c}
    assert {p.id for p in everyone_of(inputs.professionals)} == {world.a, world.c}
    for scope in (pool, whole):
        assert set(_listed(inputs, scope)) == {f"prof|{world.a}", f"prof|{world.c}"}
        assert _listed(inputs, scope, q="bruno") == []
        assert not _accepts(inputs, scope, world.b)
        assert _accepts(inputs, scope, world.a)

    await _switch(db, world.tenant_id, world.b, True)
    inputs = await _inputs()
    assert _accepts(inputs, pool, world.b) and _accepts(inputs, whole, world.b)


# --------------------------------------------------------------------------------------------
# 6. The AI agent's own tools (what the model can list, pick, read and book)
# --------------------------------------------------------------------------------------------


@contextmanager
def _agent_context(tenant_id, conversation_id=None):
    """What `graph.run_agent` sets before a model turn (tenant, no runtime config, conversation)."""
    from secretaria.ai import tools as ai_tools

    tokens = (
        (ai_tools._tenant_id_ctx, ai_tools._tenant_id_ctx.set(tenant_id)),
        (ai_tools._tenant_config_ctx, ai_tools._tenant_config_ctx.set(None)),
        (ai_tools._conversation_id_ctx, ai_tools._conversation_id_ctx.set(conversation_id)),
    )
    try:
        yield
    finally:
        for var, token in tokens:
            var.reset(token)


def _after(error: str, marker: str = "disponíveis:") -> str:
    """The part of a tool error that LISTS the doctors the patient may choose from."""
    assert marker in error, error
    return error.split(marker, 1)[1]


async def test_the_agents_professional_tools_follow_the_switch(db):
    from secretaria.ai.tools import SelectProfessionalRequested
    from secretaria.plugins import multi_professional as mp

    world = await _world(db, with_c=True)

    async def _listed() -> list[str]:
        with _agent_context(world.tenant_id):
            return sorted(
                p["name"] for p in (await mp.list_professionals.ainvoke({}))["professionals"]
            )

    async def _select(name: str):
        with _agent_context(world.tenant_id):
            try:
                return await mp.select_professional_and_continue.ainvoke(
                    {"professional_name": name}
                )
            except SelectProfessionalRequested as picked:
                return picked

    assert await _listed() == ["Dr. Bruno Tester", "Dr. Caio Tester", "Dra. Ana Tester"]
    picked = await _select("Dr. Bruno Tester")
    assert isinstance(picked, SelectProfessionalRequested) and picked.professional_id == world.b

    await _switch(db, world.tenant_id, world.b, False)
    assert await _listed() == ["Dr. Caio Tester", "Dra. Ana Tester"]
    for spelling in ("Dr. Bruno Tester", "dr. bruno tester", "DR. BRUNO TESTER"):
        refused = await _select(spelling)
        assert isinstance(refused, dict), spelling  # no SelectProfessionalRequested raised
        offered = _after(refused["error"])
        assert "Bruno" not in offered and "Ana" in offered and "Caio" in offered
    picked = await _select("Dra. Ana Tester")
    assert isinstance(picked, SelectProfessionalRequested) and picked.professional_id == world.a

    await _switch(db, world.tenant_id, world.b, True)
    assert "Dr. Bruno Tester" in await _listed()
    picked = await _select("Dr. Bruno Tester")
    assert isinstance(picked, SelectProfessionalRequested) and picked.professional_id == world.b


async def test_the_agent_cannot_read_or_book_the_switched_off_doctors_agenda(db):
    """Reading free times or creating a consultation names the doctor: B off -> a "not found"
    answer listing only the doctors left, no slots, nothing written. The control call (A, with a
    service that does not exist) gets past the doctor step and fails on the SERVICE, which proves
    the refusal for B is about B."""
    from secretaria.plugins import multi_professional as mp

    world = await _world(db, with_c=True)
    await _switch(db, world.tenant_id, world.b, False)
    day = (datetime.now(UTC) + timedelta(days=3)).date()
    start = f"{day.isoformat()}T10:00:00"
    end = f"{day.isoformat()}T10:30:00"

    with _agent_context(world.tenant_id, world.conversation):
        slots = await mp.list_free_slots_for_professional.ainvoke(
            {"professional_name": "Dr. Bruno Tester", "day": day.isoformat()}
        )
        booked = await mp.create_event_for_professional.ainvoke(
            {
                "professional_name": "Dr. Bruno Tester",
                "start": start,
                "end": end,
                "summary": "Consulta - Maria Tester",
                "appointment_type": "Retina",
            }
        )
        control = await mp.create_event_for_professional.ainvoke(
            {
                "professional_name": "Dra. Ana Tester",
                "start": start,
                "end": end,
                "summary": "Consulta - Maria Tester",
                "appointment_type": "Servico Que Nao Existe",
            }
        )

    for refused in (slots, booked):
        assert set(refused) == {"error"}, refused
        offered = _after(refused["error"])
        assert "Bruno" not in offered and "Ana" in offered and "Caio" in offered
    assert "Profissionais disponíveis" not in control.get("error", ""), control
    assert await _appointments(db) == [] and await _events(db) == []


async def test_the_availability_tool_refuses_the_switched_off_doctor_in_every_roster_size(db):
    from secretaria.ai.availability_tool import get_availability

    world = await _world(db, with_c=True)

    async def _ask(professional: str = "Dr. Bruno Tester") -> dict:
        with _agent_context(world.tenant_id, world.conversation):
            return await get_availability.ainvoke({"professional": professional})

    # two doctors left (multi): "not found" + the names of the two
    await _switch(db, world.tenant_id, world.b, False)
    refused = await _ask()
    assert set(refused) == {"error"}
    offered = _after(refused["error"])
    assert "Bruno" not in offered and "Ana" in offered and "Caio" in offered

    # one doctor left (sole): the clinic "is" Dra. Ana now, and says so
    await _switch(db, world.tenant_id, world.c, False)
    refused = await _ask()
    assert set(refused) == {"error"}
    assert "Bruno" not in _after(refused["error"], "atende com:") and "Ana" in refused["error"]

    # nobody left: a named doctor is refused with "no professionals" (no name offered at all)
    await _switch(db, world.tenant_id, world.a, False)
    refused = await _ask()
    assert set(refused) == {"error"}
    assert "Bruno" not in refused["error"] and "Ana" not in refused["error"]


# --------------------------------------------------------------------------------------------
# 7. Everything else that PRESENTS a doctor to a patient
# --------------------------------------------------------------------------------------------


async def test_the_first_greeting_speaks_for_the_only_active_doctor_never_for_an_off_one(db):
    """ "Sou a SecretarIA, assistente virtual da Dra. X" is said only when exactly ONE doctor is
    active; the roster of the clinic decides, so a switched-off doctor can never be that one."""
    from secretaria.workers.shared.greeting import _load_sole_professional

    world = await _world(db, flow_state=FlowState.IDLE)

    async def _sole():
        async with db() as session:
            return await _load_sole_professional(session, world.tenant_id)

    async def _first_contact(wa_id: str) -> str:
        _WireClient.sends = []
        await _turn("Oi", wa_id=wa_id)
        return _everything_sent()

    assert await _sole() is None  # two doctors: the greeting speaks for the clinic
    text = await _first_contact("5511955550001")
    assert "assistente virtual da clínica" in text

    await _switch(db, world.tenant_id, world.b, False)
    assert await _sole() == ("Dra. Ana Tester", "Oftalmologia")
    text = await _first_contact("5511955550002")
    assert "assistente virtual da Dra. Ana Tester" in text and "Bruno" not in text

    await _switch(db, world.tenant_id, world.a, False)
    assert await _sole() is None
    text = await _first_contact("5511955550003")  # nobody active: no doctor named at all
    assert "assistente virtual da clínica" in text
    assert "Ana" not in text and "Bruno" not in text

    await _switch(db, world.tenant_id, world.b, True)
    assert await _sole() == ("Dr. Bruno Tester", "Oftalmologia")


async def test_independent_convenio_plans_and_payment_rules_drop_the_switched_off_doctor(db):
    """Convênio mode "independent": the plans the patient is asked about are the UNION of the
    ACTIVE doctors' own plans, and when two doctors have different payment rules for one plan the
    answer to the patient NAMES them. B off: his exclusive plan disappears and his name is gone
    from the rule."""
    from secretaria.services.insurance_catalog import load_tenant_insurance
    from secretaria.services.insurance_payment_note import payment_rules_for

    world = await _world(db, tenant_config={"insurance_mode": "independent"})
    async with db() as session:
        session.add_all(
            [
                ProfessionalInsurancePlan(
                    professional_id=world.a,
                    tenant_id=world.tenant_id,
                    custom_name="Plano Comum",
                    custom_payment_note="Pagamento na clinica",
                    is_active=True,
                ),
                ProfessionalInsurancePlan(
                    professional_id=world.b,
                    tenant_id=world.tenant_id,
                    custom_name="Plano Comum",
                    custom_payment_note="Pagamento na recepcao",
                    is_active=True,
                ),
                ProfessionalInsurancePlan(
                    professional_id=world.b,
                    tenant_id=world.tenant_id,
                    custom_name="Plano So Bruno",
                    is_active=True,
                ),
            ]
        )
        await session.commit()

    async def _plans() -> set[str]:
        async with db() as session:
            loaded = await load_tenant_insurance(session, world.tenant_id)
            return {p["name"] for p in loaded.plans}

    async def _rules() -> list[tuple[str | None, str | None]]:
        async with db() as session:
            tenant = await session.get(Tenant, world.tenant_id)
            return await payment_rules_for(session, tenant, "Plano Comum")

    assert await _plans() == {"Plano Comum", "Plano So Bruno"}
    labelled = await _rules()
    assert {(names, note) for names, note in labelled} == {
        ("Dra. Ana Tester", "Pagamento na clinica"),
        ("Dr. Bruno Tester", "Pagamento na recepcao"),
    }

    await _switch(db, world.tenant_id, world.b, False)
    assert await _plans() == {"Plano Comum"}
    assert await _rules() == [(None, "Pagamento na clinica")]  # one rule left: unlabelled

    await _switch(db, world.tenant_id, world.b, True)
    assert await _plans() == {"Plano Comum", "Plano So Bruno"}
    assert len(await _rules()) == 2


async def test_the_revision_offer_is_not_made_in_the_name_of_a_switched_off_doctor(db):
    """ "Você fez uma primeira consulta com o Dr. X ... quer marcar a revisão?" (Instituto
    Gicovate only) is made only for a first visit whose doctor is still bookable. B off: the
    question is not asked about B's first visit (and would not have named him); A's patients are
    not affected; B back on: the question returns.

    OBSERVATION (LOW, by design of the rule "the doctor still offers one"): a patient whose first
    consultation was with a switched-off doctor is simply not asked about the revision."""
    from secretaria.services.revision_offer import find_revision_offer

    world = await _world(db, clinic_name="Instituto Gicovate", flow_state=FlowState.IDLE)
    revision = {"name": "Revisão", "duration_min": 30, "is_active": True}
    async with db() as session:
        for doctor_id in (world.a, world.b):
            (await session.get(Professional, doctor_id)).appointment_types = [*RETINA, revision]
        await session.commit()

    other = uuid4()
    async with db() as session:
        session.add(
            Patient(
                id=other,
                tenant_id=world.tenant_id,
                wa_id="5511955559999",
                name="Joao Tester",
                lgpd_accepted_at=datetime.now(UTC),
            )
        )
        long_ago = datetime.now(UTC) - timedelta(days=20)
        for patient_id, doctor_id in ((world.patient, world.b), (other, world.a)):
            session.add(
                Appointment(
                    tenant_id=world.tenant_id,
                    patient_id=patient_id,
                    professional_id=doctor_id,
                    unit_id=world.sede,
                    google_event_id=f"loc_{uuid4().hex}",
                    appointment_type="Primeira Consulta",
                    start_at=long_ago,
                    end_at=long_ago + timedelta(minutes=30),
                    status=AppointmentStatus.ATTENDED,
                )
            )
        await session.commit()

    async def _offer(patient_id):
        async with db() as session:
            tenant = await session.get(Tenant, world.tenant_id)
            return await find_revision_offer(session, tenant, patient_id)

    offer = await _offer(world.patient)
    assert offer is not None and offer.professional_id == world.b
    assert "Dr. Bruno Tester" in offer.body

    await _switch(db, world.tenant_id, world.b, False)
    assert await _offer(world.patient) is None
    offer = await _offer(other)  # a patient of A: untouched
    assert offer is not None and offer.professional_id == world.a

    await _switch(db, world.tenant_id, world.b, True)
    offer = await _offer(world.patient)
    assert offer is not None and offer.professional_id == world.b


async def test_a_service_only_the_switched_off_doctor_offers_leaves_the_list_with_him(
    db, monkeypatch
):
    """The service list a patient picks from is built from the doctors who can be booked. A
    service that only B offers ("Cirurgia") is listed while he is on, is gone while he is off
    (typing its name does not start a booking), and returns with him."""
    from secretaria.services.attendee import LABEL_ATTENDEE_SELF

    _fake_agent(monkeypatch)
    world = await _world(db, flow_state=FlowState.IDLE)
    surgery = {"name": "Cirurgia", "duration_min": 60, "is_active": True}
    async with db() as session:
        (await session.get(Professional, world.b)).appointment_types = [*RETINA, surgery]
        await session.commit()

    async def _offered_services() -> list[str]:
        async with db() as session, session.begin():
            row = await session.get(Conversation, world.conversation)
            row.flow_state = FlowState.IDLE
            row.flow_step = None
            row.flow_selected_type = None
            row.flow_selected_professional_id = None
        _WireClient.sends = []
        await _turn("Oi")
        await _turn("🗓️ Agendar")
        step = (await _conversation(db, world.conversation)).flow_step
        if step == fr.STEP_AWAITING_ATTENDEE_CHOICE:
            await _turn(LABEL_ATTENDEE_SELF)
        kind, _body, rows = _WireClient.sends[-1]
        assert kind == "list"
        return [r for r in _ids(rows) if r.startswith("svc|")]

    assert await _offered_services() == ["svc|Cirurgia", "svc|Retina"]
    await _switch(db, world.tenant_id, world.b, False)
    assert await _offered_services() == ["svc|Retina"]

    await _turn("Cirurgia")  # the patient types it anyway
    assert (await _conversation(db, world.conversation)).flow_selected_type != "Cirurgia"
    assert await _appointments(db) == []

    await _switch(db, world.tenant_id, world.b, True)
    assert await _offered_services() == ["svc|Cirurgia", "svc|Retina"]
