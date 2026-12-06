"""TASK-113: the Portal patient's own account, as seen from this service.

Two internal routes brain-api calls on behalf of a Portal patient:

* `PATCH /internal/brain-message/patient` - the patient changed their name or e-mail in the
  Portal account; this clinic's stored copy is OVERWRITTEN (unlike /registered-patients, which
  only fills blanks).
* `GET /internal/brain-message/consultation-history` - the patient's own appointment history,
  the SAME body the console's `GET /tenants/me/conversations/{id}/appointments` answers.

What is pinned: the overwrite really overwrites, an unknown patient is 404 / empty, another
clinic's patient_ref is never found, both routes need the internal key, and the history body
equals the console's.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from secretaria.core.database import Base
from secretaria.models import (
    Appointment,
    AppointmentStatus,
    Conversation,
    HandoverState,
    Patient,
    Professional,
    Tenant,
)
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE

GOOD_KEY = "test-internal-key-113"
KEY = {"X-Internal-Api-Key": GOOD_KEY}
PATCH_PATH = "/internal/brain-message/patient"
HISTORY_PATH = "/internal/brain-message/consultation-history"
REF = "bm-account-113"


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


@pytest_asyncio.fixture
async def client(db, monkeypatch: pytest.MonkeyPatch):
    from secretaria.config import get_settings
    from secretaria.core.database import get_session

    monkeypatch.setenv("INTERNAL_API_KEY", GOOD_KEY)
    get_settings.cache_clear()
    from secretaria.main import app

    async def _override_session():
        async with db() as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c
    app.dependency_overrides.pop(get_session, None)
    get_settings.cache_clear()


async def _tenant(db) -> Tenant:
    async with db() as session:
        tenant = Tenant(id=uuid4(), clinic_name="Clinic", phone_number_id=str(uuid4())[:12])
        session.add(tenant)
        await session.commit()
        return tenant


async def _patient(
    db, tenant: Tenant, *, ref: str = REF, name: str | None = "Maria Silva", email=None
) -> Patient:
    async with db() as session:
        patient = Patient(
            tenant_id=tenant.id,
            channel=CHANNEL_BRAIN_MESSAGE,
            external_id=ref,
            name=name,
            email=email,
        )
        session.add(patient)
        await session.commit()
        return patient


async def _stored(db, patient_id) -> Patient:
    async with db() as session:
        return await session.get(Patient, patient_id)


async def _appointment(db, tenant: Tenant, patient: Patient, *, days: float, **fields):
    begin = datetime.now(UTC) + timedelta(days=days)
    async with db() as session:
        row = Appointment(
            id=uuid4(),
            tenant_id=tenant.id,
            patient_id=patient.id,
            google_event_id=f"evt-{uuid4()}",
            appointment_type="Consulta",
            start_at=begin,
            end_at=begin + timedelta(minutes=30),
            status=fields.pop("status", AppointmentStatus.SCHEDULED),
            **fields,
        )
        session.add(row)
        await session.commit()
        return row.id


async def _patch(client, tenant_id, **body) -> httpx.Response:
    return await client.patch(
        PATCH_PATH, headers=KEY, json={"tenant_id": str(tenant_id), "patient_ref": REF, **body}
    )


async def _history(client, tenant_id, ref: str = REF) -> httpx.Response:
    return await client.get(
        HISTORY_PATH, params={"tenant_id": str(tenant_id), "patient_ref": ref}, headers=KEY
    )


# --- A1: PATCH /internal/brain-message/patient -------------------------------------------


async def test_the_name_is_overwritten_not_only_filled(client, db) -> None:
    tenant = await _tenant(db)
    patient = await _patient(db, tenant, name="Maria Silva", email="old@exemplo.com")

    response = await _patch(client, tenant.id, name="  Maria   Souza  ")

    assert response.status_code == 204
    assert response.content == b""
    stored = await _stored(db, patient.id)
    assert stored.name == "Maria Souza"
    assert stored.email == "old@exemplo.com"  # untouched when not sent


async def test_the_email_is_overwritten_too(client, db) -> None:
    tenant = await _tenant(db)
    patient = await _patient(db, tenant, email="old@exemplo.com")

    response = await _patch(client, tenant.id, email=" new@exemplo.com ")

    assert response.status_code == 204
    stored = await _stored(db, patient.id)
    assert stored.email == "new@exemplo.com"
    assert stored.name == "Maria Silva"  # untouched when not sent


async def test_name_and_email_together(client, db) -> None:
    tenant = await _tenant(db)
    patient = await _patient(db, tenant, name=None, email=None)

    response = await _patch(client, tenant.id, name="Ana", email="ana@exemplo.com")

    assert response.status_code == 204
    stored = await _stored(db, patient.id)
    assert (stored.name, stored.email) == ("Ana", "ana@exemplo.com")


async def test_an_unknown_patient_is_404(client, db) -> None:
    tenant = await _tenant(db)

    response = await _patch(client, tenant.id, name="Ana")

    assert response.status_code == 404


async def test_another_clinics_patient_ref_is_never_found(client, db) -> None:
    mine = await _tenant(db)
    other = await _tenant(db)
    theirs = await _patient(db, other, name="Dela")

    response = await _patch(client, mine.id, name="Invasor")

    assert response.status_code == 404
    assert (await _stored(db, theirs.id)).name == "Dela"


async def test_only_the_brain_message_patient_is_touched(client, db) -> None:
    """A WhatsApp patient whose wa_id equals the ref is another channel: not found."""
    tenant = await _tenant(db)
    async with db() as session:
        whatsapp = Patient(tenant_id=tenant.id, wa_id=REF[:32], name="Zap")
        session.add(whatsapp)
        await session.commit()

    response = await _patch(client, tenant.id, name="Outro")

    assert response.status_code == 404
    assert (await _stored(db, whatsapp.id)).name == "Zap"


@pytest.mark.parametrize(
    "body",
    [
        {},  # nothing to change
        {"name": "   "},
        {"name": "x" * 121},
        {"email": "sem-arroba"},
        {"email": "a b@exemplo.com"},
        {"name": "Ana", "extra": 1},
    ],
)
async def test_a_malformed_body_is_422_and_changes_nothing(client, db, body) -> None:
    tenant = await _tenant(db)
    patient = await _patient(db, tenant)

    response = await _patch(client, tenant.id, **body)

    assert response.status_code == 422
    assert (await _stored(db, patient.id)).name == "Maria Silva"


async def test_the_name_may_be_exactly_120_characters(client, db) -> None:
    tenant = await _tenant(db)
    patient = await _patient(db, tenant)

    assert (await _patch(client, tenant.id, name="a" * 120)).status_code == 204
    assert (await _stored(db, patient.id)).name == "a" * 120


async def test_the_patch_needs_the_internal_key(client, db) -> None:
    tenant = await _tenant(db)
    await _patient(db, tenant)
    body = {"tenant_id": str(tenant.id), "patient_ref": REF, "name": "Ana"}

    assert (await client.patch(PATCH_PATH, json=body)).status_code == 401
    bad = {"X-Internal-Api-Key": "nope"}
    assert (await client.patch(PATCH_PATH, json=body, headers=bad)).status_code == 401


async def test_the_patch_never_logs_the_name_or_email(client, db, capsys) -> None:
    tenant = await _tenant(db)
    await _patient(db, tenant)

    await _patch(client, tenant.id, name="Nome Secreto", email="secreto@exemplo.com")

    captured = capsys.readouterr()
    assert "Nome Secreto" not in captured.out + captured.err
    assert "secreto@exemplo.com" not in captured.out + captured.err


# --- A2: GET /internal/brain-message/consultation-history --------------------------------


async def test_the_patients_own_history_split_and_newest_first(client, db) -> None:
    tenant = await _tenant(db)
    patient = await _patient(db, tenant)
    async with db() as session:
        prof = Professional(id=uuid4(), tenant_id=tenant.id, name="Dra. Ana", is_active=True)
        session.add(prof)
        await session.commit()
    later = await _appointment(db, tenant, patient, days=10, professional_id=prof.id)
    past = await _appointment(db, tenant, patient, days=-5, status=AppointmentStatus.CANCELLED)
    for_mother = await _appointment(db, tenant, patient, days=3, attendee_name="Mãe")

    response = await _history(client, tenant.id)

    assert response.status_code == 200
    body = response.json()
    assert [row["id"] for row in body["own"]] == [str(later), str(past)]
    assert [row["id"] for row in body["for_others"]] == [str(for_mother)]
    assert body["own"][0]["professional_name"] == "Dra. Ana"
    assert body["own"][1]["status"] == "cancelled"
    assert body["for_others"][0]["attendee_name"] == "Mãe"
    assert body["restricted"] is False
    assert body["truncated"] is False
    assert set(body["own"][0]) == {
        "id",
        "status",
        "service",
        "start",
        "end",
        "professional_name",
        "unit_name",
        "insurance",
        "attendee_name",
        "open_until",
    }


async def test_an_unknown_patient_is_200_with_empty_lists(client, db) -> None:
    tenant = await _tenant(db)

    response = await _history(client, tenant.id)

    assert response.status_code == 200
    assert response.json() == {
        "own": [],
        "for_others": [],
        "restricted": False,
        "truncated": False,
    }


async def test_another_clinics_patient_ref_shows_nothing(client, db) -> None:
    mine = await _tenant(db)
    other = await _tenant(db)
    theirs = await _patient(db, other)
    await _appointment(db, other, theirs, days=2)

    response = await _history(client, mine.id)

    assert response.status_code == 200
    assert response.json()["own"] == []
    assert response.json()["for_others"] == []


async def test_the_history_is_the_same_body_the_console_sees(client, db) -> None:
    from secretaria.api.hub.deps import get_current_tenant
    from secretaria.main import app

    tenant = await _tenant(db)
    patient = await _patient(db, tenant)
    await _appointment(db, tenant, patient, days=4)
    await _appointment(db, tenant, patient, days=-2, status=AppointmentStatus.ATTENDED)
    await _appointment(db, tenant, patient, days=1, attendee_name="Filho")
    async with db() as session:
        conv = Conversation(
            tenant_id=tenant.id, patient_id=patient.id, handover_state=HandoverState.BOT_ACTIVE
        )
        session.add(conv)
        await session.commit()

    async def _tenant_dep():
        return tenant

    app.dependency_overrides[get_current_tenant] = _tenant_dep
    try:
        staff = await client.get(f"/tenants/me/conversations/{conv.id}/appointments")
    finally:
        app.dependency_overrides.pop(get_current_tenant, None)
    mine = await _history(client, tenant.id)

    assert staff.status_code == 200
    assert mine.json() == staff.json()


async def test_the_history_follows_the_same_cap(client, db, monkeypatch) -> None:
    from secretaria.services import patient_appointment_history

    monkeypatch.setattr(patient_appointment_history, "HISTORY_LIMIT", 2)
    tenant = await _tenant(db)
    patient = await _patient(db, tenant)
    for day in (1, 2, 3):
        await _appointment(db, tenant, patient, days=day)

    body = (await _history(client, tenant.id)).json()

    assert len(body["own"]) == 2
    assert body["truncated"] is True


async def test_the_history_needs_the_internal_key_and_both_params(client, db) -> None:
    tenant = await _tenant(db)
    params = {"tenant_id": str(tenant.id), "patient_ref": REF}

    assert (await client.get(HISTORY_PATH, params=params)).status_code == 401
    only_tenant = {"tenant_id": str(tenant.id)}
    assert (await client.get(HISTORY_PATH, params=only_tenant, headers=KEY)).status_code == 422
    bad_tenant = {"tenant_id": "nope", "patient_ref": REF}
    assert (await client.get(HISTORY_PATH, params=bad_tenant, headers=KEY)).status_code == 422
