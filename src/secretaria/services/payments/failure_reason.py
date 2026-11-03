"""Closed vocabulary of Pix charge-failure reasons.

A failed charge is recorded as stage + reason + HTTP status, never as free text: `classify`
only ever returns a member of `FailureReason`, and anything it does not recognise is `unknown`.
`user_text` gives the plain-Portuguese sentence shown to the clinic (e-mail, badge).

Provider names (TASK-074, ruling R2): every sentence is written ONCE, naming "Asaas". For another
provider (`provider="mercadopago"`) the provider's display name replaces "Asaas" through
`_PROVIDER_DISPLAY_NAMES`, and the Asaas panel link becomes that provider's panel link through
`_PANEL_LINKS`. The default (`provider="asaas"`) and any unknown provider value return the Asaas
copy byte for byte, so no existing caller changes behaviour. A reason whose remedy differs for a
provider (Mercado Pago connects by OAuth: there is no key to paste) has its own entry in the ONE
override table `_PROVIDER_OVERRIDES`; nothing else is copied.
"""

from enum import StrEnum
from typing import NamedTuple


class FailureReason(StrEnum):
    customer_rejected = "customer_rejected"
    customer_document_invalid = "customer_document_invalid"
    charge_rejected = "charge_rejected"
    value_too_low = "value_too_low"
    account_not_enabled = "account_not_enabled"
    pix_key_missing = "pix_key_missing"
    qr_unavailable = "qr_unavailable"
    api_key_invalid = "api_key_invalid"
    permission_denied = "permission_denied"
    rate_limited = "rate_limited"
    provider_unavailable = "provider_unavailable"
    persist_failed = "persist_failed"
    no_account = "no_account"
    unknown = "unknown"


_CHARGE_TEXT_REASONS = {
    "value": FailureReason.value_too_low,
    "pix_key": FailureReason.pix_key_missing,
    "account": FailureReason.account_not_enabled,
}


def classify(
    stage: str, status_code: int, code_hint: str | None, text_reason: str | None
) -> FailureReason:
    """Map one failed provider call to a closed reason. Status rules come first; `text_reason`
    is a fixed keyword (never Asaas text) and only refines a 400. `code_hint` is accepted for
    the day a symbolic code is worth a rule; no rule uses it yet."""
    if status_code == 401:
        return FailureReason.api_key_invalid
    if status_code == 403:
        return FailureReason.permission_denied
    if status_code == 429:
        return FailureReason.rate_limited
    if status_code == 0 or status_code >= 500:
        return FailureReason.provider_unavailable
    if status_code == 400 and stage == "customer":
        if text_reason == "document":
            return FailureReason.customer_document_invalid
        return FailureReason.customer_rejected
    if status_code == 400 and stage == "charge":
        return _CHARGE_TEXT_REASONS.get(text_reason or "", FailureReason.charge_rejected)
    return FailureReason.unknown


_USER_TEXT: dict[FailureReason, str] = {
    FailureReason.customer_rejected: "O Asaas não aceitou o cadastro do paciente.",
    FailureReason.customer_document_invalid: (
        "O Asaas não aceitou o CPF informado pelo paciente."
    ),
    FailureReason.charge_rejected: "O Asaas não aceitou a cobrança do sinal.",
    FailureReason.value_too_low: "O valor do sinal é menor que o mínimo aceito pelo Asaas.",
    FailureReason.account_not_enabled: (
        "A conta do Asaas ainda não está habilitada para receber cobranças."
    ),
    FailureReason.pix_key_missing: "A conta do Asaas ainda não tem uma chave Pix cadastrada.",
    FailureReason.qr_unavailable: (
        "O Asaas criou a cobrança, mas não devolveu o código Pix. "
        "Normalmente falta cadastrar uma chave Pix na conta do Asaas."
    ),
    FailureReason.api_key_invalid: "A chave do Asaas guardada não é mais válida.",
    FailureReason.permission_denied: "A chave do Asaas não tem permissão para criar cobranças.",
    FailureReason.rate_limited: "O Asaas recebeu pedidos demais e pediu para aguardar um pouco.",
    FailureReason.provider_unavailable: "O Asaas ficou fora do ar ou não respondeu a tempo.",
    FailureReason.persist_failed: "A cobrança foi criada, mas não conseguimos registrá-la aqui.",
    FailureReason.no_account: "A clínica ainda não conectou uma conta do Asaas.",
    FailureReason.unknown: "Não foi possível identificar o motivo da falha na cobrança.",
}


