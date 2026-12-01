# ruff: noqa: F811 - `db`/`_worker` are pytest fixtures imported from test_visit_merge
"""TASK-107 S1: the durable queue of Portal visit -> account merges, adoption and the rules.

What this pins (brief S1 of TASK-107, owner decision 2026-12-01):

  * the request is a ROW (`portal_visit_merges`); `merge` upserts it, `merge-state` answers
    `none | waiting | merging | merged` from the row and ONE blockers function;
  * RULE A (adoption): an account with no record - or an EMPTY one - takes the visit's record
    over by changing only `patients.external_id`; nothing moves;
  * RULE B: an account with a record is joined only when the visit is quiet; forced mode ignores
    the patient blockers, never the worker ones (until a ceiling);
  * NOTHING is diverted before the commit; a failure backs off and leaves everything working.

The real-factory continuations (the Pix tap, the CPF answer, the payment promotion) live in
`tests/test_visit_merge_continuation.py`.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from arq import Retry
from sqlalchemy import func, select

from secretaria.models import (
    Appointment,
    ConsentEvent,
    Conversation,
    FlowState,
    HandoverState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    PixDeposit,
    PixDepositStatus,
    PortalVisitMerge,
)
from secretaria.models.booking_hold import BookingHold
from secretaria.models.deposit_adjustment import DepositAdjustment
from secretaria.models.pix_deposit import DEPOSIT_TIMING_AFTER, DEPOSIT_TIMING_BEFORE
from secretaria.services import visit_activity as va, visit_merge_queue as queue
from secretaria.workers import tasks
from secretaria.workers.portal.merge import sweep_portal_visit_merges
from tests.before_support import recorded_logs
from tests.test_visit_busy_merge import _BrokenRedis
from tests.test_visit_merge import (  # noqa: F401 - fixtures
    ACCOUNT,
    KEY,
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

MERGE_URL = "/internal/brain-message/visits/merge"
STATE_URL = "/internal/brain-message/visits/merge-state"


def _body(tenant, **extra) -> dict:
    return {
        "tenant_id": str(tenant.id),
        "visit_external_id": VISIT,
        "into_external_id": ACCOUNT,
        **extra,
    }


@pytest_asyncio.fixture
async def qapi(db):
    """The API with a pool that is also a real (fake) Redis: busy marks, push lock, jobs."""
    from secretaria.config import get_settings
    from secretaria.core.database import get_session

    get_settings.cache_clear()
    from secretaria.main import app

    async def _override_session():
        async with db() as session:
            yield session

    app.dependency_overrides[get_session] = _override_session
    pool = _JoinRedis()
    app.state.arq_pool = pool
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield SimpleNamespace(client=client, pool=pool, app=app)
    app.dependency_overrides.clear()


async def _state(qapi, tenant, **extra) -> str:
    response = await qapi.client.post(STATE_URL, json=_body(tenant, **extra), headers=KEY)
    assert response.status_code == 200, response.text
    return response.json()["state"]


async def _the_row(db) -> PortalVisitMerge:
    async with db() as session:
        return await session.scalar(select(PortalVisitMerge))


# --- the request: `merge` writes the row ----------------------------------------------------


async def test_merge_creates_a_waiting_row_and_repeating_it_is_idempotent(db, qapi) -> None:
    tenant = await _tenant(db)
    for _ in range(2):
        response = await qapi.client.post(
            MERGE_URL, json=_body(tenant, browser_completed=False), headers=KEY
        )
        assert response.status_code == 202 and response.json() == {"status": "queued"}
    row = await _the_row(db)
    assert await _count(db, PortalVisitMerge) == 1
    assert (row.state, row.outcome, row.failed_attempts) == ("waiting", None, 0)
    assert (row.visit_external_id, row.into_external_id) == (VISIT, ACCOUNT)
    assert row.browser_completed_at is None
    # an explicit request is never swallowed by the push lock: one job each
    assert [job[0] for job in qapi.pool.jobs] == ["merge_brain_message_visit"] * 2


async def test_browser_completed_is_stamped_once(db, qapi) -> None:
    tenant = await _tenant(db)
    await qapi.client.post(MERGE_URL, json=_body(tenant, browser_completed=False), headers=KEY)
    assert (await _the_row(db)).browser_completed_at is None
    await qapi.client.post(MERGE_URL, json=_body(tenant, browser_completed=True), headers=KEY)
    first = (await _the_row(db)).browser_completed_at
    assert first is not None
    await qapi.client.post(MERGE_URL, json=_body(tenant, browser_completed=True), headers=KEY)
    assert (await _the_row(db)).browser_completed_at == first


async def test_merge_never_demotes_a_merged_row_and_a_waiting_one_follows_the_new_account(
    db, qapi
) -> None:
    tenant = await _tenant(db)
    await qapi.client.post(MERGE_URL, json=_body(tenant, browser_completed=False), headers=KEY)
    other = {**_body(tenant, browser_completed=False), "into_external_id": "account-cccc"}
    await qapi.client.post(MERGE_URL, json=other, headers=KEY)
    assert (await _the_row(db)).into_external_id == "account-cccc"
    async with db() as session:
        row = await session.scalar(select(PortalVisitMerge))
        row.state, row.outcome = "merged", "adopted"
        await session.commit()
    await qapi.client.post(MERGE_URL, json=_body(tenant, browser_completed=False), headers=KEY)
    row = await _the_row(db)
    assert (row.state, row.outcome, row.into_external_id) == ("merged", "adopted", "account-cccc")


# --- S4 (H-08): the three bodies of the merge request ---------------------------------------------


async def test_a_legacy_body_without_browser_completed_reads_as_the_browser_already_switched(
    db, qapi
) -> None:
    """The old brain-api asks only AFTER `/pending/complete`, and never sends the key."""
    tenant = await _tenant(db)
    response = await qapi.client.post(MERGE_URL, json=_body(tenant), headers=KEY)
    assert response.status_code == 202
    assert (await _the_row(db)).browser_completed_at is not None


async def test_an_explicit_false_is_the_early_request_of_the_code_check(db, qapi) -> None:
    tenant = await _tenant(db)
    response = await qapi.client.post(
        MERGE_URL, json=_body(tenant, browser_completed=False), headers=KEY
    )
    assert response.status_code == 202
    assert (await _the_row(db)).browser_completed_at is None


async def test_an_explicit_true_is_stamped_and_a_later_early_request_does_not_clear_it(
    db, qapi
) -> None:
    tenant = await _tenant(db)
    await qapi.client.post(MERGE_URL, json=_body(tenant, browser_completed=True), headers=KEY)
    stamped = (await _the_row(db)).browser_completed_at
    assert stamped is not None
    await qapi.client.post(MERGE_URL, json=_body(tenant, browser_completed=False), headers=KEY)
    assert (await _the_row(db)).browser_completed_at == stamped


async def test_a_legacy_request_for_a_visit_with_a_payment_in_flight_joins_in_forced_mode(
    db, qapi, _worker
) -> None:
    """The point of H-08: the old brain-api's only request comes after the complete; the visit
    waiting behind the patient blockers would stay for 24 h. Legacy = forced = joined."""
    ctx = await _scenario(db, qapi)
    await _deposit_open_on(ctx)
    await qapi.client.post(MERGE_URL, json=_body(ctx.tenant, browser_completed=False), headers=KEY)
    await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).state == "waiting"  # the early request waits for the patient
    await qapi.client.post(MERGE_URL, json=_body(ctx.tenant), headers=KEY)  # legacy, post-complete
    await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(ctx.tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert row.browser_completed_at is not None
    assert (row.state, row.outcome) == ("merged", "carried")


@pytest.mark.parametrize("url", [MERGE_URL, STATE_URL])
async def test_a_visit_cannot_be_merged_into_itself(db, qapi, url) -> None:
    body = {**_body(await _tenant(db)), "into_external_id": VISIT}
    response = await qapi.client.post(url, json=body, headers=KEY)
    assert response.status_code == 422
    assert await _count(db, PortalVisitMerge) == 0


async def test_merge_state_needs_the_internal_key_and_rejects_unknown_fields(db, qapi) -> None:
    body = _body(await _tenant(db))
    assert (await qapi.client.post(STATE_URL, json=body)).status_code in (401, 403)
    extra = {**body, "browser_completed": True}
    assert (await qapi.client.post(STATE_URL, json=extra, headers=KEY)).status_code == 422


# --- merge-state ------------------------------------------------------------------------------


async def test_state_is_none_for_a_visit_that_never_accepted_the_terms_even_when_busy(
    db, qapi
) -> None:
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, lgpd=False)
    await va.mark_busy(qapi.pool, tenant.id, VISIT, "turn")
    assert await _state(qapi, tenant) == "none"
    assert (await _the_row(db)).state == "waiting"  # the row exists; nothing was joined
    assert qapi.pool.jobs == []


async def test_state_for_a_visit_without_a_record_is_merging_and_the_job_writes_absent(
    db, qapi, _worker
) -> None:
    """S4 (M-09): the ROUTE never publishes `merged/absent`; it nudges the job, which decides."""
    tenant = await _tenant(db)
    assert await _state(qapi, tenant) == "merging"
    row = await _the_row(db)
    assert (row.state, row.outcome) == ("waiting", None)
    assert [job[0] for job in qapi.pool.jobs] == ["merge_brain_message_visit"]
    await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "absent") and row.merged_at is not None
    assert await _state(qapi, tenant) == "merged"  # stays so


async def _put_recent_message(db, conversation, ago=timedelta(minutes=5)) -> None:
    async with db() as session:
        session.add(
            Message(
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="recent",
                created_at=datetime.now(UTC) - ago,
                updated_at=datetime.now(UTC) - ago,
            )
        )
        await session.commit()


async def _appointment(db, tenant, patient, conversation, **kw) -> Appointment:
    start = datetime.now(UTC) + timedelta(days=3)
    async with db() as session:
        appointment = Appointment(
            tenant_id=tenant.id,
            patient_id=patient.id,
            conversation_id=conversation.id,
            google_event_id="local-evt-1",
            appointment_type="Consulta",
            start_at=start,
            end_at=start + timedelta(minutes=30),
            created_at=datetime.now(UTC) - timedelta(minutes=2),
            **kw,
        )
        session.add(appointment)
        await session.commit()
        return appointment


async def _deposit(db, tenant, patient, conversation, **kw) -> PixDeposit:
    values = {
        "status": PixDepositStatus.AWAITING,
        "provider": "asaas",
        "provider_charge_id": f"pay_{uuid4().hex[:8]}",
        "deposit_timing": DEPOSIT_TIMING_BEFORE,
        "created_at": datetime.now(UTC) - timedelta(minutes=2),
    }
    values.update(kw)
    async with db() as session:
        deposit = PixDeposit(
            tenant_id=tenant.id,
            patient_id=patient.id,
            conversation_id=conversation.id,
            amount_cents=6000,
            percent_applied=30,
            **values,
        )
        session.add(deposit)
        await session.commit()
        return deposit


async def _hold(db, tenant, patient, conversation, *, phase="payment", minutes=20) -> BookingHold:
    start = datetime.now(UTC) + timedelta(days=3)
    async with db() as session:
        hold = BookingHold(
            tenant_id=tenant.id,
            patient_id=patient.id,
            conversation_id=conversation.id,
            start_at=start,
            end_at=start + timedelta(minutes=30),
            expires_at=datetime.now(UTC) + timedelta(minutes=minutes),
            phase=phase,
        )
        session.add(hold)
        await session.commit()
        return hold


async def _adjustment(db, tenant, deposit, appointment, status) -> DepositAdjustment:
    async with db() as session:
        adjustment = DepositAdjustment(
            tenant_id=tenant.id,
            deposit_id=deposit.id,
            appointment_id=appointment.id,
            kind="increase",
            status=status,
            old_service="Consulta",
            new_service="Retorno",
            diff_cents=1000,
        )
        session.add(adjustment)
        await session.commit()
        return adjustment


async def _set(db, model, row_id, **values) -> None:
    async with db() as session:
        row = await session.get(model, row_id)
        for key, value in values.items():
            setattr(row, key, value)
        await session.commit()


# Each blocker: how to make it true on a visit, how to make it go away, and the code it reports.
async def _busy_on(ctx) -> None:
    await va.mark_busy(ctx.redis, ctx.tenant.id, VISIT, "turn")


async def _busy_off(ctx) -> None:
    await va.clear_busy(ctx.redis, ctx.tenant.id, VISIT, "turn")


async def _paid_on(ctx) -> None:
    ctx.deposit = await _deposit(
        ctx.db,
        ctx.tenant,
        ctx.visit,
        ctx.conversation,
        status=PixDepositStatus.PAID,
        fulfillment_status="promoting",
        paid_at=datetime.now(UTC),
    )


async def _paid_off(ctx) -> None:
    await _set(
        ctx.db,
        PixDeposit,
        ctx.deposit.id,
        fulfillment_status="confirmed",
        paid_notice_sent_at=datetime.now(UTC),
    )


async def _paid_notice_on(ctx) -> None:
    await _deposit(
        ctx.db,
        ctx.tenant,
        ctx.visit,
        ctx.conversation,
        status=PixDepositStatus.PAID,
        fulfillment_status="confirmed",
        paid_at=datetime.now(UTC),
        deposit_timing=DEPOSIT_TIMING_AFTER,
    )


async def _paid_notice_off(ctx) -> None:
    async with ctx.db() as session:
        deposit = await session.scalar(select(PixDeposit))
        deposit.paid_notice_sent_at = datetime.now(UTC)
        await session.commit()


async def _restoring_on(ctx) -> None:
    deposit = await _deposit(ctx.db, ctx.tenant, ctx.visit, ctx.conversation)
    appointment = await _appointment(ctx.db, ctx.tenant, ctx.visit, ctx.conversation)
    ctx.adjustment = await _adjustment(ctx.db, ctx.tenant, deposit, appointment, "restoring")


async def _adjustment_off(ctx) -> None:
    await _set(ctx.db, DepositAdjustment, ctx.adjustment.id, status="applied")


async def _pending_adjustment_on(ctx) -> None:
    deposit = await _deposit(ctx.db, ctx.tenant, ctx.visit, ctx.conversation)
    ctx.deposit = deposit
    appointment = await _appointment(ctx.db, ctx.tenant, ctx.visit, ctx.conversation)
    ctx.adjustment = await _adjustment(ctx.db, ctx.tenant, deposit, appointment, "awaiting_choice")


async def _flow_on(ctx) -> None:
    await _put_recent_message(ctx.db, ctx.conversation)
    await _set(
        ctx.db,
        Conversation,
        ctx.conversation.id,
        flow_state=FlowState.SERVICE_CATALOG,
        flow_step="awaiting_confirmation",
    )


async def _flow_off(ctx) -> None:
    await _set(ctx.db, Conversation, ctx.conversation.id, flow_state=FlowState.MENU)


async def _human_on(ctx) -> None:
    await _set(ctx.db, Conversation, ctx.conversation.id, handover_state=HandoverState.HUMAN_ACTIVE)


async def _human_off(ctx) -> None:
    await _set(ctx.db, Conversation, ctx.conversation.id, handover_state=HandoverState.BOT_ACTIVE)


async def _deposit_open_on(ctx) -> None:
    ctx.deposit = await _deposit(
        ctx.db,
        ctx.tenant,
        ctx.visit,
        ctx.conversation,
        expires_at=datetime.now(UTC) + timedelta(minutes=20),
    )


async def _deposit_open_off(ctx) -> None:
    await _set(
        ctx.db,
        PixDeposit,
        ctx.deposit.id,
        status=PixDepositStatus.PAID,
        fulfillment_status="confirmed",
        paid_notice_sent_at=datetime.now(UTC),
    )


async def _hold_on(ctx) -> None:
    ctx.hold = await _hold(ctx.db, ctx.tenant, ctx.visit, ctx.conversation)


async def _hold_off(ctx) -> None:
    await _set(
        ctx.db, BookingHold, ctx.hold.id, expires_at=datetime.now(UTC) - timedelta(minutes=1)
    )


WORKER_CASES = {
    "busy": (_busy_on, _busy_off),
    "paid_unconfirmed": (_paid_on, _paid_off),
    "adjustment_restoring": (_restoring_on, _adjustment_off),
}
PATIENT_CASES = {
    "flow": (_flow_on, _flow_off),
    "human": (_human_on, _human_off),
    "deposit_open": (_deposit_open_on, _deposit_open_off),
    "hold_payment": (_hold_on, _hold_off),
    "adjustment_pending": (_pending_adjustment_on, _adjustment_off),
}


async def _scenario(db, qapi=None, *, redis=None) -> SimpleNamespace:
    """A clinic, a visit that accepted the terms and an account that has a record WITH content
    (it wrote, so adoption does not apply and Rule B does)."""
    tenant = await _tenant(db)
    visit, conversation = await _portal_patient(db, tenant, VISIT, messages=3)
    account, account_conversation = await _portal_patient(db, tenant, ACCOUNT, messages=5)
    return SimpleNamespace(
        db=db,
        tenant=tenant,
        visit=visit,
        conversation=conversation,
        account=account,
        account_conversation=account_conversation,
        redis=redis if redis is not None else (qapi.pool if qapi else _JoinRedis()),
    )


@pytest.mark.parametrize("code", list(WORKER_CASES) + list(PATIENT_CASES))
async def test_state_is_waiting_with_each_blocker_then_merging_when_it_is_gone(
    db, qapi, code
) -> None:
    on, off = {**WORKER_CASES, **PATIENT_CASES}[code]
    ctx = await _scenario(db, qapi)
    await on(ctx)

    assert await _state(qapi, ctx.tenant) == "waiting"
    assert (await _the_row(db)).wait_reason == code
    assert qapi.pool.jobs == []  # nothing is pushed while the visit is not quiet

    await off(ctx)
    assert await _state(qapi, ctx.tenant) == "merging"
    assert [job[0] for job in qapi.pool.jobs] == ["merge_brain_message_visit"]


async def test_state_is_waiting_with_a_confirmed_charge_whose_notice_is_still_to_go(
    db, qapi
) -> None:
    ctx = await _scenario(db, qapi)
    await _paid_notice_on(ctx)
    assert await _state(qapi, ctx.tenant) == "waiting"
    assert (await _the_row(db)).wait_reason == "paid_unconfirmed"
    await _paid_notice_off(ctx)
    assert await _state(qapi, ctx.tenant) == "merging"


async def test_state_waits_with_busy_unknown_when_redis_cannot_be_read(db, qapi) -> None:
    ctx = await _scenario(db, qapi)
    qapi.app.state.arq_pool = _BrokenRedis()
    assert await _state(qapi, ctx.tenant) == "waiting"
    row = await _the_row(db)
    assert (row.wait_reason, row.unreadable_since is not None) == ("busy_unknown", True)
    # past the ceiling an unreadable mark no longer holds anyone
    await _set(
        db,
        PortalVisitMerge,
        row.id,
        unreadable_since=datetime.now(UTC) - timedelta(seconds=va.UNREADABLE_CEILING_SECONDS + 5),
    )
    assert await _state(qapi, ctx.tenant) == "merging"


async def test_state_with_no_pool_cannot_read_the_mark_so_it_waits(db, qapi) -> None:
    ctx = await _scenario(db, qapi)
    qapi.app.state.arq_pool = None
    assert await _state(qapi, ctx.tenant) == "waiting"
    assert (await _the_row(db)).wait_reason == "busy_unknown"


async def test_a_reserva_of_the_code_phase_alone_does_not_block(db, qapi) -> None:
    ctx = await _scenario(db, qapi)
    await _hold(ctx.db, ctx.tenant, ctx.visit, ctx.conversation, phase="code")
    assert await _state(qapi, ctx.tenant) == "merging"


async def test_a_stale_step_older_than_the_reactivation_window_does_not_block(db, qapi) -> None:
    ctx = await _scenario(db, qapi)
    await _put_recent_message(db, ctx.conversation, ago=timedelta(hours=7))
    await _set(db, Conversation, ctx.conversation.id, flow_state=FlowState.SERVICE_CATALOG)
    assert await _state(qapi, ctx.tenant) == "merging"


@pytest.mark.parametrize(
    "state",
    [
        FlowState.IDLE,
        FlowState.MENU,
        FlowState.LLM,
        FlowState.AWAITING_EMAIL,
        FlowState.AWAITING_EMAIL_CODE,
        FlowState.AWAITING_NAME,
    ],
)
async def test_idle_menu_llm_and_identity_steps_are_not_a_flow(db, qapi, state) -> None:
    ctx = await _scenario(db, qapi)
    await _put_recent_message(db, ctx.conversation)
    await _set(db, Conversation, ctx.conversation.id, flow_state=state)
    assert await _state(qapi, ctx.tenant) == "merging"


@pytest.mark.parametrize(
    "state",
    [
        FlowState.AWAITING_DEPOSIT,
        FlowState.AWAITING_PAYER_DATA,
        FlowState.SERVICE_CATALOG,
        FlowState.MANAGE_BOOKING,
        FlowState.EDIT_BOOKING,
    ],
)
async def test_a_payment_or_a_question_in_flight_is_a_flow(db, qapi, state) -> None:
    ctx = await _scenario(db, qapi)
    await _put_recent_message(db, ctx.conversation)
    await _set(db, Conversation, ctx.conversation.id, flow_state=state)
    assert await _state(qapi, ctx.tenant) == "waiting"
    assert (await _the_row(db)).wait_reason == "flow"


async def test_state_merging_nudges_the_queue_once_in_a_burst_of_polls(db, qapi) -> None:
    ctx = await _scenario(db, qapi)
    assert await _state(qapi, ctx.tenant) == "merging"
    assert await _state(qapi, ctx.tenant) == "merging"
    assert await _state(qapi, ctx.tenant) == "merging"
    assert qapi.pool.jobs == [
        ("merge_brain_message_visit", (str(ctx.tenant.id), VISIT, ACCOUNT), {})
    ]


async def test_state_is_waiting_never_merging_after_three_real_failures(db, qapi) -> None:
    ctx = await _scenario(db, qapi)
    await _row(db, ctx.tenant, failed_attempts=2)
    assert await _state(qapi, ctx.tenant) == "merging"
    await _row(db, ctx.tenant, failed_attempts=3)
    assert await _state(qapi, ctx.tenant) == "waiting"
    assert (await _the_row(db)).wait_reason == "failing"


async def test_state_is_merged_after_the_job_ran(db, qapi, _worker) -> None:
    ctx = await _scenario(db, qapi)
    assert await _state(qapi, ctx.tenant) == "merging"
    await tasks.merge_brain_message_visit(_ctx(qapi.pool), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert await _state(qapi, ctx.tenant) == "merged"


async def test_state_route_is_cheap_and_logs_no_identifier(db, qapi) -> None:
    ctx = await _scenario(db, qapi)
    await _paid_on(ctx)
    with recorded_logs() as logs:
        await _state(qapi, ctx.tenant)
        await qapi.client.post(MERGE_URL, json=_body(ctx.tenant), headers=KEY)
    text = repr(logs)
    assert VISIT not in text and ACCOUNT not in text
    assert any(log["event"] == "brain_message_visit_merge_state" for log in logs)


async def test_the_job_logs_no_identifier(db, _worker) -> None:
    ctx = await _scenario(db)
    with recorded_logs() as logs:
        await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert VISIT not in repr(logs) and ACCOUNT not in repr(logs)


# --- Rule A: adoption ------------------------------------------------------------------------


async def _full_visit(db, tenant) -> SimpleNamespace:
    """A visit with a consultation, a Pix waiting, a reservation and a step mid-flow."""
    visit, conversation = await _portal_patient(db, tenant, VISIT, messages=3)
    await _set(
        db,
        Conversation,
        conversation.id,
        flow_state=FlowState.AWAITING_DEPOSIT,
        flow_selected_type="Consulta",
    )
    appointment = await _appointment(db, tenant, visit, conversation)
    deposit = await _deposit(
        db, tenant, visit, conversation, expires_at=datetime.now(UTC) + timedelta(minutes=20)
    )
    hold = await _hold(db, tenant, visit, conversation)
    return SimpleNamespace(
        visit=visit, conversation=conversation, appointment=appointment, deposit=deposit, hold=hold
    )


async def test_an_account_without_a_record_adopts_the_visit_and_nothing_moves(db, _worker) -> None:
    tenant = await _tenant(db)
    full = await _full_visit(db, tenant)
    async with db() as session:
        before = {
            "messages": sorted(str(m) for m in await session.scalars(select(Message.id))),
            "conv": (await session.get(Conversation, full.conversation.id)).flow_state,
        }
    redis = _JoinRedis()

    # not quiet for the PATIENT (a Pix wait): adoption does not care - nothing moves
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    async with db() as session:
        patient = await session.get(Patient, full.visit.id)
        assert patient.external_id == ACCOUNT  # the ONLY thing that changed
        assert await session.scalar(select(func.count()).select_from(Patient)) == 1
        conversation = await session.get(Conversation, full.conversation.id)
        assert conversation.patient_id == patient.id
        assert conversation.flow_state == before["conv"] == FlowState.AWAITING_DEPOSIT
        assert conversation.flow_selected_type == "Consulta"
        appointment = await session.get(Appointment, full.appointment.id)
        deposit = await session.get(PixDeposit, full.deposit.id)
        hold = await session.get(BookingHold, full.hold.id)
        assert (appointment.patient_id, appointment.conversation_id) == (
            patient.id,
            conversation.id,
        )
        assert (deposit.patient_id, deposit.conversation_id) == (patient.id, conversation.id)
        assert (hold.patient_id, hold.conversation_id) == (patient.id, conversation.id)
        assert (
            sorted(str(m) for m in await session.scalars(select(Message.id))) == before["messages"]
        )  # no greeting, no menu, nothing added or removed
        row = await session.scalar(select(PortalVisitMerge))
        assert (row.state, row.outcome, row.wait_reason) == ("merged", "adopted", None)
        audit = list(
            await session.scalars(
                select(ConsentEvent).where(ConsentEvent.kind == queue.ADOPTED_CONSENT_KIND)
            )
        )
        assert [event.wa_id for event in audit] == [ACCOUNT]
    # the cache is written AFTER the commit
    assert await va.merged_into(redis, tenant.id, VISIT) == ACCOUNT


async def test_adoption_is_idempotent_and_leaves_one_audit_row(db, _worker) -> None:
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3)
    for _ in range(2):
        await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)
    async with db() as session:
        audit = await session.scalar(
            select(func.count())
            .select_from(ConsentEvent)
            .where(ConsentEvent.kind == queue.ADOPTED_CONSENT_KIND)
        )
    assert audit == 1 and await _count(db, Patient) == 1


async def test_an_account_with_an_empty_record_is_replaced_by_the_visits(db, _worker) -> None:
    """Only the opening greeting was ever written there: the visit's record takes its place; the
    account's name/e-mail the visit lacks are copied first."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT, messages=3)
    account, account_conv = await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False)
    await _set(db, Patient, visit.id, name=None)
    await _set(db, Patient, account.id, name="Ana", email="ana@example.com")

    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    async with db() as session:
        patients = list(await session.scalars(select(Patient)))
        assert [(p.id, p.external_id) for p in patients] == [(visit.id, ACCOUNT)]
        assert (patients[0].name, patients[0].email) == ("Ana", "ana@example.com")
        assert await session.get(Conversation, account_conv.id) is None
        assert await session.get(Conversation, visit_conv.id) is not None
        assert await session.scalar(select(func.count()).select_from(Message)) == 3
    assert (await _the_row(db)).outcome == "adopted"


