"""Closed vocabulary of Pix charge-failure reasons (Plano 2, Task 1).

Every failed charge is recorded as stage + reason + HTTP status, never free text. The reason is a
member of `FailureReason`; whatever does not match becomes `unknown`.
"""

import re

import httpx
import pytest

from secretaria.services.payments import asaas as asaas_module
from secretaria.services.payments.asaas import AsaasClient, AsaasError, _classify_text
from secretaria.services.payments.failure_reason import FailureReason, classify, user_text
from secretaria.services.payments.provider import ProviderError

R = FailureReason


@pytest.mark.parametrize(
    ("stage", "status", "code_hint", "text_reason", "expected"),
    [
        ("charge", 401, None, None, R.api_key_invalid),
        ("customer", 401, "invalid_access_token", None, R.api_key_invalid),
        ("charge", 403, None, None, R.permission_denied),
        ("charge", 429, None, None, R.rate_limited),
        ("charge", 503, None, None, R.provider_unavailable),
        ("customer", 500, None, None, R.provider_unavailable),
        ("charge", 0, "connection_error", None, R.provider_unavailable),
        ("customer", 400, "invalid_object", None, R.customer_rejected),
        ("customer", 400, None, "document", R.customer_document_invalid),
        ("charge", 400, "invalid_object", None, R.charge_rejected),
        ("charge", 400, None, "value", R.value_too_low),
        ("charge", 400, None, "pix_key", R.pix_key_missing),
        ("charge", 400, None, "account", R.account_not_enabled),
        ("charge", 400, None, "something-else", R.charge_rejected),
        ("charge", 404, None, None, R.unknown),
        ("charge", 422, None, None, R.unknown),
        ("qr", 400, None, None, R.unknown),
    ],
)
def test_classify_by_status(stage, status, code_hint, text_reason, expected) -> None:
    assert classify(stage, status, code_hint, text_reason) is expected


def test_status_rules_win_over_text_reason() -> None:
    assert classify("charge", 401, None, "pix_key") is R.api_key_invalid
    assert classify("charge", 503, None, "value") is R.provider_unavailable


def test_classify_never_returns_free_text() -> None:
    stages = ["customer", "charge", "qr", "", "free text with CPF 123.456.789-09"]
    statuses = [-1, 0, 200, 400, 401, 403, 404, 429, 500, 599]
    hints = [None, "", "invalid_object", "Maria da Silva maria@example.com"]
    texts = [None, "", "document", "value", "pix_key", "account", "Maria 12345678909"]
    for stage in stages:
        for status in statuses:
            for hint in hints:
                for text in texts:
                    result = classify(stage, status, hint, text)
                    assert isinstance(result, FailureReason)


def test_user_text_covers_every_reason() -> None:
    for reason in FailureReason:
        text = user_text(reason)
        assert isinstance(text, str) and text.strip()
        assert "@" not in text
        assert not re.search(r"\d", text)


def test_user_text_examples() -> None:
    assert user_text(R.pix_key_missing) == (
        "A conta do Asaas ainda não tem uma chave Pix cadastrada."
    )
    assert user_text(R.qr_unavailable) == (
        "O Asaas criou a cobrança, mas não devolveu o código Pix. "
        "Normalmente falta cadastrar uma chave Pix na conta do Asaas."
    )


def test_reason_values_are_the_agreed_symbols() -> None:
    assert {r.value for r in FailureReason} == {
        "customer_rejected",
        "customer_document_invalid",
        "charge_rejected",
        "value_too_low",
        "account_not_enabled",
        "pix_key_missing",
        "qr_unavailable",
        "api_key_invalid",
        "permission_denied",
        "rate_limited",
        "provider_unavailable",
        "persist_failed",
        "no_account",
        "unknown",
    }


def test_provider_error_carries_reason_and_stage_defaulting_to_none() -> None:
    plain = ProviderError("create_failed", status_code=400)
    assert plain.reason is None and plain.stage is None
    rich = ProviderError("create_failed", status_code=400, reason=R.pix_key_missing, stage="charge")
    assert rich.reason is R.pix_key_missing and rich.stage == "charge"
    assert str(rich) == "payment provider error: create_failed"


def _install_transport(monkeypatch: pytest.MonkeyPatch, handler) -> None:
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    def _factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(asaas_module.httpx, "AsyncClient", _factory)


def test_classify_text_detects_only_the_document_for_now() -> None:
    doc = httpx.Response(
        400, json={"errors": [{"code": "invalid_object", "description": "Informe o CPF ou CNPJ."}]}
    )
    other = httpx.Response(
        400, json={"errors": [{"code": "invalid_object", "description": "Valor mínimo é 5."}]}
    )
    assert _classify_text(doc) == "document"
    assert _classify_text(other) is None
    assert _classify_text(httpx.Response(400, content=b"<html>")) is None