# The ONE substitution table: the copy above names "Asaas"; other providers swap the name.
_COPY_PROVIDER_NAME = "Asaas"
_PROVIDER_DISPLAY_NAMES: dict[str, str] = {
    "asaas": "Asaas",
    "mercadopago": "Mercado Pago",
}


def _for_provider(text: str, provider: str) -> str:
    """The copy with the provider's display name. Unknown providers read as the Asaas copy."""
    name = _PROVIDER_DISPLAY_NAMES.get(provider, _COPY_PROVIDER_NAME)
    return text if name == _COPY_PROVIDER_NAME else text.replace(_COPY_PROVIDER_NAME, name)


def _override(reason: FailureReason, provider: str) -> "_Override | None":
    return _PROVIDER_OVERRIDES.get(provider, {}).get(reason)


def user_text(reason: FailureReason, provider: str = "asaas") -> str:
    """Plain-Portuguese sentence for one reason: no names, documents, e-mails or provider text."""
    override = _override(reason, provider)
    if override is not None:
        return override.user
    return _for_provider(_USER_TEXT[reason], provider)


def coerce(value: "FailureReason | str | None") -> FailureReason | None:
    """A stored or carried reason back into the closed vocabulary: None/blank stays None (no
    reason), anything not in the vocabulary becomes `unknown` - never raises, so a stray value
    can never be stored or shown as it is."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        return FailureReason(value)
    except ValueError:
        return FailureReason.unknown


def text_for(value: "FailureReason | str | None", provider: str = "asaas") -> str | None:
    """`user_text` of a stored reason (unknown values read as `unknown`), None without one."""
    reason = coerce(value)
    return user_text(reason, provider) if reason is not None else None


_ACTION_TEXT: dict[FailureReason, str] = {
    FailureReason.customer_rejected: (
        "Confira no painel do Asaas se a conta está liberada para cadastrar clientes"
    ),
    FailureReason.customer_document_invalid: (
        "Nada a fazer na clínica: peça ao paciente o CPF correto "
        "ao confirmar a consulta com ele"
    ),
    FailureReason.charge_rejected: "Confira no painel do Asaas se a conta pode criar cobranças",
    FailureReason.value_too_low: (
        "Aumente o valor do sinal no Portal para pelo menos o mínimo aceito pelo Asaas"
    ),
    FailureReason.account_not_enabled: "Conclua o cadastro no painel do Asaas",
    FailureReason.pix_key_missing: "Cadastre uma chave Pix no painel do Asaas",
    FailureReason.qr_unavailable: "Cadastre uma chave Pix no painel do Asaas",
    FailureReason.api_key_invalid: (
        "Gere uma chave nova no painel do Asaas e cole na configuração do sinal no Portal"
    ),
    FailureReason.permission_denied: (
        "Gere no painel do Asaas uma chave nova com permissão para cobranças e cole na "
        "configuração do sinal no Portal"
    ),
    FailureReason.rate_limited: "Nada a fazer: o Asaas costuma voltar ao normal em poucos minutos",
    FailureReason.provider_unavailable: (
        "Nada a fazer: o Asaas costuma voltar ao normal em poucos minutos"
    ),
    FailureReason.persist_failed: "Avise o suporte da SecretarIA e confira a cobrança no Asaas",
    FailureReason.no_account: "Conecte a conta do Asaas no Portal",
    FailureReason.unknown: "Avise o suporte da SecretarIA",
}


def action_text(reason: FailureReason, provider: str = "asaas") -> str:
    """One-line "what to do" for the clinic, per reason. Kept next to `user_text`: both are
    fixed plain-Portuguese copy with no names, documents, e-mails or provider text."""
    override = _override(reason, provider)
    if override is not None:
        return override.action
    return _for_provider(_ACTION_TEXT[reason], provider)


class ActionLink(StrEnum):
    """Where the clinic fixes a reason: the provider's panel or the deposit settings in the
    Portal. `mercadopago_panel` resolves to `Settings.MERCADOPAGO_PANEL_URL`."""

    asaas_panel = "asaas_panel"
    portal_deposit = "portal_deposit"
    mercadopago_panel = "mercadopago_panel"


# Owner's decision (2026-10-29): the e-mail carries a link straight to where the "O que fazer"
# happens. Reasons with nothing for the clinic to do (patient's CPF, Asaas busy or down, unknown
# -> support) carry none.
_ACTION_LINKS: dict[FailureReason, tuple[ActionLink, ...]] = {
    FailureReason.customer_rejected: (ActionLink.asaas_panel,),
    FailureReason.customer_document_invalid: (),
    FailureReason.charge_rejected: (ActionLink.asaas_panel,),
    FailureReason.value_too_low: (ActionLink.portal_deposit,),
    FailureReason.account_not_enabled: (ActionLink.asaas_panel,),
    FailureReason.pix_key_missing: (ActionLink.asaas_panel,),
    FailureReason.qr_unavailable: (ActionLink.asaas_panel,),
    FailureReason.api_key_invalid: (ActionLink.asaas_panel, ActionLink.portal_deposit),
    FailureReason.permission_denied: (ActionLink.asaas_panel, ActionLink.portal_deposit),
    FailureReason.rate_limited: (),
    FailureReason.provider_unavailable: (),
    FailureReason.persist_failed: (ActionLink.asaas_panel,),
    FailureReason.no_account: (ActionLink.portal_deposit,),
    FailureReason.unknown: (),
}


# The table above names the Asaas panel; another provider's panel takes its place.
_PANEL_LINKS: dict[str, ActionLink] = {
    "asaas": ActionLink.asaas_panel,
    "mercadopago": ActionLink.mercadopago_panel,
}


def action_links(reason: FailureReason, provider: str = "asaas") -> tuple[ActionLink, ...]:
    """The places (in order) the e-mail links to for this reason; empty when there is none."""
    override = _override(reason, provider)
    if override is not None:
        return override.links
    panel = _PANEL_LINKS.get(provider, ActionLink.asaas_panel)
    links = _ACTION_LINKS[reason]
    return tuple(panel if link is ActionLink.asaas_panel else link for link in links)


class _Override(NamedTuple):
    user: str
    action: str
    links: tuple[ActionLink, ...]


# Reasons whose remedy is different for a provider, not just its name. Mercado Pago connects by
# OAuth only (TASK-074 fix round 1): an invalid or under-permitted connection is fixed by
# reconnecting in the Portal, never by generating and pasting a key.
_MP_RECONNECT = "Reconecte a conta do Mercado Pago na configuração do sinal no Portal"
_PROVIDER_OVERRIDES: dict[str, dict[FailureReason, _Override]] = {
    "mercadopago": {
        FailureReason.api_key_invalid: _Override(
            "A conexão com o Mercado Pago não é mais válida.",
            _MP_RECONNECT,
            (ActionLink.portal_deposit,),
        ),
        FailureReason.permission_denied: _Override(
            "A conta do Mercado Pago não tem permissão para criar cobranças.",
            _MP_RECONNECT,
            (ActionLink.portal_deposit,),
        ),
    },
}
