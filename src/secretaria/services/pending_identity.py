"""The two inline identity steps a Brain-Message visitor goes through, and their wire leg.

WhatsApp does not appear anywhere in this module, and that is the point: on
WhatsApp the phone number IS the identity, delivered by Meta and already proven
before the first message reaches us. A Brain-Message visitor arrives with
nothing — brain-api opened a "pending visit" for their browser and handed
secretarIA a `patient_ref` that names a row with no address on it
(`brain-api/docs/CHECKPOINT_portal_sessao_pendente.md` §3). So the address has
to be collected IN the conversation, and proven in the conversation, and this
module is the only place that knows it.

## The order the owner fixed (2026-09-16), and why it is not negotiable here

    link -> chat -> greeting (no LGPD) -> e-mail -> LGPD -> booking -> code

The e-mail is asked BEFORE the LGPD notice and the code is asked AFTER the
appointment is already committed. Both positions are product decisions, not
implementation ones: the appointment must not depend on a code
(`PLANO_LOGIN_SEM_GATE_PACIENTE_NOVO.md`, "Decisões de produto fechadas"), and
the greeting must not arrive welded to a consent wall.

## Claimed vs. proven

`claim_email` writes the address onto the VISIT, never onto an identity and
never onto an account. It is the patient's word for it. `verify_code` is what
turns that word into an account, and until it happens the address is invisible
to every query that means "this person's clinics" — brain-api enforces that,
not us (CHECKPOINT §3).

That split is also why `request_code` takes NO address. A caller that could
name the inbox to mail would be a caller that could aim a code at any inbox;
brain-api reads the one the visit already claimed (CHECKPOINT §6.1). The same
reasoning applies one hop earlier, here: `claim_email` is reachable only from
the conversation that typed the address, keyed on the `external_id` that
conversation already owns.

## Fail-closed, and what "closed" means for each call

Every function returns an outcome enum and NEVER raises — same contract as
`services/precheck.py`, whose shape this module deliberately mirrors. What
differs is what the caller does with a failure, and the three are not alike:

  * `claim_email` UNAVAILABLE -> the conversation stays before LGPD and asks
    again later. The owner's order is strict: the notice only follows a claim
    brain-api actually acknowledged.
  * `request_code` UNAVAILABLE -> no code notice is sent at all. The
    appointment is already committed; a promise of a code that never arrives is
    worse than silence (same reasoning as `plugins/precheck_handoff.py`).
  * `verify_code` UNAVAILABLE -> the patient is told the account could not be
    activated right now AND that the appointment stands, because they are
    staring at a prompt they just answered.

## The masked address, and why it is checked on the way IN

`request_code` came back with a bare status until TASK-003 §3 added
`email_masked` to it. That value is the only part of this whole module that
reaches the patient's transcript verbatim, so it is validated here
(`masked_email_or_none`) before anything is allowed to render it: it must
LOOK masked. brain-api is the one that masks, and this is not distrust of
it so much as a refusal to let one bug over there become a permanent row in
`messages` over here. An absent or malformed mask silently falls back to
wording that names no inbox at all — never to a guess.

## What is never logged

No address, ever — not even hashed, which is the one difference from
`services/precheck.py::_phone_hash`. A hashed phone number is useful there
because the same number recurs across handoffs and a hash lets two log lines be
tied together without storing the number. Nothing here needs that tie: one
address belongs to one visit, and the visit already has an id worth logging.
No code either, in any state — a six-digit secret with a ten-minute life is
exactly the thing a log aggregator should never see. The MASK is not logged
either: it is a fragment of the same address, and a log line only ever
records whether one arrived (`has_email_mask`), never its characters.
"""

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

import httpx
from cryptography.fernet import Fernet, InvalidToken

from secretaria.config import get_settings
from secretaria.core.logging import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Copy (pure)
# ---------------------------------------------------------------------------
# Message 2 of a Brain-Message first contact: it takes the slot the LGPD notice
# holds on WhatsApp, and the LGPD notice moves one message later. Button-free
# on purpose, exactly like the greeting that precedes it — there is nothing to
# tap, the answer is typed.
EMAIL_REQUEST_MESSAGE = (
    "📧 Antes de continuarmos, qual é o seu *e-mail*?\n\n"
    "Uso ele para guardar esta conversa e te enviar as confirmações do seu "
    "agendamento.\n\n"
    "✍️ É só digitar aqui."
)

# The re-ask. Says what was wrong (the SHAPE, not the address — we never echo
# what they typed back at them, because a mistyped address is often a real
# address belonging to someone else) and shows the shape expected.
EMAIL_INVALID_MESSAGE = (
    "Hmm, não consegui ler esse e-mail. 😕\n\n"
    "✍️ Pode digitar de novo? Assim, por exemplo: nome@email.com"
)

# The address was syntactically valid, but brain-api did not acknowledge the
# claim. Do not echo it (a typo can be somebody else's real address) and do not
# advance to LGPD: the product order is claim -> consent, not best effort.
EMAIL_CLAIM_RETRY_MESSAGE = (
    "Não consegui salvar seu e-mail agora. 😕\n\n"
    "✍️ Pode tentar digitá-lo novamente em alguns instantes?"
)

EMAIL_PAUSED_MESSAGE = (
    "Tudo bem, seu atendimento ficou pausado.\n\n"
    "Quando quiser continuar, é só mandar uma nova mensagem por aqui."
)

