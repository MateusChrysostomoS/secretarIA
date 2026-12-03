"""LangGraph agent for SecretarIA (Phase 5 / Fase B).

create_react_agent gives us the exact LLM -> tool -> LLM loop validated in
Fase A, now driven by the arq worker. Conversation history is rebuilt from
the messages table on every call so the worker stays stateless.

Multi-tenant: the CalendarService and system prompt are scoped per invocation
via ContextVars so the process-wide cached agent can serve multiple tenants
concurrently without interference.
"""

import asyncio
import hashlib
import json
import re
import time
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import replace
from typing import Any
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langgraph.prebuilt import create_react_agent
from sqlalchemy import select

from secretaria.ai.chat_model import (
    TRANSIENT_ERRORS,
    build_chat_model,
    model_name,
    reply_text,
    system_message,
    token_cap,
    whatsapp_emphasis,
)
from secretaria.ai.pii import (
    rehydrate_reply,
    scrub_messages,
    wrap_tools_with_pseudonymizer,
)
from secretaria.ai.prompts import secretary_system_prompt
from secretaria.ai.prompts_v2 import secretary_system_prompt_v2
from secretaria.ai.tool_output import wrap_tools_with_output_allowlist
from secretaria.ai.tools import (
    AI_TOOLSET_V2_RETIRED,
    AI_TOOLSET_V2_STAGING,
    AI_TOOLSET_V2_WITHHELD,
    BLIND_STAGING_VARIANT,
    AppointmentEditRequested,
    BookingDraftRequested,
    GuidedBookingRequested,
    HumanHandoffOfferRequested,
    HumanHandoffRequested,
    ManageAppointmentRequested,
    SelectProfessionalRequested,
    ShowMainMenuRequested,
    _ai_toolset_v2_ctx,
    _booking_topology_ctx,
    _calendar_ctx,
    _conversation_id_ctx,
    _editing_ctx,
    _patient_notices_ctx,
    _redis_ctx,
    _tenant_config_ctx,
    _tenant_id_ctx,
    cancel_event,
    check_availability,
    create_event,
    get_service_info,
    iniciar_pre_consulta,
    list_free_slots,
    list_patient_appointments,
    propose_appointment_edit,
    show_main_menu,
)
from secretaria.ai.trace import diagnose, summarize_turn
from secretaria.config import get_settings
from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import Message, MessageSender
from secretaria.schemas.webhook import inbound_routing_text
from secretaria.services.attendee import (
    ATTENDEE_NAME_LLM_PLACEHOLDER,
    is_attendee_name_question,
)
from secretaria.services.booking_scope import (
    BOOKING_TOPOLOGY_MULTI,
    BOOKING_TOPOLOGY_UNKNOWN,
)
from secretaria.services.calendar import CalendarService, CalendarUnavailableError
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE, CHANNEL_WHATSAPP
from secretaria.services.patient_name import NAME_ANSWER_LLM_PLACEHOLDER, is_name_question
from secretaria.services.pii_pseudonymization import (
    _pseudonymizer_ctx,
    load_pseudonymizer,
    persist_pseudonymizer,
)
from secretaria.services.tenant_config import (
    ClinicFeatures,
    PatientIdentityStatus,
    TenantRuntimeConfig,
)

logger = get_logger(__name__)

HISTORY_LIMIT = 30
FALLBACK_REPLY = (
    "Desculpe, tive uma instabilidade rápida aqui 🙏. Pode me repetir sua "
    "última mensagem? Já te respondo."
)
# Returned by run_agent when a tool failed because Google Calendar is
# unreachable / the credentials were rejected. The worker turns this into a
# patient-facing message and hands the conversation to a human secretary.
CALENDAR_UNAVAILABLE_SENTINEL = "__CALENDAR_UNAVAILABLE__"
# Returned by run_agent when the agent called the show_main_menu tool: the
# worker resets the conversation's flow to the menu (non-destructively — the
# opposite of the dev-only /menu wipe) and sends the effective menu bubbles.
# Same exception->sentinel mechanism as CALENDAR_UNAVAILABLE above.
SHOW_MAIN_MENU_SENTINEL = "__SHOW_MAIN_MENU__"
# Prefix returned when the agent called select_professional_and_continue; the
# resolved professional's UUID rides after the colon and the worker re-enters
# the deterministic flow at that doctor's greeting + services.
SELECT_PROFESSIONAL_SENTINEL_PREFIX = "__SELECT_PROFESSIONAL__:"
# Prefix returned when the agent called manage_existing_appointment; the
# canonical action ("reschedule" or "cancel"), or the v2 ManageRequest JSON,
# rides after the colon and the
# worker re-enters the deterministic manage (cancel/reschedule) flow via
# services/flow_router.py::enter_manage_action instead of ever executing the
# reschedule/cancel itself. Same exception->sentinel mechanism as the others.
MANAGE_APPOINTMENT_SENTINEL_PREFIX = "__MANAGE_APPOINTMENT__:"
# Prefix returned when the agent called start_guided_booking; the CANONICAL
# service name rides after the colon (empty when the clinic has no catalog)
# and the worker re-enters the deterministic booking flow at the step that
# follows the service choice — convênio or the day picker, decided by
# services/flow_router.py::enter_guided_booking. Same exception->sentinel
# mechanism as the others; unlike them it is an OPTIONAL hand-back the model
# offers, not a request it is obliged to make.
START_GUIDED_BOOKING_SENTINEL_PREFIX = "__START_GUIDED_BOOKING__:"

# Prefix returned when the agent called set_booking_draft (v1 or v2); the draft rides
# after the colon as compact JSON - keys t/p/i/w/d/h, null for absent
# (services/booking_draft.py::BookingDraft) - and
# workers/shared/sentinels.py::_handle_set_booking_draft lands it. None of the values is a
# patient's or a third party's name: "w" is only "self"/"other".
HUMAN_HANDOFF_SENTINEL_PREFIX = "__HUMAN_HANDOFF__:"
BOOKING_DRAFT_SENTINEL_PREFIX = "__BOOKING_DRAFT__:"
APPOINTMENT_EDIT_SENTINEL_PREFIX = "__APPOINTMENT_EDIT__:"
# Returned when the agent called offer_human_handoff (TASK-038): the worker sends the
# fixed "quer que eu chame nosso atendente humano?" card with ✅ Sim / ❌ Não
# (workers/shared/sentinels.py::_handle_offer_human_handoff); the tap decides.
HUMAN_HANDOFF_OFFER_SENTINEL = "__HUMAN_HANDOFF_OFFER__"

