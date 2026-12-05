"""Parse the agent's text output into a sequence of WhatsApp message bubbles.

The LLM emits a simple markup that the worker turns into one or more sends:

    Plain text bubble 1.

    ---

    Plain text bubble 2.

    [CONFIRM]
    Body of the confirm card.
    [/CONFIRM]

    [SLOTS]
    2026-05-29T14:00|14:00
    2026-05-29T15:00|15:00
    [/SLOTS]

Each bubble becomes one outbound WhatsApp message: plain text, an interactive
reply-button card (Confirmar / Cancelar) or an interactive list of selectable
slot rows. Malformed markup falls back to a plain-text bubble so a bad LLM
turn still reaches the patient.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from secretaria.core.whatsapp_limits import (
    EMOJI_SCHEDULE,
    MAX_LIST_ROWS,
    decorate_and_truncate,
)

# Product caps on how much WE choose to send per turn. These are ours, not
# Meta's, which is why they live here: a text message may carry 4096 characters
# but a wall of text is a bad answer, so a bubble stops at 1024.
MAX_BUBBLES_PER_TURN = 4
MAX_TEXT_BUBBLE_CHARS = 1024
MAX_BUTTON_BODY_CHARS = 1024
MAX_LIST_BODY_CHARS = 1024

# `MAX_LIST_ROWS` is NOT one of ours - it is Meta's hard cap, and it used to be
# re-declared here as a second `= 10` beside the copy in core/whatsapp_limits.py
# that flow_router and the WhatsApp client already read. Re-exported instead of
# redefined so `from secretaria.ai.formatter import MAX_LIST_ROWS` keeps working
# (tests/test_flow_day_picker.py) while there is only one place to change it.

# Deterministic IDs the webhook parser maps back to plain text.
BUTTON_ID_CONFIRM = "confirm_yes"
BUTTON_ID_CANCEL = "confirm_no"
SLOT_ID_PREFIX = "slot|"

# Block markup recognised in the LLM output.
_CONFIRM_RE = re.compile(r"\[CONFIRM\](.*?)\[/CONFIRM\]", re.DOTALL | re.IGNORECASE)
_SLOTS_RE = re.compile(r"\[SLOTS\](.*?)\[/SLOTS\]", re.DOTALL | re.IGNORECASE)
_BUBBLE_SEPARATOR_RE = re.compile(r"^\s*---+\s*$", re.MULTILINE)


@dataclass
class TextBubble:
    kind: Literal["text"] = "text"
    body: str = ""


@dataclass
class ButtonBubble:
    body: str
    kind: Literal["buttons"] = "buttons"
    confirm_label: str = "Confirmar"
    cancel_label: str = "Cancelar"


# Rows on a paged card's first page and per options request (services/list_options.py).
OPTION_PAGE_SIZE = 10


@dataclass
class OptionSource:
    """Where a catalogue list's rows come from, for a channel that pages it (TASK-082).

    `kind` is "service" | "professional" | "insurance"; `scope` is the server-only
    pointer `services/list_options.py::resolve` rebuilds the list from (never sent to a
    browser); `items` is the WHOLE ordered list as Portal rows (full titles, no cap);
    `pinned` are the fixed rows ("Não sei", "Particular", "Outro") drawn after it.
    `has_clinic_notes` (convênio lists only, TASK-085 R U1b): whether any listed plan carries
    the clinic's own note - the Portal shows "Ver regras de pagamento dos convênios" only
    then; None on every other kind. TASK-090: the notes no longer exist, so it is always False
    on a convênio card (kept only for deploy-window compatibility; follow-up: remove it with the
    BMF sheet).
    WhatsApp ignores all of this and sends `SlotsBubble.rows`, exactly as before.
    """

    kind: str
    scope: dict
    items: list[tuple] = field(default_factory=list)
    pinned: list[tuple] = field(default_factory=list)
    has_clinic_notes: bool | None = None


@dataclass
class SlotsBubble:
    body: str
    # Each row is (id, title) or (id, title, description) — the optional third
    # element is the WhatsApp list-row subtitle (send_list caps it at 72 chars).
    # 2-tuples remain the common case; senders must treat the description as
    # absent when the tuple has only two elements.
    rows: list[tuple] = field(default_factory=list)
    kind: Literal["slots"] = "slots"
    button_label: str = "Ver horários"
    section_title: str = "Horários livres"
    # ISO dates a channel able to draw a calendar offers on it (`SUPPORTS_CALENDAR`). The rows
    # stay the card for every other channel, and the WhatsApp cap of 10 rows still holds.
    calendar_days: list[str] = field(default_factory=list)
    # The times under each of those days ("HH:MM", keyed by ISO date), so the calendar shows
    # them the moment a day is tapped, and the ones another conversation holds (shown, not
    # pickable). A day without an entry in `calendar_slots` answers with the day tap.
    calendar_slots: dict[str, list[str]] = field(default_factory=dict)
    calendar_held: dict[str, list[str]] = field(default_factory=dict)
    # What the card's button and sheet say on a channel that draws the calendar, where the
    # card opens dates and not the rows' short list. Empty: the labels above.
    calendar_button_label: str = ""
    calendar_section_title: str = ""
    # A catalogue list a channel with `SUPPORTS_OPTION_SOURCE` pages instead of cutting
    # (workers/shared/bubbles.py::_send_bubble). None for every other list.
    source: OptionSource | None = None


Bubble = TextBubble | ButtonBubble | SlotsBubble


def parse(reply: str) -> list[Bubble]:
    """Turn an LLM reply string into a list of `Bubble`s.

    Order of operations:
      1. Pull out every `[SLOTS]` and `[CONFIRM]` block in source order.
      2. The remaining text is split into text bubbles on `---` separators
         and on the gaps where the blocks used to be.
      3. Empty bubbles, sole-emoji bubbles and bubbles past the per-turn cap
         are dropped or merged so we never spam the patient.
    """
    reply = (reply or "").strip()
    if not reply:
        return []

    bubbles: list[Bubble] = []
    cursor = 0
    # Each span is (start, end, bubble_or_None). A None bubble means the
    # span was a markup block but its body was empty/malformed — we still
    # consume the source range so the raw tags never leak into a text bubble.
    spans: list[tuple[int, int, Bubble | None]] = []

    for match in _CONFIRM_RE.finditer(reply):
        body = _clean(match.group(1))
        bubble: Bubble | None = (
            ButtonBubble(body=body[:MAX_BUTTON_BODY_CHARS]) if body else None
        )
        spans.append((match.start(), match.end(), bubble))

    for match in _SLOTS_RE.finditer(reply):
        rows = _parse_slot_rows(match.group(1))
        bubble = SlotsBubble(body="", rows=rows) if rows else None
        spans.append((match.start(), match.end(), bubble))

    spans.sort(key=lambda s: s[0])

    for start, end, bubble in spans:
        for text in _split_text(reply[cursor:start]):
            bubbles.append(TextBubble(body=text))
        if bubble is not None:
            if isinstance(bubble, SlotsBubble):
                body = _pop_preceding_text_for(bubbles)
                bubble.body = body or "Escolha um horário:"
            bubbles.append(bubble)
        cursor = end

    for text in _split_text(reply[cursor:]):
        bubbles.append(TextBubble(body=text))

    return _finalise(bubbles)


def _split_text(chunk: str) -> list[str]:
    """Split a free-text chunk into one or more text bubbles on `---`."""
    chunk = chunk.strip()
    if not chunk:
        return []
    parts = _BUBBLE_SEPARATOR_RE.split(chunk)
    out: list[str] = []
    for part in parts:
        cleaned = _clean(part)
        if cleaned:
            out.append(cleaned[:MAX_TEXT_BUBBLE_CHARS])
    return out


def _clean(text: str) -> str:
    """Trim trailing blank lines and normalise WhatsApp-unfriendly spacing.

    WhatsApp shows leading/trailing whitespace literally and collapses 3+
    consecutive newlines into one big gap, so we normalise here.
    """
    text = whatsapp_markup(text.strip())
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


_MARKDOWN_BOLD = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", re.DOTALL)


def whatsapp_markup(text: str) -> str:
    """Markdown bold (`**x**`) as WhatsApp bold (`*x*`).

    Both channels bold ONE pair of asterisks; a Markdown pair prints the outer
    ones (the Portal showed "*23/10*" to a patient, Claude Haiku 5.5, 2026-10-21).
    Done here so no model has to remember the convention.
    """
    return _MARKDOWN_BOLD.sub(r"*\1*", text)


def _parse_slot_rows(block: str) -> list[tuple[str, str]]:
    """Each non-empty line is `<id>|<label>`; malformed lines are skipped.

    The label is cut to MAX_LIST_ROW_TITLE_CHARS here, at the parse, rather than
    left for `WhatsAppClient.send_list` to cut at the very end. The system
    prompt now states the limit outright (ai/prompts.py, block B), so this is
    the backstop for a model that ignores it - and cutting on the way in means
    an over-long label never travels the rest of the pipeline, never reaches a
    log line, and never lands in a bubble some other caller renders.

    Safe to truncate because the label is NOT the key: `slot|` is in
    `_PAYLOAD_ROW_PREFIXES` (schemas/webhook.py), so a tap arrives as
    "<label> (<iso datetime>)" and the ISO is what identifies the slot.

    The calendar emoji is applied HERE too, not asked of the model. The system
    prompt states the shape and the shorter budget (block B), but a slot list is
    the one screen the LLM can build itself, and a screen that looks different
    depending on which brain drew it is exactly the inconsistency FEAT 44 set
    out to remove. Same "code guarantees it, the model does not have to
    remember" reasoning as the cut itself - and the label's non-key status is
    what lets `decorate_and_truncate` spend the emoji's three characters out of
    the label instead of dropping the emoji on a long one.
    """
    rows: list[tuple[str, str]] = []
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "|" not in line:
            continue
        slot_id, _, label = line.partition("|")
        slot_id = slot_id.strip()
        label = decorate_and_truncate(EMOJI_SCHEDULE, label)
        if not slot_id or not label:
            continue
        rows.append((f"{SLOT_ID_PREFIX}{slot_id}", label))
        if len(rows) == MAX_LIST_ROWS:
            break
    return rows


def _pop_preceding_text_for(bubbles: list[Bubble]) -> str:
    """Promote the last short text bubble into the slot card's header.

    A list message already has its own body line, so the bubble that
    introduced it ("estes são os horários livres em 29/05:") reads better
    as the list's header than as a separate WhatsApp message.
    """
    if not bubbles:
        return ""
    last = bubbles[-1]
    if isinstance(last, TextBubble) and len(last.body) <= MAX_LIST_BODY_CHARS:
        bubbles.pop()
        return last.body
    return ""


_EMOJI_ONLY_RE = re.compile(
    r"^[\s☀-➿\U0001F300-\U0001FAFF‍️]+$"
)


def _finalise(bubbles: list[Bubble]) -> list[Bubble]:
    """Drop empty/emoji-only bubbles and merge tails beyond the cap."""
    filtered: list[Bubble] = []
    for bubble in bubbles:
        if isinstance(bubble, TextBubble):
            if not bubble.body or _EMOJI_ONLY_RE.match(bubble.body):
                continue
        filtered.append(bubble)

    if len(filtered) <= MAX_BUBBLES_PER_TURN:
        return filtered

    head = filtered[: MAX_BUBBLES_PER_TURN - 1]
    tail = filtered[MAX_BUBBLES_PER_TURN - 1 :]
    merged_text_parts: list[str] = []
    interactive_tail: list[Bubble] = []
    for bubble in tail:
        if isinstance(bubble, TextBubble):
            merged_text_parts.append(bubble.body)
        else:
            interactive_tail.append(bubble)
    if merged_text_parts:
        head.append(TextBubble(body=" ".join(merged_text_parts)[:MAX_TEXT_BUBBLE_CHARS]))
    head.extend(interactive_tail[:1])
    return head[:MAX_BUBBLES_PER_TURN]