# Sent by `plugins/pending_identity.py` right after an appointment is committed
# for a visitor who has not proven their address yet.
#
# It opens by confirming the appointment on purpose. This message arrives
# unrequested, immediately after a booking, and asks for a secret — the exact
# shape of a scam. Leading with the thing the patient just did, and saying the
# appointment is already done, is what makes the ask legible.
#
# This is the FALLBACK wording: the one used when brain-api did not tell us
# which inbox the code went to. It names no address at all rather than
# inventing one — "o e-mail que você me passou" is true whatever was claimed.
CODE_NOTICE_MESSAGE = (
    "🔐 Sua consulta já está confirmada! ✅\n\n"
    "Para você conseguir voltar a esta conversa depois, de qualquer aparelho, "
    "enviei um código de *6 dígitos* para o e-mail que você me passou.\n\n"
    "✍️ Digite o código aqui para ativar sua conta."
)

# The same notice when brain-api DID hand back a masked address. Saying which
# inbox to look in is the whole reason the mask exists: the patient typed the
# address minutes ago and a code arriving at an inbox they cannot name is the
# single most common reason the step is abandoned.
_CODE_NOTICE_MASKED_MESSAGE = (
    "🔐 Sua consulta já está confirmada! ✅\n\n"
    "Para você conseguir voltar a esta conversa depois, de qualquer aparelho, "
    "enviei um código de *6 dígitos* para {email_masked}.\n\n"
    "✍️ Digite o código aqui para ativar sua conta."
)

# The three buttons the notice carries, in the order the owner listed them.
# Ids are stable strings, NOT positions: they are what comes back from the
# patient's tap (already revalidated against the cards this conversation
# offered, `workers/tasks.py::_validated_brain_message_reply_id`), and the
# router branches on the id alone — never on the label, which is display text
# that a copy change may move at any time.
IDENTITY_BACK_ACTION = "identity_back"
IDENTITY_RESEND_ACTION = "identity_resend"
IDENTITY_CHANGE_EMAIL_ACTION = "identity_change_email"
IDENTITY_MISSING_CODE_ACTION = "identity_missing_code"

CODE_NOTICE_BUTTONS: tuple[tuple[str, str], ...] = (
    (IDENTITY_CHANGE_EMAIL_ACTION, "📩 Mudar e-mail"),
    (IDENTITY_RESEND_ACTION, "↩️ Reenviar código"),
    # Fits the shared 20-character button-label limit.
    (IDENTITY_MISSING_CODE_ACTION, "Não recebi o código"),
)
EXISTING_ACCOUNT_CODE_BUTTONS = CODE_NOTICE_BUTTONS

# Older cards still in the transcript keep their back action.
_IDENTITY_ACTIONS = frozenset(action for action, _ in CODE_NOTICE_BUTTONS) | {IDENTITY_BACK_ACTION}


def identity_action_or_none(reply_id: str | None) -> str | None:
    """The code-notice action `reply_id` names, or None for anything else.

    Pure. Keeps the id vocabulary in the module that owns the card, so a
    fourth button is added in one place rather than in the router's `if`
    ladder as well.
    """
    return reply_id if reply_id in _IDENTITY_ACTIONS else None


# What a masked address looks like, per the brain-api contract (§3 of
# TASK-003): first character + `***` + last character of the local part, `@`,
# then the whole domain. A one-character local part becomes `a***@dominio`.
#
# This is checked HERE, on the way in, and that check is a safety property and
# not tidiness: `email_masked` is the only field of this contract whose value
# ends up verbatim in the patient's transcript, and the transcript is exactly
# where a raw address must never appear. A brain-api that one day sends the
# full address — a bug, a rollback, a mis-merge — must not be able to write it
# into `messages` through us. Anything that is not visibly masked is dropped
# and the fallback wording is used instead.
_MASKED_EMAIL_RE = re.compile(r"^[^@\s]*\*\*\*[^@\s]*@[^@\s]+$")


def masked_email_or_none(value: str | None) -> str | None:
    """`value` if it is a MASKED address we may show, else None.

    A SHAPE check, not a proof: a real address whose local part happened to
    contain `***` would pass. That is accepted deliberately — the input comes
    from a sibling service over an authenticated internal call, not from a
    patient, so the threat modelled here is a masking BUG upstream, not an
    attacker choosing the string. The check is what stops the ordinary version
    of that bug (masking silently turned off, a rollback to a build that sent
    the raw address) from writing an inbox into `messages`.

    Pure apart from one log line, which records only that a value was refused
    — never the value, which is precisely the thing we are refusing to let
    out.
    """
    candidate = (value or "").strip()
    if not candidate:
        return None
    if len(candidate) > 254 or not _MASKED_EMAIL_RE.match(candidate):
        logger.warning("pending_code_email_mask_rejected", length=len(candidate))
        return None
    return candidate


def code_notice_body(email_masked: str | None) -> str:
    """The code notice, naming the masked inbox when we have one.

    Pure. Degrades to `CODE_NOTICE_MESSAGE` for an absent OR unacceptable
    mask, so a brain-api that predates the field — and one that sends a
    malformed value — both produce today's message rather than an empty slot
    or a leak.
    """
    masked = masked_email_or_none(email_masked)
    if masked is None:
        return CODE_NOTICE_MESSAGE
    return _CODE_NOTICE_MASKED_MESSAGE.format(email_masked=masked)


# ---------------------------------------------------------------------------
# The GATE wording (2026-09-20) — the code now comes BEFORE the appointment
# ---------------------------------------------------------------------------
#
# `CODE_NOTICE_MESSAGE` above opens with "Sua consulta já está confirmada!" and
# that sentence is now FALSE at the moment the code is asked for: nothing has
# been committed yet, the slot is only reserved. The two wordings therefore
# coexist on purpose and are NOT interchangeable —
#
#   CODE_NOTICE_MESSAGE      the appointment exists; the code is an offer.
#                            Still reached by the reactivation and resend legs
#                            of a conversation whose booking was committed
#                            before this feature shipped, and by any booking
#                            the gate stood down on (see BookingGate's
#                            fail-open contract).
#   booking_gate_body()      the appointment does NOT exist yet; the code is
#                            what creates it.
#
# The first sentence is the owner's, verbatim, and a test pins it.
BOOKING_GATE_SENTENCE = (
    "Para registrá-lo(a) no sistema e confirmar a sua consulta, verifique o "
    "*código de 6 dígitos* que chegou no seu e-mail."
)