async def test_asaas_error_does_not_store_description(monkeypatch: pytest.MonkeyPatch) -> None:
    cpf = "123.456.789-09"
    description = f"O CPF {cpf} do cliente Maria é inválido; informe o CPF ou CNPJ."

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"errors": [{"code": "invalid_object", "description": description}]}
        )

    _install_transport(monkeypatch, handler)
    with pytest.raises(AsaasError) as exc_info:
        await AsaasClient("key").create_pix_payment("cus_1", 6000, "ref", "Sinal", "2026-10-26")
    error = exc_info.value
    assert error.text_reason == "document"
    assert error.document_missing is True
    for needle in (cpf, "123", "Maria", description):
        assert needle not in str(error) and needle not in repr(error)
        assert needle not in repr(vars(error))


async def test_asaas_error_text_reason_is_none_without_a_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, content=b"boom")

    _install_transport(monkeypatch, handler)
    with pytest.raises(AsaasError) as exc_info:
        await AsaasClient("key").delete_payment("pay_1")
    assert exc_info.value.text_reason is None


# --------------------------------------------------------------------------
# TASK-074 R2: the same copy per provider; Asaas stays byte-identical
# --------------------------------------------------------------------------

# Snapshot of the Asaas copy taken BEFORE the provider keyword existed (2026-11-02).
_ASAAS_USER_TEXT = {
    'customer_rejected': 'O Asaas não aceitou o cadastro do paciente.',
    'customer_document_invalid': 'O Asaas não aceitou o CPF informado pelo paciente.',
    'charge_rejected': 'O Asaas não aceitou a cobrança do sinal.',
    'value_too_low': 'O valor do sinal é menor que o mínimo aceito pelo Asaas.',
    'account_not_enabled': 'A conta do Asaas ainda não está habilitada para receber cobranças.',
    'pix_key_missing': 'A conta do Asaas ainda não tem uma chave Pix cadastrada.',
    'qr_unavailable': 'O Asaas criou a cobrança, mas não devolveu o código Pix. Normalmente falta cadastrar uma chave Pix na conta do Asaas.',  # noqa: E501
    'api_key_invalid': 'A chave do Asaas guardada não é mais válida.',
    'permission_denied': 'A chave do Asaas não tem permissão para criar cobranças.',
    'rate_limited': 'O Asaas recebeu pedidos demais e pediu para aguardar um pouco.',
    'provider_unavailable': 'O Asaas ficou fora do ar ou não respondeu a tempo.',
    'persist_failed': 'A cobrança foi criada, mas não conseguimos registrá-la aqui.',
    'no_account': 'A clínica ainda não conectou uma conta do Asaas.',
    'unknown': 'Não foi possível identificar o motivo da falha na cobrança.',
}
_ASAAS_ACTION_TEXT = {
    'customer_rejected': 'Confira no painel do Asaas se a conta está liberada para cadastrar clientes',  # noqa: E501
    'customer_document_invalid': 'Nada a fazer na clínica: peça ao paciente o CPF correto ao confirmar a consulta com ele',  # noqa: E501
    'charge_rejected': 'Confira no painel do Asaas se a conta pode criar cobranças',
    'value_too_low': 'Aumente o valor do sinal no Portal para pelo menos o mínimo aceito pelo Asaas',  # noqa: E501
    'account_not_enabled': 'Conclua o cadastro no painel do Asaas',
    'pix_key_missing': 'Cadastre uma chave Pix no painel do Asaas',
    'qr_unavailable': 'Cadastre uma chave Pix no painel do Asaas',
    'api_key_invalid': 'Gere uma chave nova no painel do Asaas e cole na configuração do sinal no Portal',  # noqa: E501
    'permission_denied': 'Gere no painel do Asaas uma chave nova com permissão para cobranças e cole na configuração do sinal no Portal',  # noqa: E501
    'rate_limited': 'Nada a fazer: o Asaas costuma voltar ao normal em poucos minutos',
    'provider_unavailable': 'Nada a fazer: o Asaas costuma voltar ao normal em poucos minutos',
    'persist_failed': 'Avise o suporte da SecretarIA e confira a cobrança no Asaas',
    'no_account': 'Conecte a conta do Asaas no Portal',
    'unknown': 'Avise o suporte da SecretarIA',
}
_ASAAS_ACTION_LINKS = {
    'customer_rejected': ('asaas_panel',),
    'customer_document_invalid': (),
    'charge_rejected': ('asaas_panel',),
    'value_too_low': ('portal_deposit',),
    'account_not_enabled': ('asaas_panel',),
    'pix_key_missing': ('asaas_panel',),
    'qr_unavailable': ('asaas_panel',),
    'api_key_invalid': ('asaas_panel', 'portal_deposit'),
    'permission_denied': ('asaas_panel', 'portal_deposit'),
    'rate_limited': (),
    'provider_unavailable': (),
    'persist_failed': ('asaas_panel',),
    'no_account': ('portal_deposit',),
    'unknown': (),
}