async def _content_inbound(db, account, conversation) -> None:
    async with db() as session:
        session.add(
            Message(
                conversation_id=conversation.id,
                direction=MessageDirection.INBOUND,
                sender=MessageSender.PATIENT,
                body="oi, sou eu",
            )
        )
        await session.commit()


async def _content_lgpd(db, account, conversation) -> None:
    await _set(db, Patient, account.id, lgpd_accepted_at=datetime.now(UTC))


async def _content_appointment(db, account, conversation) -> None:
    await _appointment(db, SimpleNamespace(id=account.tenant_id), account, conversation)


async def _content_human(db, account, conversation) -> None:
    await _set(db, Conversation, conversation.id, handover_state=HandoverState.HUMAN_ACTIVE)


async def _content_attachment(db, account, conversation) -> None:
    async with db() as session:
        session.add(
            Message(
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body="arquivo",
                attachment={"r2_object_key": "x", "filename": "a.pdf"},
            )
        )
        await session.commit()


async def _content_customer(db, account, conversation) -> None:
    from secretaria.models import PatientPaymentCustomer

    async with db() as session:
        session.add(
            PatientPaymentCustomer(
                tenant_id=account.tenant_id,
                patient_id=account.id,
                provider="asaas",
                provider_customer_id="cus_1",
            )
        )
        await session.commit()


