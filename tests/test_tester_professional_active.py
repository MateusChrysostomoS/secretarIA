"""TASK-124 TESTER (secretarIA) - black-box tests of the internal endpoint that switches one
professional's agenda registration OFF / ON for the patient flow.

    PUT /internal/tenants/{tenant_id}/professionals/{professional_id}/active
    body {"active": bool, "only_if_unconfigured_invitee": bool = false}
    -> 200 {"professional_id", "is_active", "was_active", "changed"}

Written from SPEC section 2 / 8.2 / 8.3 and the contract, by someone who did not write the code.
Everything runs on a REAL in-memory sqlite database with `get_session` overridden (the same seam the
neighbouring internal-provisioning tests use); no network, no brain-api, no Google.

What a patient loses if this is wrong: a doctor whose access was revoked / who was removed from the
clinic keeps being offered to patients (endpoint did not hide him), or the wrong doctor disappears
from the patient's list (endpoint hid somebody else).
"""

import os

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("META_APP_SECRET", "test-app-secret")
os.environ.setdefault("META_VERIFY_TOKEN", "test-verify-token")
os.environ.setdefault("META_ACCESS_TOKEN", "test-access-token")
os.environ.setdefault("META_PHONE_NUMBER_ID", "1234567890")
os.environ.setdefault("ENCRYPTION_KEY", "gBSpATEZoI21UX0_59nHvxdUDJ4drCttg2RAEaPJc1w=")
os.environ["INTERNAL_API_KEY"] = "test-internal-key"