def test_the_asaas_copy_is_byte_identical_to_the_snapshot() -> None:
    from secretaria.services.payments import failure_reason as fr

    for reason in FailureReason:
        for kwargs in ({}, {"provider": "asaas"}):
            assert fr.user_text(reason, **kwargs) == _ASAAS_USER_TEXT[reason.value]
            assert fr.action_text(reason, **kwargs) == _ASAAS_ACTION_TEXT[reason.value]
            links = tuple(link.value for link in fr.action_links(reason, **kwargs))
            assert links == _ASAAS_ACTION_LINKS[reason.value]
        assert fr.text_for(reason.value) == _ASAAS_USER_TEXT[reason.value]
    assert fr.text_for(None) is None and fr.text_for("not-a-reason") == _ASAAS_USER_TEXT["unknown"]


def test_the_mercadopago_copy_names_mercado_pago_and_never_asaas() -> None:
    from secretaria.services.payments import failure_reason as fr

    overridden = {R.api_key_invalid, R.permission_denied}
    for reason in FailureReason:
        user = fr.user_text(reason, provider="mercadopago")
        action = fr.action_text(reason, provider="mercadopago")
        assert "Asaas" not in user and "Asaas" not in action
        assert fr.text_for(reason.value, provider="mercadopago") == user
        if reason in overridden:
            continue
        assert user == _ASAAS_USER_TEXT[reason.value].replace("Asaas", "Mercado Pago")
        assert action == _ASAAS_ACTION_TEXT[reason.value].replace("Asaas", "Mercado Pago")
    assert fr.user_text(R.no_account, provider="mercadopago") == (
        "A clínica ainda não conectou uma conta do Mercado Pago."
    )
    assert fr.action_text(R.pix_key_missing, provider="mercadopago") == (
        "Cadastre uma chave Pix no painel do Mercado Pago"
    )


def test_the_mercadopago_links_point_to_its_own_panel() -> None:
    from secretaria.services.payments import failure_reason as fr

    assert fr.ActionLink.mercadopago_panel.value == "mercadopago_panel"
    for reason in set(FailureReason) - {R.api_key_invalid, R.permission_denied}:
        expected = tuple(
            "mercadopago_panel" if link == "asaas_panel" else link
            for link in _ASAAS_ACTION_LINKS[reason.value]
        )
        got = tuple(link.value for link in fr.action_links(reason, provider="mercadopago"))
        assert got == expected
    assert fr.action_links(R.charge_rejected, provider="mercadopago") == (
        fr.ActionLink.mercadopago_panel,
    )


def test_an_unknown_provider_reads_as_the_asaas_copy_never_raises() -> None:
    from secretaria.services.payments import failure_reason as fr

    assert fr.user_text(R.charge_rejected, provider="other") == _ASAAS_USER_TEXT["charge_rejected"]


def test_the_mercadopago_oauth_reasons_say_reconnect_never_paste_a_key() -> None:
    """The Mercado Pago connection is OAuth only: there is no key to generate or paste."""
    from secretaria.services.payments import failure_reason as fr

    reconnect = "Reconecte a conta do Mercado Pago na configuração do sinal no Portal"
    assert fr.user_text(R.api_key_invalid, provider="mercadopago") == (
        "A conexão com o Mercado Pago não é mais válida."
    )
    assert fr.user_text(R.permission_denied, provider="mercadopago") == (
        "A conta do Mercado Pago não tem permissão para criar cobranças."
    )
    for reason in (R.api_key_invalid, R.permission_denied):
        assert fr.action_text(reason, provider="mercadopago") == reconnect
        assert fr.action_links(reason, provider="mercadopago") == (fr.ActionLink.portal_deposit,)
        assert "chave" not in fr.user_text(reason, provider="mercadopago").lower()
        # the Asaas copy of the same reasons is untouched
        assert fr.user_text(reason) == _ASAAS_USER_TEXT[reason.value]
        assert fr.action_text(reason) == _ASAAS_ACTION_TEXT[reason.value]