@pytest.mark.parametrize(
    "content",
    [
        _content_inbound,
        _content_lgpd,
        _content_appointment,
        _content_human,
        _content_attachment,
        _content_customer,
    ],
)
async def test_an_account_record_with_content_is_never_adopted(db, _worker, content) -> None:
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3)
    account, account_conv = await _portal_patient(db, tenant, ACCOUNT, messages=1, lgpd=False)
    await content(db, account, account_conv)

    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    row = await _the_row(db)
    assert row.outcome != "adopted"  # Rule B: the visit was thrown away / carried instead
    async with db() as session:
        assert await session.get(Patient, account.id) is not None  # the account's record stays
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT)) is None


async def test_the_account_gaining_content_between_decision_and_update_loses_nothing(
    db, _worker, monkeypatch
) -> None:
    """The unique key refuses the swap: the transaction is undone, the row keeps waiting and
    the NEXT attempt follows Rule B."""
    tenant = await _tenant(db)
    visit, _ = await _portal_patient(db, tenant, VISIT, messages=3)
    real = queue.classify

    async def blind_classify(session, tenant_id, row, *, lock):
        plan = await real(session, tenant_id, row, lock=lock)
        if lock and plan.kind == queue.KIND_ADOPT:
            # the account got a record right after this read
            await _portal_patient(db, tenant, ACCOUNT, messages=4)
        return plan

    monkeypatch.setattr(queue, "classify", blind_classify)
    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    row = await _the_row(db)
    assert (row.state, row.wait_reason, row.failed_attempts) == (
        "waiting",
        queue.WAIT_ACCOUNT_CHANGED,
        0,
    )
    async with db() as session:
        assert (await session.get(Patient, visit.id)).external_id == VISIT
        assert await session.scalar(select(func.count()).select_from(Message)) == 3 + 4

    monkeypatch.setattr(queue, "classify", real)
    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "discarded")  # Rule B, nothing to carry


