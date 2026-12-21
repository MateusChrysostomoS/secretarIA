"""The product-defined first-contact greeting frame, and the LGPD consent notice.

As of this round the first-contact greeting is NO LONGER the clinic's own free
text. It is a FIXED product template (`GREETING_FRAME`) with exactly two
clinic-supplied slots:

  - ``{clinic_name}``        -> ``Tenant.clinic_name`` (already collected at
    onboarding; never typed into a greeting field).
  - ``{clinic_description}`` -> ``Tenant.clinic_description``, the ONLY part a
    clinic edits in the hub: what it offers, its values, a differentiator.

This mirrors the move already made for the greeting's buttons (see
``docs/CHECKPOINT_fixed_greeting_buttons.md``): the parts that carry product
obligations — disclosing that the assistant is automated, that no medical
advice is given here, how to use the buttons, the emergency escape — cannot be
left to per-clinic free text, because a clinic that never fills the field (the
common case: the column defaults to NULL) would ship none of them.

``Tenant.greeting_message`` is ORPHANED by the same logic, and for the same
reason ``greeting_buttons`` was: reinterpreting a column that today holds a
WHOLE greeting as "just the description" would render the clinic's own
"Olá! Sou a secretária…" INSIDE a frame that already says exactly that — the
duplicated, ambiguous opener this round exists to remove.

Everything here is pure string work: no DB, no ORM, no clock. The worker
renders it (``workers/tasks.py::_select_greeting``) and the hub both validates
against it and serves the rendered preview the frontend shows the clinic
(``schemas/config.py``, ``services/hub_configuration.py``), so the copy is
written down ONCE and the preview can never drift from what is actually sent.
"""

import re
import unicodedata

from secretaria.core.whatsapp_limits import MAX_INTERACTIVE_BODY_CHARS

# The LGPD terms the patient is pointed at. Product-level and identical for
# every clinic (the controller relationship is Brain Co's, not the clinic's),
# so it is a constant here rather than a per-tenant column.
LGPD_TERMS_URL = (
    "https://docs.google.com/document/d/"
    "1-eQvCuKyJ3a4wP0K5Q-YrYJUlSYEdeA6ceRgt8KBUlY/edit?usp=sharing"
)

# Message 2, sent immediately after the greeting on a patient's first contact.
# Carries ONE button (`CONSENT_BUTTON_LABEL`); tapping it records a
# ConsentEvent — see workers/tasks.py::_send_consent_notice.
LGPD_CONSENT_MESSAGE = (
    "✅ Antes de continuarmos, preciso confirmar sua concordância com os Termos "
    "de Uso e a Política de Privacidade, garantindo a proteção dos seus dados "
    "conforme a LGPD.\n\n"
    f"📄 Leia aqui: {LGPD_TERMS_URL}\n\n"
    "✍️ Para seguir, clique no botão abaixo:"
)

# Kept inside WhatsApp's button-label cap (core/whatsapp_limits.py) on purpose:
# it is matched by its LABEL, like every other deterministic tap in this
# codebase (see schemas/webhook.py::extract_inbound_body, which returns a
# plain button's title, not its id).
CONSENT_BUTTON_LABEL = "✅ Concordo"

# Sent right after the tap. Two jobs in one message: acknowledge the acceptance
# (so the patient is not left wondering whether the button worked) and open the
# actual service menu, which is the FIRST message of the conversation to carry
# action buttons. Everything before it is deliberately button-free — see
# workers/tasks.py::_persist_inbound_message's consent gate.
# The first line goes alone when the patient's own context (a consultation the clinic
# booked, TASK-112) follows it instead of the menu.
CONSENT_RECORDED_MESSAGE = "Perfeito, obrigado! ✅ Sua concordância foi registrada."
CONSENT_ACCEPTED_MESSAGE = f"{CONSENT_RECORDED_MESSAGE}\n\nO que você precisa?"