from datetime import UTC, datetime, timedelta  # noqa: E402
from uuid import UUID, uuid4  # noqa: E402

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import AsyncClient  # noqa: E402
from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import (  # noqa: E402
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import StaticPool  # noqa: E402

from secretaria.config import get_settings  # noqa: E402
from secretaria.core.database import Base, get_session  # noqa: E402
from secretaria.models import (  # noqa: E402
    Appointment,
    AppointmentStatus,
    Conversation,
    FlowState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    Professional,
    Tenant,
    Unit,
)
from secretaria.models.agenda import Agenda  # noqa: E402
from secretaria.models.calendar_event import CalendarEvent  # noqa: E402
from secretaria.models.insurance import ProfessionalInsurancePlan  # noqa: E402
from secretaria.models.professional_service_unit import ProfessionalServiceUnit  # noqa: E402
from secretaria.models.professional_unit import ProfessionalUnit  # noqa: E402
from secretaria.models.service import Service  # noqa: E402
from secretaria.services import professional_capacity  # noqa: E402
from secretaria.services.entitlements_client import EntitlementSummary  # noqa: E402

GOOD_KEY = "test-internal-key"
HEADERS = {"X-Internal-Api-Key": GOOD_KEY}

SERVICE = [{"name": "Consulta Tester", "duration_min": 30, "is_active": True}]
HOURS = {"monday": [{"start": "08:00", "end": "12:00"}]}


# --------------------------------------------------------------------------------------------
# Plumbing (same seam as tests/test_internal_provisioning.py: real sqlite + overridden session)
# --------------------------------------------------------------------------------------------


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


@pytest.fixture(autouse=True)
def _override_session(db):
    from secretaria.main import app

    async def _fake_get_session():
        async with db() as session:
            yield session

    app.dependency_overrides[get_session] = _fake_get_session
    yield
    app.dependency_overrides.pop(get_session, None)


@pytest.fixture(autouse=True)
def _no_real_entitlement_fetch(monkeypatch):
    """No test in this file may ever reach brain-api: any un-faked fetch is a test bug."""

    async def _boom(tenant_id, redis=None):  # pragma: no cover - only runs on a test bug
        raise AssertionError("get_entitlements was called without the test installing a fake")

    monkeypatch.setattr(professional_capacity, "get_entitlements", _boom)


def _url(tenant_id, professional_id) -> str:
    return f"/internal/tenants/{tenant_id}/professionals/{professional_id}/active"


async def _put(
    client: AsyncClient,
    tenant_id,
    professional_id,
    active,
    *,
    only_invitee=None,
    headers=HEADERS,
):
    body: dict = {"active": active}
    if only_invitee is not None:
        body["only_if_unconfigured_invitee"] = only_invitee
    return await client.put(_url(tenant_id, professional_id), json=body, headers=headers)


async def _tenant(db, **overrides) -> Tenant:
    fields = dict(id=uuid4(), clinic_name="Clinica Tester", phone_number_id=None, is_active=False)
    fields.update(overrides)
    async with db() as session:
        tenant = Tenant(**fields)
        session.add(tenant)
        await session.commit()
        await session.refresh(tenant)
        return tenant


async def _pro(db, tenant: Tenant, name: str = "Dr. Fulano Tester", **overrides) -> Professional:
    fields = dict(tenant_id=tenant.id, name=name, is_active=True)
    fields.update(overrides)
    async with db() as session:
        professional = Professional(**fields)
        session.add(professional)
        await session.commit()
        await session.refresh(professional)
        return professional


async def _is_active(db, professional_id) -> bool:
    async with db() as session:
        return bool((await session.get(Professional, professional_id)).is_active)


async def _dump(db) -> dict[str, list[str]]:
    """Every row of every table, as sorted text: the whole database, comparable before / after."""
    out: dict[str, list[str]] = {}
    async with db() as session:
        for table in sorted(Base.metadata.tables.values(), key=lambda t: t.name):
            rows = (await session.execute(select(table))).mappings().all()
            out[table.name] = sorted(repr(sorted(row.items())) for row in rows)
    return out


def _differs(before: dict[str, list[str]], after: dict[str, list[str]]) -> dict[str, tuple]:
    """Tables whose content changed (name -> (rows only before, rows only after))."""
    changed = {}
    for name in before:
        if before[name] != after[name]:
            only_before = [r for r in before[name] if r not in after[name]]
            only_after = [r for r in after[name] if r not in before[name]]
            changed[name] = (only_before, only_after)
    return changed


async def _world(db) -> dict:
    """A clinic with real history around doctor B, so "nothing is deleted" means something.

    A = the older doctor (stays on). B = the one the tests switch off: future and past
    consultations, a conversation that selected him, messages, a unit link, a service and its
    unit mark, a calendar event of his own agenda.
    """
    now = datetime.now(UTC)
    async with db() as session:
        tenant = Tenant(
            id=uuid4(),
            clinic_name="Clinica Mundo",
            phone_number_id=None,
            is_active=False,
            business_hours=HOURS,
            appointment_types=SERVICE,
        )
        session.add(tenant)
        await session.flush()
        a = Professional(tenant_id=tenant.id, name="Dra. Ana Tester", is_active=True)
        b = Professional(
            tenant_id=tenant.id,
            name="Dr. Bruno Tester",
            is_active=True,
            specialty="Retina",
            about="Bio ficticia",
            google_calendar_id="bruno-cal@example.com",
            appointment_types=SERVICE,
            business_hours=HOURS,
            requires_self_setup=False,
            buffer_minutes=10,
            min_booking_notice_hours=4,
        )
        session.add_all([a, b])
        await session.flush()
        unit = Unit(
            tenant_id=tenant.id,
            name="Sede",
            cep="13010100",
            street="Rua A",
            number="1",
            city="Campinas",
            state="SP",
        )
        service = Service(
            tenant_id=tenant.id, name="Consulta Tester", normalized_name="consulta tester"
        )
        session.add_all([unit, service])
        await session.flush()
        session.add(ProfessionalUnit(professional_id=b.id, unit_id=unit.id, business_hours=HOURS))
        session.add(
            ProfessionalServiceUnit(professional_id=b.id, service_id=service.id, unit_id=unit.id)
        )
        patient = Patient(
            tenant_id=tenant.id,
            wa_id="5511900000001",
            name="Maria Tester",
            lgpd_accepted_at=now,
        )
        session.add(patient)
        await session.flush()
        conversation = Conversation(
            tenant_id=tenant.id,
            patient_id=patient.id,
            flow_state=FlowState.SERVICE_CATALOG,
            flow_selected_professional_id=b.id,
            flow_attendee_name="",
        )
        session.add(conversation)
        await session.flush()
        session.add_all(
            [
                Message(
                    conversation_id=conversation.id,
                    direction=MessageDirection.INBOUND,
                    sender=MessageSender.PATIENT,
                    body="quero marcar com o Dr. Bruno",
                ),
                Message(
                    conversation_id=conversation.id,
                    direction=MessageDirection.OUTBOUND,
                    sender=MessageSender.BOT,
                    body="Certo!",
                ),
            ]
        )
        future = Appointment(
            tenant_id=tenant.id,
            patient_id=patient.id,
            conversation_id=conversation.id,
            professional_id=b.id,
            unit_id=unit.id,
            google_event_id=f"loc_{uuid4().hex}",
            appointment_type="Consulta Tester",
            start_at=now + timedelta(days=5),
            end_at=now + timedelta(days=5, minutes=30),
            status=AppointmentStatus.SCHEDULED,
        )
        confirmed = Appointment(
            tenant_id=tenant.id,
            patient_id=patient.id,
            professional_id=b.id,
            google_event_id=f"loc_{uuid4().hex}",
            appointment_type="Consulta Tester",
            start_at=now + timedelta(days=9),
            end_at=now + timedelta(days=9, minutes=30),
            status=AppointmentStatus.CONFIRMED,
        )
        past = Appointment(
            tenant_id=tenant.id,
            patient_id=patient.id,
            professional_id=b.id,
            google_event_id=f"loc_{uuid4().hex}",
            appointment_type="Consulta Tester",
            start_at=now - timedelta(days=30),
            end_at=now - timedelta(days=30, minutes=-30),
            status=AppointmentStatus.ATTENDED,
        )
        session.add_all([future, confirmed, past])
        await session.flush()
        session.add(
            CalendarEvent(
                id=future.google_event_id,
                tenant_id=tenant.id,
                professional_id=b.id,
                summary="Consulta - Maria Tester",
                start_at=future.start_at,
                end_at=future.end_at,
            )
        )
        await session.commit()
        return {
            "tenant": tenant.id,
            "a": a.id,
            "b": b.id,
            "future": future.id,
            "confirmed": confirmed.id,
            "past": past.id,
            "conversation": conversation.id,
        }


# --------------------------------------------------------------------------------------------
# Self-check of the snapshot helper: the "nothing changed" assertions below are only worth
# something if the snapshot really sees a change when there is one.
# --------------------------------------------------------------------------------------------


async def test_the_snapshot_helper_really_sees_a_changed_deleted_or_added_row(db):
    world = await _world(db)
    base = await _dump(db)
    assert _differs(base, await _dump(db)) == {}

    async with db() as session:
        appointment = await session.get(Appointment, world["future"])
        appointment.status = AppointmentStatus.CANCELLED
        await session.commit()
    changed = _differs(base, await _dump(db))
    assert set(changed) == {"appointments"}

    async with db() as session:
        appointment = await session.get(Appointment, world["past"])
        await session.delete(appointment)
        await session.commit()
    assert {"appointments"} == set(_differs(base, await _dump(db)))
    assert len((await _dump(db))["appointments"]) == len(base["appointments"]) - 1

    async with db() as session:
        session.add(Service(tenant_id=world["tenant"], name="Extra", normalized_name="extra"))
        await session.commit()
    assert "services" in _differs(base, await _dump(db))


# --------------------------------------------------------------------------------------------
# Auth guard: nothing may change when the key is wrong
# --------------------------------------------------------------------------------------------


async def test_missing_key_is_401_and_nothing_changes(client: AsyncClient, db):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    before = await _dump(db)
    response = await client.put(_url(tenant.id, pro.id), json={"active": False})
    assert response.status_code == 401
    assert _differs(before, await _dump(db)) == {}


@pytest.mark.parametrize("key", ["wrong-key", "", " test-internal-key", "TEST-INTERNAL-KEY"])
async def test_wrong_key_is_401_and_nothing_changes(client: AsyncClient, db, key):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    before = await _dump(db)
    response = await client.put(
        _url(tenant.id, pro.id), json={"active": False}, headers={"X-Internal-Api-Key": key}
    )
    assert response.status_code == 401
    assert _differs(before, await _dump(db)) == {}


async def test_bearer_header_is_not_a_substitute_for_the_internal_key(client: AsyncClient, db):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    response = await client.put(
        _url(tenant.id, pro.id),
        json={"active": False},
        headers={"Authorization": f"Bearer {GOOD_KEY}"},
    )
    assert response.status_code == 401
    assert await _is_active(db, pro.id) is True


async def test_server_without_a_configured_key_answers_403_and_changes_nothing(
    client: AsyncClient, db, monkeypatch
):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    monkeypatch.setenv("INTERNAL_API_KEY", "")
    get_settings.cache_clear()
    try:
        response = await client.put(
            _url(tenant.id, pro.id), json={"active": False}, headers={"X-Internal-Api-Key": "x"}
        )
    finally:
        monkeypatch.setenv("INTERNAL_API_KEY", GOOD_KEY)
        get_settings.cache_clear()
    assert response.status_code == 403
    assert await _is_active(db, pro.id) is True


async def test_other_http_methods_on_the_route_never_switch_anything(client: AsyncClient, db):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    before = await _dump(db)
    for method in ("get", "delete"):
        response = await getattr(client, method)(_url(tenant.id, pro.id), headers=HEADERS)
        assert response.status_code == 405, method
    for method in ("post", "patch"):
        response = await getattr(client, method)(
            _url(tenant.id, pro.id), json={"active": False}, headers=HEADERS
        )
        assert response.status_code == 405, method
    assert _differs(before, await _dump(db)) == {}


# --------------------------------------------------------------------------------------------
# Off / on / off: answer and state
# --------------------------------------------------------------------------------------------


async def test_off_on_off_cycle_reports_was_active_and_changed_exactly(client: AsyncClient, db):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    pid = str(pro.id)

    steps = [
        # (active asked, expected is_active, expected was_active, expected changed)
        (False, False, True, True),
        (False, False, False, False),  # off again: idempotent
        (True, True, False, True),
        (True, True, True, False),  # on again: nothing to do
        (False, False, True, True),
    ]
    for asked, is_active, was_active, changed in steps:
        response = await _put(client, tenant.id, pro.id, asked)
        assert response.status_code == 200, response.text
        assert response.json() == {
            "professional_id": pid,
            "is_active": is_active,
            "was_active": was_active,
            "changed": changed,
        }
        assert await _is_active(db, pro.id) is is_active


async def test_answer_has_exactly_the_four_documented_keys_and_no_person_data(
    client: AsyncClient, db
):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant, name="Dr. Sigiloso Tester")
    response = await _put(client, tenant.id, pro.id, False)
    assert set(response.json()) == {"professional_id", "is_active", "was_active", "changed"}
    assert "Sigiloso" not in response.text
    UUID(response.json()["professional_id"])