# TASK-038: a hand-back may carry the agent's own words for the patient (the tool's
# `message`, ai/tools.py::handback_message). They ride IN FRONT of the sentinel as one
# JSON string line - `__INTRO__:"..."` + newline + the sentinel - so every sentinel
# keeps its exact shape after `split_handback_intro` and the worker can send the words
# before the flow's card. JSON escapes any newline inside the text, so the first one
# always ends the envelope.
HANDBACK_INTRO_PREFIX = "__INTRO__:"


def with_handback_intro(sentinel: str, intro: str | None) -> str:
    """`sentinel`, prefixed by the intro envelope when the agent left words for the patient."""
    if not (intro or "").strip():
        return sentinel
    return f"{HANDBACK_INTRO_PREFIX}{json.dumps(intro.strip(), ensure_ascii=False)}\n{sentinel}"


def split_handback_intro(reply: str) -> tuple[str | None, str]:
    """(intro, rest) - the inverse of `with_handback_intro`; (None, reply) without one.

    A malformed envelope drops the intro and keeps the sentinel: the card must still
    reach the patient even if the words cannot.
    """
    if not reply.startswith(HANDBACK_INTRO_PREFIX):
        return None, reply
    head, _, rest = reply.partition("\n")
    try:
        intro = json.loads(head[len(HANDBACK_INTRO_PREFIX) :])
    except ValueError:
        return None, rest
    if not isinstance(intro, str) or not intro.strip():
        return None, rest
    return intro.strip(), rest


# TASK-094 D7: fixed system messages a tool queued for the patient this turn (the clinic's
# payment rule, verbatim - ai/tools.py::_patient_notices_ctx). They ride IN FRONT of whatever
# run_agent returns (plain text, a sentinel, an intro envelope) as ONE JSON list line, so every
# other shape is untouched after `split_patient_notices`; the worker sends them first.
PATIENT_NOTICES_PREFIX = "__NOTICES__:"


def with_patient_notices(reply: str, notices: list[str]) -> str:
    """`reply`, prefixed by the notices envelope (duplicates dropped, order kept)."""
    unique = list(dict.fromkeys(text for text in notices if (text or "").strip()))
    if not unique:
        return reply
    return f"{PATIENT_NOTICES_PREFIX}{json.dumps(unique, ensure_ascii=False)}\n{reply}"


def split_patient_notices(reply: str) -> tuple[list[str], str]:
    """(notices, rest) - the inverse of `with_patient_notices`; ([], reply) without one. A
    malformed envelope drops the notices and keeps the rest."""
    if not reply.startswith(PATIENT_NOTICES_PREFIX):
        return [], reply
    head, _, rest = reply.partition("\n")
    try:
        notices = json.loads(head[len(PATIENT_NOTICES_PREFIX) :])
    except ValueError:
        return [], rest
    if not isinstance(notices, list):
        return [], rest
    return [text for text in notices if isinstance(text, str) and text.strip()], rest


# Per-async-task TenantRuntimeConfig, used by _prompt_with_today. Defined in
# ai/tools.py (imported above as `_tenant_config_ctx`) rather than here, so a
# plugin tool module (e.g. plugins/multi_professional.py) can read it to build
# a CalendarService without importing graph.py.

# Per-async-task extra (plugin-contributed) tools for the CURRENT turn. Set by
# run_agent, read by invoke_agent when resolving/building the cached agent for
# this call's capability set. Same ContextVar pattern as the vars above: each
# concurrent worker task gets its own slot, and it is reset in run_agent's
# `finally` so it never leaks across turns/tenants.
_extra_tools_ctx: ContextVar[Sequence] = ContextVar("_extra_tools", default=())

# Errors that a single retry usually recovers from, for either vendor (OpenAI or Claude): TLS
# connection torn down mid-read, a gateway's brief connection refusal, a timeout we want to give
# one more shot. The SDKs already retry internally (see build_agent), but a top-level retry
# salvages the turn when even the SDK retries get exhausted by a sustained blip.
_TRANSIENT_NETWORK_EXCEPTIONS: tuple[type[BaseException], ...] = TRANSIENT_ERRORS

# Patterns the LLM should NEVER emit to a patient. If any match, the reply is
# considered a model hallucination of chat-platform meta-text and we replace
# it with FALLBACK_REPLY before WhatsApp sends it.
_META_TEXT_PATTERNS = [
    re.compile(r"generated\s+by\s+the\s+assistant", re.IGNORECASE),
    re.compile(r"conversation\s+state.{0,40}ignore", re.IGNORECASE),
    re.compile(r"\(\s*this\s+(message|content|text)\s+.{0,80}ignore", re.IGNORECASE),
    re.compile(r"system\s+(message|note|prompt).{0,40}ignore", re.IGNORECASE),
]


def _looks_like_meta_output(text: str) -> bool:
    return any(p.search(text) for p in _META_TEXT_PATTERNS)


def _meta_output_reason(text: str) -> str | None:
    """Which pattern rejected the reply, as a stable index — never the text.

    Enough to tune the prompt against ("pattern 2 keeps firing") without the
    model's own words, which quote the patient, reaching a log (PROMPT_FIX_21).
    """
    for index, pattern in enumerate(_META_TEXT_PATTERNS):
        if pattern.search(text):
            return f"meta_pattern_{index}"
    return None


