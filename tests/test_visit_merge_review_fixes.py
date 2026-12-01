# ruff: noqa: F811 - `db`/`_worker`/`qapi` are pytest fixtures imported from other test modules
"""TASK-107 S3: the findings of the independent review of S1, one test each.

H1 the job decides from what it reads AFTER the lock; M1 the "starting" mark has an owner; M2 every
failure counts; M3 the follow-up step is claimed, not borrowed from `wait_reason`; M4 the browser's
request is tried now and a deadlock is a short retry; M5 adoption of a visit parked on its identity;
L1 the state route writes conditionally and only on change; L2 `absent` looks at the busy mark; L3
the "empty record" test; L4 the queued hooks mark; L6 the sweep's pace.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from arq import Retry
from sqlalchemy import select
from sqlalchemy.exc import OperationalError

from secretaria.models import (
    Conversation,
    FlowState,
    HandoverState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    PortalVisitMerge,
)
from secretaria.services import visit_activity as va, visit_merge_queue as queue
from secretaria.workers import tasks
from tests.test_visit_busy_merge import _BrokenRedis
from tests.test_visit_merge import (  # noqa: F401 - fixtures
    ACCOUNT,
    VISIT,
    _count,
    _ctx,
    _JoinRedis,
    _portal_patient,
    _row,
    _tenant,
    _worker,
    db,
)
from tests.test_visit_merge_queue import (  # noqa: F401 - fixtures
    _put_recent_message,
    _scenario,
    _set,
    _state,
    _sweep_db,
    _the_row,
    qapi,
)

# --- the two jobs of H1: the second one's pre-check ran BEFORE the first one committed ---------


def _first_job_commits_inside_the_second(monkeypatch, db, redis, tenant, *, before_commit=None):
    """The ORDER of the race, deterministically: the outer (second) job has done its pre-check and
    is about to take the lock; right there - at its handshake - another job runs the whole join.
    `before_commit` may change the world first (the visit moves on, the account changes)."""
    ran: list[bool] = []
    real = va.mark_merge_starting

    async def mark(redis_, tenant_id, external_id, token="manual"):
        outcome = await real(redis_, tenant_id, external_id, token)
        if not ran and external_id == VISIT:
            ran.append(True)
            if before_commit is not None:
                await before_commit()
            await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
        return outcome

    monkeypatch.setattr(va, "mark_merge_starting", mark)
    return ran


async def _bodies(db, conversation_id) -> list[str]:
    async with db() as session:
        return list(
            await session.scalars(
                select(Message.body)
                .where(Message.conversation_id == conversation_id)
                .order_by(Message.created_at, Message.id)
            )
        )


async def test_h1_a_second_job_that_finds_the_join_done_changes_nothing_and_says_nothing(
    db, _worker, monkeypatch
) -> None:
    """Rule B: job 1 carried the visit; job 2 had passed its pre-check before that. The row keeps
    job 1's outcome (never `absent`), and no second menu goes to the account."""
    ctx = await _scenario(db)
    redis = _JoinRedis()
    ran = _first_job_commits_inside_the_second(monkeypatch, db, redis, ctx.tenant)

    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)

    assert ran == [True]
    row = await _the_row(db)
    assert (row.state, row.outcome, row.after_state) == ("merged", "discarded", "done")
    # the account's 5 messages + the menu job 1 sent, exactly once
    assert len(await _bodies(db, ctx.account_conversation.id)) == 5 + 1


async def test_h1_a_job_that_finds_an_adoption_done_leaves_the_conversation_step_alone(
    db, _worker, monkeypatch
) -> None:
    """Rule A: job 1 adopted the visit (a Pix wait in progress). Job 2 - pre-check earlier, lock
    later - must not overwrite `adopted`, must not send the menu that would reset the step."""
    tenant = await _tenant(db)
    visit, conversation = await _portal_patient(db, tenant, VISIT, messages=3)
    await _set(db, Conversation, conversation.id, flow_state=FlowState.AWAITING_DEPOSIT)
    redis = _JoinRedis()
    ran = _first_job_commits_inside_the_second(monkeypatch, db, redis, tenant)

    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    assert ran == [True]
    row = await _the_row(db)
    assert (row.state, row.outcome, row.after_state) == ("merged", "adopted", None)
    async with db() as session:
        adopted = await session.get(Conversation, conversation.id)
        patient = await session.get(Patient, visit.id)
    assert adopted.flow_state == FlowState.AWAITING_DEPOSIT  # not reset to a menu
    assert patient.external_id == ACCOUNT
    assert len(await _bodies(db, conversation.id)) == 3  # nothing was said