async def test_switching_off_the_only_active_doctor_is_allowed_by_the_endpoint(
    client: AsyncClient, db
):
    """The endpoint is not the place that protects "the last doctor": brain-api warns the manager.
    The call must work and leave the clinic with nobody active (no refusal, no crash)."""
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    response = await _put(client, tenant.id, pro.id, False)
    assert response.status_code == 200
    assert response.json()["changed"] is True
    assert await _is_active(db, pro.id) is False


async def test_it_works_on_a_clinic_that_is_not_activated_or_connected(client: AsyncClient, db):
    tenant = await _tenant(db, is_active=False, phone_number_id=None)
    pro = await _pro(db, tenant, is_active=False)
    on = await _put(client, tenant.id, pro.id, True)
    assert on.status_code == 200 and on.json()["changed"] is True
    off = await _put(client, tenant.id, pro.id, False)
    assert off.status_code == 200 and off.json()["changed"] is True


async def test_unknown_body_fields_are_ignored_and_cannot_rewrite_the_row(client: AsyncClient, db):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant, name="Dr. Nome Original")
    response = await client.put(
        _url(tenant.id, pro.id),
        json={"active": False, "name": "Hacker", "tenant_id": str(uuid4()), "specialty": "X"},
        headers=HEADERS,
    )
    assert response.status_code == 200
    async with db() as session:
        row = await session.get(Professional, pro.id)
    assert row.name == "Dr. Nome Original"
    assert row.tenant_id == tenant.id
    assert row.specialty is None
    assert row.is_active is False


# --------------------------------------------------------------------------------------------
# Switching off deletes NOTHING; switching on gives the same rows back
# --------------------------------------------------------------------------------------------


