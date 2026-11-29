"""Portal admission rate limiting: Redis sliding window, clinic isolation, fail-open."""

import asyncio
from datetime import UTC, datetime
from hashlib import sha256
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fakeredis.aioredis import FakeRedis
from redis.exceptions import ConnectionError
from sqlalchemy import func, select

from secretaria.ai import chat_model, scoped_help
from secretaria.config import Settings
from secretaria.models import Conversation, Message, MessageDirection, MessageSender, Patient
from secretaria.services.flow_router import STEP_SERVICE_HELP, FlowState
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
    text = kwargs.pop("text", "Uma pergunta")
    await inbound.process_brain_message_inbound(
        {"redis": redis},
        str(tenant),
        external_id,
        text=text,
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
        lambda: Settings(PORTAL_RATE_LIMIT_MAX_MESSAGES=2),
    )
    monkeypatch.setattr(inbound, "probe_identity", AsyncMock(return_value=IdentityState.VERIFIED))
    for _ in range(3):
        await _send(redis, tenant.id, external_id)

    assert agent.await_count == 2
    async with db() as session:
        inbound_count = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.direction == MessageDirection.INBOUND)
        )
        outbound_count = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.direction == MessageDirection.OUTBOUND)
        )
    assert inbound_count == 2
    # Initial seeded greeting + 2 bot replies; the 3rd message stays completely silent.
    assert outbound_count == 3


async def test_openai_fallback_and_scoped_help_pass_through_same_limit(db, redis, monkeypatch):
    """Both the Claude->OpenAI provider fallback and scoped_help sit downstream of the gate."""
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
            flow_state=FlowState.SERVICE_CATALOG,
            flow_step=STEP_SERVICE_HELP,
        )
        session.add(conversation)
        await session.flush()
        session.add(
            Message(
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="Qual serviço você procura?",
            )
        )

    fallback_settings = Settings(
        ANTHROPIC_API_KEY="",
        OPENAI_API_KEY="sk-fallback-test",
        PORTAL_RATE_LIMIT_MAX_MESSAGES=1,
    )
    monkeypatch.setattr(inbound, "get_settings", lambda: fallback_settings)
    monkeypatch.setattr(chat_model, "get_settings", lambda: fallback_settings)
    monkeypatch.setattr(chat_model, "_fallback_logged", False)
    assert chat_model.provider() == chat_model.OPENAI

    help_Decision = scoped_help.ScopedHelpOutcome(kind="clarify", question="É rotina?")
    service_help_mock = AsyncMock(return_value=help_Decision)
    agent_mock = AsyncMock(return_value="Resposta OpenAI")
    monkeypatch.setattr("secretaria.services.flow_router.run_service_help", service_help_mock)
    monkeypatch.setattr(workers_ns, "run_agent", agent_mock)
    monkeypatch.setattr(inbound, "probe_identity", AsyncMock(return_value=IdentityState.VERIFIED))

    await _send(redis, tenant.id, external_id, text="Não sei qual escolher")
    await _send(redis, tenant.id, external_id, text="Segunda tentativa bloqueada")

    assert service_help_mock.await_count == 1
    assert agent_mock.await_count == 0


