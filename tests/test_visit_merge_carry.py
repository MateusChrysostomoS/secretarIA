# ruff: noqa: F811 - `db`/`_worker` are pytest fixtures imported from test_visit_merge
"""TASK-103: a Portal visit that BOOKED before it merged into an existing account.

The rare path the 2026-10-01 decision did not foresee: the e-mail belongs to an account, the
code could not be mailed at the start, so the visitor went on to consent and booked as a
visitor; the code proven at the end merges the visit into the account. Before this task the
merge deleted the visit's patient row and the consultation was left on the clinic's agenda
with no patient (ON DELETE SET NULL), invisible to the patient, its confirmation gone with the
visit's conversation (TASK-102 evidence 10..15).

Owner, 2026-11-30: carry it into the account. Everything that points at the visit's patient
or conversation moves to the account's before the visit is deleted, and so do the messages
written from the booking on (the confirmation, the Pix card) - the greeting, e-mail and code
before it are still thrown away.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from secretaria.models import (
    ConsentEvent,
    Conversation,
    DepositReleaseOffer,
    FlowState,
    HandoverState,
    Message,
    MessageDirection,
    MessageSender,
    Patient,
    PaymentAttentionItem,
    PixDeposit,
    PixDepositStatus,
)
from secretaria.models.appointment import Appointment
from secretaria.models.appointment_reminder import AppointmentReminder
from secretaria.models.booking_hold import BookingHold
from secretaria.models.patient_payment_customer import PatientPaymentCustomer
from secretaria.models.pix_deposit import DEPOSIT_TIMING_BEFORE
from secretaria.services.patient_context import load_upcoming_appointments
from secretaria.services.visit_merge import discard_visit
from secretaria.workers import tasks
from tests.test_visit_merge import (  # noqa: F401 - fixtures
    ACCOUNT,
    VISIT,
    _count,
    _ctx,
    _portal_patient,
    _row,
    _tenant,
    _worker,
    db,
)

CONFIRMATION = "Pronto! Seu agendamento está confirmado. ✅"


def _recent(seconds: int) -> datetime:
    return datetime.now(UTC) - timedelta(seconds=seconds)


async def _book(db, tenant, patient, conversation, *, created_at: datetime) -> Appointment:
    """What `_promote_booking_hold` leaves behind: the appointment, then its confirmation."""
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
            created_at=created_at,
        )
        session.add(appointment)
        session.add(
            Message(
                conversation_id=conversation.id,
                direction=MessageDirection.OUTBOUND,
                sender=MessageSender.BOT,
                body=CONFIRMATION,
                created_at=created_at + timedelta(seconds=1),
                updated_at=created_at + timedelta(seconds=1),
            )
        )
        await session.commit()
        return appointment


async def test_merge_carries_a_booked_visit_into_the_account(db, _worker) -> None:
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT, messages=3)
    account, account_conv = await _portal_patient(db, tenant, ACCOUNT, messages=5)
    appointment = await _book(db, tenant, visit, visit_conv, created_at=_recent(30))

    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    async with db() as session:
        assert await session.scalar(select(Patient).where(Patient.external_id == VISIT)) is None
        moved = await session.get(Appointment, appointment.id)
        assert moved.patient_id == account.id
        assert moved.conversation_id == account_conv.id
        # "Gerenciar consulta" / "Suas consultas" lists exactly this query.
        upcoming = await load_upcoming_appointments(session, tenant.id, account.id)
        assert [row["id"] for row in upcoming] == [str(appointment.id)]
        rows = list(
            await session.scalars(
                select(Message)
                .where(Message.conversation_id == account_conv.id)
                .order_by(Message.created_at)
            )
        )
    # The account's history + the confirmation; the visit's greeting/e-mail/code are gone and,
    # the confirmation being seconds old, no menu is stacked on top of it.
    assert len(rows) == 6
    assert rows[-1].body == CONFIRMATION
    assert await _count(db, Message) == 6


async def test_carry_moves_every_row_that_points_at_the_visit(db) -> None:
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    account, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    appointment = await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        deposit = PixDeposit(
            tenant_id=tenant.id,
            patient_id=visit.id,
            conversation_id=visit_conv.id,
            amount_cents=6000,
            percent_applied=30,
            status=PixDepositStatus.AWAITING,
            provider="asaas",
            provider_charge_id="pay_carry",
            deposit_timing=DEPOSIT_TIMING_BEFORE,
            booking_snapshot={
                "conversation_id": str(visit_conv.id),
                "start_at": "2026-12-03T13:30:00+00:00",
                "end_at": "2026-12-03T14:00:00+00:00",
            },
        )
        session.add(deposit)
        await session.flush()
        session.add(
            PaymentAttentionItem(
                tenant_id=tenant.id,
                deposit_id=deposit.id,
                patient_id=visit.id,
                provider="asaas",
                reason="amount_under",
                dedupe_key="asaas:pay_carry:amount_under",
            )
        )
        session.add(
            AppointmentReminder(
                tenant_id=tenant.id,
                appointment_id=appointment.id,
                patient_id=visit.id,
                kind="day",
                appointment_start_at=appointment.start_at,
                due_at=appointment.start_at - timedelta(days=1),
            )
        )
        session.add(
            PatientPaymentCustomer(
                tenant_id=tenant.id,
                patient_id=visit.id,
                provider="asaas",
                provider_customer_id="cus_visit",
            )
        )
        # The slot a `before` deposit is paying for: it must stay protected for the patient.
        hold = BookingHold(
            tenant_id=tenant.id,
            patient_id=visit.id,
            conversation_id=visit_conv.id,
            start_at=appointment.start_at + timedelta(hours=2),
            end_at=appointment.start_at + timedelta(hours=3),
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        session.add(hold)
        await session.flush()
        deposit.hold_id = hold.id
        now = datetime.now(UTC)
        session.add(
            DepositReleaseOffer(
                tenant_id=tenant.id,
                deposit_id=deposit.id,
                released_appointment_id=appointment.id,
                patient_id=visit.id,
                conversation_id=visit_conv.id,
                released_at=now,
                decide_by_at=now + timedelta(hours=12),
                expires_at=now + timedelta(hours=24),
            )
        )
        await session.commit()

    async with db() as session:
        result = await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()

    assert result.status == "discarded"
    assert result.carried_appointments == 1
    async with db() as session:
        moved_deposit = await session.get(PixDeposit, deposit.id)
        assert moved_deposit.patient_id == account.id
        assert moved_deposit.conversation_id == account_conv.id
        # The paid promotion reads the conversation from the snapshot, not the column.
        assert moved_deposit.booking_snapshot["conversation_id"] == str(account_conv.id)
        assert moved_deposit.booking_snapshot["start_at"] == "2026-12-03T13:30:00+00:00"
        item = await session.scalar(select(PaymentAttentionItem))
        assert item.patient_id == account.id
        reminder = await session.scalar(select(AppointmentReminder))
        assert reminder.patient_id == account.id
        customer = await session.scalar(select(PatientPaymentCustomer))
        assert (customer.patient_id, customer.provider_customer_id) == (account.id, "cus_visit")
        hold = await session.scalar(select(BookingHold))
        assert (hold.patient_id, hold.conversation_id) == (account.id, account_conv.id)
        offer = await session.scalar(select(DepositReleaseOffer))
        assert (offer.patient_id, offer.conversation_id) == (account.id, account_conv.id)


async def test_carry_keeps_the_account_payment_customer(db) -> None:
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    account, _ = await _portal_patient(db, tenant, ACCOUNT)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        for patient, customer_id in ((visit, "cus_visit"), (account, "cus_account")):
            session.add(
                PatientPaymentCustomer(
                    tenant_id=tenant.id,
                    patient_id=patient.id,
                    provider="asaas",
                    provider_customer_id=customer_id,
                )
            )
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        customers = list(await session.scalars(select(PatientPaymentCustomer)))
    assert [(c.patient_id, c.provider_customer_id) for c in customers] == [
        (account.id, "cus_account")
    ]


async def test_carry_continues_the_visit_step_in_the_account(db) -> None:
    """A visit waiting for its Pix keeps waiting - in the conversation the patient is now in."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        live = await session.get(Conversation, visit_conv.id)
        live.flow_state = FlowState.AWAITING_DEPOSIT
        live.flow_selected_slot = "2026-12-03T13:30:00+00:00"
        live.flow_selected_type = "Consulta"
        stale = await session.get(Conversation, account_conv.id)
        stale.flow_state = FlowState.AWAITING_EMAIL_CODE
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        conversation = await session.get(Conversation, account_conv.id)
    assert conversation.flow_state == FlowState.AWAITING_DEPOSIT
    assert conversation.flow_selected_slot == "2026-12-03T13:30:00+00:00"
    assert conversation.flow_selected_type == "Consulta"