async def test_adoption_waits_for_a_worker_but_never_for_the_patient(db, _worker) -> None:
    tenant = await _tenant(db)
    full = await _full_visit(db, tenant)
    redis = _JoinRedis()
    await va.mark_busy(redis, tenant.id, VISIT, "turn")
    with pytest.raises(Retry):
        await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    async with db() as session:
        assert (await session.get(Patient, full.visit.id)).external_id == VISIT
    await va.clear_busy(redis, tenant.id, VISIT, "turn")
    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)
    async with db() as session:
        assert (await session.get(Patient, full.visit.id)).external_id == ACCOUNT


# --- Rule B: the visit must be quiet ---------------------------------------------------------


@pytest.mark.parametrize("code", list(PATIENT_CASES))
async def test_rule_b_does_not_merge_while_the_patient_is_in_the_middle_of_something(
    db, _worker, code
) -> None:
    on, off = PATIENT_CASES[code]
    ctx = await _scenario(db)
    appointment = await _appointment(db, ctx.tenant, ctx.visit, ctx.conversation)
    await on(ctx)
    redis = _JoinRedis()

    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)

    row = await _the_row(db)
    assert (row.state, row.wait_reason) == ("waiting", code)
    async with db() as session:
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT)) is not None
        assert (await session.get(Appointment, appointment.id)).patient_id == ctx.visit.id
        assert await session.scalar(select(func.count()).select_from(Message)) == 3 + 5 + (
            1 if code == "flow" else 0
        )
    assert await va.merged_into(redis, ctx.tenant.id, VISIT) is None  # nothing diverted

    await off(ctx)
    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "carried")
    async with db() as session:
        moved = await session.get(Appointment, appointment.id)
        assert moved.patient_id == ctx.account.id  # carried with everything (TASK-103)
        assert moved.conversation_id == ctx.account_conversation.id
    assert await va.merged_into(redis, ctx.tenant.id, VISIT) == ACCOUNT


