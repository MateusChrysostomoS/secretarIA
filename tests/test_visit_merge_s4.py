# ruff: noqa: F811 - `db`/`_worker`/`qapi` are pytest fixtures imported from the sibling suites
"""TASK-107 S4: the fixes of the independent review (round 1), one block per finding.

A1 (M-07) what a "simple" visit is, A2 (H-08) lives in `test_visit_merge_queue.py`, A3 (H-07) the
Pix card, A4 (H-09) the post-booking Pix, A5/A6/A7 (M-08..M-10) the routes and the handshake, A8
(M-11) the payer's keys (in `test_visit_merge_forced.py`), A9 (M-13) the orphaned files, A10 (M-14)
the logs, A11 (L-03) the account's work in flight, A12 (L-04) the post-commit step.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import func, select

from secretaria.models import (
    ConsentEvent,
    Conversation,
    FlowState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    PixDeposit,
    PortalVisitMerge,
)
from secretaria.services import visit_activity as va, visit_merge_queue as queue
from secretaria.workers import tasks
from tests.before_support import recorded_logs
from tests.test_visit_merge import (  # noqa: F401 - fixtures
    ACCOUNT,
    KEY,
    NOW,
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
    MERGE_URL,
    PATIENT_CASES,
    WORKER_CASES,
    _body,
    _deposit,
    _hold,
    _pending_adjustment_on,
    _put_recent_message,
    _scenario,
    _set,
    _state,
    _the_row,
    qapi,
)

# --- A1 (M-07): what is a "simple" visit ------------------------------------------------------


async def _mirrored_visit(db, tenant, *, flow_state=FlowState.MENU, name="Maria", own=False):
    """What the code turn at the START leaves in the visit: the terms MIRRORED from the account
    (`account_terms_verified`), the menu opened or the name asked - and nothing the patient did."""
    visit, conversation = await _portal_patient(db, tenant, VISIT, messages=3)
    async with db() as session:
        record = await session.get(Patient, visit.id)
        record.lgpd_accepted = True
        record.name = name
        (await session.get(Conversation, conversation.id)).flow_state = flow_state
        session.add(
            ConsentEvent(
                tenant_id=tenant.id,
                wa_id=VISIT,
                kind="terms_accepted" if own else "account_terms_verified",
                legal_basis="test",
            )
        )
        await session.commit()
    return visit, conversation


async def test_a1_the_code_at_the_start_leaves_a_simple_visit_that_the_route_never_holds(
    db, qapi
) -> None:
    """The account has a record WITH content: the visit that only mirrored the consent and opened
    the menu answers `none` - even while a turn of it is writing - and nothing is joined."""
    tenant = await _tenant(db)
    await _mirrored_visit(db, tenant)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    assert await _state(qapi, tenant) == "none"
    await va.mark_busy(qapi.pool, tenant.id, VISIT, "the-code-turn")
    assert await _state(qapi, tenant) == "none"
    assert qapi.pool.jobs == []
    assert (await _the_row(db)).state == "waiting"


async def test_a1_the_simple_visit_is_discarded_only_after_the_browser_switched(
    db, _worker
) -> None:
    tenant = await _tenant(db)
    await _mirrored_visit(db, tenant)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT, messages=5)
    redis = _JoinRedis()

    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.wait_reason) == ("waiting", "awaiting_browser")
    assert await _count(db, Patient) == 2

    await _row(db, tenant, browser_completed=True)
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "discarded")
    async with db() as session:
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT)) is None
        count = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.conversation_id == account_conv.id)
        )
    assert count == 6  # the account's history + its menu, exactly as in production


async def test_a1_m07_a_mirrored_consent_with_the_name_question_is_never_adopted(
    db, qapi, _worker, monkeypatch
) -> None:
    """Known identity, no local record for the account, no name: the code turn mirrored the consent
    and asked the name (`AWAITING_NAME`). It stays simple: never adopted (which would leave the
    question without the step that receives the answer); once the browser switched the account is
    opened as in production."""
    from tests._patching import workers_ns

    tenant = await _tenant(db)
    visit, conversation = await _mirrored_visit(
        db, tenant, flow_state=FlowState.AWAITING_NAME, name=None
    )
    assert await _state(qapi, tenant) == "none"
    opened: list = []

    async def _open(ctx, tenant_id, external_id, patient_name=None):
        opened.append(external_id)
        await _portal_patient(db, tenant, external_id, messages=1)

    monkeypatch.setattr(workers_ns, "process_brain_message_open", _open)
    await _row(db, tenant, browser_completed=True)
    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).outcome == "discarded"
    async with db() as session:
        assert await session.get(Patient, visit.id) is None
        assert await session.get(Conversation, conversation.id) is None
    assert opened == [ACCOUNT]


async def test_a1_a_visit_that_starts_booking_after_the_mirror_stops_being_simple(db, qapi) -> None:
    tenant = await _tenant(db)
    _, conversation = await _mirrored_visit(db, tenant)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    assert await _state(qapi, tenant) == "none"
    await _set(db, Conversation, conversation.id, flow_state=FlowState.SERVICE_CATALOG)
    assert await _state(qapi, tenant) in ("waiting", "merging")


@pytest.mark.parametrize("what", ["deposit", "hold", "attachment"])
async def test_a1_a_mirrored_visit_with_something_of_value_is_not_simple(db, qapi, what) -> None:
    tenant = await _tenant(db)
    visit, conversation = await _mirrored_visit(db, tenant)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    if what == "deposit":
        await _deposit(db, tenant, visit, conversation, expires_at=NOW + timedelta(days=9999))
    elif what == "hold":
        await _hold(db, tenant, visit, conversation)
    else:
        async with db() as session:
            session.add(
                Message(
                    conversation_id=conversation.id,
                    direction=MessageDirection.INBOUND,
                    sender=MessageSender.PATIENT,
                    body="arquivo",
                    attachment={"filename": "a.pdf"},
                )
            )
            await session.commit()
    assert await _state(qapi, tenant) != "none"


async def test_a1_a_visit_with_its_own_acceptance_follows_the_adoption_rules(db, qapi) -> None:
    """The code at the END (the visit accepted the terms itself): not simple, however quiet."""
    tenant = await _tenant(db)
    await _mirrored_visit(db, tenant, own=True)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    assert await _state(qapi, tenant) == "merging"


async def test_a1_the_code_at_the_end_in_the_middle_of_the_turn_waits_never_none(db, qapi) -> None:
    """Own acceptance, the code turn still writing, the reservation already released and the step
    still an identity one: `waiting` (a `none` would switch the Portal under the running turn)."""
    tenant = await _tenant(db)
    await _mirrored_visit(db, tenant, flow_state=FlowState.AWAITING_EMAIL_CODE, own=True)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await va.mark_busy(qapi.pool, tenant.id, VISIT, "the-code-turn")
    assert await _state(qapi, tenant) == "waiting"
    assert (await _the_row(db)).wait_reason == "busy"


async def test_a1_a_visit_that_accepted_by_an_unknown_path_is_not_simple(db, qapi) -> None:
    """Accepted, with neither the own event nor the mirror's: counted as its own acceptance."""
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3, lgpd=True)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    assert await _state(qapi, tenant) == "merging"


