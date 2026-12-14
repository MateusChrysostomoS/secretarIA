# CHECKPOINT — a secretária edita o Contexto (TASK-123, Entrega 2)

Estado: **LOCAL**, branch `task/TASK-123-secretaria-edita` (base `f53ed8c` = `origin/main`), **sem push, sem
deploy**. Sem migração. Só a API muda (rotas do hub); o worker não é tocado. Ordem de deploy, quando
autorizada: secretarIA → brain-api (a secretária lê a equipe) → Portal (a secretária abre o Contexto).

## Regra (dono, 2026-12-13)

A secretária vê e edita o Contexto **como o gestor**, sem mexer em acessos (isso vive no brain-api) e
**sem o "Pagamento do sinal"** (nem conta, nem chave, nem regras do sinal). O inventário rota por rota está
em `BRAIN/tasks/TASK-123/results/secretaria-gates.md`.

## O que entrou onde

| Peça | Onde |
|---|---|
| Regra "edita a configuração da clínica" = gestor (`is_clinic_manager`) **ou** papel `secretary` | `core/hub_roles.py::is_clinic_config_editor` |
| Portões novos: `config_editor_only`, `ensure_clinic_config_editor`, `require_clinic_config_editor` (403 `forbidden_role` / `role_claim_missing`, mensagem "Somente o gestor ou a secretária da clínica podem fazer isto.") | `api/hub/deps.py` |
| "Gestor ou o próprio médico" passa a aceitar também a secretária, para **qualquer** profissional da clínica dela (a clínica vem sempre do token; profissional de outra clínica = 404) | `api/hub/deps.py::ensure_clinic_manager_or_own_professional` (e, por ele, `professional_writer` / `require_clinic_manager_or_own_professional`) |
| Campos de pagamento da configuração só do gestor, mesmo misturados num save com outros campos (o save inteiro é recusado) | `api/hub/config.py::PAYMENT_CONFIG_FIELDS` + `_ensure_payment_fields_writer` (em `PUT /tenants/me/configuration` e no legado `PUT /tenants/me/config`) |

Rotas que trocaram de "só gestor" para "gestor ou secretária": dados/mensagens/lembretes/pós-consulta da
clínica (`PUT /configuration`, `PUT /config`, fora os campos de pagamento), `PATCH /contact-email`,
`PATCH /operating-channel`, fontes do "Ensinar a secretária" (criar, arquivo, apagar), convênios da clínica
(modo, planos, "Outro", liga/desliga, ordem, regra de pagamento do convênio, ordem por profissional),
aceite de convênio por unidade, Google Calendar da clínica (conectar/desconectar) e sincronizar agendas,
profissionais (criar, agendas, ligar/desligar), serviços (criar, ordem, editar, apagar) e unidades (criar,
editar).

**Continua só do gestor (a secretária recebe 403):** todas as rotas de `/tenants/me/payment-accounts`, os
campos de pagamento acima (`pix_*`, `payment_provider`, `deposit_timing`, `deposit_hold_ttl_minutes`,
`paid_notices_auto_approved`), resolver um "pagamento que precisa de decisão" (médicos e gestores), a conexão
do WhatsApp e o `google_calendar_id` de um profissional (`ensure_may_set_calendar_id`) — também ao **criar**
um profissional: `create_professional` (em `api/hub/professionals.py`) passa um valor não vazio pelo mesmo
portão e por `check_calendar_id_free` (409 `calendar_in_use`) antes de gravar; vazio/ausente segue livre para a
secretária (revisão independente C2, 2026-12-14, `tasks/TASK-123/REVIEW.md` no BRAIN).

A regra de pagamento **de um convênio** (`custom_payment_note`) é configuração, não pagamento da clínica: a
secretária escreve.

## Testes

`tests/test_t123_secretary_edits.py` — tabela da regra; cada escrita da clínica e de profissional passa do
portão para a secretária; o save salva de verdade; profissional de outra clínica = 404; pagamentos, campos de
pagamento (nas duas rotas de save, também misturados) e `google_calendar_id` = 403; o gestor ainda salva os
campos de pagamento; a lista de campos de pagamento é fechada (todo campo `pix_`/`payment_`/`deposit_`).

Testes antigos ajustados à nova regra (a secretária saiu da lista dos recusados e ganhou o caso "ela pode"
no mesmo arquivo; o médico que não é gestor continua recusado em todos): `test_context_sources_auth`,
`test_hub_agendas`, `test_hub_contact_email`, `test_hub_operating_channel`,
`test_hub_professional_service_units`, `test_hub_services_delete`, `test_insurance_custom_plan_active`,
`test_insurance_payment_rule`, `test_insurance_payment_rule_own_doctor`, `test_integracao_090_091_gates`
(inclui a lista de portões conhecidos: `config_editor_only` e `require_clinic_config_editor` entram nela),
`test_payment_settings_roles` (o campo da clínica que não é de pagamento) e `test_professional_units`.
Os testes de pagamento (`test_hub_payment_accounts_roles`, `test_payment_attention_roles`, o resto de
`test_payment_settings_roles`, `test_hub_whatsapp`, `test_probe_charge`) continuam com o 403 da secretária,
sem mudança.

Suíte inteira (2026-12-13/14, perto das 3h UTC): 33 falhas = as 26 dos testes acima, já corrigidos (os 21
arquivos candidatos + o novo: 584 passam), + 5 que falham igual no commit de base `f53ed8c`
(`test_service_change_agenda` ×2, `test_subscription_role_claims` ×2, `test_unit_terms_money::test_a2_...`;
dependem do horário/ambiente, não desta tarefa) + 2 que só falham na suíte longa e passam sozinhos
(`test_payment_attention_hub::test_awaiting_payment_...`, `test_portal_context_opening::test_a_consult_...`).