async def test_switching_off_changes_only_one_column_of_one_row_and_deletes_nothing(
    client: AsyncClient, db
):
    world = await _world(db)
    before = await _dump(db)

    response = await _put(client, world["tenant"], world["b"], False)
    assert response.status_code == 200 and response.json()["changed"] is True

    after = await _dump(db)
    # Row counts of EVERY table are identical (nothing deleted, nothing added) ...
    counts_before = {t: len(rows) for t, rows in before.items()}
    counts_after = {t: len(rows) for t, rows in after.items()}
    assert counts_before == counts_after
    # ... and the only table whose content differs is professionals, in the one row, and there only
    # in `is_active`.
    changed = _differs(before, after)
    assert set(changed) == {"professionals"}, changed
    only_before, only_after = changed["professionals"]
    assert len(only_before) == len(only_after) == 1
    assert only_before[0].replace("('is_active', True)", "('is_active', False)") == only_after[0]

    # The consultations of the switched-off doctor are all still there, with their own status.
    async with db() as session:
        for key, status in (
            ("future", AppointmentStatus.SCHEDULED),
            ("confirmed", AppointmentStatus.CONFIRMED),
            ("past", AppointmentStatus.ATTENDED),
        ):
            row = await session.get(Appointment, world[key])
            assert row is not None, key
            assert row.professional_id == world["b"]
            assert row.status == status
        conversation = await session.get(Conversation, world["conversation"])
        assert conversation.flow_selected_professional_id == world["b"]


async def test_switching_on_again_restores_the_database_exactly(client: AsyncClient, db):
    world = await _world(db)
    before = await _dump(db)
    assert (await _put(client, world["tenant"], world["b"], False)).status_code == 200
    assert (await _put(client, world["tenant"], world["b"], True)).status_code == 200
    assert _differs(before, await _dump(db)) == {}


async def test_the_other_doctor_of_the_same_clinic_is_never_touched(client: AsyncClient, db):
    world = await _world(db)
    before = await _dump(db)
    await _put(client, world["tenant"], world["b"], False)
    after = await _dump(db)
    a_before = [r for r in before["professionals"] if str(world["a"]) in r]
    a_after = [r for r in after["professionals"] if str(world["a"]) in r]
    assert a_before == a_after and len(a_before) == 1
    assert await _is_active(db, world["a"]) is True


# --------------------------------------------------------------------------------------------
# Tenant isolation
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("asked", [False, True])
async def test_a_professional_of_another_clinic_is_404_and_untouched(
    client: AsyncClient, db, asked
):
    mine = await _tenant(db, clinic_name="Minha")
    other = await _tenant(db, clinic_name="Outra")
    mine_pro = await _pro(db, mine, name="Dr. Meu", is_active=not asked)
    other_pro = await _pro(db, other, name="Dr. Alheio", is_active=not asked)
    before = await _dump(db)

    # my tenant id + the other clinic's professional id
    response = await _put(client, mine.id, other_pro.id, asked)
    assert response.status_code == 404
    # and the mirror image
    response = await _put(client, other.id, mine_pro.id, asked)
    assert response.status_code == 404

    assert _differs(before, await _dump(db)) == {}
    assert await _is_active(db, other_pro.id) is (not asked)
    assert await _is_active(db, mine_pro.id) is (not asked)


@pytest.mark.parametrize("asked", [False, True])
async def test_unknown_tenant_or_unknown_professional_is_404(client: AsyncClient, db, asked):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant, is_active=not asked)
    before = await _dump(db)

    # the clinic does not exist / the professional does not exist / neither exists
    assert (await _put(client, uuid4(), pro.id, asked)).status_code == 404
    assert (await _put(client, tenant.id, uuid4(), asked)).status_code == 404
    assert (await _put(client, uuid4(), uuid4(), asked)).status_code == 404

    assert _differs(before, await _dump(db)) == {}


async def test_a_404_names_no_one(client: AsyncClient, db):
    mine = await _tenant(db)
    other = await _tenant(db)
    other_pro = await _pro(db, other, name="Dr. Confidencial Tester")
    response = await _put(client, mine.id, other_pro.id, False)
    assert response.status_code == 404
    assert "Confidencial" not in response.text and str(other.id) not in response.text


# --------------------------------------------------------------------------------------------
# Invalid input -> 422, nothing changes
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"only_if_unconfigured_invitee": True},
        {"active": None},
        {"active": "maybe"},
        {"active": []},
        {"active": {}},
        {"active": 2},
        {"active": True, "only_if_unconfigured_invitee": None},
        {"active": False, "only_if_unconfigured_invitee": "perhaps"},
        {"Active": False},
    ],
)
async def test_invalid_bodies_are_422_and_change_nothing(client: AsyncClient, db, body):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    before = await _dump(db)
    response = await client.put(_url(tenant.id, pro.id), json=body, headers=HEADERS)
    assert response.status_code == 422, (body, response.text)
    assert _differs(before, await _dump(db)) == {}


@pytest.mark.parametrize("raw", [b"not json at all", b"", b"[true]", b'"false"', b"null"])
async def test_non_object_or_non_json_bodies_are_422(client: AsyncClient, db, raw):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    response = await client.put(
        _url(tenant.id, pro.id),
        content=raw,
        headers={**HEADERS, "content-type": "application/json"},
    )
    assert response.status_code == 422, (raw, response.text)
    assert await _is_active(db, pro.id) is True


@pytest.mark.parametrize(
    "path",
    [
        "/internal/tenants/not-a-uuid/professionals/{pid}/active",
        "/internal/tenants/{tid}/professionals/not-a-uuid/active",
        "/internal/tenants/{tid}/professionals/12345/active",
    ],
)
async def test_malformed_ids_in_the_path_are_422(client: AsyncClient, db, path):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    response = await client.put(
        path.format(tid=tenant.id, pid=pro.id), json={"active": False}, headers=HEADERS
    )
    assert response.status_code == 422
    assert await _is_active(db, pro.id) is True