async def test_h1_the_visit_that_moved_on_before_the_lock_is_judged_by_its_new_step(
    db, _worker, monkeypatch
) -> None:
    ctx = await _scenario(db)
    redis = _JoinRedis()

    async def the_visit_starts_booking():
        await _put_recent_message(db, ctx.conversation)
        await _set(db, Conversation, ctx.conversation.id, flow_state=FlowState.SERVICE_CATALOG)

    # The pre-check saw an idle visit; the visit then started a booking; nobody joins it now.
    real = va.mark_merge_starting

    async def mark(redis_, tenant_id, external_id, token="manual"):
        out = await real(redis_, tenant_id, external_id, token)
        await the_visit_starts_booking()
        return out

    monkeypatch.setattr(va, "mark_merge_starting", mark)

    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)

    row = await _the_row(db)
    assert (row.state, row.wait_reason) == ("waiting", "flow")
    async with db() as session:
        assert await session.get(Patient, ctx.visit.id) is not None  # nothing moved, nothing lost


async def test_h1_a_forced_join_carries_the_step_the_visit_has_AFTER_the_lock(
    db, _worker, monkeypatch
) -> None:
    ctx = await _scenario(db)
    await _row(db, ctx.tenant, browser_completed=True)
    redis = _JoinRedis()
    real = va.mark_merge_starting

    async def mark(redis_, tenant_id, external_id, token="manual"):
        out = await real(redis_, tenant_id, external_id, token)
        await _set(
            db,
            Conversation,
            ctx.conversation.id,
            flow_state=FlowState.SERVICE_CATALOG,
            flow_step="awaiting_slot",
        )
        return out

    monkeypatch.setattr(va, "mark_merge_starting", mark)
    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)

    async with db() as session:
        account = await session.get(Conversation, ctx.account_conversation.id)
    assert (account.flow_state, account.flow_step) == (FlowState.SERVICE_CATALOG, "awaiting_slot")


async def test_h1_an_account_that_gained_its_terms_before_the_lock_is_no_longer_empty(
    db, _worker, monkeypatch
) -> None:
    """Adoption was decided for an EMPTY account record; before the lock the account accepted the
    terms. Judged by the new value: Rule B, the account's record is NOT deleted."""
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=2)
    account, _ = await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False)
    redis = _JoinRedis()
    real = va.mark_merge_starting

    async def mark(redis_, tenant_id, external_id, token="manual"):
        out = await real(redis_, tenant_id, external_id, token)
        await _set(db, Patient, account.id, lgpd_accepted_at=datetime.now(UTC))
        return out

    monkeypatch.setattr(va, "mark_merge_starting", mark)
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    assert (await _the_row(db)).outcome == "discarded"  # Rule B
    async with db() as session:
        assert await session.get(Patient, account.id) is not None  # not thrown away as "empty"


# --- M1: the "starting" mark has an owner -------------------------------------------------------


async def test_m1_the_loser_of_the_lock_never_takes_the_winners_mark(
    db, _worker, monkeypatch
) -> None:
    ctx = await _scenario(db)
    redis = _JoinRedis()
    tenant_id = ctx.tenant.id
    # the winner is mid-transaction: its own member is on the mark
    await va.mark_merge_starting(redis, tenant_id, VISIT, "winner")
    row = await _row(db, ctx.tenant)
    real = va.mark_merge_starting

    async def mark(redis_, t, external_id, token="manual"):
        out = await real(redis_, t, external_id, token)
        # ... and meanwhile the row is merged by the winner: this job loses
        await _set(db, PortalVisitMerge, row.id, state="merged", outcome="discarded")
        return out

    monkeypatch.setattr(va, "mark_merge_starting", mark)

    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant_id), VISIT, ACCOUNT)

    members = await redis.zrange(va.starting_key(tenant_id, VISIT), 0, -1)
    assert members == ["winner"]  # the loser removed its own member and ONLY its own
    assert await va.merge_starting(redis, tenant_id, VISIT)  # a visit job still steps back


# --- M2: every failure counts ---------------------------------------------------------------------


async def test_m2_an_error_in_the_pre_check_is_a_real_failure_and_the_route_stops_saying_merging(
    db, qapi, _worker, monkeypatch
) -> None:
    import secretaria.workers.portal.merge as merge_job

    ctx = await _scenario(db, qapi)

    async def boom(*args, **kwargs):
        raise ValueError("a deterministic bug in the pre-check")

    monkeypatch.setattr(merge_job, "_blockers", boom)
    assert await _state(qapi, ctx.tenant) == "merging"  # quiet: the route nudges
    for attempt in (1, 2, 3):
        await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(ctx.tenant.id), VISIT, ACCOUNT)
        row = await _the_row(db)
        assert row.failed_attempts == attempt and row.state == "waiting"
        assert row.next_attempt_at is not None  # backed off
        await _set(db, PortalVisitMerge, row.id, next_attempt_at=None)

    assert await _state(qapi, ctx.tenant) == "waiting"  # never "carregando" for ever
    assert (await _the_row(db)).wait_reason == "failing"