# The re-prompt for a patient who says something else while consent is still
# pending. PreCheck's equivalent ("Reenviar LGPD") is plain TEXT, which leaves
# the patient scrolling back up the thread to find the button they need; this
# one is sent WITH the button attached, so the way forward is always one tap
# from the newest message.
CONSENT_REMINDER_MESSAGE = (
    "Para continuar, primeiro preciso da sua concordância com os Termos de Uso "
    "e a Política de Privacidade, conforme a LGPD.\n\n"
    f"📄 Leia aqui: {LGPD_TERMS_URL}\n\n"
    "✍️ É só tocar no botão abaixo:"
)

# The ConsentEvent.kind written when the button is tapped. `first_contact_service`
# (models/consent_event.py) already records patient creation; this is the
# distinct, EXPLICIT acceptance moment and must not be folded into it.
CONSENT_EVENT_KIND = "terms_accepted"

# ---------------------------------------------------------------------------
# The frame
# ---------------------------------------------------------------------------
# Written as ONE literal so what a reviewer reads is what the patient receives.
# `{clinic_description}` completes the identification sentence inline ("Sou a
# SecretarIA, assistente virtual do consultório do <nome> <descrição>") because
# it is the part the clinic controls and the part a patient actually scans;
# everything below it is obligation copy whose order is deliberate:
# automated-assistant disclosure -> what the bot can do -> how to talk to it ->
# emergency escape -> the invitation to start.
#
# The "Digite *voltar*" promise is load-bearing, not decoration: it is only
# true because `voltar` is a real menu command (workers/tasks.py::_MENU_COMMANDS,
# which this round widened from slash-only). Never edit that line without
# checking the command still exists — advertising an escape hatch that does
# nothing is worse than not advertising one.
GREETING_FRAME = """\
👋 Olá{patient_suffix}! Bem-vindo(a) {welcome_target}!

{intro_line}

🤖 Importante: você conversa com um *assistente virtual automatizado*, que usa \
inteligência artificial para organizar o seu atendimento. Nenhuma orientação \
médica é dada aqui — dúvidas sobre a sua saúde são respondidas pela equipe da \
clínica.

Posso te ajudar com:

📅 Agendar consulta, exame ou procedimento
🔄 Remarcar ou cancelar um agendamento
ℹ️ Horários, endereço, valores e preparo

Para eu te atender rápido:

⚠️ Faça um pedido por vez, em uma única mensagem.

⚠️ Quando aparecerem botões, clique no botão em vez de digitar — evita erro no \
agendamento.

⚠️ Errou? Digite *voltar* a qualquer momento para recomeçar.

🚨 Em emergência, não use este canal: procure o pronto-socorro ou ligue 192."""


_TRAILING_PUNCT = re.compile(r"[.!?…]+$")


def tenant_city(address: object) -> str:
    """The city out of `Tenant.address` (a JSON dict), or "" when not collected."""
    if not isinstance(address, dict):
        return ""
    city = address.get("city")
    return city.strip() if isinstance(city, str) else ""


def _lower_first(text: str) -> str:
    """Lower-case the first letter so the description continues the sentence
    ("..., clínica especializada em ..."). Leaves an acronym or CamelCase first
    word alone ("CRM", "iPhone") and never changes the text's length."""
    if not text or not text[0].isupper():
        return text
    first_word = text.split(None, 1)[0]
    if any(ch.isupper() for ch in first_word[1:]):
        return text
    lowered = text[0].lower()
    return lowered + text[1:] if len(lowered) == 1 else text


# First words that take a masculine article ("ao Instituto ...", "do Instituto ...").
# Anything else keeps the feminine one the frame always used ("à Clínica ...").
# Pt-BR clinic names are overwhelmingly "Clínica X" or "Instituto/Consultório/
# Centro X"; a brand-only name ("Vignolli") falls to the feminine default,
# which is what every clinic got before this list existed.
_MASCULINE_FIRST_WORDS = frozenset(
    {
        "instituto",
        "consultorio",
        "centro",
        "espaco",
        "hospital",
        "nucleo",
        "ambulatorio",
        "laboratorio",
        "grupo",
        "complexo",
        "studio",
        "estudio",
        "dr",
        "doutor",
        "consultorios",
    }
)