async def test_rule_b_with_a_quiet_visit_merges_at_once_and_the_account_gets_its_menu(
    db, _worker
) -> None:
    ctx = await _scenario(db)
    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.outcome, row.wait_reason) == ("merged", "discarded", None)
    async with db() as session:
        rows = list(
            await session.scalars(
                select(Message).where(Message.conversation_id == ctx.account_conversation.id)
            )
        )
    assert len(rows) == 6 and rows[-1].interactive is not None  # the menu, no greeting


# --- forced mode -----------------------------------------------------------------------------


@pytest.mark.parametrize("code", list(PATIENT_CASES))
async def test_forced_by_the_browser_ignores_the_patient_blockers(db, _worker, code) -> None:
    on, _ = PATIENT_CASES[code]
    ctx = await _scenario(db)
    appointment = await _appointment(db, ctx.tenant, ctx.visit, ctx.conversation)
    await on(ctx)
    await _row(db, ctx.tenant, browser_completed=True)

    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)

    assert (await _the_row(db)).state == "merged"
    async with db() as session:
        assert (await session.get(Appointment, appointment.id)).patient_id == ctx.account.id


@pytest.mark.parametrize("code", ["paid_unconfirmed", "adjustment_restoring"])
async def test_forced_merge_still_waits_for_a_database_worker_until_the_ceiling(
    db, _worker, code
) -> None:
    on, off = WORKER_CASES[code]
    ctx = await _scenario(db)
    await on(ctx)
    await _row(db, ctx.tenant, browser_completed=True)

    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).wait_reason == code  # just switched: still held

    await _row(
        db,
        ctx.tenant,
        browser_completed_at=datetime.now(UTC)
        - timedelta(seconds=queue.FORCED_WORKER_CEILING_SECONDS + 5),
    )
    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).state == "merged"


