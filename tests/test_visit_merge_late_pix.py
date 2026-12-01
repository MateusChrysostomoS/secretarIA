# ruff: noqa: F811 - `db`/`env` are pytest fixtures imported from test_before_fulfillment
"""TASK-103 N3: a visit whose only charge had EXPIRED merges into an account, then the money
arrives anyway.

The provider still accepts a Pix after its due date and the event core takes the deposit from
EXPIRED to PAID (`event_processor._claim_paid`); the promotion then creates the consultation
from the deposit's own patient and booking snapshot. Before this fix the merge left an expired
charge behind with the visit: its patient deleted (ON DELETE SET NULL in Postgres), its snapshot
naming the deleted conversation - the promotion could not attach the consultation to anyone
and the patient was never told. Owner, 2026-11-30: every charge of the visit, whatever its
status, follows the merge into the account (an expired one alone still carries nothing else).
"""

import asyncio
import os
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from secretaria.models import Appointment, Conversation, Patient, PaymentAttentionItem, PixDeposit
from secretaria.models.pix_deposit import FULFILLMENT_PROMOTING, PixDepositStatus
from secretaria.services import visit_merge
from secretaria.services.payments import booking_charge
from secretaria.services.visit_merge import discard_visit
from tests.before_support import SLOT_END, SLOT_START, make_world
from tests.test_before_fulfillment import (  # noqa: F401 - fixtures
    QUOTE,
    _fulfill,
    db,
    env,
)
from tests.test_before_postgres_concurrency import maker  # noqa: F401 - fixture

ACCOUNT = "account-late-pix"
PG_URL = os.environ.get("PAYMENTS_TEST_PG_URL")


async def _account(db, tenant_id) -> tuple[Patient, Conversation]:
    async with db() as session:
        account = Patient(
            tenant_id=tenant_id,
            channel="brain_message",
            external_id=ACCOUNT,
            wa_id=None,
            name="Maria",
            lgpd_accepted_at=datetime.now(UTC) - timedelta(days=30),
        )
        session.add(account)
        await session.flush()
        conversation = Conversation(tenant_id=tenant_id, patient_id=account.id)
        session.add(conversation)
        await session.commit()
        return account, conversation


async def _expired_charge(db, world):
    """A real `before` charge whose Pix window ended unpaid: what the expiry leaves behind
    (`jobs` + `deposit_wait.on_before_charge_expired`): EXPIRED, resolved, the hold released
    and the conversation link cleared - only the booking snapshot still names it."""
    started = await booking_charge.begin_payment(
        tenant_id=world.tenant_id,
        conversation_id=world.conversation.id,
        patient_id=world.patient.id,
        quote=QUOTE,
        professional_id=None,
        appointment_type="Consulta",
        insurance=None,
        attendee_name=None,
        start_at=SLOT_START,
        end_at=SLOT_END,
    )
    async with db() as session:
        deposit = await session.get(PixDeposit, started.deposit_id)
        await booking_charge.release_hold_of_charge(session, deposit)
        deposit.status = PixDepositStatus.EXPIRED
        deposit.resolved_at = datetime.now(UTC) - timedelta(minutes=5)
        deposit.expired_notice_sent_at = deposit.resolved_at
        deposit.conversation_id = None
        await session.commit()
    return started.deposit_id


async def _pay_late(db, deposit_id) -> None:
    """What `_claim_paid` (EXPIRED -> PAID) and `_on_paid` leave for the promotion."""
    async with db() as session:
        deposit = await session.get(PixDeposit, deposit_id)
        deposit.status = PixDepositStatus.PAID
        deposit.paid_at = datetime.now(UTC) - timedelta(seconds=5)
        deposit.paid_amount_cents = deposit.amount_cents
        deposit.fulfillment_status = FULFILLMENT_PROMOTING
        deposit.last_payment_check_at = datetime.now(UTC)
        await session.commit()


