import asyncio
from uuid import uuid4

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


async def test_correct_code_starts_failure_count_over():
    async with FakeRedis() as redis:
        state = portal_otp.OtpConversation(redis, uuid4(), str(uuid4()))
        assert await state.record_failure() == portal_otp.OtpAction.ALLOW
        assert await state.record_failure() == portal_otp.OtpAction.ALLOW
        await state.clear_verified()
        for _ in range(2):
            assert await state.record_failure() == portal_otp.OtpAction.ALLOW
        assert await state.record_failure() == portal_otp.OtpAction.SHOW_HELP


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