# --- A4 (H-09): the busy mark and the post-booking job ----------------------------------------


async def test_a4a_a_forced_visit_with_a_readable_busy_mark_waits_past_the_ceiling(
    db, qapi
) -> None:
    ctx = await _scenario(db, qapi)
    await va.mark_busy(qapi.pool, ctx.tenant.id, VISIT, "a-turn")
    long_ago = datetime.now(UTC) - timedelta(seconds=va.MERGE_WAIT_CEILING_SECONDS + 60)
    await _row(db, ctx.tenant, browser_completed=True, browser_completed_at=long_ago)
    assert await _state(qapi, ctx.tenant) == "waiting"
    assert (await _the_row(db)).wait_reason == "busy"
    await va.clear_busy(qapi.pool, ctx.tenant.id, VISIT, "a-turn")
    assert await _state(qapi, ctx.tenant) == "merging"


async def test_a4a_an_unreadable_mark_is_still_released_by_the_forced_ceiling(db, qapi) -> None:
    from tests.test_visit_busy_merge import _BrokenRedis

    ctx = await _scenario(db, qapi)
    long_ago = datetime.now(UTC) - timedelta(seconds=va.MERGE_WAIT_CEILING_SECONDS + 60)
    await _row(
        db,
        ctx.tenant,
        browser_completed=True,
        browser_completed_at=long_ago,
        unreadable_since=long_ago,
    )
    async with db() as session:
        row = await session.scalar(select(PortalVisitMerge))
        assert (
            await queue.visit_merge_blockers(
                session,
                _BrokenRedis(),
                row,
                await queue.classify(session, ctx.tenant.id, row, lock=False),
            )
            == []
        )