# The slot the patient chose, and what is still missing. TASK-072 (owner,
# 2026-10-29): NO slot is kept for anybody for a period of time, so the notice
# must never promise one ("Guardei o horário ... por 10 minutos" is gone). The
# choice travels with the patient; the slot is re-checked when the booking is
# written (`workers/shared/booking_hold.py::_promote_booking_hold`).
_BOOKING_GATE_SLOT_LINE = (
    "📅 Horário escolhido: *{when}*. Só falta confirmar o seu e-mail para finalizar o agendamento."
)

# The webmail each masked domain belongs to. Deliberately short: it covers the
# Brazilian consumer inboxes that actually show up, and an unknown domain gets
# no link at all. Guessing `https://<domain>` for an unrecognised domain would
# put an unvalidated, patient-influenced string into a clickable position in
# the transcript, which is a worse trade than one missing link.
_PROVIDERS: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("gmail.com", "googlemail.com"), "Gmail", "https://mail.google.com/"),
    (
        ("outlook.com", "hotmail.com", "live.com", "msn.com", "outlook.com.br", "hotmail.com.br"),
        "Outlook",
        "https://outlook.live.com/mail/",
    ),
    (("yahoo.com", "yahoo.com.br", "ymail.com"), "Yahoo Mail", "https://mail.yahoo.com/"),
    (("icloud.com", "me.com", "mac.com"), "iCloud Mail", "https://www.icloud.com/mail"),
    (("uol.com.br", "bol.com.br"), "UOL Mail", "https://email.uol.com.br/"),
    (("terra.com.br",), "Terra Mail", "https://mail.terra.com.br/"),
    (("proton.me", "protonmail.com", "pm.me"), "Proton Mail", "https://mail.proton.me/"),
    (("zoho.com",), "Zoho Mail", "https://mail.zoho.com/"),
)


def provider_link(email_masked: str | None) -> tuple[str, str] | None:
    """(provider name, webmail URL) for a MASKED address, or None.

    Derived from the mask, never from the address: brain-api's mask keeps the
    domain intact (`a***a@gmail.com`), so the inbox can be named and linked
    without this service ever holding the real address — which is the whole
    reason the mask is the only form allowed in here. An address that does not
    survive `masked_email_or_none` produces None, so the leak check guards the
    link exactly as it guards the text.
    """
    masked = masked_email_or_none(email_masked)
    if masked is None:
        return None
    domain = masked.rsplit("@", 1)[-1].casefold()
    for suffixes, name, url in _PROVIDERS:
        if any(domain == suffix or domain.endswith("." + suffix) for suffix in suffixes):
            return name, url
    return None


def booking_gate_body(email_masked: str | None, *, when: str | None = None) -> str:
    """The gate notice: the owner's sentence, the inbox, the link, the chosen slot.

    Pure. Every part after the first sentence is optional and disappears
    cleanly when its input is missing, so a brain-api that sends no mask, an
    unrecognised e-mail provider and a caller with no window to quote all
    produce a shorter but still correct message rather than an empty slot.

    The "Abrir e-mail" affordance ships as a LINK, not as a fourth button. The
    card this notice carries is the TASK-003 three-button card, and three is
    the cap the reply-button format allows; adding a URL button would also need
    rendering work in Brain-Message-Frontend, which the prompt that ordered
    this change puts explicitly out of scope. The provider LOGO asked for in
    that prompt needs the same frontend work and is recorded as a pendência in
    `docs/CHECKPOINT_secretaria_booking_code_gate.md`.
    """
    parts = [BOOKING_GATE_SENTENCE]
    parts.extend(_booking_gate_details(email_masked, when=when))
    return "\n\n".join(parts)


def _booking_gate_details(email_masked: str | None, *, when: str | None) -> list[str]:
    """The inbox / link / chosen-slot paragraphs, in order. Pure."""
    parts: list[str] = []
    masked = masked_email_or_none(email_masked)
    if masked is not None:
        parts.append(f"📩 Enviei para {masked}.")
    provider = provider_link(email_masked)
    if provider is not None:
        name, url = provider
        parts.append(f"Abrir o {name}:\n{url}")
    if when:
        parts.append(_BOOKING_GATE_SLOT_LINE.format(when=when))
    return parts


# The patient typed something that is not six digits WHILE their chosen slot is
# waiting on the code. Before the gate existed this ended the wait (the account
# was an offer); now leaving would cost them the booking, so the wait is repeated instead
# — with the card, whose "⬅️ Voltar" button is the explicit exit that keeps the
# conversation from being stuck. See `workers/tasks.py`'s identity gate.
BOOKING_GATE_REPROMPT_SENTENCE = (
    "Ainda preciso do *código de 6 dígitos* para confirmar a sua consulta."
)


def booking_gate_reprompt_body(email_masked: str | None, *, when: str | None = None) -> str:
    """The same notice, re-asked, naming the slot the code will book."""
    parts = [BOOKING_GATE_REPROMPT_SENTENCE]
    parts.extend(_booking_gate_details(email_masked, when=when))
    return "\n\n".join(parts)


# The reservation ran out before the code arrived. Says the one thing the
# patient can act on (the slot is free again, pick another) and never claims an
# appointment that does not exist.
BOOKING_HOLD_EXPIRED_MESSAGE = (
    "⌛ O horário que eu tinha guardado para você expirou, então ele voltou a "
    "ficar disponível para outras pessoas.\n\n"
    "Sua conta está ativa — é só escolher um novo horário quando quiser. "
    "Digite *menu* para começar de novo."
)