def _fold(text: str) -> str:
    """Lower-case, accent-free form used only for comparisons."""
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _names_place(description: str, place: str) -> bool:
    """True when `description` mentions `place` as whole words (case-insensitive).

    Accent-insensitive ("sao paulo" names "São Paulo"), except for a single accented
    word: "Pará" folds to "para", the preposition, so it only matches its accented form.
    """
    place = " ".join(place.split())
    if not place:
        return False
    cased = unicodedata.normalize("NFC", place).casefold()
    if " " not in place and _fold(place) != cased:
        needle, haystack = cased, unicodedata.normalize("NFC", description).casefold()
    else:
        needle, haystack = _fold(place), _fold(description)
    haystack = " ".join(haystack.split())
    return re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", haystack) is not None


def _is_masculine(name: str) -> bool:
    first = _fold(name).split(None, 1)[0].rstrip(".") if name.strip() else ""
    return first in _MASCULINE_FIRST_WORDS


def _welcome_target(name: str) -> str:
    """ "ao Instituto Gicovate" / "à Clínica Vignolli" / "à nossa clínica"."""
    if not name:
        return "à nossa clínica"
    return f"{'ao' if _is_masculine(name) else 'à'} {name}"


_PARTICIPLE_STARTS = ("especializ", "focad", "voltad", "dedicad", "referenci")


def _clinic_noun(name: str) -> str:
    """"instituto" for "Instituto Gicovate", "clínica" for everything else."""
    first = name.split(None, 1)[0] if name.strip() else ""
    if _fold(first).rstrip(".") in _MASCULINE_FIRST_WORDS - {"dr", "doutor"}:
        return first.lower()
    return "clínica"


def _professional_possessive(name: str) -> str:
    """"da Dra. Ana" / "do Dr. João" / "de Ana Souza" (no title: neutral "de")."""
    first = _fold(name).split(None, 1)[0].rstrip(".") if name.strip() else ""
    if first in {"dra", "doutora"}:
        return f"da {name}"
    if first in {"dr", "doutor"}:
        return f"do {name}"
    return f"de {name}"


def _identification(
    name: str,
    description: str,
    city: str,
    professional_name: str = "",
    professional_specialty: str = "",
    preposition: str = "em",
) -> str:
    """The tail of "Sou a SecretarIA, assistente virtual <tail>".

    "do/da <nome>, <descrição>, em <cidade>" — description and place are each
    optional. The place is a city ("em Campinas"), a state ("em Minas Gerais") or the
    country ("no Brasil", `preposition="no"`); see services/clinic_region.py.
    The place is left out when the description already names it
    (Instituto Gicovate's description ends "..., em Campos dos Goytacazes",
    which printed the city twice). The description's own closing punctuation
    is moved after the city so the sentence ends once ("..., em Belo
    Horizonte."). `clinic_description_budget` measures with a one-character
    probe, which never names the city, so it stays the conservative (larger)
    cost.

    A clinic with exactly ONE active professional (`professional_name` set)
    introduces the assistant as that professional's — "da Dra. Ana, especialista
    em saúde ocular" — instead of repeating the clinic name that the line
    above already said. The specialty comes from the professional; without it
    the clinic description fills the same slot.
    """
    if professional_name.strip():
        base = _professional_possessive(professional_name.strip())
        specialty = professional_specialty.strip()
        if specialty:
            description = f"especialista em {_lower_first(specialty)}"
    elif name:
        # The line above already said the clinic's name: refer to it by kind.
        noun = _clinic_noun(name)
        base = f"{'do' if _is_masculine(name) and noun != 'clínica' else 'da'} {noun}"
        # "clínica especializada em ..." must not become "da clínica, clínica ...".
        words = description.split(None, 2)
        if words and _fold(words[0]) == _fold(noun):
            if len(words) > 1 and _fold(words[1]).startswith(_PARTICIPLE_STARTS):
                description = " ".join(words[1:])
            else:
                # The description does not read on without its noun: keep the
                # name-based sentence instead of printing a mangled fragment.
                base = f"{'do' if _is_masculine(name) else 'da'} {name}"
    else:
        base = "da nossa clínica"
    desc = _lower_first(description)
    punct = ""
    if desc:
        match = _TRAILING_PUNCT.search(desc)
        if match:
            punct = match.group()
            desc = desc[: match.start()].rstrip()
    if city and desc and _names_place(desc, city):
        city = ""
    parts = [p for p in (desc, f"{preposition} {city}" if city else "") if p]
    if not parts:
        return base + "."
    return f"{base}, " + ", ".join(parts) + (punct or ".")