async def test_a4b_the_post_booking_job_steps_back_while_a_merge_is_starting(db) -> None:
    from arq import Retry

    from secretaria.plugins import post_booking

    tenant = await _tenant(db)
    redis = _JoinRedis()
    member = "hooks:abc"
    await va.mark_merge_starting(redis, tenant.id, VISIT, "merge-job")
    ran: list = []

    async def _hooks(*args, **kwargs):
        ran.append(args)

    import secretaria.plugins.post_booking as module

    original = module._run_post_booking_hooks
    module._run_post_booking_hooks = _hooks
    try:
        with pytest.raises(Retry):
            await post_booking.run_post_booking_hooks(
                {"redis": redis},
                str(tenant.id),
                str(uuid4()),
                "flow",
                portal_ref=VISIT,
                busy_member=member,
            )
        assert ran == []  # nothing ran
        assert not await va.read_busy(redis, tenant.id, VISIT)  # its own mark was let go
        # the merge ended: the retry runs the hooks and lets go at the end
        await va.clear_merge_starting(redis, tenant.id, VISIT, "merge-job")
        await post_booking.run_post_booking_hooks(
            {"redis": redis},
            str(tenant.id),
            str(uuid4()),
            "flow",
            portal_ref=VISIT,
            busy_member=member,
        )
        assert len(ran) == 1
        assert not await va.read_busy(redis, tenant.id, VISIT)
    finally:
        module._run_post_booking_hooks = original


# --- A5 (M-08): the request is a row even without a queue -------------------------------------


class _RefusingPool(_JoinRedis):
    async def enqueue_job(self, name, *args, **kwargs):
        raise ConnectionError("queue down")


async def test_a5_the_merge_request_is_recorded_when_there_is_no_queue_at_all(db, qapi) -> None:
    tenant = await _tenant(db)
    qapi.app.state.arq_pool = None
    response = await qapi.client.post(
        MERGE_URL, json=_body(tenant, browser_completed=False), headers=KEY
    )
    assert response.status_code == 202
    row = await _the_row(db)
    assert (row.state, row.browser_completed_at) == ("waiting", None)


async def test_a5_the_merge_request_is_recorded_when_the_queue_refuses_the_job(db, qapi) -> None:
    tenant = await _tenant(db)
    qapi.app.state.arq_pool = _RefusingPool()
    response = await qapi.client.post(MERGE_URL, json=_body(tenant), headers=KEY)  # legacy body
    assert response.status_code == 202
    assert (await _the_row(db)).browser_completed_at is not None


async def test_a5_the_sweep_runs_a_request_that_was_recorded_without_a_queue(
    db, qapi, monkeypatch
) -> None:
    import secretaria.workers.portal.merge as merge_job

    tenant = await _tenant(db)
    qapi.app.state.arq_pool = None
    await qapi.client.post(MERGE_URL, json=_body(tenant), headers=KEY)
    monkeypatch.setattr(merge_job, "async_session_factory", db)
    pool = _JoinRedis()
    await merge_job.sweep_portal_visit_merges({"redis": pool})
    assert [job[0] for job in pool.jobs] == ["merge_brain_message_visit"]


async def test_a5_merge_state_records_and_answers_without_a_queue_or_with_one_that_refuses(
    db, qapi
) -> None:
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    qapi.app.state.arq_pool = None
    assert await _state(qapi, tenant) == "waiting"  # nothing readable: `busy_unknown`, not an error
    assert await _count(db, PortalVisitMerge) == 1
    qapi.app.state.arq_pool = _RefusingPool()
    assert await _state(qapi, tenant) == "merging"  # the nudge failed quietly; the sweep is the net


# --- A6 (M-09): the route never publishes `absent` --------------------------------------------


async def test_a6_a_visit_being_created_waits_and_is_then_joined_not_declared_absent(
    db, qapi, _worker
) -> None:
    """The visit has no record yet, a job of it is creating it: the poll says `waiting` (never
    `merged`), the join job waits for that job, and when it is done the record that exists NOW is
    joined - it is not left under the visit's handle by an `absent` that was published too early."""
    tenant = await _tenant(db)
    await va.mark_busy(qapi.pool, tenant.id, VISIT, "open-job")  # the creation has begun
    assert await _state(qapi, tenant) == "waiting"
    ctx = _ctx(qapi.pool, job_try=va.MERGE_BUSY_RETRIES + 1)
    await tasks.merge_brain_message_visit(ctx, str(tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).state == "waiting"  # the job waits too

    visit, _ = await _portal_patient(db, tenant, VISIT, messages=2)  # ...the record is created
    await va.clear_busy(qapi.pool, tenant.id, VISIT, "open-job")
    assert await _state(qapi, tenant) == "merging"
    await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "adopted")
    async with db() as session:
        moved = await session.get(Patient, visit.id)
        assert moved.external_id == ACCOUNT  # the record is the account's, none left under VISIT


# --- A7 (M-10): the "starting" mark that cannot be written ------------------------------------