async def test_carry_gives_the_account_the_consent_the_visit_gave(db) -> None:
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    account, _ = await _portal_patient(db, tenant, ACCOUNT)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        row = await session.get(Patient, account.id)
        row.lgpd_accepted_at = None
        row.lgpd_accepted = False
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        row = await session.get(Patient, account.id)
    assert row.lgpd_accepted is True
    assert row.lgpd_accepted_at is not None


async def test_carry_opens_the_account_here_when_it_has_no_patient_yet(db) -> None:
    """The account exists in brain-api but never talked to THIS clinic: its row is created
    here, in this tenant only - the same handle at another clinic is never touched."""
    tenant = await _tenant(db)
    other = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    elsewhere, _ = await _portal_patient(db, other, ACCOUNT)
    appointment = await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        account = await session.scalar(
            select(Patient).where(Patient.tenant_id == tenant.id, Patient.external_id == ACCOUNT)
        )
        assert account is not None and account.id != elsewhere.id
        assert account.channel == "brain_message"
        assert account.lgpd_accepted is True
        conversation = await session.scalar(
            select(Conversation).where(Conversation.patient_id == account.id)
        )
        moved = await session.get(Appointment, appointment.id)
        assert (moved.patient_id, moved.conversation_id) == (account.id, conversation.id)
        confirmation = await session.scalar(
            select(Message).where(Message.conversation_id == conversation.id)
        )
        assert confirmation.body == CONFIRMATION
        assert (
            await session.scalar(
                select(Patient).where(Patient.tenant_id == other.id, Patient.external_id == ACCOUNT)
            )
            is not None
        )