# --- M3: the follow-up step is claimed ------------------------------------------------------------


async def _after_calls(monkeypatch, behaviours):
    """Replace the account's opening/menu by a scripted one; every call is recorded."""
    import secretaria.workers.portal.merge as merge_job

    calls: list[int] = []

    async def after(ctx, tenant_uuid, tenant_id, into):
        calls.append(len(calls) + 1)
        await behaviours[len(calls) - 1]()

    monkeypatch.setattr(merge_job, "_after_merge", after)
    return calls


async def test_m3_two_runs_over_the_same_row_say_it_once(db, _worker, monkeypatch) -> None:
    ctx = await _scenario(db)
    redis = _JoinRedis()

    async def slow_first_run_meets_a_second_run():
        # while the first run is sending, a second run (the sweep's) looks at the same row
        await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)

    calls = await _after_calls(monkeypatch, [slow_first_run_meets_a_second_run])

    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)

    assert calls == [1]  # the second run did not claim: it said nothing and wrote nothing
    row = await _the_row(db)
    assert (row.state, row.after_state, row.after_claimed_at) == ("merged", "done", None)


async def test_m3_the_first_run_failing_after_the_second_gave_up_leaves_the_step_to_the_sweep(
    db, _worker, _sweep_db, monkeypatch
) -> None:
    ctx = await _scenario(db)
    redis = _JoinRedis()

    async def fails_after_the_second_gave_up():
        await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)
        raise RuntimeError("brain-api was slow")

    async def works():
        return None

    calls = await _after_calls(monkeypatch, [fails_after_the_second_gave_up, works])

    with pytest.raises(Retry):
        await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)

    row = await _the_row(db)
    assert (row.state, row.after_state, row.after_claimed_at) == ("merged", "pending", None)
    assert calls == [1]
    # the sweep finds it (after its grace) and the job does it again
    await _set(db, PortalVisitMerge, row.id, updated_at=datetime.now(UTC) - timedelta(minutes=2))
    pool = _JoinRedis()
    await _sweep_db.sweep_portal_visit_merges({"redis": pool})
    assert len(pool.jobs) == 1
    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert calls == [1, 2]
    assert (await _the_row(db)).after_state == "done"


async def test_m3_a_claim_that_went_stale_can_be_taken_over(db) -> None:
    tenant = await _tenant(db)
    row = await _row(db, tenant, state="merged", outcome="discarded", after_state="pending")
    now = datetime.now(UTC)
    async with db() as session:
        assert await queue.claim_after(session, row.id, now) is not None
    async with db() as session:
        assert await queue.claim_after(session, row.id, now + timedelta(seconds=30)) is None
    async with db() as session:
        later = now + queue.AFTER_CLAIM_TTL + timedelta(seconds=1)
        assert await queue.claim_after(session, row.id, later) is not None
    async with db() as session:  # the first claimant (stale) can no longer mark it done
        assert not await queue.finish_after(session, row.id, now, later)
        assert await queue.finish_after(session, row.id, later, later)


# --- M4 ----------


async def test_m4_the_browsers_request_during_a_backoff_is_tried_now(
    db, qapi, _worker, monkeypatch
) -> None:
    ctx = await _scenario(db, qapi)
    row = await _row(
        db,
        ctx.tenant,
        failed_attempts=3,
        next_attempt_at=datetime.now(UTC) + timedelta(minutes=15),
    )
    # without the browser's request the job honours the back-off
    await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).state == "waiting"

    response = await qapi.client.post(
        "/internal/brain-message/visits/merge",
        json={
            "tenant_id": str(ctx.tenant.id),
            "visit_external_id": VISIT,
            "into_external_id": ACCOUNT,
            "browser_completed": True,
        },
        headers={"X-Internal-Api-Key": "test-internal-key"},
    )
    assert response.status_code == 202
    assert (await _the_row(db)).next_attempt_at is None  # zeroed by the request
    await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(ctx.tenant.id), VISIT, ACCOUNT)
    done = await _the_row(db)
    assert (done.state, done.id) == ("merged", row.id)


def _deadlock() -> OperationalError:
    class _Orig(Exception):
        sqlstate = "40P01"

    return OperationalError("UPDATE ...", {}, _Orig("deadlock detected"))