async def test_a7_a_starting_mark_that_cannot_be_written_is_a_real_failure(
    db, qapi, _worker, monkeypatch
) -> None:
    ctx = await _scenario(db, qapi)

    async def cannot_write(*args, **kwargs):
        return False

    monkeypatch.setattr(va, "mark_merge_starting", cannot_write)
    with recorded_logs() as logs:
        for expected in (1, 2, 3):
            await tasks.merge_brain_message_visit(
                _ctx(qapi.pool), str(ctx.tenant.id), VISIT, ACCOUNT
            )
            row = await _the_row(db)
            assert row.failed_attempts == expected and row.state == "waiting"
            assert row.unreadable_since is None  # no age that restarts on every attempt
            await _set(db, PortalVisitMerge, row.id, next_attempt_at=None)  # the back-off passed
    assert await _state(qapi, ctx.tenant) == "waiting"  # after 3 failures: never "carregando"
    assert (await _the_row(db)).wait_reason == "failing"
    assert any(
        log["event"] == "brain_message_merge_failed" and log["error"] == "HandshakeNotWritten"
        for log in logs
    )
    assert await _count(db, Patient) == 2  # nothing was joined


# --- A10 (M-14): no patient identifier in the logs --------------------------------------------


def _emit_arq_job_line(job: str, *args) -> list[str]:
    """What arq's own logger prints for the start of a job, through the redaction filter.

    The record is built by hand with arq's own format and `args_to_string` and handed to the
    filter directly (the shared `arq.worker` logger's level/handlers depend on what other tests
    did to it); that the filter IS installed on that logger is pinned by
    `test_arq_log_secret_redaction.py`."""
    import logging

    from arq.utils import args_to_string

    from secretaria.core.logging import ArqJobArgsRedactionFilter

    record = logging.LogRecord(
        "arq.worker",
        logging.INFO,
        __file__,
        0,
        "%6.2fs → %s(%s)%s",
        (0.01, f"abc123:{job}", args_to_string(args, {}), ""),
        None,
    )
    ArqJobArgsRedactionFilter().filter(record)
    return [record.getMessage()]


@pytest.mark.parametrize(
    "job",
    [
        "merge_brain_message_visit",
        "process_brain_message_inbound",
        "process_brain_message_open",
        "process_brain_message_enter",
        "run_post_booking_hooks",
    ],
)
def test_a10_arq_does_not_print_the_patient_arguments_of_the_portal_jobs(job) -> None:
    tenant, visit, into = str(uuid4()), "visit-handle-123456", "account-handle-654321"
    (line,) = _emit_arq_job_line(job, tenant, visit, into)
    assert job in line  # the job name and the duration stay: the worker's only trace
    assert visit not in line and into not in line and tenant not in line


def test_a10_other_jobs_keep_their_arguments_as_before() -> None:
    (line,) = _emit_arq_job_line("ingest_context_source", "source-id-1")
    assert "source-id-1" in line


async def test_a10_the_open_job_logs_name_no_handle(db, _worker, monkeypatch) -> None:
    import secretaria.workers.portal.open as open_job

    tenant = await _tenant(db)
    handle = "visit-handle-abcdef"
    ctx = {"redis": _JoinRedis()}

    async def claimed(key):
        return False

    monkeypatch.setattr(open_job, "_claim_event", claimed)
    with recorded_logs() as logs:
        await open_job._greet_visitor(ctx, str(tenant.id), handle)  # already claimed
    assert any(log["event"] == "brain_message_open_already_claimed" for log in logs)
    assert handle not in repr(logs)

    async def free(key):
        return True

    async def nothing(**kwargs):
        return None

    async def released(key, *, event=""):
        return None

    monkeypatch.setattr(open_job, "_claim_event", free)
    monkeypatch.setattr(open_job, "_open_brain_message_conversation", nothing)
    monkeypatch.setattr(open_job, "_release_event", released)
    for after in (1, 0):  # the greeting landed / nothing was sent
        counts = iter((0, after))

        async def sent(tenant_id, external_id, _counts=counts):
            return next(_counts)

        monkeypatch.setattr(open_job, "_portal_outbound_count", sent)
        with recorded_logs() as logs:
            await open_job._greet_visitor(ctx, str(tenant.id), handle)
        assert logs and handle not in repr(logs)


async def test_a10_a_release_that_fails_logs_no_key(monkeypatch) -> None:
    from secretaria.workers.shared import jobs

    class _Broken:
        def __call__(self):
            raise ConnectionError("db down")

    monkeypatch.setattr(jobs, "async_session_factory", _Broken())
    with recorded_logs() as logs:
        await jobs._release_event("open:tenant:visit-handle-abcdef", event="x_release_failed")
    assert logs and "visit-handle-abcdef" not in repr(logs)


# --- A11 (L-03): the account's own work in flight ---------------------------------------------