@pytest.mark.parametrize("slot_taken", [False, True])
async def test_a_late_pix_of_a_merged_visit_lands_in_the_account(db, env, slot_taken) -> None:
    async with db() as session:
        world = await make_world(session, channel="brain_message")
    account, account_conv = await _account(db, world.tenant_id)
    deposit_id = await _expired_charge(db, world)

    async with db() as session:
        result = await discard_visit(
            session, world.tenant_id, world.patient.external_id, into_external_id=ACCOUNT
        )
        await session.commit()
    assert result.status == "discarded"
    assert result.carried_appointments == 0  # an expired charge is not a booking

    async with db() as session:
        deposit = await session.get(PixDeposit, deposit_id)
    assert deposit.patient_id == account.id
    # The promotion reads the conversation from the snapshot: it must name a live one.
    assert deposit.booking_snapshot["conversation_id"] == str(account_conv.id)

    await _pay_late(db, deposit_id)
    if slot_taken:
        env.calendar.events = [{"id": "someone-else"}]
    outcome = await _fulfill(db, deposit_id)

    async with db() as session:
        appointments = list(await session.scalars(select(Appointment)))
        items = list(await session.scalars(select(PaymentAttentionItem)))
    # Delivered at all means the deposit's patient exists: the account (the visit is gone).
    assert len(env.notices) == 1
    if slot_taken:
        assert outcome == "slot_taken"
        assert appointments == []
        assert [(item.reason, item.patient_id) for item in items] == [
            ("late_slot_taken", account.id)
        ]
    else:
        assert outcome == "promoted_late"
        assert [(row.patient_id, row.conversation_id) for row in appointments] == [
            (account.id, account_conv.id)
        ]
        assert "reabri a sua reserva" in env.notices[0][1]


@pytest.mark.skipif(not PG_URL, reason="set PAYMENTS_TEST_PG_URL to a throwaway server")
async def test_a_charge_paid_while_the_merge_runs_follows_the_account_as_paid(
    maker, env, monkeypatch
) -> None:
    """The race the review named: the merge reads the charge as EXPIRED, then the late payment
    is claimed (EXPIRED -> PAID) and committed before the merge writes anything. The charge
    still follows the account and stays PAID - the merge writes only its patient, conversation
    and snapshot, never the status. Real concurrent connections (Postgres)."""
    async with maker() as session:
        world = await make_world(session, channel="brain_message")
    account, account_conv = await _account(maker, world.tenant_id)
    deposit_id = await _expired_charge(maker, world)

    charges_read = asyncio.Event()
    paid = asyncio.Event()
    real_account_rows = visit_merge._account_rows

    async def account_rows_after_the_payment(*args, **kwargs):
        charges_read.set()  # the merge holds the visit and read the charge as EXPIRED
        await paid.wait()
        return await real_account_rows(*args, **kwargs)

    monkeypatch.setattr(visit_merge, "_account_rows", account_rows_after_the_payment)

    async def merge() -> None:
        async with maker() as session:
            await discard_visit(
                session, world.tenant_id, world.patient.external_id, into_external_id=ACCOUNT
            )
            await session.commit()

    async def pay() -> None:
        await charges_read.wait()
        async with maker() as session:  # `_claim_paid`'s EXPIRED -> PAID, in its own transaction
            claimed = await session.execute(
                update(PixDeposit)
                .where(PixDeposit.id == deposit_id, PixDeposit.status == PixDepositStatus.EXPIRED)
                .values(status=PixDepositStatus.PAID)
                .returning(PixDeposit.id)
            )
            assert claimed.scalar_one_or_none() == deposit_id
            await session.commit()
        paid.set()

    # A timeout, not a hang, if the payment ever waited on the merge's lock of the visit.
    await asyncio.wait_for(asyncio.gather(merge(), pay()), timeout=30)

    async with maker() as session:
        deposit = await session.get(PixDeposit, deposit_id)
    assert deposit.status == PixDepositStatus.PAID
    assert deposit.patient_id == account.id
    assert deposit.booking_snapshot["conversation_id"] == str(account_conv.id)

    await _pay_late(maker, deposit_id)
    assert await _fulfill(maker, deposit_id) == "promoted_late"
    async with maker() as session:
        appointment = await session.scalar(select(Appointment))
    assert (appointment.patient_id, appointment.conversation_id) == (account.id, account_conv.id)