async def test_clinic_cap_is_atomic_and_strictly_isolated_across_tenants(redis, monkeypatch):
    tenant_a, tenant_b = uuid4(), uuid4()
    shared_handle = str(uuid4())
    admit = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", admit)
    monkeypatch.setattr(
        inbound,
        "get_settings",
        lambda: Settings(PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES=2),
    )
    probe = AsyncMock(return_value=IdentityState.PENDING_UNCLAIMED)
    monkeypatch.setattr(inbound, "probe_identity", probe)
    await asyncio.gather(
        _send(redis, tenant_a, str(uuid4())),
        _send(redis, tenant_a, str(uuid4())),
        _send(redis, tenant_a, shared_handle),
    )
    assert admit.await_count == 2

    eval_orig = redis.eval
    exists_orig = redis.exists
    set_orig = redis.set
    touched_keys: list[str] = []

    async def record_eval(script, numkeys, *keys_and_args):
        touched_keys.extend(str(k) for k in keys_and_args[:numkeys])
        return await eval_orig(script, numkeys, *keys_and_args)

    async def record_exists(*keys):
        touched_keys.extend(str(k) for k in keys)
        return await exists_orig(*keys)

    async def record_set(name, *args, **kwargs):
        touched_keys.append(str(name))
        return await set_orig(name, *args, **kwargs)

    monkeypatch.setattr(redis, "eval", record_eval)
    monkeypatch.setattr(redis, "exists", record_exists)
    monkeypatch.setattr(redis, "set", record_set)

    # Clinic B is unaffected even if the visitor handle string matches Clinic A's.
    await _send(redis, tenant_b, shared_handle)
    assert admit.await_count == 3
    assert admit.await_args.kwargs["tenant_id"] == tenant_b
    assert touched_keys
    assert all(str(tenant_b) in key for key in touched_keys)
    assert all(str(tenant_a) not in key for key in touched_keys)

    # Verified patient on Clinic A bypasses Clinic A's exhausted unverified cap.
    probe.return_value = IdentityState.VERIFIED
    await _send(redis, tenant_a, str(uuid4()))
    assert admit.await_count == 4


async def test_verified_identity_is_cached_and_blocked_unclaimed_stops_reprobing(
    redis, monkeypatch
):
    now = 1_800_000_000.0
    monkeypatch.setattr("fakeredis._helpers.time.time", lambda: now)
    persist = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", persist)
    monkeypatch.setattr(
        inbound,
        "get_settings",
        lambda: Settings(
            PORTAL_RATE_LIMIT_MAX_MESSAGES=10,
            PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES=1,
            PORTAL_RATE_LIMIT_WINDOW_SECONDS=10,
            PORTAL_RATE_LIMIT_SILENCE_SECONDS=4,
        ),
    )
    tenant = uuid4()

    # 1. Verified patient sending 4 messages triggers probe_identity only once.
    verified_patient = str(uuid4())
    probe = AsyncMock(return_value=IdentityState.VERIFIED)
    monkeypatch.setattr(inbound, "probe_identity", probe)
    for _ in range(4):
        await _send(redis, tenant, verified_patient)
    assert persist.await_count == 4
    assert probe.await_count == 1

    # 2. Unclaimed flood: first visitor fills unverified cap (1), second visitor trips
    # silence and caches blocked_unclaimed, so repeat messages do not hammer brain-api.
    probe.reset_mock()
    probe.return_value = IdentityState.PENDING_UNCLAIMED
    await _send(redis, tenant, str(uuid4()))
    assert persist.await_count == 5
    assert probe.await_count == 1

    now += 1
    flood_visitor = str(uuid4())
    for _ in range(4):
        await _send(redis, tenant, flood_visitor)
    assert persist.await_count == 5
    # Probed once when blocked, then short-circuited in Redis for the rest of silence.
    assert probe.await_count == 2

    # Once silence (4s) + window (10s) expire, the visitor can be admitted again.
    now += 10
    await _send(redis, tenant, flood_visitor)
    assert persist.await_count == 6


async def test_probe_exception_and_pending_claimed_defensive_branches(redis, monkeypatch):
    """Probe errors fall back to clinic cap; PENDING_CLAIMED may verify during silence."""
    persist = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", persist)
    monkeypatch.setattr(
        inbound,
        "get_settings",
        lambda: Settings(
            PORTAL_RATE_LIMIT_MAX_MESSAGES=10,
            PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES=1,
            PORTAL_RATE_LIMIT_WINDOW_SECONDS=60,
            PORTAL_RATE_LIMIT_SILENCE_SECONDS=60,
        ),
    )
    tenant = uuid4()

    # 1. Unexpected exception in probe_identity is caught and counted in unverified cap.
    probe = AsyncMock(side_effect=RuntimeError("boom"))
    monkeypatch.setattr(inbound, "probe_identity", probe)
    await _send(redis, tenant, str(uuid4()))
    assert persist.await_count == 1

    # 2. Clinic unverified cap is now full (1/1). A PENDING_CLAIMED visitor is blocked,
    #    but NOT cached in blocked_unclaimed, so once they verify OTP they pass immediately.
    claimed_visitor = str(uuid4())
    probe.side_effect = None
    probe.return_value = IdentityState.PENDING_CLAIMED
    await _send(redis, tenant, claimed_visitor)
    assert persist.await_count == 1

    probe.return_value = IdentityState.VERIFIED
    await _send(redis, tenant, claimed_visitor)
    assert persist.await_count == 2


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