def default_intro(
    clinic_name: str | None,
    clinic_description: str | None,
    city: str | None = None,
    sole_professional: tuple[str, str | None] | None = None,
    preposition: str = "em",
) -> str:
    """The presentation line the product writes when the clinic did not write its own."""
    pro_name, pro_specialty = ("", "")
    if sole_professional:
        pro_name = (sole_professional[0] or "").strip()
        pro_specialty = (sole_professional[1] or "").strip()
    tail = _identification(
        (clinic_name or "").strip(),
        (clinic_description or "").strip(),
        (city or "").strip(),
        pro_name,
        pro_specialty,
        preposition,
    )
    return f"Sou a SecretarIA, assistente virtual {tail}"


def render_greeting(
    clinic_name: str | None,
    clinic_description: str | None,
    patient_name: str | None = None,
    city: str | None = None,
    sole_professional: tuple[str, str | None] | None = None,
    preposition: str = "em",
    intro: str | None = None,
) -> str:
    """Render the frame for one tenant. Pure; never raises on missing input.

    `intro` is the clinic's own presentation line (`Tenant.greeting_intro`, TASK-126): when it
    has text it replaces the whole default sentence, description and city included.

    `sole_professional` is `(name, specialty)` of the clinic's ONE active
    professional, or None for any other roster; it swaps the clinic name in the
    identification sentence for the professional (see `_identification`).

    An empty `clinic_description` collapses cleanly: the blank line that would
    surround it goes too, so a clinic that never filled the field still gets a
    well-formed greeting rather than a visible hole. An empty `clinic_name`
    degrades to a generic but grammatical opener rather than printing an empty
    placeholder.

    `patient_name` greets the patient by name ("..., Maria!") and is only ever
    passed on the Portal channel, where the account's name is known before the
    greeting goes out. None or blank leaves the opener byte-for-byte as it was
    — never a dangling comma — so the default keeps `clinic_description_budget`
    and `FRAME_FIXED_CHARS` measuring the no-name frame, which is exactly what
    WhatsApp (the only channel with the 1024-char cap) always sends.
    """
    name = (clinic_name or "").strip()
    patient = (patient_name or "").strip()
    rendered = GREETING_FRAME.format(
        welcome_target=_welcome_target(name),
        patient_suffix=f", {patient}" if patient else "",
        intro_line=(intro or "").strip()
        or default_intro(name, clinic_description, city, sole_professional, preposition),
    )
    # Defensive: never leave trailing spaces at the end of a line.
    rendered = re.sub(r"[ \t]+\n", "\n", rendered)
    # Collapse any run of blank lines (e.g. a description typed with trailing
    # blank lines). Done with a regex, not `replace("\n\n\n", "\n\n")`, which
    # consumes only three of four newlines.
    return re.sub(r"\n{3,}", "\n\n", rendered)


