"""GET /tenants/me/conversations/{id}/appointments - the console's appointment history (TASK-110).

The Brain-Message context panel lists EVERY appointment of the conversation's patient (any
status, past or upcoming), split into the patient's own and the ones they booked for someone
else. NOT narrowed by role (owner's decision, 2026-12-02, "Ver todas"): a viewer restricted to
his own agenda sees the patient's whole history too, colleagues' appointments included.
"""

import os

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("META_APP_SECRET", "test-app-secret")
os.environ.setdefault("META_VERIFY_TOKEN", "test-verify-token")
os.environ.setdefault("META_ACCESS_TOKEN", "test-access-token")
os.environ.setdefault("META_PHONE_NUMBER_ID", "1234567890")
os.environ.setdefault("ENCRYPTION_KEY", "gBSpATEZoI21UX0_59nHvxdUDJ4drCttg2RAEaPJc1w=")

from datetime import UTC, datetime, timedelta  # noqa: E402
from uuid import UUID, uuid4  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool  # noqa: E402

from secretaria.api.hub.deps import get_current_tenant  # noqa: E402
from secretaria.core.database import Base, get_session  # noqa: E402
from secretaria.models import (  # noqa: E402
    Appointment,
    AppointmentStatus,
    Conversation,
    HandoverState,
    Patient,
    Professional,
    ProfessionalInsurancePlan,
    Tenant,
    TenantInsurancePlan,
    Unit,
)
from secretaria.services import patient_appointment_history  # noqa: E402
from secretaria.services.agenda_visibility import AgendaViewer  # noqa: E402
from tests._agenda_viewer import view_as  # noqa: E402


@pytest_asyncio.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield maker
    await engine.dispose()


async def _tenant(db, name: str) -> Tenant:
    async with db() as session:
        t = Tenant(id=uuid4(), clinic_name=name, phone_number_id=str(uuid4())[:12])
        session.add(t)
        await session.commit()
        await session.refresh(t)
        return t


@pytest_asyncio.fixture
async def tenant(db) -> Tenant:
    return await _tenant(db, "Clinic")


@pytest.fixture(autouse=True)
def _override(db, tenant):
    from secretaria.main import app

    async def _fake_get_session():
        async with db() as session:
            yield session

    async def _fake_get_current_tenant():
        return tenant

    app.dependency_overrides[get_session] = _fake_get_session
    app.dependency_overrides[get_current_tenant] = _fake_get_current_tenant
    yield
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_current_tenant, None)


async def _professional(db, tenant_id: UUID, name: str) -> UUID:
    async with db() as session:
        professional = Professional(id=uuid4(), tenant_id=tenant_id, name=name, is_active=True)
        session.add(professional)
        await session.commit()
        return professional.id


async def _unit(db, tenant_id: UUID, name: str) -> UUID:
    async with db() as session:
        unit = Unit(id=uuid4(), tenant_id=tenant_id, name=name)
        session.add(unit)
        await session.commit()
        return unit.id


async def _custom_plan(db, tenant_id: UUID, name: str) -> UUID:
    async with db() as session:
        plan = TenantInsurancePlan(id=uuid4(), tenant_id=tenant_id, custom_name=name)
        session.add(plan)
        await session.commit()
        return plan.id


async def _conversation(db, tenant: Tenant, name: str = "Paciente") -> Conversation:
    async with db() as session:
        patient = Patient(tenant_id=tenant.id, wa_id=str(uuid4().int)[:13], name=name)
        session.add(patient)
        await session.flush()
        conv = Conversation(
            tenant_id=tenant.id, patient_id=patient.id, handover_state=HandoverState.BOT_ACTIVE
        )
        session.add(conv)
        await session.commit()
        await session.refresh(conv)
        return conv


