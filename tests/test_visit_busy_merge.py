# ruff: noqa: F811 - `db`/`_worker` are pytest fixtures imported from test_visit_merge
"""TASK-104 (+ TASK-107): the merge of a Portal visit waits for the visit to be quiet.

When the code is only proven at the END (the e-mail could not go out at the start), the
very turn that verifies it is still booking, asking for the Pix and writing the
confirmation when the Portal notices "verified" and the merge job is enqueued. These tests
pin the protocol that keeps that work:

  * every piece of work on a visit (the inbound turn, its post-booking hooks job, the
    open/enter jobs) holds a "busy" mark in Redis while it runs;
  * the merge writes a short "starting" mark, THEN reads "busy", and waits while it is held
    (a few arq Retries for the turn that just ended; the sweep owns every longer wait). TASK-107:
    an UNREADABLE mark also waits (`busy_unknown`) - up to a ceiling;
  * a job of the visit marks "busy" first, THEN reads "starting"/"merged": a message that
    arrives while the merge starts steps back; once the merge COMMITTED it goes to the account.
    NOTHING is diverted before the commit - the "merged" cache is written after it.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from arq import Retry
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis as AsyncFakeRedis
from sqlalchemy import select

from secretaria.models import (
    Conversation,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    PixDeposit,
    PixDepositStatus,
    PortalVisitMerge,
    ProcessedEvent,
)
from secretaria.models.appointment import Appointment
from secretaria.models.booking_hold import BookingHold
from secretaria.models.pix_deposit import DEPOSIT_TIMING_BEFORE
from secretaria.services import visit_activity as va
from secretaria.workers import tasks
from secretaria.workers.shared.context import _ReplyContext
from secretaria.workers.shared.jobs import _claim_event as _real_claim_event
from tests._patching import workers_ns
from tests.test_visit_merge import (  # noqa: F401 - fixtures
    ACCOUNT,
    VISIT,
    _count,
    _portal_patient,
    _row,
    _tenant,
    _worker,
    db,
)

CONFIRMATION = "Pronto! Seu agendamento está confirmado. ✅"
PIX_CARD = "Para garantir o horário, pague o sinal pelo Pix abaixo."


class _Redis(AsyncFakeRedis):
    """Redis with Lua (the real atomic scripts run) that is also an arq pool."""

    def __init__(self) -> None:
        super().__init__(server=FakeServer(), decode_responses=True)
        self.jobs: list[tuple[str, tuple, dict]] = []

    async def enqueue_job(self, name, *args, **kwargs):
        self.jobs.append((name, args, kwargs))


class _BrokenRedis:
    """Every call fails, like a Redis that is down."""

    def __getattr__(self, name):
        async def _down(*a, **k):
            raise ConnectionError("redis down")

        return _down


def _merge_ctx(redis, *, enqueued_ago: float = 1.0, job_try: int = 1) -> dict:
    return {
        "redis": redis,
        "enqueue_time": datetime.now(UTC) - timedelta(seconds=enqueued_ago),
        "job_try": job_try,
    }


# --- the service ---------------------------------------------------------------------


async def test_visit_is_busy_until_every_piece_of_work_lets_go() -> None:
    redis = _Redis()
    tenant = uuid4()
    await va.mark_busy(redis, tenant, VISIT, "turn")
    await va.mark_busy(redis, tenant, VISIT, "hooks")
    assert await va.read_busy(redis, tenant, VISIT) is True
    await va.clear_busy(redis, tenant, VISIT, "turn")
    assert await va.read_busy(redis, tenant, VISIT) is True
    await va.clear_busy(redis, tenant, VISIT, "hooks")
    assert await va.read_busy(redis, tenant, VISIT) is not True


async def test_busy_is_per_clinic_and_per_visit() -> None:
    redis = _Redis()
    tenant = uuid4()
    await va.mark_busy(redis, tenant, VISIT, "turn")
    assert await va.read_busy(redis, uuid4(), VISIT) is not True
    assert await va.read_busy(redis, tenant, ACCOUNT) is not True


async def test_a_mark_past_its_deadline_holds_nothing() -> None:
    """A worker that died mid-turn never left a deadline behind: its mark simply lapses."""
    redis = _Redis()
    tenant = uuid4()
    await redis.zadd(va.busy_key(tenant, VISIT), {"dead-worker": 1.0})
    assert await va.read_busy(redis, tenant, VISIT) is not True


async def test_a_short_mark_never_shortens_a_longer_one() -> None:
    redis = _Redis()
    tenant = uuid4()
    await va.mark_busy(redis, tenant, VISIT, "long", ttl=300)
    await va.mark_busy(redis, tenant, VISIT, "short", ttl=5)
    assert await redis.ttl(va.busy_key(tenant, VISIT)) > 200


async def test_merged_marker_points_the_visit_at_its_account() -> None:
    redis = _Redis()
    tenant = uuid4()
    await va.mark_merged(redis, tenant, VISIT, ACCOUNT)
    assert await va.merged_into(redis, tenant, VISIT) == ACCOUNT
    assert await va.merged_into(redis, tenant, ACCOUNT) is None
    assert await va.merged_into(redis, uuid4(), VISIT) is None


async def test_keys_never_carry_the_raw_portal_handle() -> None:
    tenant = uuid4()
    assert VISIT not in va.busy_key(tenant, VISIT)
    assert VISIT not in va.merged_key(tenant, VISIT)


@pytest.mark.parametrize("redis", [None, _BrokenRedis()])
async def test_everything_fails_open_and_quiet(redis) -> None:
    tenant = uuid4()
    await va.mark_busy(redis, tenant, VISIT, "turn")
    await va.clear_busy(redis, tenant, VISIT, "turn")
    await va.mark_merged(redis, tenant, VISIT, ACCOUNT)
    assert (await va.read_busy(redis, tenant, VISIT) is True) is False
    assert await va.merged_into(redis, tenant, VISIT) is None


# --- the merge waits ------------------------------------------------------------------


async def test_merge_waits_while_the_visit_is_busy(db, _worker, monkeypatch) -> None:
    redis = _Redis()
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await va.mark_busy(redis, tenant.id, VISIT, "turn")

    with pytest.raises(Retry):
        await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    assert await _count(db, Patient) == 2  # the visit is untouched
    # TASK-107: nothing is diverted while it waits - the "merged" cache does not exist yet, the
    # short "starting" mark was taken back, and the row says why it waits.
    assert await va.merged_into(redis, tenant.id, VISIT) is None
    assert not await va.merge_starting(redis, tenant.id, VISIT)
    async with db() as session:
        row = await session.scalar(select(PortalVisitMerge))
        assert (row.state, row.wait_reason) == ("waiting", "busy")

    await va.clear_busy(redis, tenant.id, VISIT, "turn")
    await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    async with db() as session:
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT)) is None
    assert await va.merged_into(redis, tenant.id, VISIT) == ACCOUNT  # written AFTER the commit
    assert not await va.merge_starting(redis, tenant.id, VISIT)


async def test_a_forced_merge_keeps_honouring_a_readable_busy_mark_past_the_ceiling(
    db, _worker
) -> None:
    """S4 (H-09, A4a): the browser already switched: patient blockers are ignored, but a busy
    mark that can be READ always holds - its members lapse by their own deadline - so the ceiling
    (`FORCED_WORKER_CEILING_SECONDS`) no longer pushes the join through a worker still writing.
    Only a mark that cannot be read is released by it (tests below)."""
    redis = _Redis()
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await va.mark_busy(redis, tenant.id, VISIT, "stuck")
    long_ago = datetime.now(UTC) - timedelta(seconds=va.MERGE_WAIT_CEILING_SECONDS + 1)

    await _row(db, tenant, browser_completed=True, browser_completed_at=datetime.now(UTC))
    with pytest.raises(Retry):  # just switched: the worker still holds it
        await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    assert await _count(db, Patient) == 2

    async with db() as session:
        row = await session.scalar(select(PortalVisitMerge))
        row.browser_completed_at = long_ago
        await session.commit()
    with pytest.raises(Retry):  # past the ceiling, the mark is still readable: still holds
        await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    assert await _count(db, Patient) == 2

    await va.clear_busy(redis, tenant.id, VISIT, "stuck")  # the work ended (or its mark lapsed)
    await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    assert await _count(db, Patient) == 1


async def test_an_unforced_busy_visit_retries_only_a_few_times_then_the_sweep_owns_it(
    db, _worker
) -> None:
    """No rapid-fire Retry loop: past `MERGE_BUSY_RETRIES` the job just records the wait."""
    redis = _Redis()
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await va.mark_busy(redis, tenant.id, VISIT, "turn")

    ctx = _merge_ctx(redis, job_try=va.MERGE_BUSY_RETRIES + 1)
    await tasks.merge_brain_message_visit(ctx, str(tenant.id), VISIT, ACCOUNT)  # no Retry
    assert await _count(db, Patient) == 2
    async with db() as session:
        assert (await session.scalar(select(PortalVisitMerge))).wait_reason == "busy"


@pytest.mark.parametrize("redis", [None, _BrokenRedis()])
async def test_an_unreadable_mark_waits_and_only_the_ceiling_lets_the_merge_go(
    db, _worker, redis
) -> None:
    """TASK-107 (changed from TASK-104, where an unreadable mark read as "free"): no Redis, or
    one that errors, holds the merge as `busy_unknown` - never longer than the ceiling counted
    from `unreadable_since`."""
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    ctx = _merge_ctx(redis, job_try=va.MERGE_BUSY_RETRIES + 1)

    await tasks.merge_brain_message_visit(ctx, str(tenant.id), VISIT, ACCOUNT)
    assert await _count(db, Patient) == 2
    async with db() as session:
        row = await session.scalar(select(PortalVisitMerge))
        assert row.wait_reason == "busy_unknown" and row.unreadable_since is not None
        row.unreadable_since = datetime.now(UTC) - timedelta(
            seconds=va.UNREADABLE_CEILING_SECONDS + 5
        )
        await session.commit()

    await tasks.merge_brain_message_visit(ctx, str(tenant.id), VISIT, ACCOUNT)
    assert await _count(db, Patient) == 1


async def test_a_readable_mark_clears_unreadable_since(db, _worker) -> None:
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await _row(db, tenant, unreadable_since=datetime.now(UTC) - timedelta(seconds=100))
    await tasks.merge_brain_message_visit(_merge_ctx(_Redis()), str(tenant.id), VISIT, ACCOUNT)
    async with db() as session:
        assert (await session.scalar(select(PortalVisitMerge))).unreadable_since is None


def test_merge_job_needs_few_tries_and_the_visit_jobs_enough_to_outlast_a_dead_mark() -> None:
    from secretaria.workers.arq_worker import WorkerSettings

    by_name = {getattr(f, "name", None): f for f in WorkerSettings.functions}
    assert by_name["merge_brain_message_visit"].max_tries == va.MERGE_MAX_TRIES <= 10
    for name in (
        "process_brain_message_inbound",
        "process_brain_message_open",
        "process_brain_message_enter",
    ):
        assert by_name[name].max_tries == va.VISIT_JOB_MAX_TRIES
    # the short mark lives STARTING_TTL_SECONDS; the retries cover it with room to spare
    assert va.VISIT_JOB_MAX_TRIES * va.VISIT_JOB_RETRY_SECONDS > va.STARTING_TTL_SECONDS


# --- the acceptance case: the merge fires in the middle of the code turn ---------------


async def test_merge_fired_mid_code_turn_keeps_booking_confirmation_and_pix(
    db, _worker, monkeypatch
) -> None:
    """E1/E2/E3 of the investigation: the merge arrives while the turn that verified the code
    is still booking. It waits; once the turn is done the consultation, the Pix and both
    messages are in the account."""
    from secretaria.workers.portal import inbound

    redis = _Redis()
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT, messages=3)
    account, account_conv = await _portal_patient(db, tenant, ACCOUNT, messages=5)
    merge_attempts: list[str] = []

    async def _persist(**kwargs):
        return _ReplyContext(
            channel="brain_message",
            conversation_id=visit_conv.id,
            patient_ref=VISIT,
            inbound_body="123456",
            tenant_id=tenant.id,
        )

    async def _code_turn(reply, *, redis=None):
        # brain-api already said "verified": the Portal switched screens and the merge job
        # is running NOW, while this turn still has its booking to write.
        try:
            await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
            merge_attempts.append("ran")
        except Retry:
            merge_attempts.append("waited")
        now = datetime.now(UTC)
        start = now + timedelta(days=3)
        async with db() as session:
            session.add(
                Appointment(
                    tenant_id=tenant.id,
                    patient_id=visit.id,
                    conversation_id=visit_conv.id,
                    google_event_id="local-evt-1",
                    appointment_type="Consulta",
                    start_at=start,
                    end_at=start + timedelta(minutes=30),
                    created_at=now,
                )
            )
            session.add(
                BookingHold(
                    tenant_id=tenant.id,
                    patient_id=visit.id,
                    conversation_id=visit_conv.id,
                    start_at=start + timedelta(days=1),
                    end_at=start + timedelta(days=1, minutes=30),
                    expires_at=now + timedelta(minutes=30),
                )
            )
            await session.flush()
            session.add(
                PixDeposit(
                    tenant_id=tenant.id,
                    patient_id=visit.id,
                    conversation_id=visit_conv.id,
                    amount_cents=6000,
                    percent_applied=30,
                    status=PixDepositStatus.AWAITING,
                    provider="asaas",
                    provider_charge_id="pay_live",
                    deposit_timing=DEPOSIT_TIMING_BEFORE,
                    created_at=now,
                )
            )
            for offset, body in ((1, CONFIRMATION), (2, PIX_CARD)):
                session.add(
                    Message(
                        conversation_id=visit_conv.id,
                        direction=MessageDirection.OUTBOUND,
                        sender=MessageSender.BOT,
                        body=body,
                        created_at=now + timedelta(seconds=offset),
                        updated_at=now + timedelta(seconds=offset),
                    )
                )
            await session.commit()

    async def _admit(*a, **k):
        return True

    monkeypatch.setattr(inbound, "_admit_portal_message", _admit)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", _persist)
    monkeypatch.setattr(inbound, "_send_bot_reply", _code_turn)

    await tasks.process_brain_message_inbound({"redis": redis}, str(tenant.id), VISIT, "123456")
    assert merge_attempts == ["waited"]

    # arq runs the merge again a few seconds later: the turn is over.
    await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    async with db() as session:
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT)) is None
        appointment = await session.scalar(select(Appointment))
        assert appointment.patient_id == account.id
        assert appointment.conversation_id == account_conv.id
        deposit = await session.scalar(select(PixDeposit))
        assert deposit.patient_id == account.id
        bodies = list(
            await session.scalars(
                select(Message.body).where(Message.conversation_id == account_conv.id)
            )
        )
    assert CONFIRMATION in bodies
    assert PIX_CARD in bodies


async def test_inbound_turn_holds_the_visit_and_always_lets_go(db, _worker, monkeypatch) -> None:
    from secretaria.workers.portal import inbound

    redis = _Redis()
    tenant = await _tenant(db)
    _, visit_conv = await _portal_patient(db, tenant, VISIT)
    seen: list[bool] = []

    async def _admit(*a, **k):
        return True

    async def _persist(**kwargs):
        seen.append(await va.read_busy(redis, tenant.id, VISIT) is True)
        return _ReplyContext(
            channel="brain_message",
            conversation_id=visit_conv.id,
            patient_ref=VISIT,
            inbound_body="oi",
            tenant_id=tenant.id,
        )

    async def _turn(reply, *, redis=None):
        seen.append(await va.read_busy(redis, tenant.id, VISIT) is True)
        raise RuntimeError("synthetic turn failure")

    monkeypatch.setattr(inbound, "_admit_portal_message", _admit)
    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", _persist)
    monkeypatch.setattr(inbound, "_send_bot_reply", _turn)

    with pytest.raises(RuntimeError):
        await tasks.process_brain_message_inbound({"redis": redis}, str(tenant.id), VISIT, "oi")
    assert seen == [True, True]
    assert await va.read_busy(redis, tenant.id, VISIT) is not True


# --- a visit job that arrives after (or during) the merge ------------------------------


async def test_message_queued_after_the_merge_goes_to_the_account(db, _worker, monkeypatch) -> None:
    """E5: the patient's last message was still in the queue when the merge ran. It is
    answered in the account's conversation (where the screen already is) and no visit is
    recreated under the old handle."""
    from secretaria.workers.portal import inbound

    redis = _Redis()
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT)
    account, _ = await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    routed: list[tuple[str, object]] = []

    async def _admit(*a, **k):
        return True

    async def _route(session, *, patient, patient_ref, **kwargs):
        routed.append((patient_ref, patient.id))
        return None

    monkeypatch.setattr(inbound, "_admit_portal_message", _admit)
    monkeypatch.setattr(inbound, "_route_inbound_turn", _route)

    await tasks.process_brain_message_inbound(
        {"redis": redis}, str(tenant.id), VISIT, "ainda está aí?"
    )

    assert routed == [(ACCOUNT, account.id)]
    async with db() as session:
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT)) is None
    assert await va.read_busy(redis, tenant.id, VISIT) is not True


async def test_message_during_a_waiting_merge_stays_in_the_visit(db, _worker, monkeypatch) -> None:
    """TASK-107 (flipped from TASK-104): the merge is only WAITING for an earlier turn - nothing
    committed - so a newer message of the visit is the visit's own. Never diverted early."""
    from secretaria.workers.portal import inbound

    redis = _Redis()
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await va.mark_busy(redis, tenant.id, VISIT, "earlier-turn")
    with pytest.raises(Retry):
        await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    routed: list[str] = []

    async def _admit(*a, **k):
        return True

    async def _route(session, *, patient_ref, **kwargs):
        routed.append(patient_ref)
        return None

    monkeypatch.setattr(inbound, "_admit_portal_message", _admit)
    monkeypatch.setattr(inbound, "_route_inbound_turn", _route)
    await tasks.process_brain_message_inbound({"redis": redis}, str(tenant.id), VISIT, "oi")

    assert routed == [VISIT]