# Somebody else is holding the exact window this patient just confirmed. Short
# and free of blame: from the patient's seat this is indistinguishable from the
# slot having been booked a second earlier, which is a thing that already
# happens today.
BOOKING_SLOT_TAKEN_MESSAGE = (
    "Poxa, alguém acabou de reservar esse horário. 😕\n\nQuer escolher outro?"
)


# ---------------------------------------------------------------------------
# The KNOWN-ADDRESS wording (2026-09-21) — the e-mail already has an account
# ---------------------------------------------------------------------------
#
# A third wording for the same three-button card, and like the two above it is
# NOT interchangeable with them: here there is no appointment at all (not
# committed, not reserved) and no consent yet — the visitor just typed an
# address brain-api recognised (`ClaimResult.account_exists`). So the card must
# not mention a consultation. The first sentence is the owner's ("seu e-mail já
# está no nosso sistema, digite o código de 6 dígitos que mandamos para ...").
# It names the inbox with the MASK brain-api returned on the claim, never with
# the address this conversation captured: the mask is the only form allowed in
# the transcript, and it is the same string the code request returns.
EXISTING_ACCOUNT_SENTENCE = "📧 Seu e-mail já está no nosso sistema! 🙌"

_EXISTING_ACCOUNT_CODE_LINE = (
    "🔐 Para confirmar que é você, enviei um *código de 6 dígitos* para {inbox}."
)


def existing_account_code_body(email_masked: str | None) -> str:
    """The code card for a visitor whose address already has an account.

    Pure. Names the masked inbox when there is a valid one and says "o seu
    e-mail" otherwise — never a guess, same degradation as `code_notice_body`.
    The provider link rides along exactly as on the booking gate, because the
    patient's next move is the same: open the inbox.
    """
    masked = masked_email_or_none(email_masked)
    parts = [
        EXISTING_ACCOUNT_SENTENCE,
        _EXISTING_ACCOUNT_CODE_LINE.format(inbox=masked or "o seu e-mail"),
    ]
    provider = provider_link(masked)
    if provider is not None:
        name, url = provider
        parts.append(f"Abrir o {name}:\n{url}")
    parts.append("✍️ Digite o código aqui.")
    return "\n\n".join(parts)


# A dead end on the known-address code (brain-api unreachable, visit gone,
# code not mailed). `CODE_GIVE_UP_MESSAGE` would say "sua consulta continua
# marcada", which is false here: there is no consultation. The conversation
# simply continues as a new visitor would — the LGPD notice follows this line.
ACCOUNT_CODE_GIVE_UP_MESSAGE = (
    "Não consegui confirmar o seu código agora. 😕\n\n"
    "Sem problema: podemos seguir com o seu atendimento por aqui mesmo."
)


CODE_ACCEPTED_MESSAGE = "✅ Tudo certo, sua conta está ativa! Esta conversa fica salva para você."

# Wrong or expired code. Does NOT say how many attempts are left: the budget is
# brain-api's (5 per challenge) and mirroring a number we do not own here would
# be a second source of truth that drifts on its first change.
CODE_INVALID_MESSAGE = (
    "❌ Esse código não confere, ou já expirou.\n\n"
    "✍️ Confira o e-mail e digite os 6 dígitos de novo."
)

# Every dead end that is not "wrong code": brain-api unreachable, the attempt
# budget spent, the visit gone. One message for all of them, and it says the
# appointment stands — that is the fact the patient actually needs, and the
# reason for the dead end is not something they can act on.
#
# ONLY when an appointment really stands (`code_give_up_message`). Since the
# gate (`docs/CHECKPOINT_secretaria_booking_code_gate.md`) a Portal code wait
# normally has nothing behind it but a ten-minute hold, and this sentence told
# those patients a booking existed (live test, 2026-10-05).
CODE_GIVE_UP_MESSAGE = (
    "Não consegui ativar sua conta agora. 😕\n\n"
    "Mas fique tranquilo(a): *sua consulta continua marcada*. A gente resolve "
    "isso da próxima vez que você voltar por aqui."
)

# The new address was accepted, but the code for it hit the per-minute limit (or the mailer
# failed). The wait goes on: "Reenviar código" on this same card sends it.
EMAIL_CHANGED_CODE_LATER_MESSAGE = (
    "Anotei o novo e-mail, mas ainda não consegui enviar o código para ele. "
    "Espere 1 minuto e toque em *Reenviar código*."
)

# The same dead end when NO appointment stands: the slot was only held, and an
# unverified code means it was never booked. Says so, and gives the way back.
CODE_GIVE_UP_UNCONFIRMED_MESSAGE = (
    "Não consegui ativar sua conta agora. 😕\n\n"
    "Atenção: o horário que você escolheu *não foi confirmado*. Quando quiser, "
    "é só digitar *menu* para escolher um horário de novo."
)


def code_give_up_message(appointment_stands: bool) -> str:
    """The code dead end that is true for this patient. Pure."""
    return CODE_GIVE_UP_MESSAGE if appointment_stands else CODE_GIVE_UP_UNCONFIRMED_MESSAGE


# The code card when NOTHING stands behind it and no slot is held any more —
# a code wait resumed or re-sent after its reservation ran out. Neither
# `code_notice_body` ("Sua consulta já está confirmada!") nor the gate notice
# (a live reservation) is true then: the code only activates the account.
_UNBOOKED_CODE_LINE = "🔐 Para ativar a sua conta, enviei um código de *6 dígitos* para {inbox}."


