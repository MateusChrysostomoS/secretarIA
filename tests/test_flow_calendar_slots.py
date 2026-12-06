"""The day card opens straight on the calendar, with each day's times (owner, 2026-12-04).

Before, the Portal showed a short list of days, "Outra data" opened the calendar on a second
card, and the times of a day only came on a third one - a patient comparing days had to go
back and forth. Now every day card carries the calendar AND the times of each day, the Portal
shows them the moment a day is tapped, and a time picked there answers the day step with the
slot itself. WhatsApp keeps its rows and its steps exactly as they were.
"""

import os
from datetime import datetime, time, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

os.environ.setdefault("APP_ENV", "test")
os.environ.setdefault("META_APP_SECRET", "test-app-secret")
os.environ.setdefault("META_VERIFY_TOKEN", "test-verify-token")
os.environ.setdefault("META_ACCESS_TOKEN", "test-access-token")
os.environ.setdefault("META_PHONE_NUMBER_ID", "1234567890")

import pytest  # noqa: E402

from secretaria.ai.formatter import ButtonBubble, SlotsBubble  # noqa: E402
from secretaria.models import FlowState  # noqa: E402
from secretaria.schemas.conversation import InteractiveRead  # noqa: E402
from secretaria.schemas.webhook import inbound_routing_text  # noqa: E402
from secretaria.services import flow_router as fr  # noqa: E402
from secretaria.services.appointment_edit import EditDraft  # noqa: E402
from secretaria.services.appointment_edit_flow import edit_step  # noqa: E402
from secretaria.services.availability import free_slots_by_day  # noqa: E402
from secretaria.services.calendar import CalendarUnavailableError  # noqa: E402
from secretaria.services.whatsapp import interactive_list_record  # noqa: E402
from secretaria.workers.portal.inbound import offered_reply_ids  # noqa: E402
from secretaria.workers.shared.bubbles import _send_bubble  # noqa: E402
from secretaria.workers.shared.flow_simulation import SimCalendar  # noqa: E402
from tests._edit_flow_support import (  # noqa: E402
    EditCalendar,
    context,
    conversation,
    draft_for,
    original_appointment,
    professionals,
    tenant as edit_tenant,  # noqa: E402
)

_TZ = ZoneInfo("America/Sao_Paulo")
_SERVICE = "Consulta Geral"
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
# Every day 08:00-10:00: four 30-minute times, so "tomorrow" never depends on the weekday.
_HOURS = {key: [{"start": "08:00", "end": "10:00"}] for key in _WEEKDAYS}
_ALL = ["08:00", "08:30", "09:00", "09:30"]


def _day(offset: int):
    return (datetime.now(_TZ) + timedelta(days=offset)).date()