def _body_digest(text: str) -> str:
    """Short SHA-256 prefix of a rejected reply — correlates repeats, leaks nothing."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


# Tenant-level calendar tools: they act on (or read) the CLINIC's own agenda,
# with no professional in the loop. Correct for a tenant whose bookings have
# exactly one possible owner (or none); wrong — and unfixable by prompting —
# for a multi-professional clinic, where `create_event`/`cancel_event` would
# write to the wrong agenda and `check_availability`/`list_free_slots` would
# report the wrong one (the former also hands the model real event ids and
# titles from an agenda this turn has no business reading).
_TENANT_LEVEL_CALENDAR_TOOLS = (
    check_availability,
    list_free_slots,
    create_event,
    cancel_event,
)

# Scope-independent tools: nothing here touches a calendar, so they are safe
# on every topology. `list_patient_appointments` reads only THIS patient's own
# rows and deliberately exposes no ids (see its docstring); `show_main_menu`
# is the way back to the deterministic flow and must never be taken away —
# it is what a degraded turn falls back to.
_SCOPE_FREE_TOOLS = (
    iniciar_pre_consulta,
    get_service_info,
    list_patient_appointments,
    show_main_menu,
)

# The historical base set, unchanged: what a tenant-level turn still gets.
_BASE_TOOLS = (*_TENANT_LEVEL_CALENDAR_TOOLS, *_SCOPE_FREE_TOOLS)


def base_tools_for(topology: str, *, toolset_v2: bool = False) -> tuple:
    """The base tools a turn on `topology` may use (services/booking_scope.py).

    Capability is decided by the tenant's REAL shape, not by an entitlement
    and not by the prompt. A multi-professional clinic gets the scope-free
    tools ONLY: booking, cancelling and availability there require a resolved
    professional, which the `multi_professional` plugin tools provide
    (plugins/multi_professional.py, appended as `extra_tools`).

    That is deliberately independent of entitlements: a multi-professional
    tenant WITHOUT the addon loses the professional-aware tools and gains
    nothing back, so the agent's only remaining moves are `show_main_menu`
    (the deterministic flow, which handles multi-doctor booking natively) and
    the read-only tools. Failing closed to the button flow is the point — the
    old behaviour degraded to the tenant-level agenda instead, which is
    precisely the wrong agenda.

    On the AI toolset v2 (TASK-030 P4, `toolset_v2`) NO topology gets a tenant-level
    calendar tool: the AI reads availability through `get_availability` and its
    `create_event`/`cancel_event` are the blind staging tools the worker hands it
    (ai/staging_tools.py), so the base set is the scope-free one everywhere.
    """
    if toolset_v2 or topology == BOOKING_TOPOLOGY_MULTI:
        return _SCOPE_FREE_TOOLS
    return _BASE_TOOLS


def _kept_on_v2(tool: Any) -> bool:
    """Whether an extra tool may join a v2 turn (lock one of two).

    Never a tool in `AI_TOOLSET_V2_WITHHELD`. For a name in `AI_TOOLSET_V2_STAGING`
    (`create_event`, `cancel_event`), only its blind variant - ai/staging_tools.py, marked
    `metadata["cache_variant"] == BLIND_STAGING_VARIANT` -, never the legacy implementation
    of the same name, which writes to the agenda. The second lock is each legacy tool's own
    refusal (`ai/tools.py::_blocked_by_toolset_v2`).
    """
    name = getattr(tool, "name", str(tool))
    if name in AI_TOOLSET_V2_WITHHELD or name in AI_TOOLSET_V2_RETIRED:
        return False
    if name in AI_TOOLSET_V2_STAGING:
        variant = (getattr(tool, "metadata", None) or {}).get("cache_variant")
        return variant == BLIND_STAGING_VARIANT
    return True


def effective_tools(
    topology: str, extra_tools: Sequence = (), *, toolset_v2: bool = False, editing: bool = False
) -> list:
    """THE tool list of one turn: base set + the tenant's extra tools.

    One assembly for `build_agent` and for the `agent_capabilities_resolved` log, so what
    is logged is what ran. With `toolset_v2` the extras are filtered by `_kept_on_v2` (no
    busy reader, no legacy writer; the blind create/cancel pass). With it off this is
    exactly `[*base_tools_for(topology), *extra_tools]`, as it always was.
    """
    if editing:
        # Allowlist, not a name blacklist: new plugin writers cannot silently escape an edit.
        allowed = {
            "get_service_info",
            "get_availability",
            "list_professionals",
            "list_units",
            "list_free_slots",
            "list_free_slots_for_professional",
            "request_human_handoff",
            "offer_human_handoff",
            "get_insurance_payment_rule",
            "list_accepted_insurances",
        }
        candidates = [*base_tools_for(topology, toolset_v2=toolset_v2), *extra_tools]
        kept = [
            t
            for t in candidates
            if getattr(t, "name", "") in allowed and (not toolset_v2 or _kept_on_v2(t))
        ]
        return [*kept, propose_appointment_edit]
    if not toolset_v2:
        return [*base_tools_for(topology), *extra_tools]
    kept = [t for t in extra_tools if _kept_on_v2(t)]
    return [*base_tools_for(topology, toolset_v2=True), *kept]


# Compiled agent cache, keyed by the frozenset of tool NAMES the agent was
# built with (base tools + whatever plugins a tenant is entitled to). Replaces
# the old process-wide `_AGENT` singleton: different tenants can be entitled to
# different plugin tool sets concurrently, so a single cached graph is no
# longer enough. Tool set combinations are small and bounded (one entry per
# distinct combination actually seen in production), so this dict stays small.
_AGENTS: dict[frozenset[str], Any] = {}


def _turn_tool_names() -> frozenset[str]:
    """The tool NAMES of THIS turn's agent, from the assembly `build_agent` uses.

    Read from the context vars `run_agent` sets (topology, extra tools, v2 switch), so the
    prompt rendered for a turn can only name tools that turn's agent was built with.
    """
    tools = effective_tools(
        _booking_topology_ctx.get(),
        _extra_tools_ctx.get(),
        toolset_v2=_ai_toolset_v2_ctx.get(),
        editing=_editing_ctx.get(),
    )
    return frozenset(getattr(t, "name", str(t)) for t in tools)


def _turn_system_prompt(config: TenantRuntimeConfig) -> str:
    """The system prompt of THIS turn: v2 on a v2 turn (TASK-030 P5), else the v1 one.

    Decided on every model call from `_ai_toolset_v2_ctx` - the per-clinic switch the
    worker hands to `run_agent(toolset_v2=...)` - and never frozen into a cached agent.
    With the switch off this is `secretary_system_prompt(config)`, byte for byte.
    """
    prompt = (
        secretary_system_prompt_v2(config, tool_names=_turn_tool_names())
        if _ai_toolset_v2_ctx.get()
        else secretary_system_prompt(config, name_tool=not _editing_ctx.get())
    )
    if _editing_ctx.get():
        prompt += """