async def test_a_request_older_than_24_hours_is_forced_too(db, _worker) -> None:
    ctx = await _scenario(db)
    await _human_on(ctx)
    await _row(db, ctx.tenant, requested_at=datetime.now(UTC) - timedelta(hours=23))
    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).wait_reason == "human"

    await _row(
        db, ctx.tenant, requested_at=datetime.now(UTC) - queue.FORCED_AFTER - timedelta(seconds=10)
    )
    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).state == "merged"


async def test_the_24_hour_cap_also_holds_a_worker_for_the_ceiling_counted_from_the_cap(
    db, _worker
) -> None:
    ctx = await _scenario(db)
    await _paid_on(ctx)
    await _row(
        db, ctx.tenant, requested_at=datetime.now(UTC) - queue.FORCED_AFTER - timedelta(seconds=10)
    )
    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).wait_reason == "paid_unconfirmed"
    await _row(
        db,
        ctx.tenant,
        requested_at=datetime.now(UTC)
        - queue.FORCED_AFTER
        - timedelta(seconds=queue.FORCED_WORKER_CEILING_SECONDS + 10),
    )
    await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).state == "merged"


# --- nothing is diverted before the commit ----------------------------------------------------


async def test_a_visit_message_that_meets_the_starting_mark_retries_and_writes_nothing(
    db, _worker, monkeypatch
) -> None:
    from secretaria.workers.portal import inbound

    ctx = await _scenario(db)
    redis = _JoinRedis()
    await va.mark_merge_starting(redis, ctx.tenant.id, VISIT)
    persisted: list = []

    async def _persist(**kwargs):
        persisted.append(kwargs)

    async def _admit(*a, **k):
        return True

    monkeypatch.setattr(inbound, "_persist_brain_message_inbound", _persist)
    monkeypatch.setattr(inbound, "_admit_portal_message", _admit)
    with pytest.raises(Retry):
        await tasks.process_brain_message_inbound({"redis": redis}, str(ctx.tenant.id), VISIT, "oi")
    assert persisted == []
    assert await va.read_busy(redis, ctx.tenant.id, VISIT) is not True  # it let go of its own mark

    # the merge committed: the same message now goes to the ACCOUNT
    await va.clear_merge_starting(redis, ctx.tenant.id, VISIT)
    await va.mark_merged(redis, ctx.tenant.id, VISIT, ACCOUNT)
    await tasks.process_brain_message_inbound({"redis": redis}, str(ctx.tenant.id), VISIT, "oi")
    assert [call["external_id"] for call in persisted] == [ACCOUNT]


@pytest.mark.parametrize("job", ["open", "enter"])
async def test_open_and_enter_of_a_visit_step_back_while_the_merge_starts(db, _worker, job) -> None:
    ctx = await _scenario(db)
    redis = _JoinRedis()
    await va.mark_merge_starting(redis, ctx.tenant.id, VISIT)
    run = getattr(tasks, f"process_brain_message_{job}")
    with pytest.raises(Retry):
        await run({"redis": redis}, str(ctx.tenant.id), VISIT)
    assert await va.read_busy(redis, ctx.tenant.id, VISIT) is not True


async def test_the_merged_cache_does_not_exist_while_waiting_nor_after_a_failure(
    db, _worker, monkeypatch
) -> None:
    ctx = await _scenario(db)
    appointment = await _appointment(db, ctx.tenant, ctx.visit, ctx.conversation)
    redis = _JoinRedis()

    await _human_on(ctx)  # waiting (a patient blocker)
    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert await va.merged_into(redis, ctx.tenant.id, VISIT) is None
    await _human_off(ctx)

    real = queue.discard_visit

    async def boom(*a, **k):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(queue, "discard_visit", boom)
    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert await va.merged_into(redis, ctx.tenant.id, VISIT) is None  # a failure leaves no mark
    assert not await va.merge_starting(redis, ctx.tenant.id, VISIT)
    async with db() as session:
        assert (await session.get(Appointment, appointment.id)).patient_id == ctx.visit.id
    monkeypatch.setattr(queue, "discard_visit", real)


async def test_a_join_that_fails_again_and_again_diverts_nothing_then_succeeds(
    db, qapi, _worker, monkeypatch
) -> None:
    ctx = await _scenario(db, qapi)
    redis = qapi.pool
    real = queue.discard_visit
    failing = {"on": True}

    async def flaky(*a, **k):
        if failing["on"]:
            raise RuntimeError("synthetic")
        return await real(*a, **k)

    monkeypatch.setattr(queue, "discard_visit", flaky)
    for expected in (1, 2, 3, 4):
        await _row(db, ctx.tenant, next_attempt_at=None)  # the back-off passed
        await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)
        row = await _the_row(db)
        assert (row.state, row.failed_attempts) == ("waiting", expected)
        assert row.next_attempt_at is not None
        assert await va.merged_into(redis, ctx.tenant.id, VISIT) is None
    # the visit keeps working: its own jobs are not diverted, and the Portal is told to wait
    assert await _state(qapi, ctx.tenant) == "waiting"
    async with db() as session:
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT))

    failing["on"] = False
    await _row(db, ctx.tenant, next_attempt_at=None)
    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)
    row = await _the_row(db)
    assert (row.state, row.failed_attempts) == ("merged", 0)


async def test_a_failure_logs_the_error_type_and_no_identifier(db, _worker, monkeypatch) -> None:
    ctx = await _scenario(db)

    async def boom(*a, **k):
        raise RuntimeError("secret detail " + VISIT)

    monkeypatch.setattr(queue, "discard_visit", boom)
    with recorded_logs() as logs:
        await tasks.merge_brain_message_visit(_ctx(), str(ctx.tenant.id), VISIT, ACCOUNT)
    (failed,) = [log for log in logs if log["event"] == "brain_message_merge_failed"]
    assert failed["log_level"] == "error" and failed["error"] == "RuntimeError"
    assert VISIT not in repr(logs) and ACCOUNT not in repr(logs)


def test_the_back_off_is_15s_60s_5min_then_every_15_min() -> None:
    assert [queue.backoff_seconds(n) for n in (1, 2, 3, 4, 5, 20)] == [15, 60, 300, 900, 900, 900]


# --- the visit's jobs after (or during) the join ---------------------------------------------


async def _joined(db, tenant, *, outcome="discarded") -> None:
    await _row(db, tenant, state="merged", outcome=outcome, merged_at=datetime.now(UTC))


async def test_a_message_for_a_joined_visit_with_no_record_is_the_accounts_not_a_new_visit(
    db, _worker, monkeypatch
) -> None:
    """No Redis mark (expired, Redis down): the ROW decides. Nothing is recreated under V."""
    from secretaria.workers.portal import inbound

    tenant = await _tenant(db)
    account, _ = await _portal_patient(db, tenant, ACCOUNT, messages=3)
    await _joined(db, tenant)
    seen: list[tuple] = []

    async def _route(session, *, patient, patient_ref, **kwargs):
        seen.append((patient_ref, patient.id))
        return None

    async def _admit(*a, **k):
        return True

    monkeypatch.setattr(inbound, "_route_inbound_turn", _route)
    monkeypatch.setattr(inbound, "_admit_portal_message", _admit)
    await tasks.process_brain_message_inbound(
        {"redis": _JoinRedis()}, str(tenant.id), VISIT, "ainda aí?"
    )

    assert seen == [(ACCOUNT, account.id)]
    async with db() as session:
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT)) is None
    assert await _count(db, Patient) == 1