async def test_visit_without_a_booking_carries_nothing(db) -> None:
    """The 2026-10-01 path is unchanged: nothing booked, nothing carried, nothing created."""
    tenant = await _tenant(db)
    await _portal_patient(db, tenant, VISIT, messages=3)
    async with db() as session:
        result = await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    assert (result.status, result.carried_appointments) == ("discarded", 0)
    assert await _count(db, Patient) == 0
    assert await _count(db, Conversation) == 0
    assert await _count(db, Message) == 0


async def test_carry_target_is_looked_up_on_the_portal_channel_only(db) -> None:
    """A WhatsApp patient whose number equals the handle string is never the target."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    whatsapp, _ = await _portal_patient(db, tenant, ACCOUNT, channel="whatsapp")
    appointment = await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        moved = await session.get(Appointment, appointment.id)
        target = await session.get(Patient, moved.patient_id)
    assert target.id != whatsapp.id
    assert target.channel == "brain_message"


# --- Review findings (Codex, tasks/TASK-103/REVIEW.md) -------------------------------------


async def _add_message(db, conversation, *, created_at, **fields) -> None:
    async with db() as session:
        fields.setdefault("direction", MessageDirection.OUTBOUND)
        fields.setdefault("sender", MessageSender.BOT)
        session.add(
            Message(
                conversation_id=conversation.id,
                created_at=created_at,
                updated_at=created_at,
                **fields,
            )
        )
        await session.commit()


async def test_only_the_bots_own_booking_messages_are_carried(db) -> None:
    """H2/M2: after the booking the visit may still hold the code card, the patient's (masked)
    code and a file. Only the bot's plain messages travel: the code exchange stays thrown away
    and an attachment keyed to the visit's storage prefix never lands in the account."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    booked = _recent(120)
    await _book(db, tenant, visit, visit_conv, created_at=booked)
    await _add_message(
        db,
        visit_conv,
        created_at=booked + timedelta(seconds=5),
        body="Para confirmar, digite o código",
        interactive={
            "kind": "buttons",
            "body": "Para confirmar, digite o código",
            "options": [{"id": "identity_resend", "title": "↩️ Reenviar código"}],
        },
    )
    await _add_message(
        db,
        visit_conv,
        created_at=booked + timedelta(seconds=10),
        direction=MessageDirection.INBOUND,
        sender=MessageSender.PATIENT,
        body="••••••",
    )
    await _add_message(
        db,
        visit_conv,
        created_at=booked + timedelta(seconds=15),
        body="arquivo",
        attachment={
            "r2_object_key": f"tenants/{tenant.id}/patients/{visit.id}/x.pdf",
            "content_type": "application/pdf",
            "size_bytes": 10,
            "filename": "x.pdf",
        },
    )
    async with db() as session:
        result = await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    assert result.carried_messages == 1
    async with db() as session:
        bodies = list(
            await session.scalars(
                select(Message.body).where(Message.conversation_id == account_conv.id)
            )
        )
    assert CONFIRMATION in bodies
    assert "••••••" not in bodies
    assert "arquivo" not in bodies
    assert "Para confirmar, digite o código" not in bodies