def unbooked_code_notice_body(email_masked: str | None) -> str:
    """The code card for a post-consent wait with no appointment and no hold. Pure.

    Same degradation as `existing_account_code_body`: the masked inbox when
    there is a valid one, "o seu e-mail" otherwise, and the webmail link only
    for a recognised provider.
    """
    masked = masked_email_or_none(email_masked)
    parts = [_UNBOOKED_CODE_LINE.format(inbox=masked or "o seu e-mail")]
    provider = provider_link(masked)
    if provider is not None:
        name, url = provider
        parts.append(f"Abrir o {name}:\n{url}")
    parts.append("✍️ Digite o código aqui.")
    return "\n\n".join(parts)


# Deliberately permissive, and deliberately NOT RFC 5322. The address is about
# to be handed to brain-api, which mails a code to it — so the only question
# this regex has to answer is "is it worth spending a send on?", and the real
# verdict is whether a code arrives. A stricter pattern here can only produce
# one outcome the loose one cannot: rejecting an address that would have
# worked, in a chat, with no way for the patient to argue.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")

# Brain-Message bodies arrive with whatever the keyboard added. Autocorrect
# capitalises the first letter of a line, and folding is safe for the domain
# and safe in practice for the local part everywhere that matters, so it saves
# a class of "it says my e-mail is wrong" reports. `mailto:` shows up when a
# patient copies from a contact card.
_EMAIL_PREFIXES = ("mailto:", "e-mail:", "email:")


def parse_email(body: str | None) -> str | None:
    """The address in `body`, normalized — or None if it does not look like one.

    Pure. Accepts the message as a WHOLE: a patient answering "qual é o seu
    e-mail?" types the address and nothing else far more often than not, and
    fishing an address out of a sentence would also fish one out of
    "meu e-mail antigo era x@y.com, não use esse".
    """
    text = (body or "").strip()
    if not text:
        return None
    lowered = text.casefold()
    for prefix in _EMAIL_PREFIXES:
        if lowered.startswith(prefix):
            lowered = lowered[len(prefix) :].strip()
    # Trailing punctuation a sentence-ending keyboard adds on its own.
    lowered = lowered.rstrip(".,;:!?")
    if not _EMAIL_RE.match(lowered):
        return None
    # Upper bound so a pathological body cannot be stored or forwarded. 254 is
    # the RFC 5321 limit on a forward path, which is the bound the mail leg
    # will actually enforce.
    if len(lowered) > 254:
        return None
    return lowered


# Six digits, and the message may carry nothing else. Spaces and dashes are
# stripped first because a patient copying "123 456" out of an e-mail is the
# common case, not an attack.
_CODE_RE = re.compile(r"^\d{6}$")


def parse_code(body: str | None) -> str | None:
    """The 6-digit code in `body`, or None if the message is not one.

    Pure. A None here is what tells the caller "this turn is not an answer to
    the code prompt" — which is the difference between re-prompting and letting
    the patient say something else entirely.
    """
    text = (body or "").strip()
    if not text:
        return None
    compact = re.sub(r"[\s\-.]", "", text)
    return compact if _CODE_RE.match(compact) else None


# ---------------------------------------------------------------------------
# The wire leg
# ---------------------------------------------------------------------------


class ClaimOutcome(StrEnum):
    """What `claim_email` achieved."""

    CLAIMED = "claimed"
    # No live pending visit for this (tenant, external_id). Per CHECKPOINT §5.3
    # brain-api answers 404 identically for an unknown handle, the wrong clinic,
    # an expired visit and one already turned into an account — so this value
    # means "there is nothing pending to write on", never "something is wrong".
    NOT_PENDING = "not_pending"
    UNAVAILABLE = "unavailable"


class RequestCodeOutcome(StrEnum):
    """What `request_code` achieved."""

    SENT = "sent"
    # The visit never captured an address (409 pending_email_missing).
    NO_EMAIL = "no_email"
    NOT_PENDING = "not_pending"
    RETRYABLE = "retryable"
    UNAVAILABLE = "unavailable"


class VerifyOutcome(StrEnum):
    """What `verify_code` achieved."""

    VERIFIED = "verified"
    # Wrong code, expired code, code already spent, attempt budget exhausted,
    # clinic closed mid-flow: brain-api answers 400 for all of them on purpose
    # (CHECKPOINT §5.5), and so do we. The patient may try again.
    INVALID = "invalid"
    NO_EMAIL = "no_email"
    NOT_PENDING = "not_pending"
    UNAVAILABLE = "unavailable"


class IdentityState(StrEnum):
    """Where this `external_id` stands with brain-api, as of one probe."""

    # A live visit with no address claimed yet — the ONLY state that earns the
    # e-mail question.
    PENDING_UNCLAIMED = "pending_unclaimed"
    # A live visit that already has an address, not yet proven.
    PENDING_CLAIMED = "pending_claimed"
    # Already an account. Asking for an address again would be asking a patient
    # to re-prove something they proved — possibly at another clinic, which is
    # the case this probe exists for (a verified patient opening a NEW clinic's
    # link is a first contact HERE and would otherwise be asked again).
    VERIFIED = "verified"
    # The same proven account, but nobody ever accepted the Terms for it: the clinic
    # registered the patient, or they only logged in (TASK-112). Asked once, at any clinic
    # (Terms, 3.1). Derived HERE from `terms_pending`; never a status brain-api sends.
    VERIFIED_TERMS_PENDING = "verified_terms_pending"
    # No pending visit and no account brain-api will talk about.
    UNKNOWN = "unknown"
    UNAVAILABLE = "unavailable"

    @property
    def is_verified(self) -> bool:
        """The e-mail is proven - which says nothing about the Terms."""
        return self in (IdentityState.VERIFIED, IdentityState.VERIFIED_TERMS_PENDING)