async def test_a11_the_adoption_waits_for_a_job_of_the_account_and_then_goes_ahead(
    db, qapi, _worker
) -> None:
    tenant = await _tenant(db)
    visit, _ = await _portal_patient(db, tenant, VISIT, messages=3)
    empty_account, _ = await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False)
    await va.mark_busy(qapi.pool, tenant.id, ACCOUNT, "open-of-the-account")  # e.g. its `open`
    assert await _state(qapi, tenant) == "waiting"
    assert (await _the_row(db)).wait_reason == "account_busy"

    ctx = _ctx(qapi.pool, job_try=va.MERGE_BUSY_RETRIES + 1)
    await tasks.merge_brain_message_visit(ctx, str(tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).state == "waiting"
    async with db() as session:
        assert await session.get(Patient, empty_account.id) is not None  # not deleted under it

    await va.clear_busy(qapi.pool, tenant.id, ACCOUNT, "open-of-the-account")
    assert await _state(qapi, tenant) == "merging"
    await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).outcome == "adopted"
    async with db() as session:
        assert await session.get(Patient, empty_account.id) is None
        assert (await session.get(Patient, visit.id)).external_id == ACCOUNT


async def test_a11_the_accounts_own_jobs_step_back_while_the_adoption_runs(
    db, _worker, monkeypatch
) -> None:
    """The handshake of the account's handle: the "starting" mark stands during the transaction (so
    a job of the account that marks itself busy NOW sees it and steps back) and is gone after."""
    from secretaria.workers.portal import merge as merge_job

    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3)
    await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False)
    redis = _JoinRedis()
    seen: list[bool] = []
    real = merge_job._transaction

    async def watching(session, redis_, tenant_uuid, row_id, now, **kwargs):
        seen.append(await va.merge_starting(redis_, tenant_uuid, ACCOUNT))
        return await real(session, redis_, tenant_uuid, row_id, now, **kwargs)

    monkeypatch.setattr(merge_job, "_transaction", watching)
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    assert seen == [True]
    assert not await va.merge_starting(redis, tenant.id, ACCOUNT)
    assert not await va.merge_starting(redis, tenant.id, VISIT)


# --- A12 (L-04): the opening ledger held by the account's entry -------------------------------


async def test_a12_an_opening_ledger_held_by_another_executor_is_not_a_delivered_menu(
    db, _worker, monkeypatch
) -> None:
    from secretaria.models import ProcessedEvent
    from secretaria.workers.portal import merge as merge_job
    from tests.test_visit_merge import _real_claim_event

    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, lgpd=False)  # a simple visit
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await _row(db, tenant, browser_completed=True)
    monkeypatch.setattr(merge_job, "_claim_event", _real_claim_event)
    # the account's ENTRY claimed the shared key and is sending (or died holding it)
    async with db() as session:
        latest = await session.scalar(
            select(Message)
            .where(Message.conversation_id == account_conv.id)
            .order_by(Message.created_at.desc())
            .limit(1)
        )
        session.add(
            ProcessedEvent(event_id=merge_job._enter_ledger_key(account_conv.id, latest.id))
        )
        await session.commit()

    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    row = await _the_row(db)
    assert (row.state, row.after_state) == ("merged", "pending")  # NOT `done`
    assert row.after_claimed_at is None  # the claim was let go
    async with db() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.conversation_id == account_conv.id)
        )
    assert count == 5  # nothing was sent by this executor

    # the entry delivered its menu meanwhile: the next look finds the chat freshly greeted -> done
    async with db() as session:
        session.add(
            Message(
                conversation_id=account_conv.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="menu",
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()
    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).after_state == "done"


def test_a9_the_orphaned_media_row_holds_a_key_and_a_reason_only() -> None:
    from secretaria.models import PortalOrphanedMedia

    assert {c.name for c in PortalOrphanedMedia.__table__.columns} == {
        "id",
        "tenant_id",
        "object_key",
        "reason",
        "created_at",
    }


# --- S5 (A6, M-17): the adoption deletes only an account record that took part in the handshake


async def test_a6_a_record_the_account_creates_after_the_precheck_is_not_deleted_that_attempt(
    db, _worker, monkeypatch
) -> None:
    from secretaria.workers.portal import merge as merge_job

    tenant = await _tenant(db)
    visit, _ = await _portal_patient(db, tenant, VISIT, messages=3)  # own acceptance
    redis = _JoinRedis()
    real = merge_job._transaction
    created: list = []

    async def open_job_creates_the_record_first(*args, **kwargs):
        if not created:  # the account's `open` slips in between the pre-check and the transaction
            created.append(await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False))
        return await real(*args, **kwargs)

    monkeypatch.setattr(merge_job, "_transaction", open_job_creates_the_record_first)
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    (account, _conversation) = created[0]
    row = await _the_row(db)
    assert (row.state, row.wait_reason, row.failed_attempts) == ("waiting", "account_changed", 0)
    async with db() as session:
        assert await session.get(Patient, account.id) is not None  # NOT deleted under the job
        assert (await session.get(Patient, visit.id)).external_id == VISIT  # nothing adopted

    # the next attempt finds the record at the pre-check, coordinates it and concludes
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "adopted")
    async with db() as session:
        assert await session.get(Patient, account.id) is None
        assert (await session.get(Patient, visit.id)).external_id == ACCOUNT