async def test_open_of_a_merged_visit_does_nothing(db, _worker, monkeypatch) -> None:
    """E6: no greeting, no patient/conversation recreated, and the open claim is not spent."""
    monkeypatch.setattr(workers_ns, "_claim_event", _real_claim_event)
    redis = _Redis()
    tenant = await _tenant(db)
    await va.mark_merged(redis, tenant.id, VISIT, ACCOUNT)

    await tasks.process_brain_message_open({"redis": redis}, str(tenant.id), VISIT)

    assert await _count(db, Patient) == 0
    assert await _count(db, Conversation) == 0
    assert await _count(db, ProcessedEvent) == 0
    assert await va.read_busy(redis, tenant.id, VISIT) is not True


async def test_enter_of_a_merged_visit_does_nothing(db, _worker, monkeypatch) -> None:
    from secretaria.workers.portal import open as open_job

    redis = _Redis()
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3)
    await va.mark_merged(redis, tenant.id, VISIT, ACCOUNT)

    async def _must_not_decide(*a, **k):
        raise AssertionError("a merged visit has no entry opening")

    monkeypatch.setattr(open_job, "_brain_message_entry_decision", _must_not_decide)
    await tasks.process_brain_message_enter({"redis": redis}, str(tenant.id), VISIT)
    assert await _count(db, Message) == 3
    assert await va.read_busy(redis, tenant.id, VISIT) is not True