# A single non-blank character, used only to measure the frame's true cost
# (see `clinic_description_budget`). Any one-character string works; a
# printable one keeps the probe render readable when debugging.
_BUDGET_PROBE = "x"

# What the frame costs with both slots empty — i.e. what a clinic that
# configured nothing actually sends. DERIVED, never hand-counted: the literal
# above will be edited over time, and a stale number here would silently hand
# the clinic a budget that overflows the send. NOTE this is NOT the number the
# budget is computed from — an empty slot collapses its own blank lines, so it
# understates the frame by two characters. See `clinic_description_budget`.
FRAME_FIXED_CHARS = len(render_greeting("", ""))


def clinic_description_budget(
    clinic_name: str | None,
    city: str | None = None,
    sole_professional: tuple[str, str | None] | None = None,
    preposition: str = "em",
) -> int:
    """How many characters of description still fit for THIS clinic.

    The greeting always ships with action buttons attached, so the whole
    rendered message must fit WhatsApp's interactive-body cap (1024), not the
    4096-char plain-text one — see schemas/config.py's greeting validator and
    services/whatsapp.py::send_buttons, which does NOT truncate the body: an
    over-cap greeting is a 400 from Meta, and `_send_greeting` logs it and
    moves on, so the patient receives NOTHING at all.

    The budget therefore depends on the clinic's own name length, which is why
    this is a function and not a constant. Never negative.

    Measured against a ONE-CHARACTER probe rather than an empty slot, and that
    is not a nicety: an empty slot makes `render_greeting` collapse the two
    blank lines around it, so measuring there hands back a budget two
    characters too generous — enough to push a description that the hub
    accepted at exactly the cap to 1026 chars on the wire, which Meta rejects
    outright. Subtracting the probe leaves the true cost of the frame
    INCLUDING the separators a real description reinstates.
    """
    probe = render_greeting(
        clinic_name,
        _BUDGET_PROBE,
        city=city,
        sole_professional=sole_professional,
        preposition=preposition,
    )
    frame_cost = len(probe) - len(_BUDGET_PROBE)
    return max(0, MAX_INTERACTIVE_BODY_CHARS - frame_cost)


def greeting_intro_budget(clinic_name: str | None) -> int:
    """How long the clinic's own presentation line may be. Never negative.

    The line replaces description, city and professional, so only the clinic's name counts.
    """
    probe = render_greeting(clinic_name, None, intro=_BUDGET_PROBE)
    return max(0, MAX_INTERACTIVE_BODY_CHARS - (len(probe) - len(_BUDGET_PROBE)))


# Marks the WHOLE presentation line in `greeting_intro_template` (TASK-126).
INTRO_PLACEHOLDER = "{{apresentacao}}"


def greeting_intro_template(clinic_name: str | None) -> str:
    """The frame for this clinic with `INTRO_PLACEHOLDER` where the presentation line goes."""
    return render_greeting(clinic_name, None, intro=INTRO_PLACEHOLDER)


# The token the hub's live preview splits on. The frontend must show the clinic
# what its patients will receive WHILE it types, which a fully-rendered string
# cannot do — but re-typing 800+ characters of frame copy in TypeScript would
# guarantee the preview and the real message drift apart the first time either
# is edited. So the frame is served ONCE, with this token marking the slot, and
# the frontend does a single `split` on it.
PREVIEW_PLACEHOLDER = "{{descricao}}"


def greeting_preview_template(
    clinic_name: str | None, city: str | None = None, preposition: str = "em"
) -> str:
    """The frame for this clinic with `PREVIEW_PLACEHOLDER` in the slot.

    Byte-for-byte what `render_greeting` produces, except the clinic's own text
    is replaced by the token — so whatever the hub renders around the token IS
    the message the patient receives, including the clinic's name.
    """
    return render_greeting(clinic_name, PREVIEW_PLACEHOLDER, city=city, preposition=preposition)