async def _appointment(
    db,
    tenant_id: UUID,
    conversation: Conversation,
    *,
    days: float = 1,
    status: AppointmentStatus = AppointmentStatus.SCHEDULED,
    service: str | None = "Consulta",
    professional_id: UUID | None = None,
    unit_id: UUID | None = None,
    insurance: str | None = None,
    plan_id: UUID | None = None,
    professional_plan_id: UUID | None = None,
    attendee_name: str | None = None,
    start: datetime | None = None,
    with_end: bool = True,
    open_until: datetime | None = None,
) -> UUID:
    begin = start if start is not None else datetime.now(UTC) + timedelta(days=days)
    async with db() as session:
        row = Appointment(
            id=uuid4(),
            tenant_id=tenant_id,
            patient_id=conversation.patient_id,
            professional_id=professional_id,
            unit_id=unit_id,
            google_event_id=f"evt-{uuid4()}",
            appointment_type=service,
            start_at=begin,
            end_at=begin + timedelta(minutes=30) if with_end else None,
            status=status,
            insurance=insurance,
            insurance_plan_id=plan_id,
            insurance_professional_plan_id=professional_plan_id,
            attendee_name=attendee_name,
            open_until=open_until,
        )
        session.add(row)
        await session.commit()
        return row.id


def _url(conversation: Conversation) -> str:
    return f"/tenants/me/conversations/{conversation.id}/appointments"


async def test_returns_every_status_split_by_who_the_visit_is_for(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    ids = {
        status: await _appointment(db, tenant.id, conv, days=index + 1, status=status)
        for index, status in enumerate(AppointmentStatus)
    }
    for_mother = await _appointment(db, tenant.id, conv, days=30, attendee_name="Maria Souza")
    for_son = await _appointment(
        db,
        tenant.id,
        conv,
        days=-4,
        status=AppointmentStatus.ATTENDED,
        attendee_name="João Souza",
    )

    response = await client.get(_url(conv))

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"own", "for_others", "restricted", "truncated"}
    assert {row["id"] for row in body["own"]} == {str(i) for i in ids.values()}
    assert {row["status"] for row in body["own"]} == {s.value for s in AppointmentStatus}
    assert all(row["attendee_name"] is None for row in body["own"])
    assert {row["id"]: row["attendee_name"] for row in body["for_others"]} == {
        str(for_mother): "Maria Souza",
        str(for_son): "João Souza",
    }
    assert body["restricted"] is False
    assert body["truncated"] is False


