# ruff: noqa: F811 - `maker` is a pytest fixture imported from test_before_postgres_concurrency
"""TASK-107 S1 on REAL Postgres (opt-in): what SQLite cannot show about the join's locks.

Opt-in like the other concurrency tests: `PAYMENTS_TEST_PG_URL=postgresql+asyncpg://user@host:port/
postgres` (a throwaway server; each test makes and drops its own database).

  * the adoption's `UPDATE patients SET external_id` runs while another connection INSERTs a
    consultation for the same record: the writer waits for the commit and then succeeds - the
    record's id never changed, so nothing breaks and nothing is lost;
  * two runs of the job for the same queue row: `FOR UPDATE SKIP LOCKED` lets one in; the other
    leaves quietly. One join, one audit row.
"""

import asyncio
import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from secretaria.models import (
    Appointment,
    ConsentEvent,
    Conversation,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    PortalVisitMerge,
    Tenant,
)
from secretaria.services import visit_merge_queue as queue
from secretaria.workers import tasks
from tests._patching import workers_ns
from tests.test_before_postgres_concurrency import maker  # noqa: F401 - fixture
from tests.test_visit_merge import ACCOUNT, VISIT, _ctx

PG_URL = os.environ.get("PAYMENTS_TEST_PG_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="set PAYMENTS_TEST_PG_URL to a throwaway server")


async def _visit(maker, monkeypatch):
    monkeypatch.setattr(workers_ns, "async_session_factory", maker)
    async with maker() as session:
        tenant = Tenant(
            id=uuid4(),
            clinic_name="Clinic",
            phone_number_id=str(uuid4().int)[:20],
            is_active=True,
            clinic_description="x",
            initial_flows={},
        )
        session.add(tenant)
        await session.flush()
        patient = Patient(
            tenant_id=tenant.id,
            channel="brain_message",
            external_id=VISIT,
            name="Maria",
            lgpd_accepted_at=datetime.now(UTC),
        )
        session.add(patient)
        await session.flush()
        conversation = Conversation(tenant_id=tenant.id, patient_id=patient.id)
        session.add(conversation)
        await session.flush()
        session.add(
            Message(
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="oi",
            )
        )
        await session.commit()
    return tenant, patient, conversation


@needs_pg
async def test_adoption_does_not_block_nor_break_a_consultation_written_meanwhile(
    maker, monkeypatch
) -> None:
    tenant, patient, conversation = await _visit(maker, monkeypatch)
    real_adopt = queue.adopt_visit
    adopted = asyncio.Event()
    go = asyncio.Event()

    async def adopt_then_hold_the_transaction_open(*args, **kwargs):
        result = await real_adopt(*args, **kwargs)  # the UPDATE ran; the lock is held
        adopted.set()
        await go.wait()  # ... and the commit has not happened yet
        return result

    monkeypatch.setattr(queue, "adopt_visit", adopt_then_hold_the_transaction_open)

    async def job() -> None:
        await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    async def writer() -> Appointment:
        await adopted.wait()
        start = datetime.now(UTC) + timedelta(days=3)
        async with maker() as session:
            appointment = Appointment(
                tenant_id=tenant.id,
                patient_id=patient.id,
                conversation_id=conversation.id,
                google_event_id="evt",
                appointment_type="Consulta",
                start_at=start,
                end_at=start + timedelta(minutes=30),
            )
            session.add(appointment)
            await session.commit()  # waits for the adoption's lock, then goes through
            return appointment

    job_task = asyncio.create_task(job())
    writer_task = asyncio.create_task(writer())
    await adopted.wait()
    await asyncio.sleep(0.5)
    assert not writer_task.done()  # the writer is queued behind the UPDATE, not failed
    go.set()
    # a timeout, not a hang, if the two ever deadlocked
    await asyncio.wait_for(asyncio.gather(job_task, writer_task), timeout=30)

    async with maker() as session:
        row = await session.scalar(select(PortalVisitMerge))
        saved = await session.get(Patient, patient.id)
        appointment = await session.scalar(select(Appointment))
    assert (row.state, row.outcome) == ("merged", "adopted")
    assert saved.external_id == ACCOUNT
    assert appointment is not None and appointment.patient_id == patient.id


@needs_pg
async def test_two_runs_of_the_job_for_the_same_row_join_it_once(maker, monkeypatch) -> None:
    tenant, patient, _ = await _visit(maker, monkeypatch)
    real_execute = queue.execute_plan
    inside = asyncio.Event()
    go = asyncio.Event()

    async def hold_inside(*args, **kwargs):
        inside.set()
        await go.wait()
        return await real_execute(*args, **kwargs)

    monkeypatch.setattr(queue, "execute_plan", hold_inside)

    async def job() -> None:
        await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    first = asyncio.create_task(job())
    await inside.wait()  # the first run holds the row's lock
    second = asyncio.create_task(job())
    await asyncio.wait_for(second, timeout=30)  # SKIP LOCKED: it leaves, it does not wait
    assert not first.done()
    go.set()
    await asyncio.wait_for(first, timeout=30)

    async with maker() as session:
        rows = list(await session.scalars(select(PortalVisitMerge)))
        audits = await session.scalar(
            select(func.count())
            .select_from(ConsentEvent)
            .where(ConsentEvent.kind == queue.ADOPTED_CONSENT_KIND)
        )
        saved = await session.get(Patient, patient.id)
    assert [(row.state, row.outcome) for row in rows] == [("merged", "adopted")]
    assert audits == 1 and saved.external_id == ACCOUNT