@dataclass(frozen=True)
class ClaimResult:
    """The outcome of one `claim_email` call, plus whether the inbox is known.

    `account_exists` is brain-api's answer to "does this address already
    belong to a `MessagePatientAccount`?" — a PLATFORM fact, asked before the
    claim was written and in the same transaction (brain-api CHECKPOINT §2).
    It decides the NEXT question the conversation asks, nothing about the
    claim itself: True skips the name question and goes straight to the code
    (`existing_account_code_body`); False is a new person, who is asked their
    name before the LGPD notice (`services/patient_name.py`).

    `email_masked` is present only with `account_exists=True` and only when it
    survives `masked_email_or_none` — the same rule, and the same shape, as
    `RequestCodeResult.email_masked`, which brain-api guarantees is byte for
    byte the same string for the same visit.
    """

    outcome: ClaimOutcome
    account_exists: bool = False
    email_masked: str | None = None


@dataclass(frozen=True)
class VerifyResult:
    """The outcome of one `verify_code` call.

    `patient_name` (2026-09-24): the name the proven address's ACCOUNT already
    gave at another clinic, when brain-api has one — so a known person who typed
    their e-mail here is not asked their name again. Best effort: absent from an
    older brain-api, and never a reason to change the outcome.
    """

    outcome: VerifyOutcome
    patient_name: str | None = None


@dataclass(frozen=True)
class RequestCodeResult:
    """The outcome of one `request_code` call, plus where the code went.

    `email_masked` is brain-api's own masking of the address the visit
    claimed (`a***a@gmail.com`) — the ONLY form of it this service is ever
    handed, and the only form allowed into the transcript. It is None
    whenever brain-api did not send the field (a deploy that predates it) or
    sent something that is not visibly masked (`masked_email_or_none`), and
    every caller must cope with that rather than substituting a guess.
    """

    outcome: RequestCodeOutcome
    email_masked: str | None = None


async def _post(path: str, body: dict, *, tenant_id: UUID, event: str) -> httpx.Response | None:
    """One internal POST to brain-api, or None if it could not be made.

    Shares the settings gate, the header and the timeout with
    `services/precheck.py`; kept as a local helper rather than imported from
    there because that module's function is about a handoff and folding a
    second caller into it would make its logging lie.
    """
    settings = get_settings()
    if not settings.BRAIN_API_BASE_URL or not settings.INTERNAL_API_KEY:
        logger.warning(f"{event}_unconfigured", tenant_id=str(tenant_id))
        return None
    try:
        async with httpx.AsyncClient(
            base_url=settings.BRAIN_API_BASE_URL,
            headers={"X-Internal-Api-Key": settings.INTERNAL_API_KEY},
            timeout=settings.BRAIN_API_TIMEOUT_SECONDS,
        ) as client:
            return await client.post(path, json=body)
    except httpx.HTTPError as exc:
        logger.warning(
            f"{event}_failed",
            reason="network_error",
            tenant_id=str(tenant_id),
            error_type=type(exc).__name__,
        )
        return None


def _status_field(response: httpx.Response, *, tenant_id: UUID, event: str) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        logger.warning(f"{event}_failed", reason="invalid_json", tenant_id=str(tenant_id))
        return None
    value = payload.get("status") if isinstance(payload, dict) else None
    return value if isinstance(value, str) else None


async def probe_identity(tenant_id: UUID, external_id: str) -> IdentityState:
    """Where this visitor stands, so the conversation knows whether to ask.

    One call, made once per Brain-Message first contact. UNAVAILABLE is its own
    value rather than collapsing into UNKNOWN: the caller treats them
    differently on purpose (see `workers/tasks.py`'s pending-identity gate) —
    UNKNOWN means "brain-api says there is nothing pending here", which is a
    real answer, and UNAVAILABLE means we did not get one.
    """
    response = await _post(
        "/internal/brain-message/pending-identity",
        {"tenant_id": str(tenant_id), "external_id": external_id},
        tenant_id=tenant_id,
        event="pending_identity_probe",
    )
    if response is None:
        return IdentityState.UNAVAILABLE
    if response.status_code == 404:
        return IdentityState.UNKNOWN
    if response.status_code != 200:
        logger.warning(
            "pending_identity_probe_failed",
            reason="unexpected_status",
            status_code=response.status_code,
            tenant_id=str(tenant_id),
        )
        return IdentityState.UNAVAILABLE
    raw = _status_field(response, tenant_id=tenant_id, event="pending_identity_probe")
    try:
        state = IdentityState(raw or "")
    except ValueError:
        logger.warning(
            "pending_identity_probe_failed",
            reason="unexpected_status_body",
            tenant_id=str(tenant_id),
        )
        return IdentityState.UNAVAILABLE
    if state in (IdentityState.UNAVAILABLE, IdentityState.VERIFIED_TERMS_PENDING):
        # Not values brain-api is allowed to send; treating them as such would let
        # the far side fabricate our own failure mode.
        return IdentityState.UNKNOWN
    # Absent on a brain-api that predates the field: the account counts as accepted, as before.
    if state is IdentityState.VERIFIED and response.json().get("terms_pending") is True:
        state = IdentityState.VERIFIED_TERMS_PENDING
    logger.info("pending_identity_probed", state=state.value, tenant_id=str(tenant_id))
    return state


