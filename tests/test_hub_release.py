# ruff: noqa: F811
"""POST /appointments/{id}/release - guards and effect (TASK-032 R4; TASK-101 "horário em aberto").

Since TASK-101 the release leaves the consultation OPEN: it stays live, its agenda event is never
touched, and nothing is sent, decided or cancelled. The guards are TASK-032 R4's. What happens
when the open slot is taken, and every availability path, is in tests/test_open_slot.py.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.hub import calendar as hub_calendar
from secretaria.api.hub.deps import get_current_tenant
from secretaria.core.database import get_session
from secretaria.models import (
    Appointment,
    AppointmentStatus,
    Conversation,
    DepositReleaseOffer,
    FlowState,
    PaymentAttentionItem,
    PixDeposit,
    PixDepositStatus,
    Tenant,
)
from secretaria.services import brain_staff
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.services.flow_router import STEP_EDIT_MENU
from secretaria.services.tenant_config import set_google_refresh_token
from tests._reminder_fixtures import db  # noqa: F401
from tests._reminders_v2 import add_reminder, outbound_messages, seed_paid_deposit, seed_world

CALENDAR = "/tenants/me/calendar"


def _future() -> datetime:
    return datetime.now(UTC) + timedelta(days=3)


class _FakeCalendar:
    """Any call to the agenda is recorded: the release never touches the event."""

    touched: list[str] = []

    def __init__(self, label: str = "tenant") -> None:
        self.label = label

    @classmethod
    def from_tenant_config(cls, config):
        return cls("tenant")

    async def cancel_event(self, event_id: str) -> None:
        type(self).touched.append(event_id)


class _Pool:
    def __init__(self) -> None:
        self.jobs: list = []

    async def enqueue_job(self, *args, **kwargs):
        self.jobs.append((args, kwargs))


@pytest.fixture
def acting() -> dict:
    return {"tenant_id": None}


@pytest.fixture
def pool() -> _Pool:
    return _Pool()


@pytest.fixture(autouse=True)
def _wire(db, acting, pool, monkeypatch: pytest.MonkeyPatch):
    from fastapi import Depends

    from secretaria.main import app

    async def _fake_get_session():
        async with db() as session:
            yield session

    async def _fake_get_current_tenant(session: AsyncSession = Depends(get_session)) -> Tenant:
        return await session.get(Tenant, acting["tenant_id"])

    async def _never(*_args, **_kwargs):  # TASK-052 Task 16: brain-api is never asked now
        raise AssertionError("brain-api asked at a release")

    app.dependency_overrides[get_session] = _fake_get_session
    app.dependency_overrides[get_current_tenant] = _fake_get_current_tenant
    monkeypatch.setattr(hub_calendar, "CalendarService", _FakeCalendar)
    monkeypatch.setattr(brain_staff, "fetch_has_secretary", _never)
    _FakeCalendar.touched = []
    app.state.arq_pool = pool
    yield
    app.dependency_overrides.pop(get_session, None)
    app.dependency_overrides.pop(get_current_tenant, None)
    app.state.arq_pool = None


async def _setup(db, acting, **kwargs):
    kwargs.setdefault("start_at", _future())
    world = await seed_world(db, **kwargs)
    acting["tenant_id"] = world.tenant.id
    async with db() as session:
        await set_google_refresh_token(session, world.tenant.id, "fake-refresh-token")
        await session.commit()
    return world


async def _release(client: AsyncClient, appointment_id, **body):
    return await client.post(f"{CALENDAR}/appointments/{appointment_id}/release", json=body)


async def _appointment(db, appointment_id) -> Appointment:
    async with db() as session:
        return await session.get(Appointment, appointment_id)


def _assert_open(row: Appointment, start: datetime) -> None:
    assert row.status in (AppointmentStatus.SCHEDULED, AppointmentStatus.CONFIRMED)
    open_until = row.open_until if row.open_until.tzinfo else row.open_until.replace(tzinfo=UTC)
    assert open_until == start


async def test_release_leaves_the_consultation_open_and_touches_nothing_else(
    client: AsyncClient, db, acting, pool
):
    world = await _setup(db, acting)
    await add_reminder(db, world, kind="day", status="pending")

    response = await _release(client, world.appointment.id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "scheduled" and body["id"] == str(world.appointment.id)
    assert datetime.fromisoformat(body["open_until"]) == world.start_at
    assert body["patient_notice"] == "not_attempted" and body["deposit_outcome"] is None
    _assert_open(await _appointment(db, world.appointment.id), world.start_at)
    assert _FakeCalendar.touched == [] and pool.jobs == []
    assert await outbound_messages(db, world.conversation.id) == []


async def test_a_second_release_is_already_open(client: AsyncClient, db, acting):
    world = await _setup(db, acting)

    first = await _release(client, world.appointment.id)
    second = await _release(client, world.appointment.id)

    assert first.status_code == 200 and second.status_code == 409
    assert second.json()["detail"]["code"] == "already_open"


async def test_release_with_an_open_alterar_dados_draft_leaves_the_draft(
    client: AsyncClient, db, acting
):
    """The patient keeps editing: the release changes nothing of the conversation."""
    world = await _setup(db, acting)
    async with db() as session:
        conversation = await session.get(Conversation, world.conversation.id)
        conversation.state = FlowState.SERVICE_CATALOG
        conversation.flow_step = STEP_EDIT_MENU
        await session.commit()

    assert (await _release(client, world.appointment.id)).status_code == 200

    async with db() as session:
        conversation = await session.get(Conversation, world.conversation.id)
        assert conversation.flow_step == STEP_EDIT_MENU


async def test_the_clinic_without_google_releases_too(client: AsyncClient, db, acting):
    world = await seed_world(db, start_at=_future())
    acting["tenant_id"] = world.tenant.id  # no Google credential

    response = await _release(client, world.appointment.id)

    assert response.status_code == 200, response.text
    _assert_open(await _appointment(db, world.appointment.id), world.start_at)


async def test_another_clinics_staff_gets_a_404_and_nothing_happens(
    client: AsyncClient, db, acting
):
    mine = await seed_world(db, start_at=_future())
    await _setup(db, acting, phone_number_id="pnid-2", wa_id="5511900000002")

    response = await _release(client, mine.appointment.id)

    assert response.status_code == 404
    assert (await _appointment(db, mine.appointment.id)).open_until is None


async def test_a_malformed_id_is_a_404(client: AsyncClient, db, acting):
    await _setup(db, acting)

    assert (await _release(client, "not-a-uuid")).status_code == 404
    assert (await _release(client, uuid4())).status_code == 404


async def test_a_block_without_a_patient_is_not_releasable(client: AsyncClient, db, acting):
    world = await _setup(db, acting)
    async with db() as session:
        await session.execute(
            update(Appointment).where(Appointment.id == world.appointment.id).values(
                patient_id=None
            )
        )
        await session.commit()

    response = await _release(client, world.appointment.id)

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "not_a_patient_appointment"


@pytest.mark.parametrize(
    "status",
    [AppointmentStatus.ATTENDED, AppointmentStatus.NO_SHOW, AppointmentStatus.CANCELLED],
)
async def test_a_closed_appointment_is_not_releasable(client: AsyncClient, db, acting, status):
    world = await _setup(db, acting, status=status)

    response = await _release(client, world.appointment.id)

    assert response.status_code == 409 and response.json()["detail"]["code"] == "not_live"
    assert response.json()["detail"]["status"] == status.value


async def test_a_patient_who_confirmed_needs_an_explicit_override(
    client: AsyncClient, db, acting
):
    world = await _setup(db, acting, confirmation_count=1, status=AppointmentStatus.CONFIRMED)

    refused = await _release(client, world.appointment.id)
    forced = await _release(client, world.appointment.id, release_confirmed=True)

    assert refused.status_code == 409
    assert refused.json()["detail"]["code"] == "already_confirmed"
    assert refused.json()["detail"]["confirmation_count"] == 1
    assert forced.status_code == 200 and forced.json()["status"] == "confirmed"
    assert forced.json()["open_until"] is not None


async def test_a_consultation_that_already_started_is_not_releasable(
    client: AsyncClient, db, acting
):
    world = await _setup(db, acting, start_at=datetime.now(UTC) - timedelta(minutes=5))

    response = await _release(client, world.appointment.id)

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "already_started"
    assert (await _appointment(db, world.appointment.id)).open_until is None


async def test_a_staff_release_works_with_the_clinic_switch_off(client: AsyncClient, db, acting):
    world = await _setup(db, acting, v2=False)

    response = await _release(client, world.appointment.id)

    assert response.status_code == 200 and response.json()["open_until"] is not None


async def test_a_portal_patient_is_not_told_either(client: AsyncClient, db, acting, pool):
    world = await _setup(db, acting, channel=CHANNEL_BRAIN_MESSAGE, email="maria@x.test")

    assert (await _release(client, world.appointment.id)).status_code == 200

    assert await outbound_messages(db, world.conversation.id) == [] and pool.jobs == []


async def test_the_response_keeps_the_appointment_read_shape(client: AsyncClient, db, acting):
    world = await _setup(db, acting)

    body = (await _release(client, world.appointment.id)).json()

    for key in (
        "id", "tenant_id", "patient_id", "status", "start_at", "deposit_status",
        "deposit_outcome", "confirmation_count", "open_until", "patient_notice", "whatsapp_link",
    ):
        assert key in body


# ------------------------------------------------------------------- Pix deposit


async def _rows(db, model) -> list:
    async with db() as session:
        return list(await session.scalars(select(model)))


async def test_a_paid_deposit_needs_the_acknowledgement_and_nothing_is_decided(
    client: AsyncClient, db, acting
):
    world = await _setup(db, acting)
    await seed_paid_deposit(db, world)

    refused = await _release(client, world.appointment.id)

    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert detail["code"] == "retention_ack_required" and detail["amount_cents"] == 10000
    assert detail["held_cents"] == 10000
    for words in ("100,00", "em aberto", "remarcar", "sinal de volta", "painel do provedor"):
        assert words in detail["message"]
    assert (await _appointment(db, world.appointment.id)).open_until is None

    accepted = await _release(client, world.appointment.id, acknowledge_retention=True)

    assert accepted.status_code == 200
    assert accepted.json()["deposit_status"] == PixDepositStatus.PAID.value
    # Nothing about the money happens at the release (TASK-052's offer opens only if taken).
    assert await _rows(db, DepositReleaseOffer) == []
    assert await _rows(db, PaymentAttentionItem) == []


async def test_an_unpaid_charge_needs_no_acknowledgement_and_stays_payable(
    client: AsyncClient, db, acting
):
    world = await _setup(db, acting)
    async with db() as session:
        session.add(
            PixDeposit(
                id=uuid4(), tenant_id=world.tenant.id, appointment_id=world.appointment.id,
                patient_id=world.patient.id, asaas_payment_id=None, amount_cents=10000,
                percent_applied=30, status=PixDepositStatus.AWAITING,
            )
        )
        await session.commit()

    response = await _release(client, world.appointment.id)

    assert response.status_code == 200 and response.json()["deposit_outcome"] is None
    [deposit] = await _rows(db, PixDeposit)
    assert deposit.status == PixDepositStatus.AWAITING
    assert await _rows(db, DepositReleaseOffer) == []


async def test_the_flag_is_harmless_without_a_deposit(client: AsyncClient, db, acting):
    world = await _setup(db, acting)

    response = await _release(client, world.appointment.id, acknowledge_retention=True)

    assert response.status_code == 200 and response.json()["deposit_outcome"] is None
