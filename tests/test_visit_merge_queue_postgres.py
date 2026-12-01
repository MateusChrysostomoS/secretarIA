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


@needs_pg
async def test_forced_join_carries_the_flow_in_progress_on_real_postgres(
    maker, monkeypatch
) -> None:
    """TASK-107 S2 (H01/H02/H03): the forced carry of a visit with a question and a live
    reservation (timestamp comparisons, bulk UPDATEs under the row locks) on real Postgres."""
    from secretaria.models import BookingHold, FlowState
    from secretaria.services.payments import payer_data as pdata
    from tests.test_visit_merge import _JoinRedis

    tenant, patient, conversation = await _visit(maker, monkeypatch)
    async with maker() as session:
        account = Patient(
            tenant_id=tenant.id,
            channel="brain_message",
            external_id=ACCOUNT,
            name="Maria",
            lgpd_accepted_at=datetime.now(UTC) - timedelta(days=30),
        )
        session.add(account)
        await session.flush()
        account_conversation = Conversation(tenant_id=tenant.id, patient_id=account.id)
        session.add(account_conversation)
        await session.flush()
        session.add(
            Message(
                conversation_id=account_conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="menu da conta",
            )
        )
        visit_conversation = await session.get(Conversation, conversation.id)
        visit_conversation.flow_state = FlowState.AWAITING_PAYER_DATA
        visit_conversation.flow_step = pdata.step_for("before", "document", 0)
        visit_conversation.flow_selected_type = "Consulta"
        start = datetime.now(UTC) + timedelta(days=3)
        hold = BookingHold(
            tenant_id=tenant.id,
            patient_id=patient.id,
            conversation_id=conversation.id,
            start_at=start,
            end_at=start + timedelta(minutes=30),
            expires_at=datetime.now(UTC) + timedelta(minutes=30),
            phase="code",
        )
        session.add(hold)
        session.add(
            Message(
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="qual é o seu CPF?",
                created_at=datetime.now(UTC) + timedelta(seconds=5),  # after the reservation
            )
        )
        session.add(
            PortalVisitMerge(
                tenant_id=tenant.id,
                visit_external_id=VISIT,
                into_external_id=ACCOUNT,
                state="waiting",
                failed_attempts=0,
                requested_at=datetime.now(UTC),
                updated_at=datetime.now(UTC),
                browser_completed_at=datetime.now(UTC),
            )
        )
        await session.commit()
        hold_id, account_conversation_id = hold.id, account_conversation.id
    redis = _JoinRedis()
    await redis.set(f"payer_pending:{tenant.id}:{conversation.id}", str(uuid4()), ex=600)

    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    async with maker() as session:
        row = await session.scalar(select(PortalVisitMerge))
        moved = await session.get(BookingHold, hold_id)
        carried = await session.get(Conversation, account_conversation_id)
        bodies = list(
            await session.scalars(
                select(Message.body).where(Message.conversation_id == account_conversation_id)
            )
        )
    assert (row.state, row.outcome) == ("merged", "carried")
    assert (moved.conversation_id, moved.patient_id) == (account_conversation_id, account.id)
    assert carried.flow_state == FlowState.AWAITING_PAYER_DATA
    # what the bot said from the reservation on (the question); the greeting before it stays
    assert "qual é o seu CPF?" in bodies and "oi" not in bodies
    assert await redis.get(f"payer_pending:{tenant.id}:{account_conversation_id}") is not None
    assert await redis.get(f"payer_pending:{tenant.id}:{conversation.id}") is None


@needs_pg
async def test_a_second_job_whose_precheck_preceded_the_first_commit_changes_nothing(
    maker, monkeypatch
) -> None:
    """TASK-107 S3 (H1) on real Postgres: job 2 has done its pre-check (row `waiting`) when job 1
    runs the whole adoption and commits; job 2 then takes the row lock. It must read the row
    AFTER the lock: `adopted` stays, the conversation's step stays, nothing is said."""
    from secretaria.models import FlowState
    from secretaria.services import visit_activity as va
    from tests.test_visit_merge import _JoinRedis

    tenant, patient, conversation = await _visit(maker, monkeypatch)
    async with maker() as session:
        (await session.get(Conversation, conversation.id)).flow_state = FlowState.AWAITING_DEPOSIT
        await session.commit()
    redis = _JoinRedis()
    ran: list[bool] = []
    real = va.mark_merge_starting

    async def first_job_commits_here(redis_, tenant_id, external_id, token="manual"):
        out = await real(redis_, tenant_id, external_id, token)
        if not ran:
            ran.append(True)
            await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
        return out

    monkeypatch.setattr(va, "mark_merge_starting", first_job_commits_here)
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    assert ran == [True]
    async with maker() as session:
        row = await session.scalar(select(PortalVisitMerge))
        saved = await session.get(Conversation, conversation.id)
        said = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.conversation_id == conversation.id)
        )
    assert (row.state, row.outcome, row.after_state) == ("merged", "adopted", None)
    assert saved.flow_state == FlowState.AWAITING_DEPOSIT
    assert said == 1  # the one message the fixture wrote: no menu, no greeting