# --- the post-booking hooks job holds the visit too (E4) -------------------------------


async def test_post_booking_hooks_hold_the_visit_until_they_finish(
    db, _worker, monkeypatch
) -> None:
    from secretaria.plugins import post_booking

    redis = _Redis()
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    appointment_id = uuid4()

    await post_booking.enqueue_post_booking_hooks(
        redis, tenant.id, appointment_id, "flow", portal_ref=VISIT
    )
    ((name, args, kwargs),) = redis.jobs
    assert name == "run_post_booking_hooks"
    assert await va.read_busy(redis, tenant.id, VISIT) is True

    # The code turn is over, the hooks job (the Pix "after", the e-mails) is not: wait.
    with pytest.raises(Retry):
        await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    monkeypatch.setattr(post_booking, "async_session_factory", db)
    await post_booking.run_post_booking_hooks({"redis": redis}, *args, **kwargs)
    assert await va.read_busy(redis, tenant.id, VISIT) is not True

    await tasks.merge_brain_message_visit(_merge_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    assert await _count(db, Patient) == 1


async def test_post_booking_enqueue_failure_lets_the_visit_go() -> None:
    from secretaria.plugins import post_booking

    class _QueueDown(_Redis):
        async def enqueue_job(self, name, *args, **kwargs):
            raise ConnectionError("queue down")

    redis = _QueueDown()
    tenant = uuid4()
    await post_booking.enqueue_post_booking_hooks(redis, tenant, uuid4(), "flow", portal_ref=VISIT)
    assert await va.read_busy(redis, tenant, VISIT) is not True


async def test_post_booking_without_a_portal_visit_marks_nothing() -> None:
    from secretaria.plugins import post_booking

    redis = _Redis()
    await post_booking.enqueue_post_booking_hooks(redis, uuid4(), uuid4(), "agent")
    ((_, _, kwargs),) = redis.jobs
    assert kwargs == {}
    assert await redis.keys("*") == []


def test_only_a_portal_turn_names_its_visit_to_the_hooks() -> None:
    from secretaria.plugins.post_booking import portal_ref_for

    assert portal_ref_for("brain_message", VISIT) == VISIT
    assert portal_ref_for("whatsapp", "5511900000000") is None
    assert portal_ref_for("brain_message", None) is None