EDIÇÃO DE CONSULTA EM ANDAMENTO — estas regras prevalecem sobre agendar/remarcar.
Você ajuda a alterar UMA consulta já marcada, permanecendo na edição. O estado
mascarado contém current: esse é o valor que vale no rascunho; não o descarte.
Tudo que o paciente não mencionou fica como está em current, inclusive convênio.
Use propose_appointment_edit para interpretar texto e trocar de assunto/campo.
'Mesmo dia', 'mesmo horário', 'não quero mudar o convênio' preservam esses campos.
'Por hoje é só' com mudanças pendentes mostra o cartão final (finish); nunca confirma.
Só abandono explícito sem mudanças pendentes encerra a edição (abandon).
Nunca ofereça cancelar a consulta para mudar médico ou serviço; nunca cancele,
remarque ou inicie outro agendamento. Nenhum valor é apagado ao abrir uma lista.
Um médico ocupado exige horários DAQUELE médico, sem perder o horário atual.
Nunca afirme que salvou: somente Confirmar no cartão final aplica as mudanças.
"""
        if "list_units" in _turn_tool_names():
            # Follow-up E1 (D5): only a clinic with an active unit (the multi_unit plugin's
            # `list_units`, offered by registry.agent_tools_for(has_active_units=...)) -
            # every other clinic's edit prompt stays byte for byte.
            prompt += (
                "Outra unidade: proponha unit com o nome exato da unidade; o sistema confere "
                "se o serviço é feito lá e, se não for, mostra as unidades certas.\n"
            )
    return prompt


def _prompt_with_today(state: dict) -> list[BaseMessage]:
    """Prepend a freshly-rendered system prompt so today's date is current.

    Reads TenantRuntimeConfig from the ContextVar set by run_agent; which prompt (v1 or
    the TASK-030 v2) is `_turn_system_prompt`'s call, made here on every model call.
    Falls back to a settings-based prompt for dev scripts (Fase A convenience).
    """
    config = _tenant_config_ctx.get()
    if config is not None:
        content = _turn_system_prompt(config)
    else:
        # Dev fallback: single-tenant prompt from env vars.
        from secretaria.services.tenant_config import TenantRuntimeConfig as _RC

        s = get_settings()
        content = secretary_system_prompt(
            _RC(
                tenant_id=None,  # type: ignore[arg-type]
                clinic_name="Clínica",
                language="pt-BR",
                timezone=s.CLINIC_TIMEZONE,
                appointment_duration_min=30,
                appointment_types=[],
                business_hours={},
                google_calendar_id="primary",
                google_refresh_token=None,
            )
        )
    return [system_message(content), *state["messages"]]


def _tool_cache_key(tool: Any) -> str:
    """A tool's identity in `_AGENTS`: its NAME, plus a declared variant.

    Two implementations may share one model-facing name - TASK-030's v1 and v2
    `set_booking_draft`, picked per clinic. Keyed by name alone, whichever compiled first
    would serve every clinic. A tool declares `metadata={"cache_variant": ...}` to be told
    apart; every other tool keys exactly as before.
    """
    name = getattr(tool, "name", str(tool))
    variant = (getattr(tool, "metadata", None) or {}).get("cache_variant")
    return f"{name}#{variant}" if variant else name


def build_agent(
    extra_tools: Sequence = (),
    topology: str = BOOKING_TOPOLOGY_UNKNOWN,
    *,
    toolset_v2: bool = False,
    editing: bool = False,
) -> Any:
    """Compile (or fetch from cache) the ReAct agent for THIS turn's capabilities.

    The capability set is `base_tools_for(topology)` + `extra_tools` (the
    tenant's entitled plugin tools). Cached per distinct set, keyed by tool
    NAME (see `_AGENTS` above) — the key therefore describes the EFFECTIVE set
    exactly, so two tenants that differ in topology, in entitlements, or in
    both can never share a graph: a multi-professional tenant's key simply has
    no `create_event` in it.
    """
    tools = effective_tools(topology, extra_tools, toolset_v2=toolset_v2, editing=editing)
    key = frozenset(_tool_cache_key(t) for t in tools)
    if editing:
        key = key | {"#editing"}
    if toolset_v2:
        # TASK-030 P4: a v2 agent's tools are wrapped differently (below), so it never
        # shares a cache entry with a v1 agent of the same names (a multi clinic, no extras).
        key = key | {"#toolset_v2"}
    cached = _AGENTS.get(key)
    if cached is not None:
        return cached
    # Guard the tool boundary in BOTH directions (ai/pii.py): tool arguments
    # are re-hydrated before they reach Google Calendar, tool results are
    # masked before they re-enter the model's context. The wrapper preserves
    # every tool's name, so `key` above — computed on the originals — still
    # describes this agent exactly.
    if toolset_v2:
        # TASK-030 P4: every answer passes its tool's declared allowlist (ai/tool_output.py)
        # BEFORE the pseudonymization guard sees it. The guard is the second wall, not the
        # first: it cannot mask a third party's name it has never seen.
        tools = list(wrap_tools_with_output_allowlist(tools))
    tools = list(wrap_tools_with_pseudonymizer(tools))

    # Claude, or OpenAI without an Anthropic key (ai/chat_model.py).
    model = build_chat_model(
        openai_max_tokens=get_settings().OPENAI_MAX_TOKENS,
        # Default is 2 — bumping to 5 cushions us against SSL_EOF /
        # APIConnectionError flakes that show up under sustained load.
        # Both SDKs apply exponential backoff between attempts.
        max_retries=5,
        # Per-request HTTP timeout. Without an explicit value the SDK falls
        # back to "no timeout", which means a stuck socket can block the
        # whole arq job until the worker is killed.
        timeout=60,
    )
    agent = create_react_agent(
        model,
        tools=tools,
        prompt=_prompt_with_today,
    )
    _AGENTS[key] = agent
    return agent


async def invoke_agent(messages: list[BaseMessage]) -> str:
    """Run the agent on a message list, return the last assistant reply.

    Shared by the dev terminal (scripts/test_agent.py) and run_agent below.
    Reads `_extra_tools_ctx` and `_booking_topology_ctx` (both set by
    run_agent) rather than taking them as parameters, so this function's
    signature — and every existing test that monkeypatches it with a
    `(messages)`-only fake — stays unchanged.
    """
    started = time.monotonic()
    agent = build_agent(
        _extra_tools_ctx.get(),
        _booking_topology_ctx.get(),
        toolset_v2=_ai_toolset_v2_ctx.get(),
        editing=_editing_ctx.get(),
    )
    result = await agent.ainvoke({"messages": messages})
    # The input history comes back first; everything after it is what THIS turn
    # did (model calls, tool calls, tool results).
    _log_agent_trace(
        result["messages"][len(messages) :],
        elapsed_ms=int((time.monotonic() - started) * 1000),
    )
    last = result["messages"][-1]
    # Claude answers in content blocks (thinking + text); only the text reaches the patient,
    # with Markdown bold turned into WhatsApp bold.
    return whatsapp_emphasis(reply_text(last))


def _log_agent_trace(new_messages: Sequence[BaseMessage], *, elapsed_ms: int) -> None:
    """One `llm_turn_trace` line per agent run: the black box, opened.

    Never raises: observability must not be able to fail a turn. A truncated or
    text-less run is logged at ERROR with a stable `verdict` so it can be counted.
    """
    try:
        summary = summarize_turn(new_messages)
        verdict = diagnose(summary)
        log = logger.info if verdict == "ok" else logger.error
        log(
            "llm_turn_trace",
            conversation_id=str(_conversation_id_ctx.get() or ""),
            model=model_name(),
            max_completion_tokens=token_cap(get_settings().OPENAI_MAX_TOKENS),
            verdict=verdict,
            elapsed_ms=elapsed_ms,
            **summary,
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("llm_turn_trace_failed", error_type=type(exc).__name__)


def _log_trace_content(
    history: Sequence[BaseMessage],
    tenant_config: TenantRuntimeConfig | None,
    conversation_id: UUID,
) -> None:
    """Opt-in (`LLM_TRACE_CONTENT`): exactly what the model is about to read.

    `history` is already pseudonymized (`scrub_messages` runs first), so patient
    names/phones/e-mails are tokens here. The system prompt is tenant config,
    not patient data. Two events (prompt, history) so a log backend with a
    line-size cap cannot truncate one behind the other.
    """
    try:
        prompt = _turn_system_prompt(tenant_config) if tenant_config is not None else None
        logger.info(
            "llm_trace_prompt",
            conversation_id=str(conversation_id),
            prompt_chars=len(prompt or ""),
            prompt_sha256=_body_digest(prompt or ""),
            system_prompt=prompt,
        )
        logger.info(
            "llm_trace_history",
            conversation_id=str(conversation_id),
            messages=[
                {"role": getattr(m, "type", "?"), "text": str(m.content)} for m in history
            ],
        )
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("llm_trace_content_failed", error_type=type(exc).__name__)


async def _invoke_agent_with_retry(
    messages: list[BaseMessage],
    conversation_id: UUID,
) -> str:
    """Top-level safety net: one extra attempt on transient network errors.

    The vendor SDK already retries connection errors / timeouts 5x
    inside a single LLM call. This wrapper covers the remaining failure
    mode: a TLS connection that survives the SDK retries but dies between
    the LLM call and the tool call (or vice-versa) inside the ReAct loop.
    One full re-invocation of the agent salvages the turn at the cost of
    re-doing the work already done in the failed attempt.
    """
    try:
        return await invoke_agent(messages)
    except _TRANSIENT_NETWORK_EXCEPTIONS as exc:
        logger.warning(
            "ai_run_agent_transient_retry",
            error=str(exc),
            error_type=type(exc).__name__,
            conversation_id=str(conversation_id),
        )
        await asyncio.sleep(1)
        return await invoke_agent(messages)


async def _load_history(conversation_id: UUID) -> list[BaseMessage]:
    """Reconstruct LangChain message history from the DB.

    Pulls the most recent HISTORY_LIMIT messages, returns them in chronological
    order. The inbound message that just triggered this call MUST already be
    persisted (workers/tasks.py guarantees this before calling run_agent).
    """
    async with async_session_factory() as session:
        rows = await session.scalars(
            select(Message)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc())
            .limit(HISTORY_LIMIT)
        )
        recent = list(rows)
    recent.reverse()

    out: list[BaseMessage] = []
    # The answer to the name question is replaced before the model sees it
    # (services/patient_name.py): an answer that did not parse holds a name
    # the pseudonymizer never registered. Keyed on the bot row that asked, so
    # no column is needed and the staff console keeps the real text.
    previous_bot_body: str | None = None
    for m in recent:
        if m.sender == MessageSender.PATIENT and is_name_question(previous_bot_body):
            previous_bot_body = None
            out.append(HumanMessage(content=NAME_ANSWER_LLM_PLACEHOLDER))
            continue
        # Same treatment for the answer to "qual é o nome da pessoa que vai
        # ser atendida?" (services/attendee.py): a parsed answer is also
        # masked as ATENDIDO, but a refused one ("minha mãe, Ana") is a third
        # party's name nobody registered.
        if m.sender == MessageSender.PATIENT and is_attendee_name_question(previous_bot_body):
            previous_bot_body = None
            out.append(HumanMessage(content=ATTENDEE_NAME_LLM_PLACEHOLDER))
            continue
        previous_bot_body = m.body if m.sender != MessageSender.PATIENT else None
        # A tap is stored as its title alone (the text staff see); the agent
        # reads it with the row's payload re-attached - the "<rótulo> (<iso>)"
        # its [SLOTS] instructions promise, on this turn AND on the later
        # [CONFIRM] turn that actually books it.
        content = inbound_routing_text(m.body, m.interactive_reply_id) or ""
        if not content:
            continue
        if m.sender == MessageSender.PATIENT:
            out.append(HumanMessage(content=content))
        else:
            # BOT and HUMAN secretary turns both look like assistant turns to
            # the LLM. A human reply acts as the model's prior message.
            out.append(AIMessage(content=content))
    return out


def _config_with_selected_professional(
    tenant_config: TenantRuntimeConfig | None, selected_professional
) -> TenantRuntimeConfig | None:
    """Overlay an explicitly-selected professional onto the runtime config.

    `load_tenant_config` only carries professional context when the tenant has
    EXACTLY ONE active professional — that behavior is relied on elsewhere and
    stays untouched. For multi-professional tenants the deterministic flow
    records the patient's pick on the conversation
    (`flow_selected_professional_id`); the worker passes that professional's
    snapshot here so the prompt's SOBRE O PROFISSIONAL block renders for THIS
    turn exactly as it would for a single-professional tenant. Only the
    prompt-facing fields are replaced — calendar resolution is untouched (the
    base tools stay tenant-level; per-professional booking remains the
    multi_professional plugin tools' job).
    """
    if tenant_config is None or selected_professional is None:
        return tenant_config
    return replace(
        tenant_config,
        professional_id=getattr(selected_professional, "id", None),
        specialty=getattr(selected_professional, "specialty", None),
        about=getattr(selected_professional, "about", None),
        context_doctor_message=getattr(selected_professional, "context_doctor_message", None),
    )


async def run_agent(
    message: str,
    context: dict,
    tenant_config: TenantRuntimeConfig | None = None,
    **kwargs,
) -> str:
    """arq-side entry point - `_run_agent_turn` (every keyword documented there), plus the
    patient notices a tool queued during the turn (TASK-094 D7): a fresh list per turn, and
    the reply comes back wrapped by `with_patient_notices` whatever its shape (text, sentinel,
    fallback), so a rule the patient must read is never lost to a hand-back or an error."""
    notices: list[str] = []
    token = _patient_notices_ctx.set(notices)
    try:
        reply = await _run_agent_turn(message, context, tenant_config, **kwargs)
    finally:
        _patient_notices_ctx.reset(token)
    return with_patient_notices(reply, notices)


async def _run_agent_turn(
    message: str,
    context: dict,
    tenant_config: TenantRuntimeConfig | None = None,
    extra_tools: Sequence = (),
    redis=None,
    selected_professional=None,
    include_post_consult_knowledge: bool = False,
    appointment_context: str | None = None,
    booking_topology: str = BOOKING_TOPOLOGY_UNKNOWN,
    conversation_state: str | None = None,
    toolset_v2: bool = False,
    editing: bool = False,
    channel: str = CHANNEL_WHATSAPP,
    patient_identity: PatientIdentityStatus | None = None,
    clinic_features: ClinicFeatures | None = None,
    selected_unit_id: UUID | None = None,
) -> str:
    """arq-side entry point: build history + run agent + return reply text.

    `conversation_state` is turn-scoped, see services/llm_context.py.
    `channel` is the conversation's channel (`_ReplyContext.channel`), so the
    prompt names the surface the patient is on (ai/prompts.py); the default
    keeps every existing caller on the WhatsApp wording.
    `patient_identity` / `clinic_features` (TASK-072): booleans on which identity data we hold
    and which optional features are ON for the clinic, built by the worker
    (services/llm_context.py); None leaves the prompt without those blocks.
    `tenant_config` provides per-tenant Calendar credentials and prompt data.
    When None, falls back to the single-tenant env-var scaffold (Fase A / dev).
    `extra_tools` are plugin-contributed LangChain tools for THIS tenant's
    entitlements (see plugins/registry.py:agent_tools_for) — appended to the
    base tools; the agent for that exact combination is resolved/cached by
    build_agent (via invoke_agent, which reads them off `_extra_tools_ctx`).
    `redis` is the arq Redis pool (workers/tasks.py's `ctx["redis"]`), threaded
    through via `_redis_ctx` purely so a tool deep inside the agent loop
    (ai/tools.py:_persist_appointment) can fire-and-forget enqueue
    `run_post_booking_hooks` after a successful booking. `None` (dev scripts,
    tests) makes that enqueue a silent no-op.
    `selected_professional` is the flow-selected professional's plain snapshot
    (id/specialty/about/context_doctor_message), overlaid onto the prompt
    config for this turn — see `_config_with_selected_professional`.
    `include_post_consult_knowledge` gates `tenant_config.post_consult_knowledge`
    for THIS turn's prompt: False (the default) blanks it so the system prompt
    stays turn-appropriate; the caller (workers/tasks.py's
    `_should_inject_post_consult_knowledge`) decides when the turn qualifies.
    `booking_topology` is the tenant's real shape (services/booking_scope.py),
    computed by the worker from the ACTIVE professionals roster it already
    loaded. It decides the capability set for this turn (`base_tools_for`) and
    rides in a ContextVar so each tool can also refuse defensively — the
    default UNKNOWN keeps the historical tenant-level behaviour for dev
    scripts and direct callers.
    `appointment_context` is the mirror image of that gate: a pre-rendered
    "consultas marcadas" block (workers/tasks.py's `_appointment_context_text`,
    gated by `_should_inject_appointment_context`) that this call should carry
    for THIS turn's prompt — None (the default) leaves
    `tenant_config.appointment_context` at its normal unset state, since unlike
    post_consult_knowledge this field is NEVER populated by `load_tenant_config`
    (see services/tenant_config.py::TenantRuntimeConfig.appointment_context).
    `toolset_v2` is the per-clinic switch `flow_router.ai_draft_v2_enabled`, decided by the
    worker (workers/shared/llm_context.py::_ai_toolset_v2): True builds the agent without
    the tools that read busy intervals or write to the agenda (`effective_tools`; the
    blind create/cancel the worker hands over stay) and makes each of them refuse if one
    arrives anyway. False (the default) changes nothing.
    """
    conversation_id = UUID(context["conversation_id"])
    tenant_config = _config_with_selected_professional(tenant_config, selected_professional)
    if (
        tenant_config is not None
        and not include_post_consult_knowledge
        and tenant_config.post_consult_knowledge is not None
    ):
        # Turn-scoped injection: only a qualifying turn (see
        # _should_inject_post_consult_knowledge) gets this in its prompt.
        tenant_config = replace(tenant_config, post_consult_knowledge=None)
    if tenant_config is not None and appointment_context is not None:
        # Turn-scoped injection, filling rather than blanking (see the
        # docstring above): only a qualifying turn (see
        # _should_inject_appointment_context) ever passes a value here.
        tenant_config = replace(tenant_config, appointment_context=appointment_context)
    if tenant_config is not None and conversation_state is not None:
        tenant_config = replace(tenant_config, conversation_state=conversation_state)
    if tenant_config is not None and channel != tenant_config.channel:
        tenant_config = replace(tenant_config, channel=channel)
    if tenant_config is not None and (patient_identity is not None or clinic_features is not None):
        # TASK-072: per-turn facts (booleans only), never loaded from the DB here.
        tenant_config = replace(
            tenant_config, patient_identity=patient_identity, clinic_features=clinic_features
        )
    if tenant_config is not None and selected_unit_id is not None:
        # TASK-094 D4: the unit this booking already has - the prompt then cites only its
        # address (ai/prompts.py::_units_to_cite). Per turn, never loaded from the DB here.
        tenant_config = replace(tenant_config, selected_unit_id=selected_unit_id)

    # Build a per-tenant CalendarService and inject it via ContextVar so the
    # cached process-wide agent uses the right credentials for this call.
    cal = (
        CalendarService.from_tenant_config(tenant_config)
        if tenant_config is not None
        else CalendarService()
    )
    tok_cal = _calendar_ctx.set(cal)
    tok_cfg = _tenant_config_ctx.set(tenant_config)
    tok_conv = _conversation_id_ctx.set(conversation_id)
    tok_tid = _tenant_id_ctx.set(tenant_config.tenant_id if tenant_config else None)
    tok_tools = _extra_tools_ctx.set(extra_tools)
    tok_redis = _redis_ctx.set(redis)
    tok_topology = _booking_topology_ctx.set(booking_topology)
    tok_toolset_v2 = _ai_toolset_v2_ctx.set(toolset_v2)
    tok_editing = _editing_ctx.set(editing)
    # Seeded from this conversation's stored map, so a phone tokenized last
    # week keeps its token today. Installed in a ContextVar because the tool
    # wrapper (ai/pii.py) runs deep inside the ReAct loop, in a context
    # LangGraph copies — a value SET here is visible there, and the map GROWS
    # there, on the same object.
    pseudonymizer = await load_pseudonymizer(conversation_id)
    tok_pii = _pseudonymizer_ctx.set(pseudonymizer)

    capabilities = [
        getattr(t, "name", str(t))
        for t in effective_tools(
            booking_topology, extra_tools, toolset_v2=toolset_v2, editing=editing
        )
    ]
    logger.info(
        "agent_capabilities_resolved",
        conversation_id=str(conversation_id),
        tenant_id=str(tenant_config.tenant_id) if tenant_config is not None else None,
        topology=booking_topology,
        toolset_v2=toolset_v2,
        # Tool NAMES are product surface, not tenant data — safe to log, and
        # the only way to prove after the fact which set a turn actually ran
        # with. Nothing from the prompt or the arguments is included.
        capabilities=sorted(capabilities),
        capability_count=len(capabilities),
    )

    try:
        history = await _load_history(conversation_id)
        if not history:
            logger.warning("ai_run_agent_no_history", conversation_id=str(conversation_id))
            history = [HumanMessage(content=message)]
        # Nothing below this line sends un-masked patient text abroad: the
        # history is the ONLY patient-authored material in the request (the
        # system prompt is tenant/professional config — ai/prompts.py — and
        # tool results are masked at the boundary by the wrapper).
        history = scrub_messages(
            history, pseudonymizer, portal_history=channel == CHANNEL_BRAIN_MESSAGE
        )
        settings = get_settings()
        logger.info(
            "llm_turn_started",
            conversation_id=str(conversation_id),
            model=model_name(),
            history_messages=len(history),
            history_chars=sum(len(str(m.content)) for m in history),
            # Whether the turn-scoped blocks reached the prompt. A turn that
            # "ignores the state" is first suspected of never having received it.
            has_conversation_state=bool(tenant_config and tenant_config.conversation_state),
            has_appointment_context=bool(tenant_config and tenant_config.appointment_context),
            has_post_consult_knowledge=bool(tenant_config and tenant_config.post_consult_knowledge),
            has_tenant_config=tenant_config is not None,
            timeout_s=settings.LLM_TURN_TIMEOUT_SECONDS,
        )
        if settings.LLM_TRACE_CONTENT:
            _log_trace_content(history, tenant_config, conversation_id)
        started = time.monotonic()
        model_reply = await asyncio.wait_for(
            _invoke_agent_with_retry(history, conversation_id),
            timeout=settings.LLM_TURN_TIMEOUT_SECONDS,
        )
        if settings.LLM_TRACE_CONTENT:
            # The model-facing form (pseudonymized), logged BEFORE rehydrate so
            # no real name ever reaches the log even with the trace on.
            logger.info(
                "llm_trace_reply", conversation_id=str(conversation_id), reply=model_reply
            )
        reply = rehydrate_reply(model_reply, pseudonymizer, conversation_id)
        logger.info(
            "llm_turn_finished",
            conversation_id=str(conversation_id),
            elapsed_ms=int((time.monotonic() - started) * 1000),
            reply_len=len(reply or ""),
            is_sentinel=bool(reply and reply.startswith("__")),
        )
    except TimeoutError:
        # The whole turn blew its wall-clock budget (see LLM_TURN_TIMEOUT_SECONDS).
        # Answering with the apology beats arq cancelling the job at 300s and the
        # patient seeing nothing at all.
        logger.error(
            "ai_run_agent_turn_timeout",
            conversation_id=str(conversation_id),
            timeout_s=get_settings().LLM_TURN_TIMEOUT_SECONDS,
        )
        return FALLBACK_REPLY
    except CalendarUnavailableError:
        # A calendar tool failed (token revoked / Google down / 5xx). It
        # propagates unwrapped out of the LangGraph ToolNode, so we catch it by
        # type here. The worker turns this sentinel into a patient message and
        # hands the conversation to a human secretary. (A ContextVar flag would
        # NOT work: LangGraph runs tool nodes in a copied context.)
        logger.warning(
            "ai_run_agent_calendar_unavailable",
            conversation_id=str(conversation_id),
        )
        return CALENDAR_UNAVAILABLE_SENTINEL
    except HumanHandoffRequested as exc:
        logger.info(
            "ai_run_agent_human_handoff",
            conversation_id=str(conversation_id),
            reason=exc.reason,
        )
        return f"{HUMAN_HANDOFF_SENTINEL_PREFIX}{exc.reason}"
    except HumanHandoffOfferRequested as exc:
        logger.info(
            "ai_run_agent_human_handoff_offer",
            conversation_id=str(conversation_id),
            has_intro=bool(exc.intro),
        )
        return with_handback_intro(HUMAN_HANDOFF_OFFER_SENTINEL, exc.intro)

    except ShowMainMenuRequested as exc:
        # The agent chose to hand the patient back to the button menu — same
        # propagation path as CalendarUnavailableError above.
        logger.info(
            "ai_run_agent_show_main_menu",
            conversation_id=str(conversation_id),
            has_intro=bool(exc.intro),
        )
        return with_handback_intro(SHOW_MAIN_MENU_SENTINEL, exc.intro)
    except SelectProfessionalRequested as exc:
        logger.info(
            "ai_run_agent_select_professional",
            conversation_id=str(conversation_id),
            professional_id=str(exc.professional_id),
            has_intro=bool(exc.intro),
        )
        return with_handback_intro(
            f"{SELECT_PROFESSIONAL_SENTINEL_PREFIX}{exc.professional_id}", exc.intro
        )
    except ManageAppointmentRequested as exc:
        # The agent chose to hand a reschedule/cancel request back to the
        # deterministic manage flow — same propagation path as the sentinels
        # above; it NEVER performs the action itself. A v1 request (action only)
        # serializes to the bare action, byte for byte (services/manage_request.py).
        request = exc.request
        logger.info(
            "ai_run_agent_manage_appointment",
            conversation_id=str(conversation_id),
            action=request.action,
            has_appointment=request.appointment is not None,
            has_day=request.day is not None,
            has_time=request.time is not None,
            has_intro=bool(exc.intro),
        )
        return with_handback_intro(
            f"{MANAGE_APPOINTMENT_SENTINEL_PREFIX}{request.to_payload()}", exc.intro
        )
    except AppointmentEditRequested as exc:
        logger.info("ai_run_agent_propose_appointment_edit", conversation_id=str(conversation_id))
        return APPOINTMENT_EDIT_SENTINEL_PREFIX + json.dumps(exc.proposal, ensure_ascii=False)
    except BookingDraftRequested as exc:
        draft = exc.draft
        logger.info(
            "ai_run_agent_set_booking_draft",
            conversation_id=str(conversation_id),
            has_type=draft.service is not None,
            has_professional=draft.professional_id is not None,
            has_insurance=draft.insurance is not None,
            has_for_whom=draft.attendee is not None,
            has_day=draft.day is not None,
            has_time=draft.time is not None,
            has_intro=bool(exc.intro),
        )
        return with_handback_intro(BOOKING_DRAFT_SENTINEL_PREFIX + draft.to_payload(), exc.intro)
    except GuidedBookingRequested as exc:
        # The agent chose to hand the BOOKING itself to the button flow —
        # same propagation path as the sentinels above. The service name is
        # already canonical (the tool proved it against the catalog), so only
        # its presence is logged: WHICH service this patient is booking is not
        # something the count-only observability here needs.
        logger.info(
            "ai_run_agent_start_guided_booking",
            conversation_id=str(conversation_id),
            has_type=exc.appointment_type is not None,
            has_intro=bool(exc.intro),
        )
        return with_handback_intro(
            f"{START_GUIDED_BOOKING_SENTINEL_PREFIX}{exc.appointment_type or ''}", exc.intro
        )
    except Exception as exc:
        logger.error(
            "ai_run_agent_failed",
            error=str(exc),
            error_type=type(exc).__name__,
            conversation_id=str(conversation_id),
        )
        return FALLBACK_REPLY
    finally:
        _calendar_ctx.reset(tok_cal)
        _tenant_config_ctx.reset(tok_cfg)
        _conversation_id_ctx.reset(tok_conv)
        _tenant_id_ctx.reset(tok_tid)
        _extra_tools_ctx.reset(tok_tools)
        _redis_ctx.reset(tok_redis)
        _booking_topology_ctx.reset(tok_topology)
        _ai_toolset_v2_ctx.reset(tok_toolset_v2)
        _editing_ctx.reset(tok_editing)
        _pseudonymizer_ctx.reset(tok_pii)
        # In `finally`, not on the happy path: the map has already grown by the
        # time any of the sentinel exceptions above fires, and re-minting those
        # tokens next turn would make the model read one person as two. The
        # save happens AFTER the invoke because the tool wrapper adds entries
        # during it.
        await persist_pseudonymizer(conversation_id, pseudonymizer)

    if not reply:
        logger.warning("ai_run_agent_empty_reply", conversation_id=str(conversation_id))
        return FALLBACK_REPLY
    if _looks_like_meta_output(reply):
        # Model hallucinated chat-platform narration ("this message was
        # generated by the assistant... ignore"). Block it from reaching the
        # patient and capture the rejected body for prompt-tuning later.
        logger.error(
            "ai_run_agent_meta_output_rejected",
            conversation_id=str(conversation_id),
            # Length + digest + which pattern matched. NEVER the reply itself:
            # the model's narration quotes the patient back (PROMPT_FIX_21).
            rejected_len=len(reply),
            rejected_sha256=_body_digest(reply),
            reason=_meta_output_reason(reply),
        )
        return FALLBACK_REPLY
    return reply