async def report_name(tenant_id: UUID, external_id: str, name: str) -> bool:
    """Hand the name this conversation just captured to brain-api. Best effort.

    brain-api keeps it on the clinic identity so that, when the same ACCOUNT is
    later added to another clinic, it can send the name in that clinic's
    `POST /internal/brain-message/open` (`patient_name`) and the patient is not
    asked again (owner, 2026-09-24: the clinic needs the name for the calendar
    event and the flow messages). The link between clinics is the account
    brain-api already owns — this side never looks a name up by any attribute.

    Never raises and never blocks the turn: a name brain-api did not get only
    means the next clinic asks for it once. The name is PII and is not logged.
    """
    response = await _post(
        "/internal/brain-message/patient-name",
        {"tenant_id": str(tenant_id), "external_id": external_id, "name": name},
        tenant_id=tenant_id,
        event="patient_name_report",
    )
    if response is None:
        return False
    if response.status_code != 200:
        logger.warning(
            "patient_name_report_failed",
            reason="unexpected_status",
            status_code=response.status_code,
            tenant_id=str(tenant_id),
        )
        return False
    logger.info("patient_name_reported", tenant_id=str(tenant_id))
    return True


async def report_terms_acceptance(tenant_id: UUID, external_id: str) -> bool:
    """Tell brain-api this patient tapped "✅ Concordo". Best effort, never raises.

    The acceptance counts for the whole Portal ACCOUNT, at every clinic (Terms, 3.1), and only
    brain-api knows the account. One that did not get through only means the next clinic asks
    once more; here it is already recorded.
    """
    response = await _post(
        "/internal/brain-message/terms-acceptance",
        {"tenant_id": str(tenant_id), "external_id": external_id},
        tenant_id=tenant_id,
        event="terms_acceptance_report",
    )
    if response is None:
        return False
    if response.status_code != 200:
        logger.warning(
            "terms_acceptance_report_failed",
            reason="unexpected_status",
            status_code=response.status_code,
            tenant_id=str(tenant_id),
        )
        return False
    logger.info("terms_acceptance_reported", tenant_id=str(tenant_id))
    return True


async def claim_email(tenant_id: UUID, external_id: str, email: str) -> ClaimResult:
    """Write the address the patient typed onto their pending visit.

    Never logs the address (module docstring). Re-claiming overwrites, which is
    what a chat needs: the patient corrected a typo.

    Reads brain-api's two OPTIONAL fields off a 200
    (`brain-api/docs/CHECKPOINT_portal_email_ja_cadastrado.md` §3):
    `account_exists` and, only with it, `email_masked`. Best-effort in the same
    way `request_code` reads its mask — an absent, non-boolean or unreadable
    field is "a brain-api that predates the field", never an error, and it
    reads as `account_exists=False`, i.e. exactly the behaviour before the
    field existed. The claim itself succeeded either way.
    """
    response = await _post(
        "/internal/brain-message/pending-email",
        {"tenant_id": str(tenant_id), "external_id": external_id, "email": email},
        tenant_id=tenant_id,
        event="pending_email_claim",
    )
    if response is None:
        return ClaimResult(ClaimOutcome.UNAVAILABLE)
    if response.status_code == 404:
        logger.info("pending_email_claim_not_pending", tenant_id=str(tenant_id))
        return ClaimResult(ClaimOutcome.NOT_PENDING)
    if response.status_code != 200:
        logger.warning(
            "pending_email_claim_failed",
            reason="unexpected_status",
            status_code=response.status_code,
            tenant_id=str(tenant_id),
        )
        return ClaimResult(ClaimOutcome.UNAVAILABLE)
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    account_exists = payload.get("account_exists") is True
    raw_mask = payload.get("email_masked")
    masked = (
        masked_email_or_none(raw_mask) if account_exists and isinstance(raw_mask, str) else None
    )
    logger.info(
        "pending_email_claimed",
        tenant_id=str(tenant_id),
        # A fact about a clinic's visit, not about a person — brain-api logs it
        # too. Whether the inbox can be named, never which one it is.
        account_exists=account_exists,
        has_email_mask=masked is not None,
    )
    return ClaimResult(ClaimOutcome.CLAIMED, account_exists=account_exists, email_masked=masked)


async def request_code(tenant_id: UUID, external_id: str) -> RequestCodeResult:
    """Ask brain-api to mail the code. Takes no address — see the docstring.

    Reads the OPTIONAL `email_masked` off a 200 (TASK-003 §3). Optional in
    both directions: a brain-api that does not send it yet still produces
    SENT, and a mask that does not look like one is dropped without
    downgrading the outcome — the code WAS mailed either way, and refusing to
    say so because the cosmetic half of the answer was malformed would turn a
    copy problem into a silence.
    """
    response = await _post(
        "/internal/brain-message/pending-otp/request",
        {"tenant_id": str(tenant_id), "external_id": external_id},
        tenant_id=tenant_id,
        event="pending_code_request",
    )
    if response is None:
        return RequestCodeResult(RequestCodeOutcome.UNAVAILABLE)
    if response.status_code == 404:
        return RequestCodeResult(RequestCodeOutcome.NOT_PENDING)
    if response.status_code == 409:
        return RequestCodeResult(RequestCodeOutcome.NO_EMAIL)
    if response.status_code == 429:
        return RequestCodeResult(RequestCodeOutcome.RETRYABLE)
    if response.status_code == 503:
        try:
            refusal = response.json()
        except ValueError:
            refusal = None
        if isinstance(refusal, dict) and refusal.get("detail") == "notification_unavailable":
            return RequestCodeResult(RequestCodeOutcome.RETRYABLE)
    if response.status_code != 200:
        logger.warning(
            "pending_code_request_failed",
            reason="unexpected_status",
            status_code=response.status_code,
            tenant_id=str(tenant_id),
        )
        return RequestCodeResult(RequestCodeOutcome.UNAVAILABLE)
    masked = masked_email_or_none(_masked_email_field(response, tenant_id=tenant_id))
    logger.info(
        "pending_code_requested",
        tenant_id=str(tenant_id),
        # Whether we can name the inbox, never which one it is.
        has_email_mask=masked is not None,
    )
    return RequestCodeResult(RequestCodeOutcome.SENT, email_masked=masked)