async def test_a6_an_account_mark_that_cannot_be_written_is_a_real_failure_not_a_blind_delete(
    db, _worker, monkeypatch
) -> None:
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3)
    account, _ = await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False)
    real = va.mark_merge_starting

    async def only_the_visits_mark(redis, tenant_id, external_id, token="manual"):
        if external_id == ACCOUNT:
            return False
        return await real(redis, tenant_id, external_id, token)

    monkeypatch.setattr(va, "mark_merge_starting", only_the_visits_mark)
    await tasks.merge_brain_message_visit(_ctx(_JoinRedis()), str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.failed_attempts) == ("waiting", 1)
    async with db() as session:
        assert await session.get(Patient, account.id) is not None


async def test_m20_an_unreadable_redis_past_the_ceiling_never_deletes_the_empty_account_record(
    db, _worker
) -> None:
    """S6: the visit's unreadable-mark ceiling lets a CARRY go, but it never authorises deleting the
    account's empty record when nothing could tell the account's jobs: nothing is deleted; when
    Redis
    is back the attempt coordinates it and concludes."""
    from tests.test_visit_busy_merge import _BrokenRedis

    tenant = await _tenant(db)
    visit, _ = await _portal_patient(db, tenant, VISIT, messages=3)
    account, _ = await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False)
    long_ago = datetime.now(UTC) - timedelta(seconds=va.UNREADABLE_CEILING_SECONDS + 60)
    await _row(db, tenant, unreadable_since=long_ago)

    broken = _ctx(_BrokenRedis(), job_try=va.MERGE_BUSY_RETRIES + 1)
    await tasks.merge_brain_message_visit(broken, str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert row.state == "waiting" and row.failed_attempts == 0
    # the public answer agrees (S7, M-23): never "carregando" while the worker will not join
    async with db() as session:
        answer = await queue.answer_merge_state(session, _BrokenRedis(), tenant.id, VISIT, ACCOUNT)
    assert answer.state == "waiting"
    async with db() as session:
        assert await session.get(Patient, account.id) is not None  # NOT deleted blind
        assert (await session.get(Patient, visit.id)).external_id == VISIT

    await tasks.merge_brain_message_visit(_ctx(_JoinRedis()), str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "adopted")
    async with db() as session:
        assert await session.get(Patient, account.id) is None


# --- S7 (A3, M-23): the public answer never says `merging` when the worker will park -----------


async def _adoption_state(db, redis) -> SimpleNamespace:
    """A visit that accepted by itself, an account with an EMPTY record: Rule A deletes it."""
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3)
    account, _ = await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False)
    return SimpleNamespace(db=db, tenant=tenant, redis=redis, account=account)


async def _case_quiet(db, qapi):
    return await _scenario(db, qapi), "joins"


def _worker_or_patient_case(code):
    on = {**WORKER_CASES, **PATIENT_CASES}[code][0]

    async def build(db, qapi):
        ctx = await _scenario(db, qapi)
        await on(ctx)
        return ctx, "parks"

    return build


async def _case_unreadable_before_the_ceiling(db, qapi):
    from tests.test_visit_busy_merge import _BrokenRedis

    ctx = await _scenario(db, qapi, redis=_BrokenRedis())
    return ctx, "parks"


async def _case_unreadable_after_the_ceiling(db, qapi):
    """A CARRY (the account has content): the ceiling lets it go - nothing is deleted blind."""
    from tests.test_visit_busy_merge import _BrokenRedis

    ctx = await _scenario(db, qapi, redis=_BrokenRedis())
    long_ago = datetime.now(UTC) - timedelta(seconds=va.UNREADABLE_CEILING_SECONDS + 60)
    await _row(db, ctx.tenant, unreadable_since=long_ago)
    return ctx, "joins"


async def _case_adoption_without_coordination(db, qapi):
    from tests.test_visit_busy_merge import _BrokenRedis

    ctx = await _adoption_state(db, _BrokenRedis())
    long_ago = datetime.now(UTC) - timedelta(seconds=va.UNREADABLE_CEILING_SECONDS + 60)
    await _row(
        db,
        ctx.tenant,
        unreadable_since=long_ago,
        browser_completed=True,
        browser_completed_at=long_ago,
    )
    return ctx, "parks"


async def _case_adoption_before_the_ceiling(db, qapi):
    from tests.test_visit_busy_merge import _BrokenRedis

    return await _adoption_state(db, _BrokenRedis()), "parks"


async def _case_account_busy(db, qapi):
    ctx = await _adoption_state(db, qapi.pool)
    await va.mark_busy(qapi.pool, ctx.tenant.id, ACCOUNT, "open-of-the-account")
    return ctx, "parks"