async def test_pydantic_lax_boolean_strings_are_accepted_observation(client: AsyncClient, db):
    """OBSERVATION, not a requirement: `"false"` / `0` are coerced to booleans by pydantic's lax
    mode. brain-api sends real JSON booleans, so this is only a note for the report."""
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    response = await client.put(_url(tenant.id, pro.id), json={"active": "false"}, headers=HEADERS)
    assert response.status_code == 200
    assert await _is_active(db, pro.id) is False


# --------------------------------------------------------------------------------------------
# only_if_unconfigured_invitee: who is switched off and who is left alone
# --------------------------------------------------------------------------------------------

_SHELL = dict(requires_self_setup=True, appointment_types=[], business_hours={})


def _case(id_, fields, *, expect_off, units="none", insurance=None, plan=False):
    return pytest.param(fields, units, insurance, plan, expect_off, id=id_)


_INVITEE_MATRIX = [
    # An invitee who never finished their own setup: the one person this flag may hide.
    _case("shell_nothing_configured", dict(_SHELL), expect_off=True),
    _case("shell_services_only", dict(_SHELL, appointment_types=SERVICE), expect_off=True),
    _case("shell_hours_only", dict(_SHELL, business_hours=HOURS), expect_off=True),
    # An invitee who DID finish: left alone.
    _case(
        "invitee_ready_services_and_hours",
        dict(_SHELL, appointment_types=SERVICE, business_hours=HOURS),
        expect_off=False,
    ),
    _case(
        "invitee_ready_hours_only_through_the_unit_link",
        dict(_SHELL, appointment_types=SERVICE),
        expect_off=False,
        units="linked_with_hours",
    ),
    _case(
        "invitee_ready_with_unit_link",
        dict(_SHELL, appointment_types=SERVICE, business_hours=HOURS),
        expect_off=False,
        units="linked_with_hours",
    ),
    # Clinic has an active unit and the invitee attends none: still a shell.
    _case(
        "invitee_with_services_and_hours_but_no_unit_in_a_clinic_with_units",
        dict(_SHELL, appointment_types=SERVICE, business_hours=HOURS),
        expect_off=True,
        units="clinic_has_unit_not_linked",
    ),
    # independent insurance mode: needs a plan of their own.
    _case(
        "invitee_with_services_and_hours_but_no_own_convenio",
        dict(_SHELL, appointment_types=SERVICE, business_hours=HOURS),
        expect_off=True,
        insurance="independent",
    ),
    _case(
        "invitee_with_services_hours_and_own_convenio",
        dict(_SHELL, appointment_types=SERVICE, business_hours=HOURS),
        expect_off=False,
        insurance="independent",
        plan=True,
    ),
    # Anyone who is NOT a flagged invitee is never ours to hide on the strength of "never entered".
    _case(
        "owner_blank_services_and_hours",
        dict(requires_self_setup=False, appointment_types=[], business_hours={}),
        expect_off=False,
    ),
    _case(
        "older_doctor_inheriting_the_clinic",
        dict(requires_self_setup=False, appointment_types=None, business_hours=None),
        expect_off=False,
    ),
    _case(
        "older_doctor_fully_configured",
        dict(requires_self_setup=False, appointment_types=SERVICE, business_hours=HOURS),
        expect_off=False,
    ),
    _case(
        "older_doctor_blank_in_a_clinic_with_units",
        dict(requires_self_setup=False, appointment_types=[], business_hours={}),
        expect_off=False,
        units="clinic_has_unit_not_linked",
    ),
    # Flag on, but the row inherits the clinic's catalog and hours, which are configured: ready.
    _case(
        "flagged_but_inheriting_a_configured_clinic",
        dict(requires_self_setup=True, appointment_types=None, business_hours=None),
        expect_off=False,
    ),
]


@pytest.mark.parametrize("fields,units,insurance,plan,expect_off", _INVITEE_MATRIX)
async def test_only_if_unconfigured_invitee_matrix(
    client: AsyncClient, db, fields, units, insurance, plan, expect_off
):
    tenant = await _tenant(
        db, business_hours=HOURS, appointment_types=SERVICE, insurance_mode=insurance
    )
    # a normal active doctor, so the clinic is never empty
    await _pro(db, tenant, name="Dra. Antiga Tester")
    target = await _pro(db, tenant, name="Dr. Alvo Tester", **fields)
    async with db() as session:
        if units != "none":
            unit = Unit(tenant_id=tenant.id, name="Sede", city="Campinas", state="SP")
            session.add(unit)
            await session.flush()
            if units == "linked_with_hours":
                session.add(
                    ProfessionalUnit(
                        professional_id=target.id, unit_id=unit.id, business_hours=HOURS
                    )
                )
        if plan:
            session.add(
                ProfessionalInsurancePlan(
                    professional_id=target.id, tenant_id=tenant.id, custom_name="Plano Proprio"
                )
            )
        await session.commit()
    before = await _dump(db)

    response = await _put(client, tenant.id, target.id, False, only_invitee=True)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["professional_id"] == str(target.id)
    assert body["was_active"] is True
    if expect_off:
        assert body == {
            "professional_id": str(target.id),
            "is_active": False,
            "was_active": True,
            "changed": True,
        }
        assert await _is_active(db, target.id) is False
    else:
        assert body["is_active"] is True and body["changed"] is False
        assert _differs(before, await _dump(db)) == {}
    # the other doctor is never involved
    async with db() as session:
        others = list(
            await session.scalars(select(Professional).where(Professional.id != target.id))
        )
    assert [p.is_active for p in others] == [True]


