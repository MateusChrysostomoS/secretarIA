"""TASK-111: whatever answers the Portal's e-mail question never reaches the row or the AI.

`parse_email` refuses a badly typed address and the address filter does not recognise it either,
so the protection is keyed on the STATE of the conversation, never on the shape of the text.
"""

# ruff: noqa: F811 - pytest fixtures imported from the sibling file

import pytest
from sqlalchemy import select, update

from secretaria.ai import graph
from secretaria.models import Conversation, FlowState
from secretaria.services.answer_masks import EMAIL_ANSWER_MASK
from secretaria.services.pending_identity import EMAIL_INVALID_MESSAGE, parse_email
from secretaria.workers import tasks
from tests.test_brain_message_email_otp_inline import (
    EXTERNAL_ID,
    _bm_tap,
    _bm_turn,
    _card_state,
    _flow_state,
    _inbound,
    _outbound,
    _patient,
    _seed_tenant,
    _wire,  # noqa: F401 - autouse fixture
    calls,  # noqa: F401
    db,  # noqa: F401
)

BROKEN = [
    "joao@gmailcom",
    "joao @ gmail.com",
    "joao@ gmail.com",
    "joao arroba gmail ponto com",
    "joao(at)gmail.com",
    "joao@gmail,com",
    "meu email: joao@gmailcom",
    "meu nome é joao arroba gmail ponto com",
]
ACCEPTED = ["joao@gmail.con", "E-mail: Joao@Gmail.com", "mailto:joao@gmail.com."]


async def _llm_input(db, monkeypatch) -> str:
    monkeypatch.setattr(graph, "async_session_factory", db)
    async with db() as session:
        conversation_id = await session.scalar(select(Conversation.id))
    return "\n".join(str(m.content) for m in await graph._load_history(conversation_id))


async def _assert_hidden(db, tenant, monkeypatch, typed: str) -> None:
    assert (await _inbound(db, tenant))[-1] == EMAIL_ANSWER_MASK
    history = await _llm_input(db, monkeypatch)
    assert EMAIL_ANSWER_MASK in history
    assert typed.casefold() not in history.casefold()
    assert "joao" not in history.casefold()
    patient = await _patient(db, tenant)
    assert "joao" not in (patient.name or "").casefold()


async def _at_email_question(db):
    tenant = await _seed_tenant(db)
    await _bm_turn(tenant, "oi")
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL
    return tenant


async def _nameless(db) -> None:
    from secretaria.models import Patient

    async with db() as session, session.begin():
        await session.execute(update(Patient).values(name=None))


async def _nameless_turn(tenant, text: str) -> None:
    """A turn with no profile name, so only the message itself could name the patient."""
    reply = await tasks._persist_brain_message_inbound(
        tenant_id=tenant.id, external_id=EXTERNAL_ID, text=text, patient_name=None
    )
    assert reply is not None
    await tasks._send_bot_reply(reply, redis=None)


@pytest.mark.parametrize("typed", BROKEN)
async def test_a_refused_address_is_never_stored_or_given_to_the_ai(
    db, calls, monkeypatch, typed
) -> None:
    assert parse_email(typed) is None
    tenant = await _at_email_question(db)
    await _nameless(db)

    await _nameless_turn(tenant, typed)

    assert calls.claimed == []
    assert (await _outbound(db, tenant))[-1] == EMAIL_INVALID_MESSAGE
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL
    await _assert_hidden(db, tenant, monkeypatch, typed)


@pytest.mark.parametrize("typed", ACCEPTED)
async def test_an_accepted_address_is_claimed_but_never_stored(
    db, calls, monkeypatch, typed
) -> None:
    tenant = await _at_email_question(db)

    await _bm_turn(tenant, typed)

    assert calls.claimed == [parse_email(typed)]
    assert (await _inbound(db, tenant))[-1] == EMAIL_ANSWER_MASK
    assert "joao@" not in (await _llm_input(db, monkeypatch)).casefold()


@pytest.mark.parametrize("origin", ["offer_open", "just_expired"])
async def test_an_answer_around_the_resume_offer_stays_hidden(db, monkeypatch, origin) -> None:
    from datetime import UTC, datetime, timedelta

    from secretaria.models import Message

    tenant = await _at_email_question(db)
    async with db() as session, session.begin():
        if origin == "offer_open":
            await session.execute(
                update(Conversation).values(
                    flow_state=FlowState.IDLE,
                    reactivation_origin=FlowState.AWAITING_EMAIL.value,
                )
            )
        else:
            await session.execute(
                update(Message).values(created_at=datetime.now(UTC) - timedelta(days=3))
            )

    await _bm_turn(tenant, "joao@gmailcom")

    history = await _llm_input(db, monkeypatch)
    assert "joao" not in history.casefold()
    assert EMAIL_ANSWER_MASK in await _inbound(db, tenant)


async def test_a_yes_to_the_resume_offer_stays_readable(db) -> None:
    tenant = await _at_email_question(db)
    async with db() as session, session.begin():
        await session.execute(
            update(Conversation).values(
                flow_state=FlowState.IDLE, reactivation_origin=FlowState.AWAITING_EMAIL.value
            )
        )

    await _bm_turn(tenant, "Sim")

    assert (await _inbound(db, tenant))[-1] == "Sim"


async def test_a_refused_address_after_change_email_stays_hidden(db, monkeypatch) -> None:
    from secretaria.services.pending_identity import IDENTITY_CHANGE_EMAIL_ACTION

    tenant = await _seed_tenant(db)
    await _card_state(db, tenant)
    await _bm_tap(tenant, "Mudar e-mail", IDENTITY_CHANGE_EMAIL_ACTION)
    assert await _flow_state(db, tenant) == FlowState.AWAITING_EMAIL

    await _bm_turn(tenant, "joao@gmail,com")

    assert (await _outbound(db, tenant))[-1] == EMAIL_INVALID_MESSAGE
    assert (await _inbound(db, tenant))[-1] == EMAIL_ANSWER_MASK
    assert "joao@" not in await _llm_input(db, monkeypatch)
    # The tap itself is not an answer: it stays readable.
    assert "Mudar e-mail" in await _inbound(db, tenant)


async def test_the_payer_answer_never_becomes_the_patient_name(db) -> None:
    from secretaria.services.payments import payer_data

    tenant = await _at_email_question(db)
    await _nameless(db)
    async with db() as session, session.begin():
        await session.execute(update(Conversation).values(flow_state=payer_data._AWAITING_STATE))

    await tasks._persist_brain_message_inbound(
        tenant_id=tenant.id,
        external_id=EXTERNAL_ID,
        text="meu nome é joao arroba gmail ponto com",
        patient_name=None,
    )

    assert "joao" not in ((await _patient(db, tenant)).name or "").casefold()
