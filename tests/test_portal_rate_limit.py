"""Portal admission with the actual Redis script and worker entry point."""

import asyncio
from datetime import UTC, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fakeredis.aioredis import FakeRedis
from redis.exceptions import ConnectionError
from sqlalchemy import func, select

from secretaria.config import Settings
from secretaria.models import Conversation, Message, MessageDirection, MessageSender, Patient
from secretaria.services.flow_router import FlowState
from secretaria.services.pending_identity import IdentityState
from secretaria.workers.portal import inbound
from tests._patching import workers_ns
from tests.test_brain_message_pipeline import _seed_tenant, _wire, db  # noqa: F401

# Imported pytest fixtures are injected by name.
# ruff: noqa: F811


@pytest.fixture
async def redis():
    async with FakeRedis() as client:
        yield client


async def _send(redis, tenant, external_id, **kwargs):
    await inbound.process_brain_message_inbound(
        {"redis": redis, "job_id": uuid4().hex},
        str(tenant),
        external_id,
        text="Uma pergunta",
        **kwargs,
    )


async def test_over_limit_never_enters_ai_or_persists_inbound(db, redis, monkeypatch):
    tenant = await _seed_tenant(db)
    external_id = str(uuid4())
    async with db.begin() as session:
        patient = Patient(
            tenant_id=tenant.id,
            channel="brain_message",
            external_id=external_id,
            lgpd_accepted_at=datetime.now(UTC),
        )
        session.add(patient)
        await session.flush()
        conversation = Conversation(
            tenant_id=tenant.id,
            patient_id=patient.id,
            flow_state=FlowState.LLM,
        )
        session.add(conversation)
        await session.flush()
        session.add(
            Message(
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="Olá",
            )
        )

    agent = AsyncMock(return_value="Resposta")
    monkeypatch.setattr(workers_ns, "run_agent", agent)
    monkeypatch.setattr(
        inbound,
        "get_settings",
        lambda: Settings(
            PORTAL_RATE_LIMIT_MAX_MESSAGES=2,
        ),
    )
    monkeypatch.setattr(inbound, "probe_identity", AsyncMock(return_value=IdentityState.VERIFIED))
    for _ in range(3):
        await _send(redis, tenant.id, external_id)

    assert agent.await_count == 2
    async with db() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(Message)
                .where(Message.direction == MessageDirection.INBOUND)
            )
            == 2
        )


async def test_clinic_cap_is_atomic_and_isolated(redis, monkeypatch):
    tenant_a, tenant_b = uuid4(), uuid4()
    visitor = str(uuid4())
    admit = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", admit)
    monkeypatch.setattr(
        inbound,
        "get_settings",
        lambda: Settings(
            PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES=2,
        ),
    )
    probe = AsyncMock(return_value=IdentityState.PENDING_UNCLAIMED)
    monkeypatch.setattr(inbound, "probe_identity", probe)
    await asyncio.gather(
        _send(redis, tenant_a, str(uuid4())),
        _send(redis, tenant_a, str(uuid4())),
        _send(redis, tenant_a, visitor),
    )
    assert admit.await_count == 2

    eval_script = redis.eval
    keys_read = []

    async def record_eval(script, numkeys, *keys_and_args):
        keys_read.extend(keys_and_args[:numkeys])
        return await eval_script(script, numkeys, *keys_and_args)

    monkeypatch.setattr(redis, "eval", record_eval)
    await _send(redis, tenant_b, visitor)
    assert admit.await_count == 3
    assert admit.await_args.kwargs["tenant_id"] == tenant_b
    assert keys_read
    assert all(str(tenant_b) in key for key in keys_read)

    probe.return_value = IdentityState.VERIFIED
    await _send(redis, tenant_a, str(uuid4()))
    assert admit.await_count == 4


async def test_window_slides_and_silence_expires(redis, monkeypatch):
    now = 1_800_000_000.0
    monkeypatch.setattr("fakeredis._helpers.time.time", lambda: now)
    monkeypatch.setattr(
        inbound,
        "get_settings",
        lambda: Settings(
            PORTAL_RATE_LIMIT_MAX_MESSAGES=2,
            PORTAL_RATE_LIMIT_WINDOW_SECONDS=10,
            PORTAL_RATE_LIMIT_SILENCE_SECONDS=3,
        ),
    )
    monkeypatch.setattr(inbound, "probe_identity", AsyncMock(return_value=IdentityState.VERIFIED))
    persist = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", persist)
    tenant, visitor = uuid4(), str(uuid4())

    async def send_after(seconds, count):
        nonlocal now
        now += seconds
        await _send(redis, tenant, visitor)
        assert persist.await_count == count

    await send_after(0, 1)
    await send_after(6, 2)
    await send_after(5, 3)  # Only the oldest message has expired.
    await send_after(0, 3)  # The two most recent messages fill the window.
    await send_after(2, 3)  # Silence did not extend when challenged.
    await send_after(3, 4)


async def test_redis_failure_never_persists_or_calls_ai(redis, monkeypatch):
    persist = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", persist)
    monkeypatch.setattr(redis, "eval", AsyncMock(side_effect=ConnectionError))
    await _send(redis, uuid4(), str(uuid4()))
    persist.assert_not_awaited()


async def test_attachment_keeps_its_existing_pipeline_during_text_silence(redis, monkeypatch):
    tenant, visitor = uuid4(), str(uuid4())
    persist = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", persist)
    monkeypatch.setattr(redis, "eval", AsyncMock(side_effect=ConnectionError))
    attachment = {"filename": "documento.pdf"}

    await _send(redis, tenant, visitor, attachment=attachment)

    assert persist.await_args.kwargs["attachment"] == attachment
    redis.eval.assert_not_awaited()