async def test_redis_failure_or_absence_fails_open_like_whatsapp(redis, monkeypatch):
    persist = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", persist)
    monkeypatch.setattr(redis, "eval", AsyncMock(side_effect=ConnectionError))

    await _send(redis, uuid4(), str(uuid4()))
    await inbound.process_brain_message_inbound({}, str(uuid4()), str(uuid4()), text="Oi")

    assert persist.await_count == 2


async def test_non_positive_settings_do_not_crash_and_disable_limits(redis, monkeypatch):
    persist = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", persist)
    probe = AsyncMock(return_value=IdentityState.PENDING_UNCLAIMED)
    monkeypatch.setattr(inbound, "probe_identity", probe)

    disabled = Settings(
        PORTAL_RATE_LIMIT_MAX_MESSAGES=0,
        PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES=0,
        PORTAL_RATE_LIMIT_WINDOW_SECONDS=0,
        PORTAL_RATE_LIMIT_SILENCE_SECONDS=0,
    )
    monkeypatch.setattr(inbound, "get_settings", lambda: disabled)
    tenant, visitor = uuid4(), str(uuid4())
    for _ in range(5):
        await _send(redis, tenant, visitor)
    assert persist.await_count == 5
    probe.assert_not_awaited()

    # Silence=0 keeps the sliding window cap without issuing invalid `SET ... EX 0`.
    no_silence = Settings(
        PORTAL_RATE_LIMIT_MAX_MESSAGES=1,
        PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES=0,
        PORTAL_RATE_LIMIT_WINDOW_SECONDS=10,
        PORTAL_RATE_LIMIT_SILENCE_SECONDS=0,
    )
    monkeypatch.setattr(inbound, "get_settings", lambda: no_silence)
    await _send(redis, tenant, visitor)
    await _send(redis, tenant, visitor)
    assert persist.await_count == 6


async def test_rate_limit_log_carries_only_clinic_and_count_never_pii(redis, monkeypatch):
    tenant = uuid4()
    secret_handle = "visit-handle-secret-999"
    secret_text = "Meu CPF é 123.456.789-00"
    secret_name = "Maria Paciente"
    subject_hash = sha256(secret_handle.encode()).hexdigest()

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        inbound.logger,
        "info",
        lambda event, **kw: events.append((event, kw)),
    )
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", AsyncMock(return_value=None))
    monkeypatch.setattr(
        inbound,
        "get_settings",
        lambda: Settings(PORTAL_RATE_LIMIT_MAX_MESSAGES=1),
    )
    monkeypatch.setattr(inbound, "probe_identity", AsyncMock(return_value=IdentityState.VERIFIED))

    for _ in range(3):
        await _send(
            redis,
            tenant,
            secret_handle,
            text=secret_text,
            patient_name=secret_name,
        )

    assert len(events) == 1
    event_name, payload = events[0]
    assert event_name == "portal_rate_limited"
    assert payload == {"tenant_id": str(tenant), "scope": "patient", "count": 1}
    serialized = repr(events)
    assert secret_handle not in serialized
    assert subject_hash not in serialized
    assert secret_text not in serialized
    assert secret_name not in serialized


async def test_attachment_keeps_its_existing_pipeline_during_text_silence(redis, monkeypatch):
    tenant, visitor = uuid4(), str(uuid4())
    persist = AsyncMock(return_value=None)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", persist)
    monkeypatch.setattr(redis, "eval", AsyncMock(side_effect=AssertionError("must skip eval")))
    attachment = {"filename": "documento.pdf"}

    await _send(redis, tenant, visitor, attachment=attachment)

    assert persist.await_args.kwargs["attachment"] == attachment