async def test_m4_a_deadlock_is_a_short_retry_that_does_not_count(db, _worker, monkeypatch) -> None:
    ctx = await _scenario(db)
    redis = _JoinRedis()

    async def deadlocked(*args, **kwargs):
        raise _deadlock()

    monkeypatch.setattr(queue, "execute_plan", deadlocked)

    for job_try in (1, 2, 5):
        with pytest.raises(Retry):
            await tasks.merge_brain_message_visit(
                _ctx(redis, job_try=job_try), str(ctx.tenant.id), VISIT, ACCOUNT
            )
        assert (await _the_row(db)).failed_attempts == 0
    # the sixth in a row is a real failure
    await tasks.merge_brain_message_visit(
        _ctx(redis, job_try=6), str(ctx.tenant.id), VISIT, ACCOUNT
    )
    assert (await _the_row(db)).failed_attempts == 1
    async with db() as session:
        assert await session.get(Patient, ctx.visit.id) is not None  # nothing lost


# --- M5 ----------


@pytest.mark.parametrize(
    "state", [FlowState.AWAITING_EMAIL, FlowState.AWAITING_EMAIL_CODE, FlowState.AWAITING_NAME]
)
async def test_m5_a_visit_parked_on_its_identity_rests_when_adopted(db, _worker, state) -> None:
    tenant = await _tenant(db)
    _, conversation = await _portal_patient(db, tenant, VISIT, messages=3)
    await _set(db, Conversation, conversation.id, flow_state=state, flow_step="x")
    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "adopted")
    async with db() as session:
        adopted = await session.get(Conversation, conversation.id)
    assert (adopted.flow_state, adopted.flow_step) == (FlowState.IDLE, None)
    assert len(await _bodies(db, conversation.id)) == 3  # the rest is not touched

    reply = await tasks._persist_brain_message_inbound(
        tenant_id=tenant.id, external_id=ACCOUNT, text="oi"
    )
    assert reply is not None and reply.pending_code is None and reply.identity_action is None
    async with db() as session:
        later = await session.get(Conversation, conversation.id)
    assert later.flow_state != state  # the next text did not fall into the identity flow


# --- L1 / L2 --------------------------------------------------------------------------------------


async def test_l1_a_job_that_merges_between_the_polls_read_and_write_keeps_its_outcome(
    db, qapi, _worker, monkeypatch
) -> None:
    ctx = await _scenario(db, qapi)
    await _row(db, ctx.tenant)
    real = queue.visit_merge_blockers
    running: list[bool] = []

    async def merge_meanwhile(*args, **kwargs):
        if running:  # the job's own evaluation: the real thing
            return await real(*args, **kwargs)
        running.append(True)
        await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(ctx.tenant.id), VISIT, ACCOUNT)
        return ["flow"]  # what the poll had decided before the job committed

    monkeypatch.setattr(queue, "visit_merge_blockers", merge_meanwhile)
    answer = await _state(qapi, ctx.tenant)

    row = await _the_row(db)
    assert answer == "waiting"
    assert (row.state, row.outcome, row.wait_reason, row.after_state) == (
        "merged",
        "discarded",
        None,
        "done",
    )


async def test_l1_the_poll_writes_nothing_when_nothing_changed(db, qapi) -> None:
    ctx = await _scenario(db, qapi)
    await va.mark_busy(qapi.pool, ctx.tenant.id, VISIT, "turn")
    assert await _state(qapi, ctx.tenant) == "waiting"
    first = await _the_row(db)
    assert first.wait_reason == "busy"
    for _ in range(3):
        assert await _state(qapi, ctx.tenant) == "waiting"
    again = await _the_row(db)
    assert again.updated_at == first.updated_at  # not stamped at every poll


async def test_l1_the_route_never_writes_absent_so_it_cannot_overwrite_a_jobs_outcome(
    db, qapi, monkeypatch
) -> None:
    """S4 (M-09) supersedes the S3 L1 case for `absent`: the route does not publish `merged/absent`
    at all (the job does, inside its handshake), so a job that merges meanwhile is never touched."""
    tenant = await _tenant(db)
    row = await _row(db, tenant)  # no visit record at all: the poll used to say `absent`
    real = queue.busy_blocker

    async def merged_by_a_job_meanwhile(*args, **kwargs):
        result = await real(*args, **kwargs)
        await _set(db, PortalVisitMerge, row.id, state="merged", outcome="adopted")
        return result

    monkeypatch.setattr(queue, "busy_blocker", merged_by_a_job_meanwhile)
    assert await _state(qapi, tenant) == "merging"
    assert (await _the_row(db)).outcome == "adopted"  # not overwritten by `absent`