async def test_open_and_enter_of_a_joined_visit_with_no_record_do_nothing(db, _worker) -> None:
    tenant = await _tenant(db)
    await _joined(db, tenant)
    for run in (tasks.process_brain_message_open, tasks.process_brain_message_enter):
        await run({"redis": _JoinRedis()}, str(tenant.id), VISIT)
    assert await _count(db, Patient) == 0
    assert await _count(db, Conversation) == 0
    assert await _count(db, Message) == 0


async def test_a_foreign_key_failure_in_the_middle_is_a_retry_not_a_lost_message(
    db, _worker, monkeypatch
) -> None:
    from sqlalchemy.exc import IntegrityError

    from secretaria.workers.portal import inbound

    tenant = await _tenant(db)

    class _FkViolation(Exception):
        sqlstate = "23503"

        def __str__(self) -> str:
            return (
                'insert or update violates foreign key constraint "messages_conversation_id_fkey"'
            )

    async def _route(session, **kwargs):
        raise IntegrityError("INSERT", {}, _FkViolation())

    async def _admit(*a, **k):
        return True

    monkeypatch.setattr(inbound, "_route_inbound_turn", _route)
    monkeypatch.setattr(inbound, "_admit_portal_message", _admit)
    with pytest.raises(Retry):
        await tasks.process_brain_message_inbound(
            {"redis": _JoinRedis()}, str(tenant.id), VISIT, "oi"
        )


async def test_a_unique_violation_is_still_a_quiet_duplicate(db, _worker, monkeypatch) -> None:
    from sqlalchemy.exc import IntegrityError

    from secretaria.workers.portal import inbound

    tenant = await _tenant(db)

    async def _route(session, **kwargs):
        raise IntegrityError("INSERT", {}, Exception("UNIQUE constraint failed: patients"))

    async def _admit(*a, **k):
        return True

    monkeypatch.setattr(inbound, "_route_inbound_turn", _route)
    monkeypatch.setattr(inbound, "_admit_portal_message", _admit)
    await tasks.process_brain_message_inbound(
        {"redis": _JoinRedis()}, str(tenant.id), VISIT, "oi"
    )  # no Retry, no error


async def test_an_attachment_for_a_visit_joined_by_rule_b_is_not_handed_over_with_a_foreign_prefix(
    db, _worker, monkeypatch
) -> None:
    """TASK-107 S2 (M01), was the S1 `xfail`: a file that arrives (through the visit's own job,
    the Redis mark path) for a visit joined by RULE B is filed under the ACCOUNT's prefix. The
    full scenarios - the clinic cleanup, a storage that cannot copy - are in
    test_visit_merge_forced.py."""
    from secretaria.services import media_storage
    from secretaria.workers.portal import inbound

    ctx = await _scenario(db)
    redis = _JoinRedis()
    await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).outcome == "discarded"
    seen: list[dict | None] = []

    async def _route(session, *, attachment=None, **kwargs):
        seen.append(attachment)
        return None

    async def _copy(source, target):
        return None

    async def _forget(key):
        return None

    monkeypatch.setattr(inbound, "_route_inbound_turn", _route)
    monkeypatch.setattr(media_storage, "copy_object", _copy)
    monkeypatch.setattr(media_storage, "delete_object", _forget)
    visit_prefix = media_storage.object_key_prefix(ctx.tenant.id, ctx.visit.id)
    account_prefix = media_storage.object_key_prefix(ctx.tenant.id, ctx.account.id)
    attachment = {"r2_object_key": f"{visit_prefix}file.pdf", "filename": "file.pdf"}
    await tasks.process_brain_message_inbound(
        {"redis": redis}, str(ctx.tenant.id), VISIT, None, attachment=attachment
    )
    (filed,) = seen
    assert filed is not None
    assert filed["r2_object_key"].startswith(account_prefix)
    assert not filed["r2_object_key"].startswith(visit_prefix)


# --- a "simple" visit (never accepted the terms) ----------------------------------------------


async def test_a_simple_visit_waits_for_the_browser_and_nothing_is_deleted(db, _worker) -> None:
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3, lgpd=False)
    await _portal_patient(db, tenant, ACCOUNT, messages=5)
    redis = _JoinRedis()

    await tasks.merge_brain_message_visit(_ctx(redis), str(tenant.id), VISIT, ACCOUNT)

    row = await _the_row(db)
    assert (row.state, row.wait_reason) == ("waiting", "awaiting_browser")
    assert await _count(db, Patient) == 2 and await _count(db, Message) == 8
    assert await va.merged_into(redis, tenant.id, VISIT) is None


async def test_a_simple_visit_is_discarded_once_the_browser_switched_as_it_always_was(
    db, _worker
) -> None:
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3, lgpd=False)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await _row(db, tenant, browser_completed=True)

    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    row = await _the_row(db)
    assert (row.state, row.outcome) == ("merged", "discarded")
    async with db() as session:
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT)) is None
        count = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.conversation_id == account_conv.id)
        )
    assert count == 6  # the account's history + its menu, exactly like before TASK-107


async def test_a_simple_visit_is_never_adopted_even_when_the_account_has_no_record(
    db, _worker, monkeypatch
) -> None:
    from tests._patching import workers_ns

    tenant = await _tenant(db)
    visit, _ = await _portal_patient(db, tenant, VISIT, messages=3, lgpd=False)
    await _row(db, tenant, browser_completed=True)
    opened: list = []

    async def _open(ctx, tenant_id, external_id, patient_name=None):
        opened.append(external_id)
        await _portal_patient(db, tenant, external_id, messages=1)

    monkeypatch.setattr(workers_ns, "process_brain_message_open", _open)
    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)
    assert (await _the_row(db)).outcome == "discarded"
    async with db() as session:
        assert await session.get(Patient, visit.id) is None
    assert opened == [ACCOUNT]


# --- the sweep --------------------------------------------------------------------------------


@pytest.fixture
def _sweep_db(monkeypatch, db):
    import secretaria.workers.portal.merge as merge_job

    monkeypatch.setattr(merge_job, "async_session_factory", db)
    return merge_job


async def test_the_sweep_pushes_waiting_rows_whose_backoff_passed_not_twice_in_a_burst(
    db, _sweep_db
) -> None:
    tenant = await _tenant(db)
    pool = _JoinRedis()
    await _row(db, tenant)
    await _row(
        db, tenant, visit="visit-late", next_attempt_at=datetime.now(UTC) + timedelta(hours=1)
    )
    await _row(db, tenant, visit="visit-done", state="merged")

    await sweep_portal_visit_merges({"redis": pool})
    await sweep_portal_visit_merges({"redis": pool})  # inside the push-lock window

    assert pool.jobs == [("merge_brain_message_visit", (str(tenant.id), VISIT, ACCOUNT), {})]