async def test_each_row_names_service_professional_unit_and_window(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    ana = await _professional(db, tenant.id, "Dra. Ana")
    centro = await _unit(db, tenant.id, "Unidade Centro")
    start = datetime(2027, 3, 4, 17, 30, tzinfo=UTC)
    appointment_id = await _appointment(
        db,
        tenant.id,
        conv,
        service="Primeira consulta",
        professional_id=ana,
        unit_id=centro,
        insurance="Particular",
        start=start,
    )

    response = await client.get(_url(conv))

    [row] = response.json()["own"]
    assert row == {
        "id": str(appointment_id),
        "status": "scheduled",
        "service": "Primeira consulta",
        "start": row["start"],
        "end": row["end"],
        "professional_name": "Dra. Ana",
        "unit_name": "Unidade Centro",
        "insurance": "Particular",
        "attendee_name": None,
        "open_until": None,
    }
    assert datetime.fromisoformat(row["start"]) == start
    assert datetime.fromisoformat(row["end"]) == start + timedelta(minutes=30)


async def test_naive_timestamps_from_the_database_are_served_as_utc(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    await _appointment(db, tenant.id, conv, start=datetime(2027, 3, 4, 17, 30))

    [row] = (await client.get(_url(conv))).json()["own"]

    assert datetime.fromisoformat(row["start"]) == datetime(2027, 3, 4, 17, 30, tzinfo=UTC)


async def test_rows_without_the_optional_facts_still_come(client: AsyncClient, db, tenant) -> None:
    conv = await _conversation(db, tenant)
    await _appointment(db, tenant.id, conv, service=None)

    [row] = (await client.get(_url(conv))).json()["own"]

    assert row["service"] is None
    assert row["professional_name"] is None
    assert row["unit_name"] is None
    assert row["insurance"] is None


@pytest.mark.parametrize("typed", [None, "", "   "])
async def test_a_blank_convenio_answer_is_no_answer(client: AsyncClient, db, tenant, typed) -> None:
    conv = await _conversation(db, tenant)
    await _appointment(db, tenant.id, conv, insurance=typed)

    [row] = (await client.get(_url(conv))).json()["own"]

    assert row["insurance"] is None


async def test_convenio_is_the_clinics_plan_name_when_it_resolved_else_what_was_typed(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    plan_id = await _custom_plan(db, tenant.id, "Plano Saúde Total")
    with_plan = await _appointment(
        db, tenant.id, conv, days=3, insurance="plano saude total ", plan_id=plan_id
    )
    typed_only = await _appointment(db, tenant.id, conv, days=2, insurance="  Cabesp ")

    rows = {row["id"]: row for row in (await client.get(_url(conv))).json()["own"]}

    assert rows[str(with_plan)]["insurance"] == "Plano Saúde Total"
    assert rows[str(typed_only)]["insurance"] == "Cabesp"


async def test_convenio_booked_with_a_doctors_own_plan_row_is_named_by_it(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    ana = await _professional(db, tenant.id, "Dra. Ana")
    async with db() as session:
        plan = ProfessionalInsurancePlan(
            id=uuid4(), professional_id=ana, tenant_id=tenant.id, custom_name="Plano da Ana"
        )
        session.add(plan)
        await session.commit()
        plan_id = plan.id
    await _appointment(
        db,
        tenant.id,
        conv,
        professional_id=ana,
        insurance="plano da ana",
        professional_plan_id=plan_id,
    )

    [row] = (await client.get(_url(conv))).json()["own"]

    assert row["insurance"] == "Plano da Ana"


async def test_a_plan_of_another_clinic_never_names_the_convenio(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    other = await _tenant(db, "Other Clinic")
    foreign_plan = await _custom_plan(db, other.id, "Plano Secreto da Outra")
    await _appointment(db, tenant.id, conv, insurance="Cabesp", plan_id=foreign_plan)

    [row] = (await client.get(_url(conv))).json()["own"]

    assert "Secreto" not in str(row)
    assert row["insurance"] == "Cabesp"


async def test_newest_first_within_each_group(client: AsyncClient, db, tenant) -> None:
    conv = await _conversation(db, tenant)
    old = await _appointment(db, tenant.id, conv, days=-10, status=AppointmentStatus.ATTENDED)
    soon = await _appointment(db, tenant.id, conv, days=3)
    recent = await _appointment(db, tenant.id, conv, days=-2, status=AppointmentStatus.NO_SHOW)
    other_old = await _appointment(db, tenant.id, conv, days=-9, attendee_name="Maria")
    other_new = await _appointment(db, tenant.id, conv, days=9, attendee_name="Maria")

    body = (await client.get(_url(conv))).json()

    assert [row["id"] for row in body["own"]] == [str(soon), str(recent), str(old)]
    assert [row["id"] for row in body["for_others"]] == [str(other_new), str(other_old)]


async def test_only_this_patients_appointments_are_listed(client: AsyncClient, db, tenant) -> None:
    conv = await _conversation(db, tenant, "Esta paciente")
    someone_else = await _conversation(db, tenant, "Outra paciente")
    mine = await _appointment(db, tenant.id, conv)
    await _appointment(db, tenant.id, someone_else)
    # A block slot on the agenda has no patient at all.
    async with db() as session:
        start = datetime.now(UTC) + timedelta(days=2)
        session.add(
            Appointment(
                tenant_id=tenant.id,
                patient_id=None,
                google_event_id=f"evt-{uuid4()}",
                start_at=start,
                end_at=start + timedelta(hours=1),
            )
        )
        await session.commit()

    body = (await client.get(_url(conv))).json()

    assert [row["id"] for row in body["own"]] == [str(mine)]
    assert body["for_others"] == []


async def test_a_patient_without_appointments_is_an_empty_answer_not_an_error(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)

    response = await client.get(_url(conv))

    assert response.status_code == 200
    assert response.json() == {"own": [], "for_others": [], "restricted": False, "truncated": False}


async def test_a_row_without_a_start_is_left_out(client: AsyncClient, db, tenant) -> None:
    conv = await _conversation(db, tenant)
    kept = await _appointment(db, tenant.id, conv)
    async with db() as session:
        session.add(
            Appointment(
                tenant_id=tenant.id,
                patient_id=conv.patient_id,
                google_event_id=f"evt-{uuid4()}",
                start_at=None,
            )
        )
        await session.commit()

    body = (await client.get(_url(conv))).json()

    assert [row["id"] for row in body["own"]] == [str(kept)]


async def test_another_clinics_conversation_is_a_404(client: AsyncClient, db, tenant) -> None:
    other = await _tenant(db, "Other Clinic")
    foreign = await _conversation(db, other, "Paciente de outra clínica")
    await _appointment(db, other.id, foreign)

    response = await client.get(_url(foreign))

    assert response.status_code == 404
    assert response.json() == {"detail": "Conversation not found"}


@pytest.mark.parametrize("conversation_id", ["not-a-uuid", str(uuid4())])
async def test_an_unknown_or_malformed_conversation_is_a_404(
    client: AsyncClient, conversation_id
) -> None:
    response = await client.get(f"/tenants/me/conversations/{conversation_id}/appointments")

    assert response.status_code == 404


async def test_another_clinics_rows_never_leak_even_with_this_patients_id(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    other = await _tenant(db, "Other Clinic")
    foreign_professional = await _professional(db, other.id, "Dr. Estranho")
    foreign_unit = await _unit(db, other.id, "Unidade Estranha")
    # An inconsistent row of the other clinic naming THIS clinic's patient.
    await _appointment(db, other.id, conv, service="Consulta alheia")
    # This clinic's row pointing at the other clinic's professional and unit by id.
    mine = await _appointment(
        db, tenant.id, conv, professional_id=foreign_professional, unit_id=foreign_unit
    )

    body = (await client.get(_url(conv))).json()

    assert [row["id"] for row in body["own"]] == [str(mine)]
    [row] = body["own"]
    assert row["professional_name"] is None
    assert row["unit_name"] is None
    assert "Estranh" not in str(body)
    assert "alheia" not in str(body)


async def test_a_viewer_restricted_to_his_own_agenda_still_sees_the_whole_history(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    ana = await _professional(db, tenant.id, "Dra. Ana")
    beto = await _professional(db, tenant.id, "Dr. Beto")
    hers = await _appointment(db, tenant.id, conv, days=1, professional_id=ana)
    hers_for_other = await _appointment(
        db, tenant.id, conv, days=2, professional_id=ana, attendee_name="Maria"
    )
    colleagues = await _appointment(db, tenant.id, conv, days=3, professional_id=beto)
    colleagues_for_other = await _appointment(
        db, tenant.id, conv, days=4, professional_id=beto, attendee_name="Maria"
    )
    nobodys = await _appointment(db, tenant.id, conv, days=5, professional_id=None)
    view_as(AgendaViewer("own", ana))

    body = (await client.get(_url(conv))).json()

    # Owner's decision (2026-12-02, "Ver todas"): the agenda's scope does not narrow the history.
    assert [row["id"] for row in body["own"]] == [str(nobodys), str(colleagues), str(hers)]
    assert [row["id"] for row in body["for_others"]] == [
        str(colleagues_for_other),
        str(hers_for_other),
    ]
    assert {row["professional_name"] for row in body["own"]} == {"Dra. Ana", "Dr. Beto", None}
    assert body["restricted"] is False


async def test_a_restricted_viewer_with_no_professional_of_his_own_sees_the_history_too(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    ana = await _professional(db, tenant.id, "Dra. Ana")
    mine = await _appointment(db, tenant.id, conv, professional_id=ana)
    nobodys = await _appointment(db, tenant.id, conv, days=2, professional_id=None)
    view_as(AgendaViewer("own", None))

    body = (await client.get(_url(conv))).json()

    assert [row["id"] for row in body["own"]] == [str(nobodys), str(mine)]
    assert body["for_others"] == []
    assert body["restricted"] is False
    assert body["truncated"] is False


async def test_a_clinic_wide_viewer_sees_everything_including_rows_without_a_professional(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    ana = await _professional(db, tenant.id, "Dra. Ana")
    beto = await _professional(db, tenant.id, "Dr. Beto")
    await _appointment(db, tenant.id, conv, days=1, professional_id=ana)
    await _appointment(db, tenant.id, conv, days=2, professional_id=beto)
    await _appointment(db, tenant.id, conv, days=3, professional_id=None)
    view_as(AgendaViewer("clinic", ana))  # a manager who is also a doctor

    body = (await client.get(_url(conv))).json()

    assert len(body["own"]) == 3
    assert body["restricted"] is False


async def test_a_long_history_is_cut_at_the_cap_and_says_so(
    client: AsyncClient, db, tenant, monkeypatch
) -> None:
    monkeypatch.setattr(patient_appointment_history, "HISTORY_LIMIT", 3)
    conv = await _conversation(db, tenant)
    newest = [await _appointment(db, tenant.id, conv, days=-d) for d in (1, 2, 3)]
    await _appointment(db, tenant.id, conv, days=-4)
    await _appointment(db, tenant.id, conv, days=-5)

    body = (await client.get(_url(conv))).json()

    assert [row["id"] for row in body["own"]] == [str(i) for i in newest]
    assert body["truncated"] is True


async def test_exactly_the_cap_is_not_truncated(
    client: AsyncClient, db, tenant, monkeypatch
) -> None:
    monkeypatch.setattr(patient_appointment_history, "HISTORY_LIMIT", 3)
    conv = await _conversation(db, tenant)
    for day in (1, 2, 3):
        await _appointment(db, tenant.id, conv, days=-day)

    body = (await client.get(_url(conv))).json()

    assert len(body["own"]) == 3
    assert body["truncated"] is False


async def test_the_cap_counts_the_whole_history_whoever_looks(
    client: AsyncClient, db, tenant, monkeypatch
) -> None:
    monkeypatch.setattr(patient_appointment_history, "HISTORY_LIMIT", 2)
    conv = await _conversation(db, tenant)
    ana = await _professional(db, tenant.id, "Dra. Ana")
    beto = await _professional(db, tenant.id, "Dr. Beto")
    hers = await _appointment(db, tenant.id, conv, days=-1, professional_id=ana)
    colleagues = await _appointment(db, tenant.id, conv, days=-2, professional_id=beto)
    await _appointment(db, tenant.id, conv, days=-3, professional_id=beto)
    view_as(AgendaViewer("own", ana))

    body = (await client.get(_url(conv))).json()

    # A colleague's older row makes "there are older ones" true for him too: no per-viewer cut.
    assert [row["id"] for row in body["own"]] == [str(hers), str(colleagues)]
    assert body["truncated"] is True


async def test_a_booking_with_no_recorded_end_comes_with_a_null_end(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    await _appointment(db, tenant.id, conv, with_end=False)

    [row] = (await client.get(_url(conv))).json()["own"]

    assert row["end"] is None
    assert row["start"] is not None


async def test_a_released_slot_says_so_until_its_start(client: AsyncClient, db, tenant) -> None:
    conv = await _conversation(db, tenant)
    start = datetime.now(UTC) + timedelta(days=2)
    released = await _appointment(db, tenant.id, conv, start=start, open_until=start)
    ordinary = await _appointment(db, tenant.id, conv, days=3)

    rows = {row["id"]: row for row in (await client.get(_url(conv))).json()["own"]}

    assert datetime.fromisoformat(rows[str(released)]["open_until"]) == start
    assert rows[str(released)]["status"] == "scheduled"  # still a live booking, on offer
    assert rows[str(ordinary)]["open_until"] is None


async def test_a_release_that_reached_its_start_is_an_ordinary_consultation_again(
    client: AsyncClient, db, tenant
) -> None:
    conv = await _conversation(db, tenant)
    start = datetime.now(UTC) - timedelta(hours=2)
    await _appointment(db, tenant.id, conv, start=start, open_until=start)

    [row] = (await client.get(_url(conv))).json()["own"]

    assert row["open_until"] is None


@pytest.mark.parametrize(
    "status", [AppointmentStatus.CANCELLED, AppointmentStatus.ATTENDED, AppointmentStatus.NO_SHOW]
)
async def test_only_a_live_consultation_can_be_open(
    client: AsyncClient, db, tenant, status
) -> None:
    conv = await _conversation(db, tenant)
    start = datetime.now(UTC) + timedelta(days=2)
    await _appointment(db, tenant.id, conv, status=status, start=start, open_until=start)

    [row] = (await client.get(_url(conv))).json()["own"]

    assert row["status"] == status.value
    assert row["open_until"] is None


async def test_the_history_requires_a_hub_token(
    client: AsyncClient, db, tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from secretaria.api.hub import deps as hub_deps
    from secretaria.main import app

    conv = await _conversation(db, tenant)
    app.dependency_overrides.pop(get_current_tenant, None)

    async def _fake_verify(token: str):
        return None

    monkeypatch.setattr(hub_deps, "verify_subscription_token", _fake_verify)

    response = await client.get(_url(conv))

    assert response.status_code == 401