async def _case_account_paying(db, qapi):
    ctx = await _scenario(db, qapi)
    for patient, conversation in (
        (ctx.visit, ctx.conversation),
        (ctx.account, ctx.account_conversation),
    ):
        await _deposit(
            db,
            ctx.tenant,
            patient,
            conversation,
            expires_at=datetime.now(UTC) + timedelta(minutes=20),
        )
    await _row(db, ctx.tenant, browser_completed=True)  # forced: the patient blockers are off
    return ctx, "parks"


async def _case_a_simple_visit_before_the_browser(db, qapi):
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3, lgpd=False)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    return SimpleNamespace(db=db, tenant=tenant, redis=qapi.pool), "parks"


M23_CASES = {
    "quiet": _case_quiet,
    **{code: _worker_or_patient_case(code) for code in (*WORKER_CASES, *PATIENT_CASES)},
    "busy_unknown_before_the_ceiling": _case_unreadable_before_the_ceiling,
    "busy_unknown_after_the_ceiling_on_a_carry": _case_unreadable_after_the_ceiling,
    "adoption_without_the_accounts_coordination": _case_adoption_without_coordination,
    "adoption_with_the_mark_unreadable_before_the_ceiling": _case_adoption_before_the_ceiling,
    "account_busy": _case_account_busy,
    "account_paying": _case_account_paying,
    "awaiting_browser": _case_a_simple_visit_before_the_browser,
}


@pytest.mark.parametrize("case", sorted(M23_CASES))
async def test_m23_the_route_never_says_merging_when_the_worker_will_park(
    db, qapi, _worker, case
) -> None:
    """Invariant (route x worker): from the SAME state, if the job parks the row without joining the
    public answer is `waiting` (or `none` for a simple visit); if it joins it was `merging`.
    The two read the same blockers - a divergence is what held the Portal on "Carregando"."""
    ctx, expectation = await M23_CASES[case](db, qapi)
    async with db() as session:
        answer = (
            await queue.answer_merge_state(session, ctx.redis, ctx.tenant.id, VISIT, ACCOUNT)
        ).state

    await tasks.merge_brain_message_visit(
        _ctx(ctx.redis, job_try=va.MERGE_BUSY_RETRIES + 1), str(ctx.tenant.id), VISIT, ACCOUNT
    )
    row = await _the_row(db)
    parked = row.state == "waiting"
    assert parked == (expectation == "parks"), (case, row.state, row.wait_reason)
    if parked:
        assert answer in ("waiting", "none"), (case, answer, row.wait_reason)
    else:
        assert answer in ("merging", "none"), (case, answer)


async def test_m23_failing_rows_answer_waiting_and_an_account_changed_park_is_followed_by_a_join(
    db, qapi, _worker, monkeypatch
) -> None:
    from secretaria.workers.portal import merge as merge_job

    # `failing`: three real failures -> waiting, whatever else is quiet
    ctx = await _scenario(db, qapi)
    await _row(db, ctx.tenant, failed_attempts=queue.FAILURES_BEFORE_WAITING_ANSWER)
    async with db() as session:
        assert (
            await queue.answer_merge_state(session, qapi.pool, ctx.tenant.id, VISIT, ACCOUNT)
        ).state == "waiting"

    # `account_changed`: the record appeared under the job; the very next look is a join and the
    # route, on the state the job leaves, already says `merging` (it waits for nothing)
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, "visit-two", messages=3)
    real = merge_job._transaction
    created: list = []

    async def record_appears(*args, **kwargs):
        if not created:
            created.append(await _portal_patient(db, tenant, "account-two", messages=1, lgpd=False))
        return await real(*args, **kwargs)

    monkeypatch.setattr(merge_job, "_transaction", record_appears)
    redis = _JoinRedis()
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), "visit-two", "account-two")
    async with db() as session:
        row = await session.scalar(
            select(PortalVisitMerge).where(PortalVisitMerge.tenant_id == tenant.id)
        )
        assert (row.state, row.wait_reason) == ("waiting", "account_changed")
        answer = await queue.answer_merge_state(
            session, redis, tenant.id, "visit-two", "account-two"
        )
    assert answer.state == "merging"
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), "visit-two", "account-two")
    async with db() as session:
        row = await session.scalar(
            select(PortalVisitMerge).where(PortalVisitMerge.tenant_id == tenant.id)
        )
    assert row.state == "merged"


# --- S9 (H-19): a payment alive on BOTH sides, in ANY combination, makes the join wait ---------


async def _live_pix(ctx, patient, conversation):
    await _deposit(
        ctx.db,
        ctx.tenant,
        patient,
        conversation,
        expires_at=datetime.now(UTC) + timedelta(minutes=20),
    )