def _at(offset: int, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(_day(offset), time(hour, minute), tzinfo=_TZ)


class _Agenda(SimCalendar):
    """The real opening-hours arithmetic over a busy list this test owns."""

    def __init__(self, busy=(), *, fail_beyond_days: int | None = None):
        super().__init__(timezone="America/Sao_Paulo", business_hours=_HOURS, slot_minutes=30)
        self.busy = list(busy)
        self.reads: list[tuple[datetime, datetime]] = []
        self._fail_beyond_days = fail_beyond_days

    async def check_availability(self, start, end, max_results: int = 0) -> list[dict]:
        self.reads.append((start, end))
        if self._fail_beyond_days is not None and (end - start).days > self._fail_beyond_days:
            raise CalendarUnavailableError("down")
        return [
            {"start": s.isoformat(), "end": e.isoformat()}
            for s, e in self.busy
            if s < end and e > start
        ]


def _tenant():
    return SimpleNamespace(
        initial_flows={"buttons": ["Serviços e Custo", "Horários", "Outro"]},
        appointment_types=[
            {"name": _SERVICE, "duration_min": 30, "is_active": True, "sort_order": 0}
        ],
        appointment_duration_min=30,
        business_hours=_HOURS,
        collect_insurance=False,
        insurances=None,
    )


def _conversation(**kw):
    base = dict(
        id=uuid4(),
        flow_state=FlowState.SERVICE_CATALOG,
        flow_step=fr.STEP_AWAITING_DAY,
        flow_selected_type=_SERVICE,
        flow_selected_day=None,
        flow_selected_slot=None,
        flow_selected_professional_id=None,
        flow_selected_insurance=None,
        flow_managing_appointment_id=None,
        patient_id=None,
    )
    base.update(kw)
    return SimpleNamespace(**base)


def _slot_tap(offset: int, label: str) -> str:
    return inbound_routing_text(
        f"🗓️ dia às {label}", fr.calendar_slot_row_id(_day(offset).isoformat(), label)
    )


async def _card(agenda=None, **kw) -> SlotsBubble:
    result = await fr.enter_day_picker(
        _conversation(), _tenant(), agenda or _Agenda(), duration_minutes=30, **kw
    )
    return result.bubbles[0]


# --- the calendar: every day and its times off one read ------------------------


async def test_one_read_answers_every_day_with_its_times():
    agenda = _Agenda(busy=[(_at(2, 8), _at(2, 9)), (_at(3, 8), _at(3, 10))])
    per_day = await agenda.list_free_slots_by_day(_at(1, 0), 4, slot_minutes=30)
    assert len(agenda.reads) == 1
    assert {day.date(): [s["label"] for s in slots] for day, slots in per_day} == {
        _day(1): _ALL,
        _day(2): ["09:00", "09:30"],
        # day 3 is full: not listed at all.
        _day(4): _ALL,
    }


async def test_each_day_is_exactly_what_its_own_time_list_would_say():
    agenda = _Agenda(busy=[(_at(1, 8, 30), _at(1, 9)), (_at(2, 9), _at(2, 9, 30))])
    per_day = await agenda.list_free_slots_by_day(_at(0, 0), 5, slot_minutes=30)
    assert per_day
    for day, slots in per_day:
        assert slots == await agenda.list_free_slots(day, slot_minutes=30, max_slots=96)


async def test_a_weekday_the_service_is_not_done_on_has_no_day():
    blocked = _WEEKDAYS[_day(1).weekday()]
    agenda = _Agenda().with_blocked_weekdays({blocked})
    per_day = await agenda.list_free_slots_by_day(_at(1, 0), 2, slot_minutes=30)
    assert [day.date() for day, _ in per_day] == [_day(2)]


# --- the rules of a slot offer, applied to the whole window --------------------


async def _by_day(agenda, **kw):
    days = await free_slots_by_day(
        agenda, start=_at(1, 0), window_days=1, duration_minutes=30, **kw
    )
    return days[0] if days else None


async def test_a_held_time_is_named_and_never_free():
    day = await _by_day(_Agenda(), holds=[(_at(1, 8, 30), _at(1, 9))])
    assert [s["label"] for s in day.free] == ["08:00", "09:00", "09:30"]
    assert [s["label"] for s in day.held] == ["08:30"]


async def test_a_day_with_only_held_times_is_still_listed():
    day = await _by_day(_Agenda(), holds=[(_at(1, 8), _at(1, 10))])
    assert day.free == [] and [s["label"] for s in day.held] == _ALL


async def test_the_minimum_notice_cuts_the_times_before_it():
    day = await _by_day(_Agenda(), not_before=_at(1, 9))
    assert [s["label"] for s in day.free] == ["09:00", "09:30"]


async def test_the_buffer_pads_a_consultation_and_the_times_start_at_its_end():
    visit = (_at(1, 8), _at(1, 8, 30))
    day = await _by_day(_Agenda(busy=[visit]), buffer_minutes=10, consultations=[visit])
    assert [s["label"] for s in day.free] == ["08:40", "09:10"]


async def test_a_calendar_that_cannot_answer_by_day_says_so():
    bare = SimpleNamespace(tzinfo=_TZ)
    assert (
        await free_slots_by_day(bare, start=_at(1, 0), window_days=1, duration_minutes=30) is None
    )


# --- the card ------------------------------------------------------------------


async def test_the_day_card_carries_the_calendar_with_each_days_times():
    agenda = _Agenda(busy=[(_at(2, 8), _at(2, 9))])
    bubble = await _card(agenda, back_target=fr.BACK_TARGET_SERVICE)
    tomorrow, after = _day(1).isoformat(), _day(2).isoformat()
    assert bubble.calendar_slots[tomorrow] == _ALL
    assert bubble.calendar_slots[after] == ["09:00", "09:30"]
    assert set(bubble.calendar_slots) == set(bubble.calendar_days)
    assert bubble.calendar_days == sorted(bubble.calendar_days)
    assert len(bubble.calendar_days) >= fr.DAY_CALENDAR_WINDOW_DAYS - 1
    # The short list's own read, and ONE more for the calendar.
    assert len(agenda.reads) == 2


async def test_whatsapp_keeps_the_card_it_had():
    bubble = await _card(back_target=fr.BACK_TARGET_SERVICE)
    labels = [row[1] for row in bubble.rows]
    assert fr.LABEL_OTHER_DATE in labels and labels[-1] == fr.LABEL_ANOTHER_SERVICE
    assert bubble.button_label == "Ver dias" and bubble.section_title == "Dias disponíveis"
    assert bubble.body == fr.DAY_PICKER_BODY
    assert bubble.calendar_button_label == "Ver datas"


async def test_the_card_stops_carrying_times_at_its_cap(monkeypatch):
    monkeypatch.setattr(fr, "DAY_CALENDAR_MAX_SLOTS", 10)
    bubble = await _card()
    assert sum(len(times) for times in bubble.calendar_slots.values()) <= 10
    assert 0 < len(bubble.calendar_slots) < len(bubble.calendar_days)
    # The days with times are the FIRST ones; the rest are still on the calendar.
    assert list(bubble.calendar_slots) == bubble.calendar_days[: len(bubble.calendar_slots)]


async def test_the_long_read_failing_leaves_the_short_list_alone():
    bubble = await _card(_Agenda(fail_beyond_days=60))
    assert [row for row in bubble.rows if row[0].startswith("day|")]
    assert bubble.calendar_days == [] and bubble.calendar_slots == {}


async def test_no_failure_of_the_calendar_costs_the_patient_the_card(monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("anything at all")

    monkeypatch.setattr(fr, "free_slots_by_day", broken)
    bubble = await _card()
    assert [row for row in bubble.rows if row[0].startswith("day|")]
    assert bubble.calendar_days == [] and bubble.calendar_slots == {}


class _Gate:
    def __init__(self, windows):
        self._windows = windows

    async def busy_windows(self, professional_id):
        return list(self._windows)


async def test_the_card_names_the_times_another_conversation_holds():
    with fr.booking_gate_scope(_Gate([(_at(1, 8, 30), _at(1, 9))])):
        bubble = await _card()
    tomorrow = _day(1).isoformat()
    assert bubble.calendar_slots[tomorrow] == ["08:00", "09:00", "09:30"]
    assert bubble.calendar_held == {tomorrow: ["08:30"]}


# --- a time picked on the calendar ---------------------------------------------


async def test_a_time_picked_on_the_calendar_goes_straight_to_the_confirmation():
    day = _day(1).isoformat()
    result = await fr.route(_conversation(), _tenant(), _Agenda(), _slot_tap(1, "09:00"))
    assert result.flow_step == fr.STEP_AWAITING_CONFIRMATION
    assert result.flow_selected_day == day
    assert result.flow_selected_slot == f"{day}T09:00"
    assert isinstance(result.bubbles[0], ButtonBubble)
    assert "09:00" in result.bubbles[0].body


@pytest.mark.parametrize("step", [fr.STEP_AWAITING_DAY, fr.STEP_AWAITING_DAY_RETRY])
async def test_a_time_taken_since_the_card_was_drawn_asks_again(step):
    agenda = _Agenda(busy=[(_at(1, 9), _at(1, 9, 30))])
    result = await fr.route(_conversation(flow_step=step), _tenant(), agenda, _slot_tap(1, "09:00"))
    bubble = result.bubbles[0]
    assert result.flow_step == fr.STEP_AWAITING_DAY
    assert result.flow_selected_slot is None
    assert bubble.body.startswith(fr.SLOT_NO_LONGER_FREE_PREFIX)
    # The card that asks again is fresh: the taken time is gone from it.
    assert "09:00" not in bubble.calendar_slots[_day(1).isoformat()]


async def test_a_time_the_agenda_never_offers_is_refused():
    result = await fr.route(_conversation(), _tenant(), _Agenda(), _slot_tap(1, "09:10"))
    assert result.flow_step == fr.STEP_AWAITING_DAY
    assert result.bubbles[0].body.startswith(fr.SLOT_NO_LONGER_FREE_PREFIX)


async def test_a_time_inside_the_minimum_notice_is_refused(monkeypatch):
    monkeypatch.setattr(fr, "_booking_floor", lambda *a, **kw: _at(1, 9, 30))
    early = await fr.route(_conversation(), _tenant(), _Agenda(), _slot_tap(1, "09:00"))
    late = await fr.route(_conversation(), _tenant(), _Agenda(), _slot_tap(1, "09:30"))
    assert early.flow_step == fr.STEP_AWAITING_DAY
    assert late.flow_step == fr.STEP_AWAITING_CONFIRMATION


async def test_a_time_another_conversation_holds_is_refused():
    # `route` publishes its own gate for the turn, so the holds come in through it.
    result = await fr.route(
        _conversation(),
        _tenant(),
        _Agenda(),
        _slot_tap(1, "09:00"),
        gate=_Gate([(_at(1, 9), _at(1, 9, 30))]),
    )
    assert result.flow_step == fr.STEP_AWAITING_DAY
    assert result.bubbles[0].calendar_held == {_day(1).isoformat(): ["09:00"]}


async def test_the_agenda_failing_on_the_check_reaches_a_human():
    result = await fr.route(
        _conversation(), _tenant(), _Agenda(fail_beyond_days=-1), _slot_tap(1, "09:00")
    )
    assert result.action == "calendar_unavailable"


async def test_a_day_the_service_is_not_done_on_answers_with_its_own_line():
    picked: list = []
    result = await fr._handle_day_step(
        _conversation(),
        _tenant(),
        _Agenda(),
        _slot_tap(1, "09:00"),
        duration_minutes=30,
        branch=fr.BOOKING_DAY_BRANCH,
        services=[],
        back_target=None,
        professionals=None,
        refuse_day=lambda day: "Este serviço não é feito nesse dia.",
        pick_slot=picked.append,
    )
    assert picked == []
    assert result.bubbles[0].body.startswith("Este serviço não é feito nesse dia.")


async def test_a_day_tap_still_opens_that_days_time_list():
    body = inbound_routing_text("Seg", fr.calendar_day_row_id(_day(1).isoformat()))
    result = await fr.route(_conversation(), _tenant(), _Agenda(), body)
    assert result.flow_step == fr.STEP_AWAITING_SLOT
    assert result.flow_selected_day == _day(1).isoformat()


def test_only_a_date_with_a_time_reads_as_a_calendar_time():
    assert fr.calendar_slot_tap("x (2027-08-02T09:30)") == datetime(2027, 8, 2, 9, 30)
    assert fr.calendar_slot_tap("x (2027-08-02|0)") is None
    assert fr.calendar_slot_tap("x (2027-08-02)") is None
    assert fr.calendar_slot_tap("2027-08-02T09:30") is None  # typed, not tapped
    assert fr.calendar_slot_tap("x (amanhãT09:30)") is None


# --- rescheduling ---------------------------------------------------------------

_APPT_ID = uuid4()


def _managing():
    return SimpleNamespace(
        id=uuid4(),
        flow_state=FlowState.MANAGE_BOOKING,
        flow_step=fr.STEP_MANAGE_DAY,
        flow_selected_type=None,
        flow_selected_day=None,
        flow_selected_slot=None,
        flow_managing_appointment_id=_APPT_ID,
        flow_selected_professional_id=None,
        flow_selected_insurance=None,
        patient_id=None,
    )


def _appointment():
    start = _at(5, 8)
    return {
        "id": str(_APPT_ID),
        "google_event_id": "evt-mine",
        "appointment_type": "Consulta",
        "start_at": start,
        "end_at": start + timedelta(minutes=30),
    }


async def test_rescheduling_takes_the_day_and_the_time_in_one_tap():
    day = _day(1).isoformat()
    result = await fr.route(
        _managing(),
        _tenant(),
        _Agenda(),
        _slot_tap(1, "09:30"),
        upcoming_appointments=[_appointment()],
    )
    assert result.flow_step == fr.STEP_MANAGE_CONFIRM
    assert result.flow_managing_appointment_id == _APPT_ID
    assert result.flow_selected_day == day
    assert result.flow_selected_slot == f"{day}T09:30"


async def test_rescheduling_to_a_time_that_is_gone_asks_again():
    agenda = _Agenda(busy=[(_at(1, 9, 30), _at(1, 10))])
    result = await fr.route(
        _managing(),
        _tenant(),
        agenda,
        _slot_tap(1, "09:30"),
        upcoming_appointments=[_appointment()],
    )
    assert result.flow_step == fr.STEP_MANAGE_DAY
    assert result.bubbles[0].body.startswith(fr.SLOT_NO_LONGER_FREE_PREFIX)


# --- "Alterar Dados" ------------------------------------------------------------


class _EditAgenda(EditCalendar):
    """The edit suite's agenda, able to answer by day: `times` are the day's free times."""

    def __init__(self, times=("09:00", "09:30")):
        super().__init__()
        self._times = list(times)

    async def list_free_slots_by_day(self, start_day, days, slot_minutes=None, **kw):
        day = start_day.date().isoformat()
        slots = [{"start": f"{day}T{t}", "end": f"{day}T{t}", "label": t} for t in self._times]
        return [(start_day, slots)] if slots else []


async def _edit_day_step(body, *, mode, agenda=None):
    draft = draft_for().with_stage(mode=mode)
    return await edit_step(
        conversation(draft, fr.STEP_EDIT_DAY),
        edit_tenant(),
        body,
        [original_appointment(draft)],
        professionals(),
        context(agenda or _EditAgenda()),
    )


def _edit_tap(label: str) -> str:
    return inbound_routing_text("🗓️ dia", fr.calendar_slot_row_id("2030-10-22", label))


@pytest.mark.parametrize("mode", ["date", "time", "reslot"])
async def test_editing_takes_the_day_and_the_time_in_one_tap(mode):
    result = await _edit_day_step(_edit_tap("09:30"), mode=mode)
    assert result.flow_step == fr.STEP_EDIT_CONFIRM
    draft = EditDraft.from_json(result.flow_edit_draft)
    assert draft.current["start_at"] == "2030-10-22T09:30"
    assert draft.current["end_at"] == "2030-10-22T10:10"  # the 40-minute service


async def test_editing_to_a_time_that_is_gone_asks_again():
    result = await _edit_day_step(_edit_tap("11:00"), mode="date")
    assert result.flow_step == fr.STEP_EDIT_DAY
    assert result.bubbles[0].body.startswith(fr.SLOT_NO_LONGER_FREE_PREFIX)
    assert EditDraft.from_json(result.flow_edit_draft).current["start_at"] == "2030-10-15T15:20"


async def test_a_day_alone_still_asks_whether_the_time_changes_too():
    body = inbound_routing_text("Ter", fr.calendar_day_row_id("2030-10-22"))
    result = await _edit_day_step(body, mode="date")
    assert result.flow_step == fr.STEP_EDIT_TIME_TOO


# --- from the bubble to the wire ------------------------------------------------

_DAYS = ["2027-08-02", "2027-08-04"]
_SLOTS = {"2027-08-02": ["09:00", "09:30"], "2027-08-04": ["14:00"]}


def _record(**kw):
    return interactive_list_record(
        "Corpo", "Ver datas", [("day|2027-08-02|0", "Seg", None)], "Datas", **kw
    )


def test_the_record_carries_the_times_under_its_days():
    record = _record(
        calendar_days=_DAYS, calendar_slots=_SLOTS, calendar_held={"2027-08-02": ["10:00"]}
    )
    assert record["calendar"] == {"days": _DAYS, "slots": _SLOTS, "held": {"2027-08-02": ["10:00"]}}
    read = InteractiveRead.model_validate(record)
    assert read.calendar.slots == _SLOTS and read.calendar.held == {"2027-08-02": ["10:00"]}


def test_times_of_a_day_the_card_does_not_offer_are_dropped():
    record = _record(calendar_days=_DAYS, calendar_slots={**_SLOTS, "2027-08-09": ["08:00"]})
    assert set(record["calendar"]["slots"]) == set(_DAYS)


def test_a_card_with_days_only_is_what_it_was():
    assert _record(calendar_days=_DAYS)["calendar"] == {"days": _DAYS}
    assert InteractiveRead.model_validate(_record(calendar_days=_DAYS)).calendar.slots == {}
    assert "calendar" not in _record(calendar_slots=_SLOTS)


def test_a_time_on_the_card_is_a_valid_tap_and_any_other_is_not():
    offered = offered_reply_ids([{"options": [], "calendar": {"days": _DAYS, "slots": _SLOTS}}])
    assert fr.calendar_slot_row_id("2027-08-02", "09:30") in offered
    assert fr.calendar_slot_row_id("2027-08-04", "14:00") in offered
    assert fr.calendar_slot_row_id("2027-08-02", "14:00") not in offered
    assert fr.calendar_slot_row_id("2027-08-03", "09:00") not in offered


@pytest.mark.parametrize(
    "slots",
    [
        None,
        "x",
        ["09:00"],
        {"2027-08-02": "09:00"},
        {"2027-08-02": [9, None]},
        {"2027-08-09": ["09:00"]},
    ],
)
def test_malformed_times_offer_nothing_more_than_the_days(slots):
    offered = offered_reply_ids([{"options": [], "calendar": {"days": _DAYS, "slots": slots}}])
    assert offered == {fr.calendar_day_row_id(day) for day in _DAYS}


def test_the_tap_comes_back_as_the_slot_the_time_list_would_send():
    body = inbound_routing_text(
        "🗓️ Seg, 02/08 às 09:30", fr.calendar_slot_row_id("2027-08-02", "09:30")
    )
    assert fr._slot_iso_from_body(body) == datetime(2027, 8, 2, 9, 30)


class _Recorder:
    def __init__(self, **attrs):
        self.calls = []
        for key, value in attrs.items():
            setattr(self, key, value)

    async def send_list(self, **kw):
        self.calls.append(kw)
        return {}


async def test_only_a_channel_that_draws_a_calendar_receives_the_times_and_its_labels():
    bubble = SlotsBubble(
        body="b",
        rows=[("a", "A")],
        button_label="Ver dias",
        section_title="Dias disponíveis",
        calendar_days=_DAYS,
        calendar_slots=_SLOTS,
        calendar_held={"2027-08-02": ["10:00"]},
        calendar_button_label="Ver datas",
        calendar_section_title="Datas disponíveis",
    )
    portal, whatsapp = _Recorder(SUPPORTS_CALENDAR=True), _Recorder()
    await _send_bubble(portal, "to", bubble)
    await _send_bubble(whatsapp, "to", bubble)
    sent = portal.calls[0]
    assert sent["calendar_slots"] == _SLOTS and sent["calendar_held"] == {"2027-08-02": ["10:00"]}
    assert (sent["button_label"], sent["section_title"]) == ("Ver datas", "Datas disponíveis")
    plain = whatsapp.calls[0]
    assert not {"calendar_days", "calendar_slots", "calendar_held"} & set(plain)
    assert (plain["button_label"], plain["section_title"]) == ("Ver dias", "Dias disponíveis")