async def read_pending_address_for_help(tenant_id: UUID, external_id: str) -> str | None:
    """Retrieve an address only to build the protected recipient view of the help card."""
    settings = get_settings()
    key = settings.PORTAL_OTP_PRESENTATION_KEY
    if not (key and settings.BRAIN_API_BASE_URL and settings.INTERNAL_API_KEY):
        return None
    try:
        visit = UUID(external_id)
    except ValueError:
        return None
    scope = {"tenant_id": str(tenant_id), "external_id": str(visit)}
    try:
        async with httpx.AsyncClient(
            base_url=settings.BRAIN_API_BASE_URL,
            headers={"X-Internal-Api-Key": settings.INTERNAL_API_KEY},
            timeout=settings.BRAIN_API_TIMEOUT_SECONDS,
        ) as client:
            response = await client.get("/internal/brain-message/pending-otp/address", params=scope)
        if response.status_code == 404:  # brain-api from before the endpoint
            return None
        response.raise_for_status()
        payload = response.json()
        token = payload.get("email_encrypted") if isinstance(payload, dict) else None
        if not isinstance(token, str):
            return None
        fernet = Fernet(key.get_secret_value().encode("ascii"))
        recipient = json.loads(fernet.decrypt(token.encode("ascii"), ttl=60))
        if isinstance(recipient, dict) and all(recipient.get(k) == v for k, v in scope.items()):
            address = recipient.get("email")
            return parse_email(address) if isinstance(address, str) else None
    except (httpx.HTTPError, InvalidToken, ValueError) as exc:
        logger.warning(
            "pending_help_address_unavailable",
            tenant_id=str(tenant_id),
            error_type=type(exc).__name__,
        )
    return None


async def cancel_pending_code(tenant_id: UUID, external_id: str) -> bool:
    """Tell brain-api this visit's code wait is abandoned. Best-effort.

    Called when the patient taps "Mudar e-mail" (`IDENTITY_CHANGE_EMAIL_ACTION`,
    `workers/tasks.py::_handle_identity_card_action`) — the chat is about to
    ask for a different address, and the Portal composer reads brain-api's
    `/pending/status` to choose between a six-digit-only field and a
    free-text one. Leaving the OLD address's `otp_requested_at` stamped would
    keep answering `otp_sent` and lock the field to digits while this turn is
    asking for an e-mail — the bug this function closes (owner, 2026-09-25,
    reported live: tapped "Mudar e-mail", got asked for the address again,
    but the input still only took 6 digits).

    Never touches the claimed address (a re-claim overwrites it once the
    patient types the new one, `claim_email`) and never raises: a brain-api
    that is down, predates this route, or has nothing to cancel all leave the
    chat's own message (`EMAIL_REQUEST_MESSAGE`) unaffected — this call can
    only widen the composer's input, never narrow the conversation.
    """
    response = await _post(
        "/internal/brain-message/pending-otp/cancel",
        {"tenant_id": str(tenant_id), "external_id": external_id},
        tenant_id=tenant_id,
        event="pending_code_cancel",
    )
    return response is not None and response.status_code == 200


def _masked_email_field(response: httpx.Response, *, tenant_id: UUID) -> str | None:
    """The raw `email_masked` value off a 200, or None if there is not one.

    A body that is not JSON, not an object, or carries the key as something
    other than a string is simply a body without the field — the code was
    still mailed, so this never turns into a failure.
    """
    try:
        payload = response.json()
    except ValueError:
        logger.warning(
            "pending_code_request_body_unreadable",
            reason="invalid_json",
            tenant_id=str(tenant_id),
        )
        return None
    value = payload.get("email_masked") if isinstance(payload, dict) else None
    return value if isinstance(value, str) else None


async def verify_code(tenant_id: UUID, external_id: str, code: str) -> VerifyResult:
    """Spend the code. The rate limit and the attempt budget are brain-api's.

    A 429 maps to INVALID rather than UNAVAILABLE deliberately: from the
    patient's seat "you are trying too fast" and "that code is wrong" both mean
    "this attempt did not work, the next one might", and the distinction is one
    we would only be able to explain by describing a limiter we do not own.
    """
    response = await _post(
        "/internal/brain-message/pending-otp/verify",
        {"tenant_id": str(tenant_id), "external_id": external_id, "code": code},
        tenant_id=tenant_id,
        event="pending_code_verify",
    )
    if response is None:
        return VerifyResult(VerifyOutcome.UNAVAILABLE)
    if response.status_code in (400, 429):
        logger.info(
            "pending_code_rejected",
            status_code=response.status_code,
            tenant_id=str(tenant_id),
        )
        return VerifyResult(VerifyOutcome.INVALID)
    if response.status_code == 404:
        return VerifyResult(VerifyOutcome.NOT_PENDING)
    if response.status_code == 409:
        return VerifyResult(VerifyOutcome.NO_EMAIL)
    if response.status_code != 200:
        logger.warning(
            "pending_code_verify_failed",
            reason="unexpected_status",
            status_code=response.status_code,
            tenant_id=str(tenant_id),
        )
        return VerifyResult(VerifyOutcome.UNAVAILABLE)
    logger.info("pending_code_verified", tenant_id=str(tenant_id))
    return VerifyResult(VerifyOutcome.VERIFIED, patient_name=_patient_name_field(response))


def _patient_name_field(response: httpx.Response) -> str | None:
    """`patient_name` from a verify body, or None. Never raises; never logs the value."""
    try:
        value = response.json().get("patient_name")
    except (ValueError, AttributeError):
        return None
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()[:255]