async def test_only_if_unconfigured_invitee_on_an_already_inactive_shell_changes_nothing(
    client: AsyncClient, db
):
    tenant = await _tenant(db)
    await _pro(db, tenant)
    shell = await _pro(db, tenant, name="Dr. Casca", is_active=False, **_SHELL)
    before = await _dump(db)
    response = await _put(client, tenant.id, shell.id, False, only_invitee=True)
    assert response.status_code == 200
    assert response.json() == {
        "professional_id": str(shell.id),
        "is_active": False,
        "was_active": False,
        "changed": False,
    }
    assert _differs(before, await _dump(db)) == {}


async def test_the_flag_means_nothing_when_switching_on(client: AsyncClient, db):
    """`only_if_unconfigured_invitee` is an OFF-only guard: with active=true it must not make the
    call refuse or skip - an ordinary doctor is switched on exactly as without the flag."""
    tenant = await _tenant(db)
    older = await _pro(db, tenant, name="Dr. Antigo", is_active=False, requires_self_setup=False)
    shell = await _pro(db, tenant, name="Dr. Casca Dois", is_active=False, **_SHELL)
    for pro in (older, shell):
        response = await _put(client, tenant.id, pro.id, True, only_invitee=True)
        assert response.status_code == 200, response.text
        assert response.json()["changed"] is True and response.json()["is_active"] is True
        assert await _is_active(db, pro.id) is True


# --------------------------------------------------------------------------------------------
# The plan gate (switching ON takes a seat; switching OFF never asks)
# --------------------------------------------------------------------------------------------


@pytest.fixture
def limit_enforced(monkeypatch):
    """The gate is OFF by product default (PROFESSIONAL_LIMIT_ENFORCED); these tests turn it on."""
    monkeypatch.setenv("PROFESSIONAL_LIMIT_ENFORCED", "true")
    get_settings.cache_clear()
    yield
    monkeypatch.delenv("PROFESSIONAL_LIMIT_ENFORCED", raising=False)
    get_settings.cache_clear()


def _install_entitlements(
    monkeypatch,
    *,
    multi: bool = True,
    limit: int | None = None,
    active: bool = True,
    unavailable: bool = False,
) -> list[UUID]:
    calls: list[UUID] = []

    async def _fake(tenant_id, redis=None):
        calls.append(tenant_id)
        if unavailable:
            return None
        return EntitlementSummary(
            tenant_id=str(tenant_id),
            status="active" if active else "canceled",
            active=active,
            secretaria_enabled=True,
            plan="bronze",
            secretaria_tier="basico",
            addons={"multi_professional": multi},
            limits={} if limit is None else {"professionals": limit},
        )

    monkeypatch.setattr(professional_capacity, "get_entitlements", _fake)
    return calls


async def test_switching_on_without_a_free_seat_returns_the_plans_refusal_and_stays_off(
    client: AsyncClient, db, limit_enforced, monkeypatch
):
    tenant = await _tenant(db)
    await _pro(db, tenant, name="Dra. Outra Ativa")
    off = await _pro(db, tenant, name="Dr. Desligado", is_active=False)
    calls = _install_entitlements(monkeypatch, limit=1)
    before = await _dump(db)

    response = await _put(client, tenant.id, off.id, True)

    assert response.status_code == 409
    assert response.json() == {"detail": "professional_limit_reached"}
    assert calls == [tenant.id]
    assert await _is_active(db, off.id) is False
    assert _differs(before, await _dump(db)) == {}


async def test_switching_on_with_a_free_seat_works_and_asks_the_plan_once(
    client: AsyncClient, db, limit_enforced, monkeypatch
):
    tenant = await _tenant(db)
    await _pro(db, tenant)
    off = await _pro(db, tenant, name="Dr. Desligado", is_active=False)
    calls = _install_entitlements(monkeypatch, limit=2)  # 1 active + this one = 2 <= limit

    response = await _put(client, tenant.id, off.id, True)

    assert response.status_code == 200
    assert response.json()["changed"] is True
    assert calls == [tenant.id]
    assert await _is_active(db, off.id) is True


async def test_the_seat_check_counts_active_professionals_not_the_inactive_target(
    client: AsyncClient, db, limit_enforced, monkeypatch
):
    """limit=1 and NOBODY else active: the one doctor can come back (he is the first seat)."""
    tenant = await _tenant(db)
    off = await _pro(db, tenant, is_active=False)
    await _pro(db, tenant, name="Dr. Tambem Inativo", is_active=False)
    _install_entitlements(monkeypatch, limit=1)
    response = await _put(client, tenant.id, off.id, True)
    assert response.status_code == 200 and response.json()["changed"] is True


async def test_plan_without_multi_professional_refuses_a_second_active_doctor(
    client: AsyncClient, db, limit_enforced, monkeypatch
):
    tenant = await _tenant(db)
    await _pro(db, tenant)
    off = await _pro(db, tenant, name="Dr. Desligado", is_active=False)
    _install_entitlements(monkeypatch, multi=False)
    response = await _put(client, tenant.id, off.id, True)
    assert response.status_code == 403
    assert response.json() == {"detail": "multi_professional_not_entitled"}
    assert await _is_active(db, off.id) is False


async def test_lapsed_subscription_refuses_switching_on(
    client: AsyncClient, db, limit_enforced, monkeypatch
):
    tenant = await _tenant(db)
    off = await _pro(db, tenant, is_active=False)
    _install_entitlements(monkeypatch, multi=True, active=False)
    response = await _put(client, tenant.id, off.id, True)
    assert response.status_code == 403
    assert await _is_active(db, off.id) is False