async def test_carry_leaves_a_conversation_a_human_is_handling_alone(db) -> None:
    """H3: the clinic's attendant owns that conversation's step; the merge does not take it."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        (await session.get(Conversation, visit_conv.id)).flow_state = FlowState.AWAITING_DEPOSIT
        human = await session.get(Conversation, account_conv.id)
        human.handover_state = HandoverState.HUMAN_ACTIVE
        human.flow_state = FlowState.MANAGE_BOOKING
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        conversation = await session.get(Conversation, account_conv.id)
    assert conversation.flow_state == FlowState.MANAGE_BOOKING


async def test_carry_leaves_an_account_conversation_in_use_alone(db) -> None:
    """H3: the account is talking right now (another device): its step is live, not stale."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    await _add_message(
        db,
        account_conv,
        created_at=_recent(30),
        direction=MessageDirection.INBOUND,
        sender=MessageSender.PATIENT,
        body="oi",
    )
    async with db() as session:
        # TASK-107 S2 (H03): a PAYMENT step of the visit is handed over even to a chat in use
        # (tests/test_visit_merge_forced.py); the old rule below is for every OTHER step.
        (await session.get(Conversation, visit_conv.id)).flow_state = FlowState.EDIT_BOOKING
        (await session.get(Conversation, account_conv.id)).flow_state = FlowState.MANAGE_BOOKING
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        conversation = await session.get(Conversation, account_conv.id)
    assert conversation.flow_state == FlowState.MANAGE_BOOKING


async def test_carried_step_drops_a_stale_reactivation_prompt(db) -> None:
    """H3: a pending "quer continuar?" of the account would eat the next reply and wipe the
    step just carried."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        (await session.get(Conversation, visit_conv.id)).flow_state = FlowState.AWAITING_DEPOSIT
        (await session.get(Conversation, account_conv.id)).reactivation_origin = "MANAGE_BOOKING"
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        conversation = await session.get(Conversation, account_conv.id)
    assert conversation.flow_state == FlowState.AWAITING_DEPOSIT
    assert conversation.reactivation_origin is None


async def test_job_never_stacks_the_menu_on_a_carried_booking(db, _worker) -> None:
    """H3: even past the quiet window (a late queue), the patient lands on what was carried
    and a carried Pix wait is not overwritten by the menu."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT, messages=3)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT, messages=5)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(3 * 3600))
    async with db() as session:
        (await session.get(Conversation, visit_conv.id)).flow_state = FlowState.AWAITING_DEPOSIT
        await session.commit()
    # TASK-107: a patient still in the Pix wait holds a merge back; this one is FORCED (the
    # browser already switched), which is the case the carried Pix wait exists for.
    await _row(db, tenant, browser_completed=True)

    await tasks.merge_brain_message_visit(_ctx(), str(tenant.id), VISIT, ACCOUNT)

    async with db() as session:
        conversation = await session.get(Conversation, account_conv.id)
        count = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(Message.conversation_id == account_conv.id)
        )
    assert count == 6  # the account's 5 + the confirmation, no menu on top
    assert conversation.flow_state == FlowState.AWAITING_DEPOSIT


async def test_adjustment_hold_keeps_its_patient(db) -> None:
    """M1: a hold waiting for a service change's difference has no conversation, only the
    patient; it must follow the patient, not lose it."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    account, _ = await _portal_patient(db, tenant, ACCOUNT)
    appointment = await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        session.add(
            BookingHold(
                tenant_id=tenant.id,
                patient_id=visit.id,
                conversation_id=None,
                start_at=appointment.start_at,
                end_at=appointment.end_at,
                expires_at=datetime.now(UTC) + timedelta(minutes=30),
            )
        )
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        hold = await session.scalar(select(BookingHold))
    assert hold.patient_id == account.id


async def _stray_hold(db, tenant, patient, conversation, appointment) -> BookingHold:
    async with db() as session:
        hold = BookingHold(
            tenant_id=tenant.id,
            patient_id=patient.id,
            conversation_id=conversation.id,
            start_at=appointment.start_at + timedelta(hours=1),
            end_at=appointment.start_at + timedelta(hours=2),
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        session.add(hold)
        await session.commit()
        return hold


async def test_a_live_stray_hold_of_the_visit_follows_it_into_the_account(db) -> None:
    """TASK-107 S2 (H01), was M1: the visit's live reservation (an abandoned pick, any phase) is
    the patient's choice kept for the answer they are about to give - it moves to the account's
    conversation and patient instead of going away with the visit."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    account, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    appointment = await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    stray = await _stray_hold(db, tenant, visit, visit_conv, appointment)
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        moved = await session.get(BookingHold, stray.id)
    assert (moved.conversation_id, moved.patient_id) == (account_conv.id, account.id)


