import asyncio
from uuid import uuid4

import pytest
from fakeredis.aioredis import FakeRedis

from secretaria.services import portal_otp


async def test_help_and_pause_are_scoped_and_escalate():
    first_clinic, second_clinic, visit = uuid4(), uuid4(), str(uuid4())
    async with FakeRedis() as redis:
        first = portal_otp.OtpConversation(redis, first_clinic, visit)
        second = portal_otp.OtpConversation(redis, second_clinic, visit)
        for seconds in (900, 3600, 21600, 21600):
            assert await first.record_failure() == portal_otp.OtpAction.ALLOW
            assert await first.before_resend(help_requested=False) == portal_otp.OtpAction.ALLOW
            assert await first.record_failure() == portal_otp.OtpAction.SHOW_HELP
            assert (
                await first.before_resend(help_requested=False)
                == portal_otp.OtpAction.RESEND_AFTER_HELP
            )
            assert await first.before_resend(help_requested=True) == portal_otp.OtpAction.SHOW_HELP
            assert await first.before_resend(help_requested=False) == portal_otp.OtpAction.PAUSED
            assert await first.before_resend(help_requested=True) == portal_otp.OtpAction.PAUSED
            assert seconds - 1 <= await redis.ttl(first.pause_key) <= seconds
            assert not await second.is_paused()
            await redis.delete(first.pause_key)

        await first.clear_verified()
        assert await first.before_resend(help_requested=True) == portal_otp.OtpAction.SHOW_HELP
        for _ in range(2):
            assert (
                await first.before_resend(help_requested=False)
                == portal_otp.OtpAction.RESEND_AFTER_HELP
            )
        assert await first.before_resend(help_requested=False) == portal_otp.OtpAction.PAUSED
        assert 899 <= await redis.ttl(first.pause_key) <= 900


async def test_address_is_encrypted_and_tied_to_the_message(monkeypatch):
    from cryptography.fernet import Fernet

    from secretaria.core import crypto

    key = Fernet.generate_key()
    monkeypatch.setattr(crypto, "_fernet", lambda: Fernet(key))
    tenant, other_tenant, visit, other_visit = uuid4(), uuid4(), str(uuid4()), str(uuid4())
    address, replacement = "synthetic@example.test", "switched@example.test"
    message = uuid4()
    async with FakeRedis() as redis:
        state = portal_otp.OtpConversation(redis, tenant, visit)
        await state.remember_email(address)
        assert await state.read_email() == address
        await state.remember_card(message, address)
        await state.remember_email(replacement)
        assert await state.read_card(message) == address
        other_clinic = portal_otp.OtpConversation(redis, other_tenant, visit)
        other_person = portal_otp.OtpConversation(redis, tenant, other_visit)
        assert await other_clinic.read_card(message) is None
        assert await other_person.read_card(message) is None
        for name in await redis.keys("*"):
            assert address.encode() not in name
            assert address.encode() not in await redis.get(name)
            assert await redis.ttl(name) > 0
        envelope = portal_otp.seal_queue_text(address)
        assert envelope != address
        assert address not in envelope
        assert portal_otp.open_queue_text(envelope) == address


async def test_correct_code_starts_failure_count_over():
    async with FakeRedis() as redis:
        state = portal_otp.OtpConversation(redis, uuid4(), str(uuid4()))
        assert await state.record_failure() == portal_otp.OtpAction.ALLOW
        assert await state.record_failure() == portal_otp.OtpAction.ALLOW
        await state.clear_verified()
        for _ in range(2):
            assert await state.record_failure() == portal_otp.OtpAction.ALLOW
        assert await state.record_failure() == portal_otp.OtpAction.SHOW_HELP


@pytest.mark.parametrize("scenario", ["valid", "other_clinic", "other_visit", "expired", "invalid"])
async def test_encrypted_address_lookup_is_scoped_and_expires(monkeypatch, scenario):
    import json
    import time

    import httpx
    from cryptography.fernet import Fernet
    from structlog.testing import capture_logs

    from secretaria.config import Settings
    from secretaria.services import pending_identity

    key = Fernet.generate_key()
    tenant_id, external_id = uuid4(), str(uuid4())
    scope = {"tenant_id": str(tenant_id), "external_id": external_id}
    address = "synthetic@example.test"
    claim = {**scope, "email": address}
    if scenario == "other_clinic":
        claim["tenant_id"] = str(uuid4())
    if scenario == "other_visit":
        claim["external_id"] = str(uuid4())
    timestamp = int(time.time()) - (61 if scenario == "expired" else 0)
    token = Fernet(key).encrypt_at_time(json.dumps(claim).encode(), timestamp).decode()
    if scenario == "invalid":
        token = "tampered"

    async def mesh(request):
        assert request.method == "GET"
        assert request.url.path == "/internal/brain-message/pending-otp/address"
        assert dict(request.url.params) == scope
        return httpx.Response(200, json={"email_encrypted": token})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        pending_identity.httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(mesh), **kwargs),
    )
    monkeypatch.setattr(
        pending_identity,
        "get_settings",
        lambda: Settings(
            BRAIN_API_BASE_URL="https://local.test",
            INTERNAL_API_KEY="only-for-test",
            PORTAL_OTP_PRESENTATION_KEY=key.decode(),
        ),
    )
    with capture_logs() as logs:
        returned = await pending_identity.read_pending_address_for_help(tenant_id, external_id)
    assert returned == (address if scenario == "valid" else None)
    assert address not in repr(logs) and token not in repr(logs)


@pytest.mark.parametrize("value", ["oi", None, "123456"])
def test_ordinary_queue_messages_keep_the_existing_encoding(value):
    assert portal_otp.seal_queue_text(value) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("a***@example.test", "[e-mail oculto]"),
        (
            "Meu e-mail é paciente+agenda@example.test, preciso de ajuda.",
            "Meu e-mail é [e-mail oculto], preciso de ajuda.",
        ),
        (
            "Contatos: <a@example.test> e b@exemplo.com.br!",
            "Contatos: <[e-mail oculto]> e [e-mail oculto]!",
        ),
        ("Vi @recepcao e preciso de ajuda", "Vi @recepcao e preciso de ajuda"),
    ],
)
def test_only_address_spans_are_hidden(text, expected):
    assert portal_otp.scrub_address_text(text) == expected


async def test_a_turn_keeps_its_short_lease_while_it_runs(monkeypatch):
    monkeypatch.setattr(portal_otp, "_TURN_LOCK_SECONDS", 1)
    monkeypatch.setattr(portal_otp, "_TURN_RENEW_SECONDS", 0.2)
    async with FakeRedis() as redis:
        state = portal_otp.OtpConversation(redis, uuid4(), str(uuid4()))
        async with state.turn_lock() as first:
            await asyncio.sleep(1.5)
            async with state.turn_lock() as second:
                assert first and not second
        async with state.turn_lock() as after:
            assert after


async def test_a_renewal_never_extends_another_turn():
    async with FakeRedis() as redis:
        await redis.set("turn", "successor", ex=5)
        assert not await redis.eval(portal_otp._RENEW, 1, "turn", "delayed", 60)
        assert await redis.ttl("turn") <= 5


def test_waiting_jobs_outlast_the_longest_turn():
    from secretaria.services import visit_activity as va
    from secretaria.workers.arq_worker import WorkerSettings

    longest = getattr(WorkerSettings, "job_timeout", 300)
    assert va.VISIT_JOB_MAX_TRIES * va.VISIT_JOB_RETRY_SECONDS > longest