async def test_entitlements_unavailable_fails_closed_with_503_when_switching_on(
    client: AsyncClient, db, limit_enforced, monkeypatch
):
    tenant = await _tenant(db)
    off = await _pro(db, tenant, is_active=False)
    _install_entitlements(monkeypatch, unavailable=True)
    response = await _put(client, tenant.id, off.id, True)
    assert response.status_code == 503
    assert await _is_active(db, off.id) is False


async def test_switching_off_an_invitee_shell_with_the_flag_makes_zero_plan_reads(
    client: AsyncClient, db, limit_enforced, monkeypatch
):
    tenant = await _tenant(db)
    await _pro(db, tenant)
    shell = await _pro(db, tenant, name="Dr. Casca Tres", **_SHELL)
    calls = _install_entitlements(monkeypatch, unavailable=True)
    response = await _put(client, tenant.id, shell.id, False, only_invitee=True)
    assert response.status_code == 200 and response.json()["changed"] is True
    assert calls == []


async def test_switching_off_with_the_gate_on_makes_zero_plan_reads(
    client: AsyncClient, db, limit_enforced, monkeypatch
):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    calls = _install_entitlements(monkeypatch, unavailable=True)
    response = await _put(client, tenant.id, pro.id, False)
    assert response.status_code == 200 and response.json()["changed"] is True
    assert calls == []


async def test_switching_on_an_already_active_doctor_makes_zero_plan_reads(
    client: AsyncClient, db, limit_enforced, monkeypatch
):
    tenant = await _tenant(db)
    pro = await _pro(db, tenant)
    calls = _install_entitlements(monkeypatch, multi=False)
    response = await _put(client, tenant.id, pro.id, True)
    assert response.status_code == 200
    assert response.json() == {
        "professional_id": str(pro.id),
        "is_active": True,
        "was_active": True,
        "changed": False,
    }
    assert calls == []


async def test_with_the_gate_off_by_default_switching_on_never_reads_the_plan(
    client: AsyncClient, db, monkeypatch
):
    """Product default: PROFESSIONAL_LIMIT_ENFORCED is false -> no entitlements read at all."""
    monkeypatch.delenv("PROFESSIONAL_LIMIT_ENFORCED", raising=False)
    get_settings.cache_clear()
    tenant = await _tenant(db)
    await _pro(db, tenant)
    off = await _pro(db, tenant, name="Dr. Desligado", is_active=False)
    response = await _put(client, tenant.id, off.id, True)  # the autouse fake would raise on a read
    assert response.status_code == 200 and response.json()["changed"] is True


# --------------------------------------------------------------------------------------------
# Two clinics, one person
# --------------------------------------------------------------------------------------------


async def _two_clinics_one_person(db) -> dict:
    now = datetime.now(UTC)
    async with db() as session:
        agenda = Agenda(person_key=f"acct-{uuid4().hex[:8]}")
        a_tenant = Tenant(id=uuid4(), clinic_name="Clinica A", phone_number_id=None)
        b_tenant = Tenant(id=uuid4(), clinic_name="Clinica B", phone_number_id=None)
        session.add_all([agenda, a_tenant, b_tenant])
        await session.flush()
        in_a = Professional(
            tenant_id=a_tenant.id,
            name="Dra. Pessoa Unica",
            is_active=True,
            agenda_id=agenda.id,
            appointment_types=SERVICE,
            business_hours=HOURS,
        )
        in_b = Professional(
            tenant_id=b_tenant.id,
            name="Dra. Pessoa Unica",
            is_active=True,
            agenda_id=agenda.id,
            appointment_types=SERVICE,
            business_hours=HOURS,
        )
        session.add_all([in_a, in_b])
        await session.flush()
        patient_a = Patient(tenant_id=a_tenant.id, wa_id="5511900000011", name="Paciente A")
        patient_b = Patient(tenant_id=b_tenant.id, wa_id="5511900000012", name="Paciente B")
        session.add_all([patient_a, patient_b])
        await session.flush()
        appt_a = Appointment(
            tenant_id=a_tenant.id,
            patient_id=patient_a.id,
            professional_id=in_a.id,
            google_event_id=f"loc_{uuid4().hex}",
            appointment_type="Consulta Tester",
            start_at=now + timedelta(days=3),
            end_at=now + timedelta(days=3, minutes=30),
            status=AppointmentStatus.SCHEDULED,
        )
        appt_b = Appointment(
            tenant_id=b_tenant.id,
            patient_id=patient_b.id,
            professional_id=in_b.id,
            google_event_id=f"loc_{uuid4().hex}",
            appointment_type="Consulta Tester",
            start_at=now + timedelta(days=4),
            end_at=now + timedelta(days=4, minutes=30),
            status=AppointmentStatus.SCHEDULED,
        )
        session.add_all([appt_a, appt_b])
        await session.commit()
        return {
            "agenda": agenda.id,
            "a_tenant": a_tenant.id,
            "b_tenant": b_tenant.id,
            "in_a": in_a.id,
            "in_b": in_b.id,
            "appt_a": appt_a,
            "appt_b": appt_b,
        }