async def _live_hold(ctx, patient, conversation):
    await _hold(ctx.db, ctx.tenant, patient, conversation)


async def _live_adjustment(ctx, patient, conversation):
    await _pending_adjustment_on(
        SimpleNamespace(db=ctx.db, tenant=ctx.tenant, visit=patient, conversation=conversation)
    )


async def _live_payer_question(ctx, patient, conversation):
    await _put_recent_message(ctx.db, conversation)
    await _set(
        ctx.db,
        Conversation,
        conversation.id,
        flow_state=FlowState.AWAITING_PAYER_DATA,
        flow_step="payer_data:before:doc:0",
    )


async def _live_booking_step(ctx, patient, conversation):
    await _put_recent_message(ctx.db, conversation)
    await _set(
        ctx.db,
        Conversation,
        conversation.id,
        flow_state=FlowState.SERVICE_CATALOG,
        flow_step="awaiting_confirmation",
    )


async def _live_payment_wait_step(ctx, patient, conversation):
    """The Pix wait step with its charge gone (the step alone is what is alive)."""
    await _put_recent_message(ctx.db, conversation)
    await _set(ctx.db, Conversation, conversation.id, flow_state=FlowState.AWAITING_DEPOSIT)


LIVE_PAYMENTS = {
    "pix": _live_pix,
    "hold": _live_hold,
    "adjustment": _live_adjustment,
    "payer_question": _live_payer_question,
    "booking_step": _live_booking_step,
    "payment_wait_step": _live_payment_wait_step,
}
MODES = ("normal", "forced_by_the_browser", "past_the_24h_cap")


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("visit_kind", sorted(LIVE_PAYMENTS))
@pytest.mark.parametrize("account_kind", sorted(LIVE_PAYMENTS))
async def test_h19_a_payment_alive_on_both_sides_never_joins_in_any_mode(
    db, qapi, _worker, account_kind, visit_kind, mode
) -> None:
    """Matrix (account x visit x mode): both sides with a live payment of ANY kind - a Pix, a
    reservation, a service-change difference, a payer question, a live booking step, the Pix wait
    step - never join: nothing moves or is deleted, the worker parks the row, the public answer is
    `waiting` (the S7 route x worker invariant)."""
    ctx = await _scenario(db, qapi)
    await LIVE_PAYMENTS[visit_kind](ctx, ctx.visit, ctx.conversation)
    await LIVE_PAYMENTS[account_kind](ctx, ctx.account, ctx.account_conversation)
    fields = {}
    if mode == "forced_by_the_browser":
        fields = {"browser_completed": True}
    elif mode == "past_the_24h_cap":
        fields = {"requested_at": datetime.now(UTC) - timedelta(hours=25)}
    await _row(db, ctx.tenant, **fields)

    async with db() as session:
        answer = (
            await queue.answer_merge_state(session, qapi.pool, ctx.tenant.id, VISIT, ACCOUNT)
        ).state
    await tasks.merge_brain_message_visit(
        _ctx(qapi.pool, job_try=va.MERGE_BUSY_RETRIES + 1), str(ctx.tenant.id), VISIT, ACCOUNT
    )

    row = await _the_row(db)
    assert row.state == "waiting", (account_kind, visit_kind, mode, row.state)
    if mode != "normal":  # the patient's own blockers are off: this one is what holds it
        assert row.wait_reason == "account_paying", (account_kind, visit_kind, mode)
    assert answer == "waiting", (account_kind, visit_kind, mode, answer)
    async with db() as session:
        assert (await session.get(Patient, ctx.visit.id)).external_id == VISIT
        assert (await session.get(Patient, ctx.account.id)).external_id == ACCOUNT
        assert await session.get(Conversation, ctx.conversation.id) is not None
    assert await _count(db, Patient) == 2


@pytest.mark.parametrize("kind", sorted(LIVE_PAYMENTS))
async def test_h19_a_payment_alive_on_only_one_side_does_not_hold_a_forced_join(
    db, qapi, _worker, kind
) -> None:
    """The control of the matrix: with a live payment on ONE side only the join is not held by this
    rule (the visit's own, in forced mode, is carried; the account's is simply kept)."""
    ctx = await _scenario(db, qapi)
    await LIVE_PAYMENTS[kind](ctx, ctx.account, ctx.account_conversation)
    await _row(db, ctx.tenant, browser_completed=True)
    await tasks.merge_brain_message_visit(
        _ctx(qapi.pool, job_try=va.MERGE_BUSY_RETRIES + 1), str(ctx.tenant.id), VISIT, ACCOUNT
    )
    row = await _the_row(db)
    assert row.state == "merged", (kind, row.wait_reason)


_unused = (MERGE_URL, KEY, _body, _scenario, PixDeposit, PortalVisitMerge, uuid4, UTC, datetime)