@pytest.mark.parametrize("redis_kind", ["busy", "unreadable"])
async def test_l2_a_visit_with_no_record_yet_is_not_merged_by_the_route_while_a_job_may_create_it(
    db, qapi, redis_kind
) -> None:
    tenant = await _tenant(db)
    if redis_kind == "busy":
        await va.mark_busy(qapi.pool, tenant.id, VISIT, "open-job")
    else:
        qapi.app.state.arq_pool = _BrokenRedis()
    assert await _state(qapi, tenant) == "waiting"
    row = await _the_row(db)
    assert (row.state, row.outcome) == ("waiting", None)
    assert row.wait_reason in ("busy", "busy_unknown")
    if redis_kind == "busy":
        await va.clear_busy(qapi.pool, tenant.id, VISIT, "open-job")
        assert await _state(qapi, tenant) == "merging"  # the route does not publish `absent`
        assert (await _the_row(db)).state == "waiting"


# --- L3 ----------


async def test_l3_a_record_with_something_a_person_wrote_or_an_opt_out_is_not_empty(
    db, _worker
) -> None:
    for case in ("human", "opt_out"):
        tenant = await _tenant(db)
        await _portal_patient(db, tenant, VISIT, messages=2)
        account, conversation = await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False)
        if case == "human":
            async with db() as session:
                session.add(
                    Message(
                        conversation_id=conversation.id,
                        direction=MessageDirection.OUTBOUND,
                        sender=MessageSender.HUMAN,
                        body="Aqui é a recepção",
                    )
                )
                await session.commit()
        else:
            await _set(db, Patient, account.id, reminder_opt_out=True)
        await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)
        async with db() as session:
            row = await session.scalar(
                select(PortalVisitMerge).where(PortalVisitMerge.tenant_id == tenant.id)
            )
            assert await session.get(Patient, account.id) is not None, case
        assert row.outcome == "discarded", case  # Rule B, never an adoption over that record


# --- L4 ----------


async def test_l4_the_hooks_mark_taken_at_enqueue_lasts_longer_than_the_queue(db) -> None:
    from secretaria.plugins import post_booking

    redis = _JoinRedis()
    tenant = uuid4()
    await post_booking.enqueue_post_booking_hooks(redis, tenant, uuid4(), "flow", portal_ref=VISIT)
    stamp = await redis.time()
    now = stamp[0] + stamp[1] / 1_000_000
    ((_, deadline),) = await redis.zrange(va.busy_key(tenant, VISIT), 0, -1, withscores=True)
    assert deadline - now > va.QUEUED_BUSY_TTL_SECONDS - 5
    assert va.QUEUED_BUSY_TTL_SECONDS == 900


# --- L6 ----------


async def test_l6_the_sweeps_pace_for_each_kind_of_wait(db, _worker) -> None:
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=2, lgpd=False)
    await _portal_patient(db, tenant, ACCOUNT, messages=3)
    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert row.wait_reason == "awaiting_browser"
    hour = (row.next_attempt_at.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds()
    assert 3500 < hour <= 3600

    tenant = await _tenant(db)
    ctx = await _scenario(db)
    await _put_recent_message(db, ctx.conversation)
    await _set(db, Conversation, ctx.conversation.id, flow_state=FlowState.SERVICE_CATALOG)
    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    async with db() as session:
        flow_row = await session.scalar(
            select(PortalVisitMerge).where(PortalVisitMerge.tenant_id == ctx.tenant.id)
        )
    assert flow_row.wait_reason == "flow"
    minute = (flow_row.next_attempt_at.replace(tzinfo=UTC) - datetime.now(UTC)).total_seconds()
    assert 50 < minute <= 60


async def test_l6_a_push_is_never_held_back_by_the_sweeps_pace(db, _worker) -> None:
    """The slow band paces the SWEEP; a job that is pushed (the state route, the browser's request)
    still evaluates the row at once."""
    ctx = await _scenario(db)
    await _row(
        db, ctx.tenant, next_attempt_at=datetime.now(UTC) + timedelta(hours=1), wait_reason="flow"
    )
    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).state == "merged"  # the visit is quiet now: joined at once


async def test_a_human_took_over_gets_the_patient_wait_pace(db, _worker) -> None:
    ctx = await _scenario(db)
    await _put_recent_message(db, ctx.conversation)
    await _set(db, Conversation, ctx.conversation.id, handover_state=HandoverState.HUMAN_ACTIVE)
    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert row.wait_reason == "human" and row.next_attempt_at is not None
    assert await _count(db, PortalVisitMerge) == 1