async def test_a_stray_hold_is_not_pushed_next_to_the_accounts_own_live_hold(db) -> None:
    """M1 still holds: never two live reservations in the account's conversation. A loose one of
    the visit (no Pix behind it) goes with the visit when the account already has its own."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    account, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    appointment = await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    await _stray_hold(db, tenant, visit, visit_conv, appointment)
    own = await _stray_hold(db, tenant, account, account_conv, appointment)
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        holds = list(await session.scalars(select(BookingHold)))
    assert [hold.id for hold in holds] == [own.id]


async def test_abandoned_pix_alone_carries_only_the_charge(db) -> None:
    """M4 + N3: an expired, never-paid charge is not a booking - the account inherits no step,
    no consent and no message from it. But the provider may still be paid late (EXPIRED ->
    PAID), so the charge itself and what points at it follow the account (opened here when it
    never talked to this clinic), its snapshot naming the account's conversation."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT, messages=3)
    async with db() as session:
        (await session.get(Conversation, visit_conv.id)).flow_state = FlowState.AWAITING_DEPOSIT
        deposit = PixDeposit(
            tenant_id=tenant.id,
            patient_id=visit.id,
            conversation_id=None,  # the expiry clears it; the snapshot keeps the conversation
            amount_cents=6000,
            percent_applied=30,
            status=PixDepositStatus.EXPIRED,
            provider="asaas",
            provider_charge_id="pay_dead",
            deposit_timing=DEPOSIT_TIMING_BEFORE,
            created_at=_recent(600),
            booking_snapshot={
                "conversation_id": str(visit_conv.id),
                "start_at": "2026-12-03T13:30:00+00:00",
                "end_at": "2026-12-03T14:00:00+00:00",
            },
        )
        session.add(deposit)
        await session.flush()
        session.add(
            PaymentAttentionItem(
                tenant_id=tenant.id,
                deposit_id=deposit.id,
                patient_id=visit.id,
                provider="asaas",
                reason="amount_under",
                dedupe_key="asaas:pay_dead:amount_under",
            )
        )
        await session.commit()
    async with db() as session:
        result = await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    assert (result.carried_appointments, result.carried_messages) == (0, 0)
    async with db() as session:
        account = await session.scalar(select(Patient).where(Patient.external_id == ACCOUNT))
        account_conv = await session.scalar(select(Conversation))
        moved = await session.get(PixDeposit, deposit.id)
        item = await session.scalar(select(PaymentAttentionItem))
        carried_consent = await session.scalar(
            select(func.count())
            .select_from(ConsentEvent)
            .where(ConsentEvent.kind == "visit_terms_carried")
        )
    assert await _count(db, Patient) == 1
    assert account_conv.patient_id == account.id
    assert (moved.patient_id, moved.conversation_id) == (account.id, None)
    assert moved.booking_snapshot["conversation_id"] == str(account_conv.id)
    assert moved.booking_snapshot["start_at"] == "2026-12-03T13:30:00+00:00"
    assert item.patient_id == account.id
    # Nothing else of the visit: no consent, no step, no message (the opening still shows once).
    assert account.lgpd_accepted is False
    assert carried_consent == 0
    assert account_conv.flow_state != FlowState.AWAITING_DEPOSIT
    assert await _count(db, Message) == 0