async def test_the_sweep_finishes_the_follow_up_of_a_merged_row_that_owes_it(db, _sweep_db) -> None:
    tenant = await _tenant(db)
    pool = _JoinRedis()
    await _row(
        db,
        tenant,
        state="merged",
        outcome="discarded",
        after_state="pending",
        updated_at=datetime.now(UTC) - timedelta(minutes=2),
    )
    await sweep_portal_visit_merges({"redis": pool})
    assert len(pool.jobs) == 1


async def test_the_sweep_rotates_least_recently_evaluated_first(db, _sweep_db) -> None:
    tenant = await _tenant(db)
    pool = _JoinRedis()
    batch = _sweep_db.SWEEP_BATCH
    for index in range(batch + 5):
        await _row(
            db,
            tenant,
            visit=f"v-{index:03d}",
            updated_at=datetime.now(UTC) - timedelta(minutes=60 - index // 2),
        )
    await sweep_portal_visit_merges({"redis": pool})
    assert len(pool.jobs) == batch
    pushed = [job[1][1] for job in pool.jobs]
    assert "v-000" in pushed and f"v-{batch + 4:03d}" not in pushed


async def test_the_sweep_without_a_pool_does_nothing(db) -> None:
    await sweep_portal_visit_merges({"redis": None})


# --- H04: the "visit busy" mark ---------------------------------------------------------------


async def test_a_hooks_job_that_waited_in_the_queue_still_holds_the_visit_while_it_runs(
    db, _worker, monkeypatch
) -> None:
    from secretaria.plugins import post_booking

    ctx = await _scenario(db)
    redis = _JoinRedis()
    await post_booking.enqueue_post_booking_hooks(
        redis, ctx.tenant.id, uuid4(), "flow", portal_ref=VISIT
    )
    ((name, args, kwargs),) = redis.jobs
    # the job sat in the queue past the mark's life: the mark lapsed
    await redis.zadd(va.busy_key(ctx.tenant.id, VISIT), {kwargs["busy_member"]: 1.0})
    assert await va.read_busy(redis, ctx.tenant.id, VISIT) is not True
    seen: list[bool] = []

    async def _hooks(ctx_, tenant_id, appointment_id, source="agent"):
        seen.append(await va.read_busy(redis, ctx.tenant.id, VISIT) is True)
        # ... and a merge that fires now waits
        with pytest.raises(Retry):
            await tasks.merge_brain_message_visit(_ctx(redis), str(ctx.tenant.id), VISIT, ACCOUNT)

    monkeypatch.setattr(post_booking, "_run_post_booking_hooks", _hooks)
    await post_booking.run_post_booking_hooks({"redis": redis}, *args, **kwargs)

    assert seen == [True]
    assert await va.read_busy(redis, ctx.tenant.id, VISIT) is not True  # released at the end


async def test_the_payment_promotion_marks_a_portal_visit_busy_for_its_hooks_job(db) -> None:
    from secretaria.services.payments import fulfillment

    tenant = await _tenant(db)
    visit, conversation = await _portal_patient(db, tenant, VISIT)
    appointment = await _appointment(db, tenant, visit, conversation)
    redis = _JoinRedis()
    async with db() as session:
        tenant_row = await session.get(type(tenant), tenant.id)
        await fulfillment._enqueue_hooks(session, redis, tenant_row, appointment)
    ((name, _args, kwargs),) = redis.jobs
    assert name == "run_post_booking_hooks" and kwargs["portal_ref"] == VISIT
    assert await va.read_busy(redis, tenant.id, VISIT) is True


async def test_the_payment_promotion_of_a_whatsapp_patient_marks_nothing(db) -> None:
    from secretaria.services.payments import fulfillment

    tenant = await _tenant(db)
    visit, conversation = await _portal_patient(db, tenant, "5511900000000", channel="whatsapp")
    appointment = await _appointment(db, tenant, visit, conversation)
    redis = _JoinRedis()
    async with db() as session:
        tenant_row = await session.get(type(tenant), tenant.id)
        await fulfillment._enqueue_hooks(session, redis, tenant_row, appointment)
    ((_, _args, kwargs),) = redis.jobs
    assert kwargs == {}
    assert await redis.keys("*") == []


# --- the migration ----------------------------------------------------------------------------


@pytest.fixture
def _logging_untouched():
    """alembic's `env.py` runs `logging.config.fileConfig`, which DISABLES every logger that
    already exists (arq's included) for the rest of the session: later tests that read those loggers
    (`test_arq_log_secret_redaction.py`) failed when this file ran first. Put the state back."""
    import logging

    manager = logging.root.manager
    state = {name: getattr(lg, "disabled", False) for name, lg in manager.loggerDict.items()}
    root = (list(logging.root.handlers), logging.root.level)
    yield
    for name, lg in manager.loggerDict.items():
        if hasattr(lg, "disabled"):
            lg.disabled = state.get(name, False)
    logging.root.handlers[:] = root[0]
    logging.root.setLevel(root[1])


def test_the_migration_only_adds_the_table(_logging_untouched) -> None:
    import contextlib
    import io
    import pathlib

    from alembic import command
    from alembic.config import Config

    repo = pathlib.Path(__file__).resolve().parent.parent
    config = Config(str(repo / "alembic.ini"))
    config.set_main_option("script_location", str(repo / "migrations"))
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        command.upgrade(config, "b7e2d4f6a8c1:d3a7e1c5b9f2", sql=True)
    sql = out.getvalue().upper()
    assert "CREATE TABLE PORTAL_VISIT_MERGES" in sql
    assert "CREATE TABLE PORTAL_ORPHANED_MEDIA" in sql  # S4 (A9): the same revision
    assert "UQ_PORTAL_VISIT_MERGES_VISIT" in sql and "IX_PORTAL_VISIT_MERGES_SWEEP" in sql
    assert "ALTER TABLE" not in sql and "DROP " not in sql  # additive: no existing table touched
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        command.downgrade(config, "d3a7e1c5b9f2:b7e2d4f6a8c1", sql=True)
    assert "DROP TABLE PORTAL_VISIT_MERGES" in out.getvalue().upper()
    assert "DROP TABLE PORTAL_ORPHANED_MEDIA" in out.getvalue().upper()


def test_the_row_holds_no_personal_data() -> None:
    columns = {c.name for c in PortalVisitMerge.__table__.columns}
    assert columns == {
        "id",
        "tenant_id",
        "visit_external_id",
        "into_external_id",
        "state",
        "outcome",
        "wait_reason",
        "browser_completed_at",
        "unreadable_since",
        "failed_attempts",
        "next_attempt_at",
        "requested_at",
        "updated_at",
        "merged_at",
        "after_state",
        "after_claimed_at",
    }