async def test_switching_off_in_clinic_a_leaves_clinic_b_and_the_shared_agenda_untouched(
    client: AsyncClient, db
):
    w = await _two_clinics_one_person(db)
    before = await _dump(db)

    response = await _put(client, w["a_tenant"], w["in_a"], False)
    assert response.status_code == 200 and response.json()["changed"] is True

    assert await _is_active(db, w["in_a"]) is False
    assert await _is_active(db, w["in_b"]) is True
    after = await _dump(db)
    assert set(_differs(before, after)) == {"professionals"}
    assert [r for r in before["professionals"] if str(w["in_b"]) in r] == [
        r for r in after["professionals"] if str(w["in_b"]) in r
    ]
    # the shared agenda row, both appointments and both patients are as they were
    for table in ("agendas", "appointments", "patients"):
        assert before[table] == after[table], table
    # the endpoint itself does not unlink the person's agenda (that is the reconcile job's call)
    async with db() as session:
        assert (await session.get(Professional, w["in_a"])).agenda_id == w["agenda"]
        assert (await session.get(Professional, w["in_b"])).agenda_id == w["agenda"]


async def test_switching_clinic_a_off_then_on_never_moves_clinic_b(client: AsyncClient, db):
    w = await _two_clinics_one_person(db)
    before = await _dump(db)
    await _put(client, w["a_tenant"], w["in_a"], False)
    await _put(client, w["a_tenant"], w["in_a"], True)
    assert _differs(before, await _dump(db)) == {}


async def test_clinic_a_cannot_switch_the_same_person_in_clinic_b_even_by_guessing_the_id(
    client: AsyncClient, db
):
    w = await _two_clinics_one_person(db)
    response = await _put(client, w["a_tenant"], w["in_b"], False)
    assert response.status_code == 404
    assert await _is_active(db, w["in_b"]) is True


async def test_the_person_stays_busy_in_clinic_b_for_clinic_as_future_consultations(
    client: AsyncClient, db
):
    """Switching the person off in A must not make her look FREE in B during A's future
    consultations (they were not cancelled): the shared-agenda busy read must still see them."""
    from secretaria.services.agenda import shared_busy

    w = await _two_clinics_one_person(db)
    a_start, a_end = w["appt_a"].start_at, w["appt_a"].end_at

    async def _busy_from_b() -> list:
        async with db() as session:
            return await shared_busy(
                session, w["in_b"], a_start - timedelta(hours=1), a_end + timedelta(hours=1)
            )

    before = await _busy_from_b()
    assert len(before) == 1  # sanity: B sees A's consultation as busy time
    await _put(client, w["a_tenant"], w["in_a"], False)
    assert await _busy_from_b() == before


# --------------------------------------------------------------------------------------------
# Shared-account calendar step (best effort, only when it really turned ON)
# --------------------------------------------------------------------------------------------


async def test_calendar_prep_runs_only_when_a_professional_really_comes_back_on(
    client: AsyncClient, db, monkeypatch
):
    from secretaria.api import internal_provisioning as api_module

    calls: list = []

    async def _spy(session, tenant, professional):
        calls.append((tenant.id, professional.id, professional.is_active))

    monkeypatch.setattr(api_module, "prepare_shared_professional_calendar", _spy)
    tenant = await _tenant(db, google_calendar_mode="shared_account")
    pro = await _pro(db, tenant)

    await _put(client, tenant.id, pro.id, False)  # off: no calendar work
    await _put(client, tenant.id, pro.id, False)  # off again
    assert calls == []
    await _put(client, tenant.id, pro.id, True)  # really back on
    assert calls == [(tenant.id, pro.id, True)]
    await _put(client, tenant.id, pro.id, True)  # already on: nothing new
    assert len(calls) == 1


async def test_a_failing_calendar_step_cannot_undo_or_break_the_switch(
    client: AsyncClient, db, monkeypatch
):
    from secretaria.services import professional_calendar_setup as setup_module

    async def _boom(session, tenant, professional):
        raise RuntimeError("google is down")

    monkeypatch.setattr(setup_module, "ensure_professional_secondary_calendar", _boom)
    tenant = await _tenant(db, google_calendar_mode="shared_account")
    pro = await _pro(db, tenant, is_active=False)

    response = await _put(client, tenant.id, pro.id, True)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "professional_id": str(pro.id),
        "is_active": True,
        "was_active": False,
        "changed": True,
    }
    assert await _is_active(db, pro.id) is True


# --------------------------------------------------------------------------------------------
# Logging: ids only
# --------------------------------------------------------------------------------------------


async def test_log_lines_carry_ids_only_never_a_name_or_an_email(
    client: AsyncClient, db, monkeypatch
):
    """The suite runs with LOG_LEVEL=WARNING, which drops INFO before any processor sees it, so the
    module loggers are replaced by recorders (the same trick tests/test_unit_hidden_doctor_topology
    uses for `unit_gate.logger`)."""
    from secretaria.api import internal_provisioning as api_module
    from secretaria.services import professional_calendar_setup as setup_module, provisioning

    events: list[tuple[str, dict]] = []

    class _Recorder:
        def _record(self, event, **kwargs):
            events.append((event, kwargs))

        info = warning = error = debug = exception = _record

    for module in (provisioning, api_module, setup_module):
        monkeypatch.setattr(module, "logger", _Recorder())

    tenant = await _tenant(db, clinic_name="Clinica Sigilosa")
    pro = await _pro(db, tenant, name="Dr. Nome Secreto Tester")
    await _put(client, tenant.id, pro.id, False)
    await _put(client, tenant.id, pro.id, True)
    await _put(client, uuid4(), uuid4(), False)

    assert events, "the endpoint must log the change (otherwise this proves nothing)"
    rendered = repr(events)
    assert "Secreto" not in rendered and "Sigilosa" not in rendered and "@" not in rendered
    changed = [kw for name, kw in events if name == "provisioning_professional_active_changed"]
    assert [kw["active"] for kw in changed] == [False, True]
    for kw in changed:
        assert set(kw) == {"tenant_id", "professional_id", "active"}
        assert kw["tenant_id"] == str(tenant.id) and kw["professional_id"] == str(pro.id)
