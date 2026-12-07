# ruff: noqa: F811
"""services/appointment_charges.py write side (TASK-115 Plano 3, Task 2)."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from secretaria.models import Appointment, AppointmentCharge
from secretaria.services.appointment_charges import (
    SOURCE_AGENT,
    SOURCE_FLOW,
    STATUS_PENDING,
    STATUS_SENT,
    STATUS_VOID,
    VOID_REPLACED,
    charge_event_id,
    move_pending_charge,
    record_pending_charge,
    void_pending_charge,
)
from tests._reminder_fixtures import NOW, db, make_appointment, other_tenant, tenant  # noqa: F401


async def _charge_rows(db) -> list[AppointmentCharge]:
    async with db() as s:
        return list((await s.execute(select(AppointmentCharge))).scalars())


async def _seed_charge(db, tenant, appt, **fields) -> AppointmentCharge:
    async with db() as s:
        row = AppointmentCharge(
            tenant_id=tenant.id, appointment_id=appt.id, source=SOURCE_FLOW, **fields
        )
        s.add(row)
        await s.commit()
        await s.refresh(row)
        return row


async def _reload(db, charge_id) -> AppointmentCharge:
    async with db() as s:
        return await s.get(AppointmentCharge, charge_id)


def test_aliases_are_the_model_constants():
    assert (SOURCE_AGENT, SOURCE_FLOW) == ("agent", "flow")
    assert (STATUS_PENDING, STATUS_SENT, STATUS_VOID) == ("pending", "sent", "void")


async def test_record_writes_one_pending_row(db, tenant):
    appt = await make_appointment(db, tenant, start_at=NOW + timedelta(days=2))
    async with db() as s:
        a = await s.get(Appointment, appt.id)
        await record_pending_charge(s, a, source=SOURCE_FLOW)
        await s.commit()
    rows = await _charge_rows(db)
    assert len(rows) == 1
    row = rows[0]
    assert row.appointment_id == appt.id
    assert row.tenant_id == tenant.id
    assert row.status == "pending"
    assert row.source == "flow"
    assert row.attempts == 0
    assert row.event_id is None


async def test_record_twice_is_one_row(db, tenant):
    appt = await make_appointment(db, tenant, start_at=NOW + timedelta(days=2))
    async with db() as s:
        a = await s.get(Appointment, appt.id)
        await record_pending_charge(s, a, source=SOURCE_FLOW)
        await record_pending_charge(s, a, source=SOURCE_AGENT)
        await s.commit()
    async with db() as s:
        await record_pending_charge(s, await s.get(Appointment, appt.id), source=SOURCE_AGENT)
        await s.commit()
    rows = await _charge_rows(db)
    assert len(rows) == 1
    assert rows[0].source == "flow"  # the first writer wins


async def test_record_rejects_unknown_source(db, tenant):
    appt = await make_appointment(db, tenant, start_at=NOW + timedelta(days=2))
    async with db() as s:
        a = await s.get(Appointment, appt.id)
        with pytest.raises(ValueError):
            await record_pending_charge(s, a, source="hub")
    assert await _charge_rows(db) == []


async def test_record_assigns_an_id_before_flush(db, tenant):
    start = NOW + timedelta(days=2)
    async with db() as s:
        appt = Appointment(
            tenant_id=tenant.id,
            google_event_id=f"evt-{uuid4()}",
            start_at=start,
            end_at=start + timedelta(minutes=30),
            phone="5511999999999",
        )
        s.add(appt)
        assert appt.id is None
        await record_pending_charge(s, appt, source=SOURCE_AGENT)
        assert appt.id is not None
        await s.commit()
        appt_id = appt.id
    rows = await _charge_rows(db)
    assert len(rows) == 1
    assert rows[0].appointment_id == appt_id


async def test_record_never_commits(db, tenant):
    appt = await make_appointment(db, tenant, start_at=NOW + timedelta(days=2))
    async with db() as s:
        await record_pending_charge(s, await s.get(Appointment, appt.id), source=SOURCE_FLOW)
        await s.rollback()
    assert await _charge_rows(db) == []


async def test_move_repoints_pending_row(db, tenant):
    old = await make_appointment(db, tenant, start_at=NOW + timedelta(days=2))
    new = await make_appointment(db, tenant, start_at=NOW + timedelta(days=3))
    charge = await _seed_charge(db, tenant, old)
    async with db() as s:
        moved = await move_pending_charge(
            s, from_appointment_id=old.id, to_appointment=await s.get(Appointment, new.id)
        )
        await s.commit()
    assert moved is True
    row = await _reload(db, charge.id)
    assert row.appointment_id == new.id
    assert row.status == "pending"


async def test_move_without_a_row_is_false(db, tenant):
    old = await make_appointment(db, tenant, start_at=NOW + timedelta(days=2))
    new = await make_appointment(db, tenant, start_at=NOW + timedelta(days=3))
    async with db() as s:
        moved = await move_pending_charge(
            s, from_appointment_id=old.id, to_appointment=await s.get(Appointment, new.id)
        )
    assert moved is False


async def test_move_refuses_other_tenant_and_sent_or_attempted_rows(db, tenant, other_tenant):
    start = NOW + timedelta(days=2)
    foreign_new = await make_appointment(db, other_tenant, start_at=start)
    own_new = await make_appointment(db, tenant, start_at=start)

    cross = await make_appointment(db, tenant, start_at=start)
    sent = await make_appointment(db, tenant, start_at=start)
    attempted = await make_appointment(db, tenant, start_at=start)
    voided = await make_appointment(db, tenant, start_at=start)
    c_cross = await _seed_charge(db, tenant, cross)
    c_sent = await _seed_charge(db, tenant, sent, status="sent", event_id=charge_event_id(sent.id))
    c_att = await _seed_charge(db, tenant, attempted, event_id=charge_event_id(attempted.id))
    c_void = await _seed_charge(db, tenant, voided, status="void")

    async with db() as s:
        target_foreign = await s.get(Appointment, foreign_new.id)
        target_own = await s.get(Appointment, own_new.id)
        results = []
        for from_id, target in (
            (cross.id, target_foreign),
            (sent.id, target_own),
            (attempted.id, target_own),
            (voided.id, target_own),
        ):
            results.append(
                await move_pending_charge(s, from_appointment_id=from_id, to_appointment=target)
            )
        await s.commit()
    assert results == [False, False, False, False]
    for charge, appt in ((c_cross, cross), (c_sent, sent), (c_att, attempted), (c_void, voided)):
        assert (await _reload(db, charge.id)).appointment_id == appt.id


async def test_void_only_touches_unattempted_pending(db, tenant):
    start = NOW + timedelta(days=2)
    plain = await make_appointment(db, tenant, start_at=start)
    attempted = await make_appointment(db, tenant, start_at=start)
    sent = await make_appointment(db, tenant, start_at=start)
    c_plain = await _seed_charge(db, tenant, plain)
    c_att = await _seed_charge(db, tenant, attempted, event_id=charge_event_id(attempted.id))
    c_sent = await _seed_charge(db, tenant, sent, status="sent")
    now = datetime(2026, 10, 1, 13, 0, tzinfo=UTC)

    async with db() as s:
        r_plain = await void_pending_charge(s, plain.id, reason=VOID_REPLACED, now=now)
        r_att = await void_pending_charge(s, attempted.id, reason=VOID_REPLACED, now=now)
        r_sent = await void_pending_charge(s, sent.id, reason=VOID_REPLACED, now=now)
        r_none = await void_pending_charge(s, uuid4(), reason=VOID_REPLACED, now=now)
        await s.commit()
    assert (r_plain, r_att, r_sent, r_none) == (True, False, False, False)

    row = await _reload(db, c_plain.id)
    assert row.status == "void"
    assert row.void_reason == "replaced"
    assert row.voided_at is not None
    assert (await _reload(db, c_att.id)).status == "pending"
    assert (await _reload(db, c_sent.id)).status == "sent"
    async with db() as s:
        assert await s.scalar(select(func.count()).select_from(AppointmentCharge)) == 3


def test_event_id_format():
    u = UUID("12345678-1234-5678-1234-567812345678")
    assert charge_event_id(u) == "appt:12345678-1234-5678-1234-567812345678"