async def test_carried_consent_leaves_an_audit_record_for_the_account(db) -> None:
    """M5: the account's acceptance must be findable under the account's own handle, saying
    where it came from (the visit's record is kept as it was)."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    account, _ = await _portal_patient(db, tenant, ACCOUNT)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    async with db() as session:
        row = await session.get(Patient, account.id)
        row.lgpd_accepted_at = None
        row.lgpd_accepted = False
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        events = list(
            await session.scalars(select(ConsentEvent).where(ConsentEvent.wa_id == ACCOUNT))
        )
    carried = [event for event in events if event.kind == "visit_terms_carried"]
    assert len(carried) == 1
    assert VISIT in carried[0].legal_basis


# --- Re-review findings (Codex, tasks/TASK-103/REVIEW.md §Re-revisão) -----------------------


async def test_the_hold_a_paid_pix_still_needs_moves(db) -> None:
    """N2: a PAID charge whose consultation is not created yet keeps its slot protected (the
    webhook extends the hold for the promotion); the hold must not go with the visit."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    account, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    start = datetime.now(UTC) + timedelta(days=2)
    async with db() as session:
        hold = BookingHold(
            tenant_id=tenant.id,
            patient_id=visit.id,
            conversation_id=visit_conv.id,
            start_at=start,
            end_at=start + timedelta(minutes=30),
            expires_at=datetime.now(UTC) + timedelta(minutes=20),
        )
        session.add(hold)
        await session.flush()
        session.add(
            PixDeposit(
                tenant_id=tenant.id,
                patient_id=visit.id,
                conversation_id=visit_conv.id,
                amount_cents=6000,
                percent_applied=30,
                status=PixDepositStatus.PAID,
                provider="asaas",
                provider_charge_id="pay_paid_pending",
                deposit_timing=DEPOSIT_TIMING_BEFORE,
                hold_id=hold.id,
                created_at=_recent(300),
                booking_snapshot={
                    "conversation_id": str(visit_conv.id),
                    "start_at": start.isoformat(),
                    "end_at": (start + timedelta(minutes=30)).isoformat(),
                },
            )
        )
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        moved = await session.scalar(select(BookingHold))
    assert moved is not None
    assert (moved.patient_id, moved.conversation_id) == (account.id, account_conv.id)


async def test_plain_code_notices_after_the_booking_stay_behind(db) -> None:
    """M2: on the paths that book BEFORE the code, the code's plain-text notices (wrong code,
    dead end) come after the booking; they belong to the thrown-away code exchange."""
    from secretaria.services.pending_identity import (
        CODE_GIVE_UP_MESSAGE,
        CODE_INVALID_MESSAGE,
    )

    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    await _portal_patient(db, tenant, ACCOUNT)
    booked = _recent(120)
    await _book(db, tenant, visit, visit_conv, created_at=booked)
    await _add_message(
        db, visit_conv, created_at=booked + timedelta(seconds=5), body=CODE_INVALID_MESSAGE
    )
    await _add_message(
        db, visit_conv, created_at=booked + timedelta(seconds=9), body=CODE_GIVE_UP_MESSAGE
    )
    async with db() as session:
        result = await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    assert result.carried_messages == 1


async def test_carry_leaves_an_open_flow_of_the_account_alone(db) -> None:
    """H3: the same rule the Portal entry uses - a flow left open within the clinic's
    reactivation gap (6 h by default) is still the account's, not a stale step."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    await _add_message(db, account_conv, created_at=_recent(45 * 60), body="Qual dia?")
    async with db() as session:
        # A non-payment step of the visit (see the note in the "in use" test above).
        (await session.get(Conversation, visit_conv.id)).flow_state = FlowState.EDIT_BOOKING
        (await session.get(Conversation, account_conv.id)).flow_state = FlowState.MANAGE_BOOKING
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        conversation = await session.get(Conversation, account_conv.id)
    assert conversation.flow_state == FlowState.MANAGE_BOOKING


async def test_carry_takes_over_an_idle_account_step(db) -> None:
    """H3 (guard): an account conversation resting at the menu is not 'in use' past the quiet
    window, so the visit's Pix wait still carries over."""
    tenant = await _tenant(db)
    visit, visit_conv = await _portal_patient(db, tenant, VISIT)
    _, account_conv = await _portal_patient(db, tenant, ACCOUNT)
    await _book(db, tenant, visit, visit_conv, created_at=_recent(60))
    await _add_message(db, account_conv, created_at=_recent(45 * 60), body="Como posso ajudar?")
    async with db() as session:
        (await session.get(Conversation, visit_conv.id)).flow_state = FlowState.AWAITING_DEPOSIT
        (await session.get(Conversation, account_conv.id)).flow_state = FlowState.MENU
        await session.commit()
    async with db() as session:
        await discard_visit(session, tenant.id, VISIT, into_external_id=ACCOUNT)
        await session.commit()
    async with db() as session:
        conversation = await session.get(Conversation, account_conv.id)
    assert conversation.flow_state == FlowState.AWAITING_DEPOSIT
