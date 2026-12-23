# SecretarIA
TASK-124 (2026-12-14, LOCAL, branch `task/TASK-124-profissional-oculto`, sem push/deploy, sem migração): rota interna `PUT /internal/tenants/{tenant_id}/professionals/{professional_id}/active` (`api/internal_provisioning.py::internal_set_professional_active`, `services/provisioning.py::set_professional_active`) para o brain-api desligar o cadastro de agenda de quem teve o acesso revogado/foi removido da Equipe (nada é apagado; ligar de novo pede a vaga ao plano; `only_if_unconfigured_invitee` só desliga convidado sem preparo); só a API, ANTES do brain-api e do Brain-Message-Frontend: [checkpoint](docs/CHECKPOINT_profissional_oculto.md).
TASK-123 (2026-12-13, LOCAL, branch `task/TASK-123-secretaria-edita`, sem push/deploy, sem migração): a secretária edita a configuração da clínica como o gestor (`core/hub_roles.py::is_clinic_config_editor`, portões `config_editor_only`/`require_clinic_config_editor`), nunca os pagamentos (`/payment-accounts` e os campos de `api/hub/config.py::PAYMENT_CONFIG_FIELDS` seguem só do gestor); só a API, ANTES do brain-api e do Brain-Message-Frontend: [checkpoint](docs/CHECKPOINT_secretaria_edita_contexto.md).
TASK-115 Plano 3 (2026-12-09, LOCAL, branch `task/TASK-115-secretaria-charges`, sem push/deploy): cobrança por consulta — cada marcação da secretária (IA, fluxo, código do Portal, Pix antes) grava uma linha em `appointment_charges` (`services/appointment_charges.py`) e o cron `workers/appointment_billing_cron.py` a relata ao brain-api (`POST /internal/usage-events`, `booked_appointments`); flag `APPOINTMENT_BILLING_ENABLED` desligada por padrão; brain-api (Plano 2) ANTES, migração `e5c1a9d7b3f8` à mão ANTES de API+worker juntos: [checkpoint](docs/CHECKPOINT_cobranca_por_consulta.md).
TASK-113 (2026-12-05, LOCAL, branch `task/TASK-113-conta-paciente`, sem push/deploy): rotas internas para a conta do paciente do Portal — `PATCH /internal/brain-message/patient` (sobrescreve nome/e-mail pelo `patient_ref`) e `GET /internal/brain-message/consultation-history` (mesmo corpo da rota da equipe, via `patient_appointment_history.py::history_read`); sem migração nem worker, só a API: [checkpoint](docs/CHECKPOINT_historico_consultas.md).
TASK-110 (2026-12-02, LOCAL, branch `task/TASK-110-historico-consultas`, sem push/deploy): rota de leitura `GET /tenants/me/conversations/{id}/appointments` (`api/hub/conversations.py::list_conversation_appointments`, `services/patient_appointment_history.py::load_patient_history`) - todas as consultas da paciente da conversa, em qualquer situação, divididas em `own` e `for_others` (esta com o nome de quem foi marcada), sem corte por papel (decisão do dono, 2026-12-02: o médico que só vê a própria agenda também vê todas; `restricted` segue no contrato, sempre `false`), limite de 200 (`truncated`) e `open_until` quando a clínica liberou o horário ("em aberto", TASK-101); só a API, sem migração nem worker, ANTES do Brain-Message-Frontend: [checkpoint](docs/CHECKPOINT_historico_consultas.md).
TASK-107 S1 (2026-12-01, LOCAL, branch `task/TASK-107-juncao-visita`, sem push/deploy): junção da visita do Portal na conta redesenhada — fila durável `portal_visit_merges`, rota `visits/merge-state`, adoção da ficha (Regra A: troca só `patients.external_id`), Regra B só com a visita quieta (`services/visit_merge_queue.py::visit_merge_blockers`), marca `visit_merged` só depois do commit, varredura de 15 s; S2+S3 (modo forçado completo + correções da revisão: H01 pergunta/escolha vão junto, H02 chaves Redis do pagador, H03 etapa de pagamento herdada, H04 hook do Pix relê a consulta, M01 anexo, M03 aviso de pagamento, L01) LOCAL, sem migração nova; migração `d3a7e1c5b9f2` ANTES de API+worker juntos, depois brain-api, depois Portal: [checkpoint](docs/CHECKPOINT_juncao_visita_conta.md).
TASK-101 (2026-11-28, LOCAL, branch `task/TASK-101-horario-em-aberto`, sem push/deploy): "Liberar horário" deixa a consulta EM ABERTO (`appointments.open_until`, predicado único `services/open_slot_state.py`) - continua na agenda, o horário é oferecido a outros e toda marcação que se sobrepõe a cancela na mesma transação (`services/open_slot.py::take_slot`; aviso/evento pelo cron `workers/open_slot_followup.py`); migração `b7e2d4f6a8c1` ANTES de API+worker juntos: [checkpoint](docs/CHECKPOINT_horario_em_aberto.md).
TASK-094 (2026-11-26, LOCAL, branch `task/TASK-094-ia-convenio-endereco`, sem push/deploy, sem migração): a IA dá o endereço das unidades usáveis ("depende do momento"; o endereço antigo da clínica não chega mais ao paciente nem é gravado pelo PUT), lista os convênios aceitos (`list_accepted_insurances`), acha o convênio por chave compacta + apelidos, mostra a regra de pagamento numa mensagem fixa literal (envelope `__NOTICES__:`) e oferece atendente uma vez só; API+worker juntos: [checkpoint](docs/CHECKPOINT_task094_ia_convenio_endereco.md).
Junção 090+091+093 (2026-11-26, LOCAL, branch `feature/integracao-090-091-093`, sem push/deploy): onde as tarefas se encontram — trava mais restritiva nas rotas de convênio, `booking_scope.topology_roster` (quem o paciente vê × "um médico ou vários"), pagamento antes de unidade completa nas travas de resposta, migração de junção `ac6a0f8102de` à mão ANTES de API+worker: [checkpoint](docs/CHECKPOINT_integracao_090_091_093.md).
TASK-090 (2026-11-22, LOCAL, branch `task/TASK-090-secretaria`, sem push/deploy): ajustes finais do /contexto no servidor — unidades sem add-on/limite e com endereço estruturado (CEP; Sede de backfill), saudação por cidade/estado/Brasil, pergunta do convênio fixa, `DELETE /tenants/me/services/{id}`, ordem única de convênios no modo "cada profissional". Adendo 1 (2026-11-23): secretária só atende com ≥1 unidade de endereço completo (portão `workers/shared/unit_gate.py`, listas do paciente só com unidades completas) e regra de pagamento OPCIONAL por convênio (`custom_payment_note`, contrato C6, lida só pela ferramenta da IA `get_insurance_payment_rule`; sem regra = chamada humana `insurance_payment_question`); o DROP `b4d0f6e8a2c5` foi apagado; C7 (2026-11-24): "Outro" com liga/desliga (`is_active`, rotas `PUT .../insurance-plans/{id}/active`), C8: a regra de pagamento do PROFISSIONAL também pode ser escrita pelo próprio médico (`require_clinic_manager_or_own_professional`); migração `c7e3a9f1d5b8` (head) ANTES de API+worker: [checkpoint](docs/CHECKPOINT_contexto_ajustes_finais.md).
TASK-093 Plano 2 (2026-11-24, LOCAL, branch `task/TASK-093-aviso-pagamento`, sem push/deploy): clínica sem pagamento → a secretária não conversa; o paciente que escreve (turno, anexo, degrade, toque em botão de lembrete) recebe 1 aviso neutro por dia (`services/payment_notice.py`, `workers/shared/payment_notice.py`, chave Redis por paciente e dia da clínica); sem migração, deploy API+worker: [checkpoint](docs/CHECKPOINT_aviso_neutro_pagamento.md).
TASK-093 Plano 3 (2026-11-24, LOCAL, branch `task/TASK-093-whatsapp-backend`, sem push/deploy): conexão do WhatsApp pela própria secretarIA (Embedded Signup → troca do código, inscrição no WABA, token cifrado via `provisioning.connect_whatsapp`; `services/whatsapp_connect.py`, rotas `/tenants/me/whatsapp/*`, aviso à Brain + cron `retry_whatsapp_connected_notices`), atrás de `WHATSAPP_CONNECT_BACKEND_ENABLED` (padrão desligado → 404); migração `e7b3d1f9a5c2`; brain-api ANTES; virada do site/Portal não feita: [checkpoint](docs/CHECKPOINT_whatsapp_backend.md).
TASK-088 (2026-11-21, LOCAL, branch `task/TASK-088`, sem push/deploy): nova ordem do Agendar serviço → médico → unidade → convênio → dia (convênio filtrado pela combinação, nenhum aceito → Particular com aviso; sem o cartão do serviço; valor só na confirmação final, com sinal quando cobrado) + intervalo entre consultas por profissional; migração `d4b7a9c2e6f1` ANTES de API+worker (API e worker juntos): [checkpoint](docs/CHECKPOINT_ordem_agendar_servico_primeiro.md).
TASK-087 (2026-11-19, LOCAL, branch `task/TASK-087-dias-do-servico`, sem push/deploy): dias da semana por serviço (por unidade) que o paciente pode marcar + dia da semana ("Seg, 24/11") nas listas de datas; ponto único `CalendarService.with_blocked_weekdays`, coluna `professional_service_unit_terms.blocked_weekdays`, migração `c8e2a4f6b1d3` ANTES de API+worker; recepção não é bloqueada: [checkpoint](docs/CHECKPOINT_service_days.md).
TASK-085 / R (2026-11-18, LOCAL, branch `task/TASK-085-preco-por-unidade`, sem push/deploy): o sinal nas trocas de serviço/unidade/médico/convênio e no preço alterado pela clínica (antiga sai da agenda na espera do Pix, "Outro horário", `old_slot_lost`, e-mail de preço com link; convênio nunca isenta o sinal); deploy: secretarIA-frontend + Brain-Message-Frontend ANTES, migração `d5a8c3e1f7b9`, API+worker juntos: [checkpoint §9.7](docs/CHECKPOINT_pix_provider_core.md).

TASK-084 (2026-11-14, branch local, sem push/deploy): ambiente da secretarIA por clínica (`tenants.operating_channel`: Portal Brain × WhatsApp; WhatsApp travado em `services/operating_channel.py::RELEASED_OPERATING_CHANNELS`), `PATCH /tenants/me/operating-channel` só gestor (409 até liberar); migração `b8d4f2a6c9e1` antes de API+worker; checklist da liberação do WhatsApp (inclui o toque `svc|`/`ins|` por título): [checkpoint](docs/CHECKPOINT_ambiente_secretaria.md).

TASK-083 (2026-11-13, LOCAL, branch `task/TASK-083-multi-unidades`, sem push/deploy): multi-unidades por profissional + agenda compartilhada por pessoa entre clínicas (`services/agenda.py`, `agenda_linking.py`, passo `awaiting_unit`, rotas do hub de unidades/agenda; migrações `e4a8c2f6b1d9` → `b5d9e3f7a1c4` ANTES de API+worker; brain-api e `scripts/reconcile_agendas.py`): [checkpoint](docs/CHECKPOINT_agenda_multi_unidades.md).

TASK-081 (2026-11-11): a ordem dos serviços na conversa do paciente é a do catálogo da clínica (`PUT /services/order`); sem migração; deploy pelo dono: [checkpoint](docs/CHECKPOINT_ordem_listas_paciente.md).

Branch `feature/out-of-mvp` (Pix): TASK-050 trouxe a `main` e portou o Pix para os workers divididos; ver [checkpoint](docs/CHECKPOINT_task050_main_into_out_of_mvp.md).
TASK-067 (sessão 01): fontes da TASK-026 (`/tenants/me/context-sources`, job `ingest_context_source`, merge de migração `f3b9d1c7a5e2`) portadas e mescladas em `feature/out-of-mvp` (local, sem push, sem deploy); migração → API+worker → front: [checkpoint](docs/CHECKPOINT_context_sources.md).
TASK-067 (sessão 02, LOCAL, não commitada): Parte B da TASK-053 — `ASAAS_REFUSE_EXCESS_PERMISSIONS` (padrão off: excesso só informativo), grupos extras na conexão, `asaas_environment`, prova do "desligar sem conta" e `GET /internal/brain-message/insurance-overview`; contrato congelado da tela: [checkpoint §8](docs/CHECKPOINT_pix_provider_core.md).
TASK-072 (LOCAL, branch `task/TASK-072-fluxo`): horário do código não é mais reservado (só Pix bloqueia), dupla checagem ao gravar volta ao seletor de dia, "Mudar e-mail" mantém o agendamento, `patients.lgpd_accepted` (migração `d4f8a2c6e1b9` ANTES de API+worker): [checkpoint](docs/CHECKPOINT_task072_horario_sem_reserva.md).
Planejamento out-of-MVP (2026-10-21): [ordem e prompts das sessões](../z_prompts/PROMPT_OUT_OF_MVP_ORDEM_SESSOES.md) — sessões 01, 02, 06 e 07; contratos para 03–05; aceite 08; MP opcional 09. Planejado em 2026-10-21 e hoje EXECUTADO na maior parte (fontes, sinal como padrão da secretarIA e Pix em `main` desde 2026-10-27; ver as linhas TASK-067/TASK-071); o roteiro fica como histórico, sessões sequenciais em worktrees de tarefa. Continuidade central em `../tasks/TASK-066/CONTINUACAO_OUT_OF_MVP.md`.

TASK-055: agenda, retorno Google e convites usam `BRAIN_MESSAGE_PUBLIC_URL` na API e no worker; [guia](docs/CHECKPOINT_urls_publicas.md). Commit e push para origin/main autorizados; sem deploy manual.

TASK-054: inativos, capacidade interativa e boas-vindas cifradas no ARQ; local, sem publicação: [checkpoint](docs/CHECKPOINT_equipe_primeiro_acesso.md).

TASK-027 simulador do Agendar (`POST /tenants/me/simulation/turn`, sem efeitos colaterais): branch local `task/TASK-027-flow-simulation`, sem deploy: [checkpoint](docs/CHECKPOINT_flow_simulation.md).
TASK-048 R9: lembrete extra por dia e horario, no fuso da clinica. Integrado à main para publicação autorizada, sem deploy: [checkpoint](docs/CHECKPOINT_lembretes_r9.md).

Plano preparado (2026-10-08): [avisos ao médico, entrada por lembrete e QA R6](../z_prompts/PROMPT_CORRECAO_EMAIL_MEDICO_ENTRADA_LEMBRETE_R6.md), com [especificação](docs/superpowers/specs/2026-10-08-email-medico-entrada-lembrete-r6-design.md). Decisão do dono: mostrar os três botões ao abrir o link preservando o rascunho. Apenas planejamento; correção/QA completa ainda não executadas.

Prompt pendente (2026-10-09): [visitas vazias somem em 24 h, e-mail digitado nunca é apagado, conta só com código](../z_prompts/PROMPT_PORTAL_VISITA_RETENCAO_E_CONTA_SO_COM_CODIGO.md) — **NÃO EXECUTADO.** O incidente "código não leva à conta (cai no LGPD)" de 2026-10-09 (`conversation_pending_code_abandoned`, nenhuma chamada de verificação ao brain-api) voltou a funcionar após deploy em andamento; o prompt [PROMPT_PORTAL_CODIGO_NAO_RECONHECIDO_URGENTE.md](../z_prompts/PROMPT_PORTAL_CODIGO_NAO_RECONHECIDO_URGENTE.md) só deve rodar se reaparecer, ou apenas no passo 6 (não derrubar a espera de código de conta conhecida para o LGPD).

Prompt pendente (2026-10-08): [IA dentro de "Alterar Dados" não pode sair da edição nem perder a consulta atual](../z_prompts/PROMPT_EDICAO_ALTERAR_DADOS_IA_NAO_PERDE_RASCUNHO.md) — texto livre na edição vai à IA, que hoje só tem ferramentas da remarcação antiga e descarta o rascunho. Decisões do dono fechadas no prompt. **NÃO EXECUTADO.**

## Product vision

SecretarIA is a **multi-tenant SaaS** that drops a conversational appointment-booking secretary into any service business's existing WhatsApp number, via the WhatsApp **Cloud API Coexistence** model (bot and human agent share the same line, the bot stays quiet when the human picks up). Initial target market is clinics, but the product is service-agnostic — clients self-schedule with the business through their own WhatsApp.

Every tenant brings its own Google Calendar (OAuth), business hours, language, services catalogue and welcome pitch. The product is **sold by adapting all of those to the customer**.

## The "Eye Company" scaffold is gone — keep it that way

`src/secretaria/ai/prompts.py` used to hardcode an Eye Company / Dr. Mateus Chrysóstomo pitch, weekday 08-18 hours, 30-minute consults and Portuguese language. That's gone: `secretary_system_prompt(config: TenantRuntimeConfig)` renders every business-specific fact from the resolved tenant (and, when applicable, professional) config — see `services/tenant_config.py::load_tenant_config`.

When extending the agent, do not add hardcoded clinic-specific facts back into `prompts.py`. Anything that varies per business goes on the `Tenant` model (or, when it varies per doctor within a clinic, the `Professional` model).

## Per-tenant config (what each clinic can configure)

Shipped product configures each tenant with at minimum:

- **Identity**: business name, founder/owner, positioning paragraph (= welcome pitch)
- **Services**: list of bookable services, each with its own duration (and price, channel routing rules, etc.)
- **Business hours**: per weekday + holiday/exception calendar
- **Timezone**: IANA, e.g. America/Sao_Paulo
- **Language**: conversation language (pt-BR default, en, es, ...)
- **Google Calendar**: encrypted `refresh_token` + `calendar_id` (per tenant, obtained via a hosted OAuth onboarding flow, not the dev `scripts/gcal_auth.py`)
- **WhatsApp Coexistence**: `phone_number_id` + `access_token` (already on `tenants`)
- **Clinic facts** (TASK-025): `clinic_facts` (JSON, nullable: parking, how to arrive, payment methods, cancellation policy, documents, accessibility, FAQ, notes) — quoted by the LLM in the "SOBRE A CLÍNICA" prompt block; the address stays in `address`

All of the above now lives on `Tenant` (and, for the professional-level fields — specialty/about/context message/business hours/services/Calendar credential — on `Professional`, one or more rows per tenant). The schema migration, onboarding flow, and encryption at rest are DONE; see `docs/CHECKPOINT_onboarding_multiprofessional.md` for the per-professional layer and `docs/CHECKPOINT_plugins.md` for the encryption-at-rest / multi-tenant round that came before it.

## What the agent became

`secretary_system_prompt(config: TenantRuntimeConfig)` (`ai/prompts.py`) is a pure function of the resolved tenant config, not of a raw timezone. `ai/graph.py::run_agent` loads conversation history per `conversation_id` AND the matching tenant's resolved config (`services/tenant_config.py::load_tenant_config`), threading it through to the prompt and to per-tenant (or per-professional — contract v1 §10, `docs/CHECKPOINT_onboarding_multiprofessional.md`) Calendar credentials in `services/calendar.py`.

## Implementation status

- **Fase A** (terminal OpenAI + Google Calendar tool loop) — validated via `scripts/test_agent.py`.
- **Fase B** (LangGraph ReAct agent inside the arq worker) — code complete and imports clean, end-to-end WhatsApp test pending.
- **Multi-tenant adaptation** — LARGELY DONE (plugin round, docs/CHECKPOINT_plugins.md): per-tenant config/calendar/WhatsApp-token on the whole reply path, entitlement-gated bot + capability plugins (registry in `src/secretaria/plugins/`). Remaining: hosted OAuth onboarding polish + outbound rate limiter.
- **Encryption at rest** — DONE. Both tenant secrets are Fernet ciphertext in `tenant_credentials` (`google_refresh_token_encrypted`, `waba_token_encrypted`); `Tenant` carries no secret column (migration `d7e8f9a0b1c2` moved + dropped `access_token`). Decryption happens ONLY in `services/tenant_config.py` (`get_google_refresh_token` / `get_waba_token`); structlog runs a `redact_secrets` processor. Requires `ENCRYPTION_KEY`.
- **Pix deposit (sinal) + payment lifecycle** — CORE da SecretarIA desde 2026-10-28, não é mais add-on (docs/CHECKPOINT_sinal_padrao.md); histórico em docs/CHECKPOINT_pix_deposit.md: antigo `pix_deposit` entitlement (renamed from `pix_whatsapp`), per-clinic Asaas charges/refunds, `/webhooks/asaas`, ungated core reminders with 3-button deposit variant, money hooks on every cancel/no-show/reschedule path.
- **Payment provider core (TASK-016, F1 of TASK F)** — BUILT locally, NOT pushed/deployed (docs/CHECKPOINT_pix_provider_core.md): every PSP goes through `services/payments/provider.py::PaymentProvider` (Asaas today, Mercado Pago in F3); per-clinic `POST /webhooks/{provider}/{webhook_slug}` that PERSISTS the event before the 200 (a payments-only exception to the fast-ACK rule); "paid" happens once and `get_charge` is the authority; the platform NEVER refunds (decision D15: a paid charge with no consultation becomes a `payment_attention_items` row the clinic resolves); the clinic pastes its Asaas key once (`PUT /tenants/me/payment-accounts/asaas/connection`, permission-probed and REFUSED when it holds more than Clientes/Cobranças/Webhooks). Migration `c8a5d3f1b7e2` first, then API + worker together.
- **Pix `before` timing (TASK-017, F2 of TASK F)** — BUILT locally, NOT pushed/deployed (docs/CHECKPOINT_pix_before_timing.md): a clinic on `deposit_timing='before'` (default `after`) HOLDS the slot for the Pix window (`booking_holds.phase='payment'`), parks the chat in `FlowState.AWAITING_DEPOSIT` and creates the Google event + `Appointment` only when the payment is identified (`services/payments/fulfillment.py` + `services/booking_promotion.py`: deterministic event id, atomic claim, late payment reopens the slot or becomes an attention item). The LLM creation tools refuse on such a clinic, the hub answers 409 over a held slot, and `GET/POST /tenants/me/payment-attention-items` is where the clinic decides what the system never refunds. When the provider needs a payer field (Asaas: CPF/CNPJ; Mercado Pago: e-mail) the chat asks for only that field right before the Pix, in BOTH timings (`FlowState.AWAITING_PAYER_DATA`, decision D7): kept only as Fernet ciphertext in Redis for 15 minutes, never in the database, logs or LLM history (`services/payments/payer_data.py`). Only a clinic manager writes the payment settings and only a manager or doctor resolves an attention item (TASK-020 role gates, enforced in the backend). Migration `e2b7c4a9d1f5` after `c8a5d3f1b7e2`, then API + worker together.
- **Onboarding + multi-professional config** — DONE (docs/CHECKPOINT_onboarding_multiprofessional.md): brain-api-mediated internal provisioning (`api/internal_provisioning.py`), per-professional config/completeness/partial-activation (`services/tenant_config.py`), per-professional Calendar OAuth + hub CRUD (`api/hub/oauth.py`, `api/hub/professionals.py`), Coexistence webhook signals (`history`/`smb_app_state_sync`), transactional onboarding email (`services/email.py`), and the onboarding-nudge + patient-usage-metering crons (`workers/onboarding_cron.py`). Onboarding STATE itself is owned by brain-api; this repo only reads/reports into it.

## Auxiliary scripts (Fase A scaffolding)

- `scripts/gcal_auth.py` — single-tenant Google OAuth token generator. **Will be replaced** by a hosted onboarding web flow for the multi-tenant product.
- `scripts/test_agent.py` — dev terminal that exercises the same LangGraph agent the worker uses, with in-memory history.
- `scripts/check_scopes.py` — OAuth scope/Calendar diagnostic when Google returns 403.

## Code conventions & project structure

These are the standing rules for how code is organized in this repo. Apply them to every change.

### Layering (where code belongs)
The request flows in one direction — keep it that way:
`api/` (HTTP) → `workers/` (orchestration) → `services/` + `ai/` (business logic) → `models/` (ORM) → `core/` (infra).

- **`api/`** — thin HTTP layer only: parse/validate input, call a service, shape the response. No business logic, no DB transactions beyond trivial reads. Each module exposes one `APIRouter` registered in `main.py`.
- **`workers/`** — async orchestration (arq jobs). Desde a TASK-023 é um pacote: `shared/` (neutro de canal),
  `whatsapp/`, `portal/`, e os dois módulos de composição `turn_router.py` / `orchestrator.py` (únicos que conhecem
  os dois canais). `tasks.py` é só uma fachada de reexports (`arq_worker.py` e os testes ainda importam dele).
  Regras de camada em `tests/test_workers_layering.py`. Não contém lógica de calendário/whatsapp — chama `services/`.
- **`services/`** — business logic, reusable by both brains (flow router AND the LLM agent). Calendar/availability logic lives ONLY in `services/calendar.py`.
- **`ai/`** — everything LLM-specific (the agent, prompts, tools, formatter). No business-specific clinic facts here (see the Eye Company rule above).
- **`core/`** — framework-agnostic infra (db engine, crypto, security, logging). Must not import from `api/`, `services/`, or `ai/`.

### Folder granularity — group by domain, not "one folder per file"
A flat package of route modules is the idiomatic FastAPI layout and is correct while small. **Do NOT create a folder per file.** Promote a flat module to a subpackage only when a single domain reaches **~3+ files** (router + its own schemas/deps). Until then, keep it flat.

Current `api/` domains (for reference when it grows):
- **MVP pipeline** (`webhook.py`, `health.py`) — patient/WhatsApp path. Keep flat; it is small and critical.
- **Admin** (`admin.py`, `tenants.py`) — SaaS-owner fleet view.
- **Doctor hub / CRM** (`config.py`, `oauth.py`, `calendar.py`, `deps.py`) — tenant-facing dashboard backend. This cluster is the one that has crossed the threshold; group it into `api/hub/` next time it is touched, updating `main.py` router imports and `tests/` accordingly.

When you restructure, do it as a dedicated change (move files + fix imports in `main.py` + fix `tests/`), then run `graphify update .` — never bundle a structural move with a behavioural change.

### Onde vive o código do Portal e do WhatsApp (workers)

Até a TASK-023 (2026-10-01) tudo vivia em `workers/tasks.py` e a decisão registrada era *não* criar `portal/`
(TASK-004, 2026-09-20). O dono reverteu isso. Estrutura atual — fonte de verdade: `docs/CHECKPOINT_workers_split.md`:

| Pasta | O que é | Pode importar |
|---|---|---|
| `workers/shared/` | neutro de canal (saudação, envio, bolhas, handover, fluxo, ações, jobs) | só `shared/` |
| `workers/whatsapp/` | webhook, rate limit, áudio, coexistência, remove-context, avisos de cancelamento | `shared/` (+ composição em `inbound`/`audio`) — nunca `portal/` |
| `workers/portal/` | entrada brain-message, `open`, identidade/OTP/nome, anexos | `shared/` (+ composição em `inbound`/`open`) — nunca `whatsapp/` |
| `workers/turn_router.py`, `workers/orchestrator.py` | composição: chamam o bloco de identidade do Portal e conhecem os dois canais (`orchestrator` usa `portal/attachments` e `portal/identity`) | tudo |

Desde a TASK-024 o código neutro não compara o canal: lê `workers/shared/channel_policy.py` (`policy_for(channel)`; uma tabela, uma linha por canal).
`tests/test_channel_branches.py` impede o retrocesso. Os únicos lugares que ainda decidem por canal são intencionais: `shared/sender.py::_reply_sender`
(o ponto único que escolhe o remetente), `plugins/precheck_handoff.py::_post_booking`, `plugins/booking_notifications.py`, `plugins/pending_identity.py`
e as rotas por canal de `api/`. Para mudar o comportamento de um canal, mude o campo da política (e o teste que o fixa).
`services/channel_sender.py` e `flow_router.py` não se moveram: o primeiro tem o Protocol dos dois canais, o segundo é 100% neutro.

### General
- Pure decision functions over side-effects: prefer the `flow_router.route()` pattern — return a result object, let the caller persist/send. Easier to test without network/DB.
- All env config goes through `config.py::Settings` (pydantic-settings). Never read `os.environ` directly elsewhere.
- Per-tenant secrets are decrypted exactly once, in `services/tenant_config.py::load_tenant_config`. Never log or return them from the API.

## Deploy — a API e o worker são DOIS serviços (regra obrigatória)

`secretaria_api` e `secretaria-worker` são dois serviços separados no EasyPanel,
implantados **manualmente**, sem auto-deploy. Nada garante que rodem o mesmo
commit — e o worker é quem responde: a API só faz fast-ACK do webhook, quem
compõe e envia toda mensagem é o job `process_webhook_event`.

**Regra: todo push que toca `src/secretaria/workers/` OU
`src/secretaria/services/flow_router.py` exige deploy do `secretaria-worker`,
não só do `secretaria_api`.** Habilitar auto-deploy nos dois serviços a partir
de `main` aposenta esta regra — é a solução preferida.

Isto não é hipotético: em 2026-08-16 o worker ficou um commit atrás e todo
greeting saiu de código velho enquanto a API parecia saudável. O sintoma leu
como "a personalização quebrou"; a causa era um clique.

## `CORS_ALLOW_ORIGINS` aceita DOIS formatos — e o valor "certo" já derrubou o portal

`config.py::cors_origins` lê tanto uma lista JSON (`["https://a","https://b"]`)
quanto a forma legada separada por vírgula. O ramo JSON existe porque o brain-api
ganhou o dele em `46b4eb3` (2026-08-21) e este serviço não: em 2026-09-12 alguém
copiou o valor JSON do painel do brain-api pro do `secretaria_api`, o split por
vírgula partiu a string em `["https://…` e `…"]`, e o hub passou a responder
**400 `Disallowed CORS origin` a toda origem** — `/configuracao` do portal do
médico ficou vazia e read-only para uma clínica real. O valor parecia perfeito
no painel. Ver `docs/CHECKPOINT_cors_json_array_hub.md`.

**Regra que sai disso:** ao endurecer o parsing de uma variável de ambiente que
operador copia entre painéis, propague para TODO serviço que lê a mesma variável
no mesmo movimento. Meio-espelho vira armadilha silenciosa.

Como provar, sem abrir `Environment`: `GET /build` na API responde a identidade
dela e a última que o worker anunciou, mais o veredito `deploy_parity`
(`match` | `divergent` | `unknown` — **`unknown` nunca significa paridade**). O
worker prova pela própria linha `worker_started`, que carrega os mesmos campos
mais os nomes dos jobs e crons registrados. Divergência emite
`deploy_sha_divergence` (WARNING) no arranque dos dois processos e de hora em
hora no worker. Ver `core/build_info.py` e a seção "Deploy both services, or
neither" do `README.md`.

## Documentação

`docs/CHECKPOINT_calendario_direto.md` — calendário direto (2026-12-04, na `main`, deploy pendente): no Portal o cartão de dias abre o calendário de 180 dias com os horários de cada dia (`interactive.calendar.slots`/`held`, `CalendarService.list_free_slots_by_day`), e o toque em um horário (`slot|<dia>T<hora>`) vai direto à confirmação nos três ramos; WhatsApp inalterado; sem migração; API+worker antes do Portal.
`docs/CHECKPOINT_calendario_outra_data.md` — "Outra data" (2026-11-04): busca de 180 dias e calendário no Portal, sem migração; API+worker antes do Portal.
`docs/CHECKPOINT_voltar_mensagem_recorrente.md` — TASK-076: digitar `voltar` envia a "Mensagem para paciente recorrente" da clínica com os botões do menu (só `voltar`; sem mensagem configurada, menu de sempre); em `main` local, sem push/deploy; exige deploy do worker.

`docs/CHECKPOINT_task072_contexto_ia.md` — TASK-072 (bateria real 2026-10-29): a IA recebe blocos de turno "DADOS DO PACIENTE" (nome/e-mail: so a situacao) e "RECURSOS DESTA CLÍNICA" (sinal/convênio/marcar ligado ou desligado; nunca mencionar o desligado), regra de responder todas as partes de uma mensagem e ferramenta `save_patient_name` (só preenche nome vazio); local, sem push/deploy.
`docs/CHECKPOINT_task052_liberar_sinal_pago.md` — TASK-052: liberar horário com sinal pago dá ao paciente Manter (pedido; a clínica aceita/recusa em 24 h) / Remarcar (a qualquer momento; leva o sinal só se o Asaas confirmar paga e sem estorno na hora; senão sinal novo — fail-safe) / Cancelar (avisa a clínica na hora com o passo a passo do Asaas); sem resposta, aviso em B e "cancelado por falta de resposta" em T+24h; contrato da aba da TASK-054 (todos os papéis, escopo da agenda); B usa o horário da clínica se o brain-api diz que há secretária ativa, senão o do médico (Task 16 ligada localmente na TASK-067 s06, checkpoint §8); modelos Meta PENDENTES; integra em `feature/out-of-mvp`; **construído, NÃO deployado**.
`docs/CHECKPOINT_convenio_paginado_antecedencia.md` — 2026-10-27 (Instituto Gicovate): lista de convênios paginada ("Ver mais convênios", nenhum plano cortado) e antecedência mínima por médico (`professionals.min_booking_notice_hours`, migração `c3d9e1f5a7b2`; só consulta nova, remarcar/cancelar livres); branch `feat/convenio-paginado-antecedencia`, sem deploy; ordem: migração → API+worker → front.

`docs/CHECKPOINT_subagendas_convite.md` — TASK-054: criação de subagenda no convite, vínculo próprio e reativação em conta compartilhada da clínica; integração à main local autorizada, sem deploy; estado em `BRAIN/tasks/TASK-054/CALENDAR_IMPLEMENTATION.md`.

`docs/CHECKPOINT_lembretes_r7.md` — TASK-044 R7: ações da clínica na agenda avisam o paciente (confirmar com botões, compareceu → pós-consulta, Editar/Remarcar, cancelar no Portal, autorização permanente de aviso pago), quem vê a agenda por papel (brain-api `agenda_scope`, aplicado no servidor), lembrete extra na configuração e dados do Editar na agenda; migração aditiva `d8e3a5c1f7b2`; local, não mesclado/pushado/deployado; deploy: migração → brain-api → API+worker → front; contrato do R5 no plano.

`docs/CHECKPOINT_conversas_meus_pacientes.md` — TASK-046 R8: `GET /tenants/me/conversations?mine=true` ("Meus pacientes", filtro e não permissão; cancelada não conta); local, não deployado; API antes do front.
`docs/CHECKPOINT_edicao_ia_nao_perde_rascunho.md` — TASK-041: IA altera o rascunho sem sair da edição; 4527 testes passaram, sem novas falhas de lint; prova real no Portal BLOCKED, sem publicação.

`docs/CHECKPOINT_primeira_mensagem_lembrete.md` — 2026-10-08: primeira mensagem com consulta reutiliza exatamente o cartão/ações de lembrete no Portal e WhatsApp; 4427 testes passaram; privacidade e concorrência verificadas; sem deploy.

`docs/CHECKPOINT_email_alteracao_consulta.md` — complemento R6: e-mail fixo ao médico atual após alteração confirmada, mudanças e dados completos, sem LLM; commitado, candidato validado com 4411 testes; merge/push autorizados, sem deploy.

`docs/CHECKPOINT_lembretes_r6.md` — TASK-032 R6: Confirmar / Cancelar / Alterar Dados e edição por rascunho; entrega commitada, candidata validada com 4411 testes; merge/push autorizados, sem deploy; migração aditiva `b1c4e7a2d9f3`. Revisão e verificações antes da liberação no checkpoint.

`docs/CHECKPOINT_lembretes_r4.md` — TASK-032 R4 (branch TASK-043): cron de aviso à clínica (`process_confirmation_warnings`), `POST .../release` (liberar horário, falha fechado no Google, aviso ao paciente, confirmação de retenção do sinal Pix) e `POST .../message`; commitado local, sem merge/push/deploy, sem migração; deploy API + worker juntos.

`docs/CHECKPOINT_ia_prompt_v2.md` - TASK-030 P5 adaptado ao atendimento atual: prompt por turno, fatos/preparo/datas/oferta humana preservados; 4266 testes verdes na integracao; modelo real e jornada continua testados; commitado, merge/push autorizados, sem deploy/ativacao; fingerprint esperado d301f7e027b3, piloto v2 pendente.

`docs/TESTES_REAIS_captura_datas_2026-10-07.md` — captura real até o cartão PASS: mensagem original pergunta só horário; amanhã/quinta da próxima semana vão direto ao cartão; consulta existente preservada, sem confirmação nova. Versão/paridade e limites da prova registrados.

`docs/CHECKPOINT_ia_get_availability.md` — TASK-030 P4: horários livres, criar/cancelar cegos, proteção de dono e filtro de saída; reutilizado por WhatsApp e Portal, commitado e compat?vel com TASK-038, publica??o autorizada, sem deploy; P5 antes de ativar.

`docs/CHECKPOINT_ia_atende_como_pessoa.md` — TASK-038: texto livre no convênio/dia vai à IA na mesma etapa ("ter" em frase não é terça), a fala da IA sai junto do cartão ao devolver aos botões (envelope `__INTRO__:`, segurada até o cartão), "Não sei" humano, bloco "COMO ATENDER" no prompt e oferta de atendente com Sim/Não (`offer_human_handoff`, cartão fixo); deploy API+worker juntos.

`docs/CHECKPOINT_outro_pergunta_fixa.md` — TASK-037: "Outro" do menu responde a pergunta fixa "O que te traz à clínica?" sem a IA (a IA começa na resposta); 12 testes reais dos outros pontos de entrada da IA e as recomendações.

`docs/TESTES_REAIS_p3_posdeploy_2026-10-06.md` — P3 `01f2af7` comprovado em API/worker; cartões/desistências e consulta preservada PASS, linguagem natural/v2 ainda não aprovadas; ler os limites antes de P4/P5 e novo reteste.

`docs/CHECKPOINT_ia_confirmacao_expressa.md` — TASK-030 P3 commitado: confirmação expressa, retomada e gerenciamento v2; revisão corrigida, validação conjunta com lembretes R2, publicação autorizada e deploy pelo dono pendente; ler antes de P4/P5.
- Lembretes/confirmação (TASK-032 R1): `docs/CHECKPOINT_lembretes_r1.md`.

`docs/CHECKPOINT_ia_p2a_rascunho_resolvedor.md` — TASK-030 P2a A1–A6 commitado e integrado em main; deploy/migração informados pelo dono, paridade comprovada. Smoke até resumo em `docs/TESTES_REAIS_ia_p2a_2026-10-06.md`. Teste posterior pela LLM criou e manteve uma consulta em 16/10/2026 às 14:40: memória/correção PASS, transferência de data/hora incompleta (P2b/P3 pendentes) e cartão de gerenciamento exibe UTC 17:40; prova em `docs/TESTES_REAIS_llm_agendamento_2026-10-06.md`. Ler antes de P2b/P3 para preservar as correções.

`docs/CHECKPOINT_workers_split.md` — TASK-023: divisão de `workers/tasks.py` (mapa nome → módulo, camadas, como provar).

`docs/CHECKPOINT_mvp_portal.md` — TASK-021: contexto/rascunho da LLM, handoff e notificações; não deployado; validação e pendências registradas.

`docs/CHECKPOINT_portal_mensagens_recentes.md` — TASK-028: a API da conversa do Portal devolve as mensagens MAIS RECENTES (`has_more`, `before`); commitado, não deployado; prova ao vivo pendente; o Portal ainda precisa de um ajuste de rolagem no front ("Dependência do front").

`docs/CHECKPOINT_lembretes_r2.md` — TASK-032 R2: motor de lembretes (3 lembretes com botões, Portal por e-mail), atrás de `reminders_v2_enabled`; commitado, não deployado; modelo da Meta em `docs/LEMBRETES_MODELOS_META.md`.

`docs/CHECKPOINT_clinic_context.md` — TASK-025: endereço e fatos da clínica (`clinic_facts`) no prompt da LLM, tool `get_service_info` e completude do contexto; mesclado em main e deployado em 2026-10-05; correção das orientações por serviço em clínicas com 2+ profissionais registrada no checkpoint.

`docs/` é a fonte de verdade deste repo (exemplo do padrão: `docs/CHECKPOINT_plugins.md`). Regra
geral de quando/como atualizar (CHECKPOINT, âncoras estáveis) em `AI_WORKFLOW.md` — aqui só o que
diverge, se houver.

`docs/JORNADA_PACIENTE_WHATSAPP_E_PORTAL.md` (gerado 2026-09-20) é o mapa de produto leigo — sem
código, sem função — de todos os fluxos determinísticos que o paciente vê, WhatsApp e Portal
lado a lado, cada bloco marcado "no ar" / "construído, não no ar" / "não existe ainda". Releia
antes de confiar: o status muda a cada rodada de trabalho.

O contrato de integração do canal Brain-Message está em
`brain-api/docs/PORTAL_MESSAGING_API.md`; mantenha em dia ao mudar este lado do contrato.

## Prompts de correção pendentes (`.claude/prompts/`)

Gerados por uma sessão de auditoria (2026-08-21) a partir de uma lista de bugs já reportados pelo usuário. Cada arquivo é autossuficiente (causa raiz já investigada, arquivo/linha citados) para rodar em uma sessão nova. Use quando for resolver o problema correspondente — releia o arquivo primeiro, os números de linha citados podem ter mudado desde a auditoria.

## Prompt pendente — `interactive` grava a string JSON `'null'` em vez de NULL

`z_prompts/PROMPT_INTERACTIVE_NULL_PORTAL_TAP_WINDOW.md` (raiz de BRAIN, gerado 2026-09-19 via
`/prompt-generator`) — achado registrado em `docs/CHECKPOINT_brain_message_anexos_secretaria.md`
§8: `models/message.py:107` não tem `none_as_null=True` (ao contrário de `attachment`, linha 118),
então `interactive=None` numa bolha de texto grava a string `'null'`, não SQL NULL. Consequência:
`workers/tasks.py::_validated_brain_message_reply_id` (linha 6493, filtro na linha 6527,
`BRAIN_MESSAGE_TAP_WINDOW=10` na linha 6474; números de linha anteriores à TASK-023, a função agora está em `workers/portal/inbound.py`) conta as 10 últimas mensagens de qualquer tipo, não
os 10 últimos cartões interactive — um cartão seguido de 10+ bolhas de texto teria o toque
recusado. Confirmado ainda pendente em 2026-09-19. **NÃO EXECUTADO.**

## Prompts de feature pendentes (`TECH/BRAIN/z_prompts/debug_secretaria_producao/`)

Convenção compartilhada entre repos da Brain (não uma pasta deste repo) — mesmo local onde vive a cadeia `FEAT_36`-`40`. Gerados 2026-08-28 a partir do incidente do tenant "Chrysostomo For Eyes" (ver memória `secretaria-agendar-inactive-tenant-2026-08-28`): hoje um profissional ativo mas com configuração incompleta (sem horário ou sem serviço) aparece normalmente no seletor de médicos e nunca avisa ninguém quando um paciente esbarra nele.

- `PROMPT_FEAT_41_PROFESSIONAL_CONFIG_GAP_ALERT_BACKEND.md` — detecta o gap (estático, não confundir com agenda cheia) e alerta por e-mail com debounce, espelhando `_handle_calendar_unavailable`. Fundação das outras duas fatias. **EXECUTADO 2026-08-29 — BUILT, 1857 testes verdes, uncommitted e não deployado; ver `docs/CHECKPOINT_professional_config_gap_alert.md`** (a §6 diz qual campo o `FEAT_42` deve ler em vez de criar endpoint novo; a §8 registra um bug de snapshot do worker que a suíte pegou).
- `PROMPT_FEAT_42_PROFESSIONAL_CONFIG_GAP_BANNER_FRONTENDS.md` — banner dispensável em `brain-frontend` + `secretarIA-frontend` avisando o médico/clínica. Depende do 41.
- `PROMPT_FEAT_43_PROFESSIONAL_CONFIG_GAP_BANNER_PRECHECK_OPTIONAL.md` — mesmo banner no PreCheck. OPCIONAL, só depois dos dois anteriores estarem no ar e o usuário reconfirmar.

Gerados 2026-08-30 a partir de um pedido de UX conversacional (emoji dinâmico nos botões, como o PreCheck faz, + redesenho do cancelamento em andamento). O `FEAT_44` já rodou (2026-08-30); o `FEAT_45` não.

- `PROMPT_FEAT_44_EMOJI_EM_BOTOES_E_LISTAS.md` — ✅/❌ em confirmações, 🏥 condicional em nome de serviço, 🗓️ em dia/horário, ⬅️ nas linhas de voltar. **EXECUTADO 2026-08-30 — BUILT, 1910 testes verdes (1 flake pré-existente de fuso), uncommitted e não deployado; ver §5 de `docs/CHECKPOINT_whatsapp_text_limits.md`.** Decisões do §3 resolvidas com o usuário: par ✅/❌ **semântico** (Confirmar/Cancelar também), 🗓️ também no `[SLOTS]` da LLM, 🏥 **condicional** (nome já truncado fica sem emoji). Duas descobertas que o prompt não previa: `🗓️ `/`⬅️ ` custam **3** code units (seletor `U+FE0F`), não 2; e `"⬅️ Escolher outro Serviço"` daria 25 — um a mais que o cap de 24 — então os rótulos de voltar viraram **"⬅️ Outro dia"/"⬅️ Outro serviço"**. O risco real não era o render e sim o **matcher**: decorar a constante quebraria um "sim" digitado, resolvido com `strip_decoration` dentro do `_norm` das três camadas.
- `PROMPT_FEAT_45_MENU_DE_EDICAO_NO_CANCELAMENTO.md` — substitui a tela "Sem problema! Quer escolher outro horário?" (`_handle_confirmation`, `STEP_AWAITING_RETRY`) por uma lista que deixa o paciente saltar para qualquer campo já preenchido na marcação (serviço/profissional/dia/horário/convênio) e por um botão "❓ Dúvida" que ativa a LLM. Recomenda-se rodar depois do `FEAT_44` — **que já rodou** (acima); o `FEAT_44` deixou `LABEL_RETRY_YES`/`LABEL_RETRY_MENU` sem emoji de propósito, para esta tela decidir a própria formatação. **Correção de premissa registrada no próprio prompt (§1):** "estados do fluxo" no pedido do usuário não é o enum `FlowState` (só 6 membros genéricos) — é o conjunto de campos já escolhidos dentro de `SERVICE_CATALOG`. Mecanismo de retorno da LLM para esta tela nova (§4.4) é uma decisão de arquitetura em aberto, não resolvida no prompt.

- **`PROMPT_01_llm_flow_reentry_gap.md`** — conversas presas em modo LLM sem retorno ao fluxo determinístico quando a tenant não tem `returning_greeting_message` configurado. A transição LLM→fluxo em si já é tratada (4 ferramentas de hand-back em `ai/tools.py`/`plugins/multi_professional.py`); o gap é a ausência de expiração para quem não tem reativação configurada. **Executado — commit `871b802`** ("Implement LLM state expiration logic and add tests for conversation timeout handling").
- **`PROMPT_02_specialty_leak_deploy_parity.md`** — mensagem solta com a especialidade do médico ao selecioná-lo (ex.: "Geriatria" sozinha). **Já corrigido em `main`** (commit `64d1af8`); sintoma ao vivo é provável recorrência de paridade de deploy API/worker — o prompt manda checar `GET /build`/`deploy_parity` antes de tocar em código.
- **`PROMPT_03_back_buttons_ambiguity.md`** — botões "Voltar" e "Escolher outro dia" na tela de horário. **Resolvido 2026-08-21**: usuário confirmou manter o destino ("Voltar" continua reabrindo a lista de serviços) e só trocar o texto pra deixar isso explícito — agora "Escolher outro Serviço" (`LABEL_ANOTHER_SERVICE`, calculado por `flow_router.py::_day_back_label`), tanto na picker de dia ("Ver dias") quanto na de horário. UNCOMMITTED.
- **`PROMPT_04_list_row_truncation.md`** — nomes longos (médico/serviço) truncados nas listas do WhatsApp. **Resolvido 2026-08-21** — backend commit `ef8f6dd`, frontend commit `00f343d` — ver `docs/CHECKPOINT_whatsapp_text_limits.md`. Os 12 literais mágicos viraram `core/whatsapp_limits.py` (constante + UMA função de corte usada no render **e** no matcher), o hub ganhou `maxLength`+erro+tooltip no nome do profissional. **Divergência deliberada do prompt:** o corte NÃO é por fronteira de palavra — isso colapsaria "Consulta de rotina adulto"/"…infantil" no mesmo título e faria `resolve_service_name` agendar o serviço errado; o corte preserva a cauda e marca com "…". Cobriu só o nome do profissional — continuação em `PROMPT_04B`.
- `z_prompts/PROMPT_BRAIN_MESSAGE_SECRETARIA_IDENTIDADE_PACIENTE.md`,
  `..._CONSOLE_STAFF.md`, `..._PIPELINE_CANAL.md` (raiz de BRAIN, convenção compartilhada,
  gerados 2026-09-07) — trazem este repo pra funcionar também pelo canal Brain-Message (além
  do WhatsApp, sem substituí-lo): migração aditiva de identidade de paciente por canal,
  endpoints de leitura/envio pro console de staff, e o núcleo channel-neutral do pipeline +
  endpoints internos `/internal/brain-message/*`. Parte de um conjunto de 10 prompts
  cross-repo (ver `z_prompts/PROMPT_BRAIN_MESSAGE_OTP_SWITCHBOARD.md` em brain-api pro plano
  completo e a ordem de execução).
  **`..._IDENTIDADE_PACIENTE.md` EXECUTADO 2026-09-08 — BUILT, `channel`/`external_id`
  aditivos em `Patient`, `wa_id` nullable, migração `c7e1a4b9d0f3`; ver
  `docs/CHECKPOINT_patient_channel_identity.md`. **Estado do banco de produção real (fora do
  banco de teste do `.env`) NÃO confirmado** — `..._PIPELINE_CANAL.md` exige esta migração já
  aplicada em produção antes de rodar; confirme isso antes de iniciar aquele prompt.**
  **`..._CONSOLE_STAFF.md` EXECUTADO 2026-09-08 — BUILT, `GET`/`POST
  /tenants/me/conversations/{id}/messages` em `api/hub/conversations.py`, suíte completa
  verde (2014 passed); ver `docs/CHECKPOINT_console_staff_messages.md`.**
  **`..._PIPELINE_CANAL.md` EXECUTADO 2026-09-08 — BUILT, suíte completa verde (2039 passed,
  baseline 2014), uncommitted e não deployado; ver `docs/CHECKPOINT_brain_message_pipeline.md`.**
  `_persist_inbound_message` virou wrapper WhatsApp + núcleo `_route_inbound_turn`
  channel-neutro; `services/channel_sender.py` (novo) é o Protocol `ChannelSender` com as
  MESMAS assinaturas de `WhatsAppClient` — por isso os ~60 call sites de envio ficaram
  inalterados. `_ReplyContext.patient_wa_id` → `patient_ref` + `channel`. Endpoints
  `POST /internal/brain-message/inbound` e
  `GET /internal/brain-message/conversations/{external_id}/messages`.
  **A resposta da pergunta em aberto do prompt:** a `Message` de saída é gravada SÓ DEPOIS de
  a Graph API responder, e o `wam_id` sai da resposta — então "enviar" por `brain_message` não
  podia ser só persistir; o sender do canal grava ele mesmo e os 3 sites que gravavam pulam
  (flag `persists_outbound`). **Corrigiu de passagem uma bomba-relógio:**
  `InternalPatient.wa_id` era não-opcional e o 1º paciente `brain_message` de um tenant daria
  500 em `GET /internal/tenants/{id}/patients`, derrubando a lista do portal daquela clínica.
  Reminders/HSM ficaram FORA por desenho (§ "lacuna conhecida" do checkpoint).
- **`z_prompts/PROMPT_BRAIN_MESSAGE_SECRETARIA_CONSOLE_SEND_CHANNEL_DISPATCH.md`** (raiz de BRAIN,
  gerado 2026-09-09 via `/prompt-generator` numa sessão de diagnóstico de produção) — fecha o fio
  solto entre `..._CONSOLE_STAFF.md` (peça 4) e `..._PIPELINE_CANAL.md` (peça 5): o endpoint
  `POST /tenants/me/conversations/{id}/messages` ainda chama `WhatsAppClient` incondicionalmente
  (`_send_via_whatsapp`, `api/hub/conversations.py:121`), então staff respondendo um paciente
  `channel="brain_message"` (que tem `wa_id=None`) quebra o envio. Precisa despachar por
  `patient.channel` via `services/channel_sender.py::ChannelSender`/`BrainMessageSender`, igual
  `workers/tasks.py::_reply_sender` já faz no caminho automático. **EXECUTADO em duas etapas.**
  (1) 2026-09-09, `5b8bfdf`: o sintoma (502 ao responder paciente do Portal) foi contido por um
  desvio inline que NÃO passava pelo `ChannelSender` (o `BrainMessageSender` era fixo em
  `sender=BOT`). (2) **2026-09-18 — BUILT, suíte completa verde (2176 passed; baseline 2165 + 11
  novos), UNCOMMITTED, não deployado:** o hub despacha por `patient.channel` em
  `_staff_sender` → `BrainMessageSender(author=HUMAN)` ou `WhatsAppClient` (ramo WhatsApp
  inalterado); `BrainMessageSender` ganhou `author` (padrão BOT — worker e `pending_identity`
  intocados) e `session=` (o hub grava resposta + handover num commit só) e devolve o id da linha
  em `RECORDED_MESSAGE_ID`. Ver §9 de
  `docs/CHECKPOINT_console_staff_messages.md` e a skill nova
  `TECH/.claude/skills/channel-aware-dispatch/`. Deploy: a rigor só `secretaria_api` precisa do
  código novo (o worker importa `channel_sender.py`, mas usa só o padrão BOT, idêntico), porém
  deployar os dois mantém `deploy_parity=match`. Na mesma sessão de 2026-09-09, o bug irmão do lado
  de LEITURA (`ConversationRead.patient_wa_id`
  não-opcional, 500 em `GET /tenants/me/conversations`) já foi corrigido diretamente — ver
  `docs/CHECKPOINT_patient_channel_identity.md`.
- **`_TEMPLATES` (`services/email.py`) sem a chave `"patient_access_otp"`** — achado 2026-09-09
  testando o OTP do paciente ao vivo: `request-otp` responde 200 e enfileira no arq, mas o
  worker acha `_TEMPLATES.get("patient_access_otp")` `None`, loga
  `transactional_email_unknown_template` e para — o e-mail nunca sai, sem erro visível em
  lugar nenhum. Corrigido pelo roteiro em `z_prompts/PROMPT_BRAIN_MESSAGE_E2E_QA_PRODUCAO.md`
  (raiz de BRAIN) junto com o bug acima — ambos vivem nesta mesma cadeia de teste ao vivo.
  Lembrete: quem lê `_TEMPLATES` é o **worker**, então o fix exige redeploy dos dois serviços
  (`secretaria_api` + `secretaria-worker`), não só um.
- **`z_prompts/PROMPT_PSEUDONYMIZE_SECRETARIA_ADOPTION.md`** (raiz de BRAIN, convenção
  compartilhada) — adota `pseudonymize-core` nos dois pontos de entrada de IA deste repo:
  `ai/graph.py::run_agent` (histórico + resposta) e `ai/scoped_help.py::_run`.
  **EXECUTADO 2026-09-07 — BUILT, 1993 testes verdes (baseline do HEAD era 1980),
  uncommitted, migração NÃO rodada em banco nenhum, não deployado; ver
  `docs/CHECKPOINT_pseudonimizacao.md`.**
  **A decisão que o prompt deixou em aberto (escopo das ferramentas do loop ReAct) foi
  tomada com o usuário: o escopo CRESCEU.** A pergunta original ("retorno de ferramenta
  carrega PII de terceiro?") tinha resposta *não* — mas a investigação achou o problema na
  direção oposta: `ai/tools.py::create_event` instrui o modelo a intitular o evento
  `'Consulta - João Silva'`, nome que ele tira do histórico. Mascarar o nome do paciente
  **sem** re-hidratar o argumento encheria a agenda real do médico de
  `Consulta - [PACIENTE_xxxx]` — corrupção, e pelo caminho instruído, não por acaso. Por
  isso o guard é **simétrico e mora no limite da ferramenta** (`ai/pii.py`): re-hidrata todo
  argumento na ida, escruda todo resultado na volta — cobre plugins e ferramentas futuras
  por construção. Duas divergências deliberadas do prompt, ambas em §4 do checkpoint:
  o nome do paciente usa `add_identifier` (não `add_person_name`, que faria "Dra. Ana Paula"
  virar o nome do paciente para uma paciente chamada Ana), e o `clarify.question` do
  `scoped_help` **precisa** de rehydrate (é prosa livre que o `flow_router` envia literal ao
  paciente) — a hipótese do prompt só valia para o `pick.choice`.
  **Duas decisões do usuário em 2026-09-07, depois da primeira rodada:**
  (a) **`check_availability` parou de expor evento alheio** (§3.1 do checkpoint): só devolve
  `summary`/`id` reais quando o evento é do PRÓPRIO paciente da conversa — provado pela
  tabela `appointments` (`google_event_id`), nunca pelo título; para qualquer outro devolve
  só `{start, end, do_paciente: false}`. Falha FECHADA (sem contexto, esconde tudo). O `id`
  sai junto de propósito: é o argumento do `cancel_event`. `ai/prompts.py` mudou na mesma
  rodada — o "mencione brevemente o conflito" virava vazamento por desenho. Varredura
  confirmou que nenhum teste dependia do summary de terceiro.
  (b) **Espaçamento não-canônico no nome NÃO se conserta aqui** (§4.1.1): a correção é do
  `pseudonymize-core` e já está lá; o pin daqui segue em `v0.1.0`, que **ainda vaza** —
  quando a tag nova sair, subir o pin em `pyproject.toml` e `uv sync`. Duplicar a lógica
  deste lado é exatamente a armadilha que motivou extrair o pacote.
  Pendências abertas em §9 do checkpoint: migração, deploy dos DOIS serviços, commit, pin.
- **`PROMPT_04B_list_row_limits_remaining_surfaces.md`** — continuação do `PROMPT_04`. **Resolvido 2026-08-22 (UNCOMMITTED)** — ver §4 de `docs/CHECKPOINT_whatsapp_text_limits.md`. A varredura achou **três** campos, não dois: nome de serviço (`ServiceCard.tsx`) e também **convênio** (`ContextSection.tsx`, não previsto). Os dois **avisam sem bloquear** — `/configuracao` salva oito seções atrás de um botão só, e um nome legado longo não pode sequestrar o resto. Convênio valida **por item** sobre `toWireInsurances` (um `maxLength` no campo proibiria três planos curtos legais). `ai/prompts.py` agora interpola `MAX_LIST_ROW_TITLE_CHARS` no bloco `[SLOTS]` e `_parse_slot_rows` corta no parse. `[CONFIRM]` não precisou de nada (labels fixos no código) — há teste fixando isso. Bônus: `formatter.py` declarava um QUARTO literal (`MAX_LIST_ROWS = 10`), agora re-export.
- `z_prompts/PROMPT_BRAIN_MESSAGE_INTERACTIVE_BUBBLES_RENDERING.md` (raiz de BRAIN, gerado
  2026-09-10 via `/prompt-generator` a partir de análise ao vivo no Chrome do console real) —
  botões/listas do WhatsApp (`ButtonBubble`/`MenuBubble`/`SlotsBubble`) chegam ao
  `Brain-Message-Frontend` (console de staff e portal do paciente) já achatados em texto puro por
  `workers/tasks.py::_bubble_history_body`; `models/message.py::Message` não tem coluna pra
  estrutura e `schemas/conversation.py::MessageRead` só expõe `body: str`. Pede migração nova
  (coluna JSON) + extensão do wire, mantendo `body` achatado intocado (é o que a LLM lê).
  **EXECUTADO 2026-09-11 — BUILT, suíte completa verde (2076 passed), UNCOMMITTED, migração
  `4c8e2a7f1b93` (`messages.interactive JSON NULL`, depois de `9d3b7e1f5a2c`) testada só em Postgres
  local descartável, não deployado; ver `docs/CHECKPOINT_interactive_bubbles.md`.** Só o caminho
  WhatsApp grava a coluna (o paciente Brain-Message recebe texto); `WhatsAppClient` monta o payload a
  partir do mesmo registro gravado; o hub expõe `interactive` + `interactive_reply_id`. **Deploy:
  migração ANTES da API e do worker.**
- `z_prompts/PROMPT_BRAIN_MESSAGE_INBOUND_PAYLOAD_LEAK.md` (raiz de BRAIN, gerado 2026-09-10,
  mesma sessão) — achado relacionado mas com causa própria: a resposta da paciente a uma lista com
  payload (`"prof|<uuid>"`, `flow_router.py` ~linha 1290) aparece no console como `"Dr. Fulano
  (8faa12e1-…)"` — o UUID interno vaza porque `schemas/webhook.py::extract_inbound_body` (linhas
  ~512-544) monta deliberadamente `"{title} ({payload})"` pro `flow_router` conseguir reconstruir a
  escolha a partir do texto salvo, e essa MESMA string vira `Message.body`. Pede separar o texto de
  exibição do sinal de roteamento. **EXECUTADO 2026-09-11 — BUILT, suíte completa verde (2066
  passed), UNCOMMITTED, migração `9d3b7e1f5a2c` NÃO aplicada, não deployado; ver
  `docs/CHECKPOINT_inbound_tap_display_vs_routing.md`.** Achado que o prompt não previa: o
  histórico da LLM (`ai/graph.py::_load_history`) também lia o payload do `body` — o `[SLOTS]` da LLM
  agenda um turno depois, lendo o ISO do histórico — por isso o id virou coluna
  (`messages.interactive_reply_id`) em vez de só viajar em memória. **Deploy: migração ANTES do
  worker** (§4 do checkpoint).
- `z_prompts/PROMPT_BRAIN_MESSAGE_PORTAL_INTERACTIVE_TAP.md` (raiz de BRAIN, gerado 2026-09-11) —
  continuação dos dois prompts acima: o Portal do paciente (`/conversa`, canal Brain-Message) ainda
  não manda nem recebe estrutura interativa nenhuma (`BrainMessageSender` só grava texto,
  `BrainMessageInbound`/`BrainMessageMessage` em `schemas/internal.py` não têm os campos novos).
  Cross-repo com brain-api (autorizado explicitamente pelo dono) e Brain-Message-Frontend. Inclui
  uma validação nova (id do toque vindo do navegador, não de webhook assinado). **NÃO EXECUTADO
  ainda.**
- `z_prompts/PROMPT_BRAIN_MESSAGE_SECRETARIA_EMAIL_OTP_INLINE.md` (raiz de BRAIN, gerado 2026-09-16
  via `/prompt-generator`, onda 2 de `PLANO_LOGIN_SEM_GATE_PACIENTE_NOVO.md`) — canal
  `brain_message` só: insere um passo de captura de e-mail (sem verificar) entre `GREETING_FRAME` e
  `LGPD_CONSENT_MESSAGE`, e depois de uma consulta confirmada com e-mail ainda não verificado, manda
  aviso de código e verifica inline no chat. `FlowState` novos com saída limitada por tempo. Não
  toca no fluxo de agendamento em si nem no canal WhatsApp. Depende do CHECKPOINT de
  `PROMPT_BRAIN_MESSAGE_PORTAL_SESSAO_PENDENTE.md` (brain-api, onda 1). **EXECUTADO 2026-09-17 —
  COMMITADO/PUSHED em `main` (`2bda47b`) e observado em produção no fingerprint Linux
  `8d7c6951e7fa`; o primeiro E2E revelou depois um gate de ativação do WhatsApp herdado
  indevidamente por `brain_message`, corrigido no sucessor `b2f3055`. O contrato do brain-api foi
  ampliado antes da implementação, com dois estados TTL + “quer continuar?”, OTP redigido e
  regressões WhatsApp/PreCheck; ver `docs/CHECKPOINT_secretaria_email_otp_inline.md`.**
- `z_prompts/PROMPT_BRAIN_MESSAGE_FECHAR_ONDA_2_ROLLOUT_E2E.md` (raiz de BRAIN, gerado 2026-09-17
  via `$prompt-generator`, revisado após o primeiro QA) — handoff de fechamento da onda 2. O
  fingerprint `8d7c6951e7fa` foi confirmado como o build Linux correto de `2bda47b`; o transcript
  vazio veio do gate WhatsApp `Tenant.is_active` aplicado indevidamente ao canal `brain_message`.
  A correção mínima e o teste estão commitados/pushed em `main@b2f3055` (fingerprint Linux esperado
  `4b6bd25a508d`), com 2164 testes verdes. Falta comprovar Deploy/Rebuild conjunto de API+worker e
  concluir o E2E greeting → e-mail → LGPD → consulta → OTP, redaction e idempotência.
  **EXECUTADO 2026-09-17 — ONDA 2 FECHADA.** O rollout de `b2f3055` (`4b6bd25a508d`) destravou o
  canal e expôs um defeito pré-existente a jusante: o agendamento pelo Portal gravava o `patient_ref`
  (UUID de 36 chars) em `appointments.phone`, que é `VARCHAR(32)` — o Postgres recusava o INSERT,
  a transação fazia rollback e o evento já criado no Google ficava órfão. Corrigido em `697c24a`
  (`595b1f80df8c`), deployado com autorização explícita do dono, e os passos 1 a 15 do E2E foram
  provados no runtime da clínica QA. Ver a seção "Rollout e prova em produção" de
  `docs/CHECKPOINT_secretaria_email_otp_inline.md` e `tasks/TASK-002/TASK.md` (BRAIN).
  Dois defeitos abertos ficaram registrados lá: DEF-2 (fuso na tela de cancelar/gerenciar) e
  DEF-3 (calendário indisponível e falha de persistência dizem a mesma coisa ao paciente).
- `z_prompts/PROMPT_BRAIN_MESSAGE_OTP_PORTAO_ANTES_DA_CONSULTA.md` (raiz de BRAIN, gerado 2026-09-17
  via `/prompt-generator`) — **emenda que reverte, para o canal `brain_message`, a regra "onda 2
  FECHADA" acima ("consulta antes do código")**: um E2E manual em produção (clínica "Chrysostomo
  For Eyes") achou que uma mensagem fora do formato de 6 dígitos derruba
  `FlowState.AWAITING_EMAIL_CODE` para `IDLE` (`workers/tasks.py:1026-1049`, por desenho — "a conta
  é uma oferta, não um portão") e a mensagem seguinte com o código correto cai na LLM genérica, que
  alucina "código verificado e conta ativada" sem nenhuma tool real por trás (`ai/` não tem nenhuma
  noção de `verify_code`/OTP; a única mensagem de sucesso real é
  `CODE_ACCEPTED_MESSAGE`/`services/pending_identity.py:126`, usada só em
  `workers/tasks.py:2654-2673`). O dono decidiu reverter: código de 6 dígitos vira portão antes da
  consulta ser criada de verdade (banco + Google Calendar), com reserva temporária do horário por
  10 minutos e dois botões novos na mensagem de pedido de código ("Abrir e-mail" com logo por
  provedor, "Reenviar Código" — reenvio só por botão, nunca por linguagem natural livre). Pede
  também uma proteção estrutural de propósito geral: a LLM de fallback nunca pode afirmar uma ação
  de segurança (verificação, pagamento, etc.) sem uma tool call real no mesmo turno — checar skills
  existentes e, se faltar, criar uma via `skill-creator`. **EXECUTADO 2026-09-20 — BUILT, 2328
  testes verdes (baseline 2301; a única falha é o flake de fuso pré-existente de
  `test_human_backup_plugin`, provado no HEAD limpo), COMMITADO/PUSHED em `main` (`b0c43a9`),
  migração `a7d2f4b9c013` NÃO aplicada, não deployado; ver `docs/CHECKPOINT_secretaria_booking_code_gate.md`.** Tabela nova
  `booking_holds` (reserva de 10 min, mesmo relógio do OTP do brain-api), `BookingGate` fail-open
  injetado no `flow_router`, promoção da reserva em `workers/tasks.py::_promote_booking_hold` — é
  de lá que os hooks de `post_booking` (handoff do PreCheck incluído) passam a disparar. O card de
  3 botões do TASK-003 foi **reaproveitado**, não recriado; só o corpo mudou. Bug 1 ganhou duas
  camadas: regra 5 nas REGRAS INEGOCIÁVEIS de `ai/prompts.py` e o filtro de saída
  `services/sensitive_claim_guard.py`. **Divergências do prompt:** "Abrir e-mail" saiu como LINK
  (o card tem teto de 3 botões e botão de URL exigiria o Brain-Message-Frontend, fora de escopo),
  e o logo por provedor ficou como pendência pela mesma razão. Pendências em §5 do checkpoint —
  entre elas, remarcar ainda pode cair num horário reservado.
- `z_prompts/PLANO_PORTAL_API_MVP.md` (raiz de BRAIN, gerado 2026-09-17) — prioridade atual do dono:
  terminar o MVP da API de mensageria do Portal (estilo WhatsApp, documentada, adaptável a qualquer
  produto) antes de retomar `PLANO_ATUALIZADO_LOGIN_E_FLUXO_PACIENTE_PRECHECK.md`. A Onda 0 desse
  plano é o item **`PROMPT_BRAIN_MESSAGE_SECRETARIA_CONSOLE_SEND_CHANNEL_DISPATCH.md`** listado acima
  (EXECUTADO 2026-09-18, BUILT e uncommitted — ver acima) — pré-requisito explícito, porque a peça de anexo abaixo edita a MESMA
  função. Peça deste repo: `z_prompts/PROMPT_BRAIN_MESSAGE_ANEXOS_SECRETARIA_2_SECRETARIA.md`
  (Opus 5, alto) — anexo de arquivo no canal Brain-Message: coluna JSON `messages.attachment`
  (mesmo espírito de `messages.interactive`), armazenamento PRÓPRIO em R2 (cópia do padrão do
  `PreCheck/app/services/r2.py`, credenciais e bucket novos, sem chamar o serviço do PreCheck),
  `ChannelSender.send_media` novo, e escopo deliberadamente limitado a transporte (o bot confirma o
  recebimento; não há OCR/IA de visão — isso é diferenciação do PreCheck, não desta API). Depende do
  pré-requisito acima e da parte 1 (`brain-api`, mesmo plano). **EXECUTADO 2026-09-18 — BUILT, UNCOMMITTED, não deployado; ver `docs/CHECKPOINT_brain_message_anexos_secretaria.md`.** Upload no request da API (o job leva só a referência; só `secretaria_api` precisa das 4 variáveis `ATTACHMENTS_R2_*`), migração `5e1f9a3c7d20` (coluna + índice parcial, provada em Postgres descartável), `send_media` como capacidade (`MediaChannelSender`) porque o `WhatsAppClient` precisa continuar satisfazendo o `ChannelSender`, 409 antes do aceite LGPD e cota diária persistida (429) — o brain-api precisa passar a repassar esses dois códigos.
- `z_prompts/PROMPT_BRAIN_MESSAGE_STATUS_ENTREGA_1_SECRETARIA.md` (Opus 5, alto; adicionada
  2026-09-18, achado do dono no console real) — Onda 3 de `PLANO_PORTAL_API_MVP.md`: "enviada,
  recebida e vista, assim como faz o WhatsApp" não funciona hoje. Causa confirmada nos DOIS
  canais: `workers/tasks.py::process_webhook_event` recebe `value.statuses` do Meta (evento real
  de entrega/leitura) e nunca lê esse campo; `Message` não tem coluna de status nenhuma.
  Colunas novas `delivered_at`/`read_at`/`failed_at`/`failure_reason`/`updated_at`; WhatsApp
  passa a consumir o `statuses[]` que já chega (idempotente, nunca regride um estado mais
  avançado); Brain-Message trata entrega como imediata e ganha duas rotas novas de "marcar como
  lido" (paciente e staff), nunca aplicável a um paciente `channel="whatsapp"` (só o Meta confirma
  leitura ali); o cursor `since` das listagens muda de `created_at` para `updated_at`, senão o
  tique nunca avança para quem já buscou a mensagem antes da mudança de status. Sequencie DEPOIS
  da peça de anexos acima (mesmos arquivos: `models/message.py`, `schemas/internal.py`,
  `api/internal.py`, `api/hub/conversations.py`). **EXECUTADO 2026-09-19 — BUILT, 2232 testes
  verdes (baseline 2202), UNCOMMITTED, migração `8b4d2f6e1a37` NÃO aplicada, não deployado; ver
  `docs/CHECKPOINT_brain_message_status_entrega.md`.** O recibo morria num 3º ponto que o prompt
  não previa: o fast-ACK (`schemas/webhook.py::minimal_event_payload`) nunca carregava
  `statuses`. Agora carrega, sem `recipient_id`. **`since` passou a comparar `updated_at`:
  o brain-api (parte 2) precisa fazer upsert por `id`.** Leitura manual de paciente WhatsApp
  devolve `applied: false` (ignorada, não recusada). Deploy: migração ANTES, depois os DOIS
  serviços.
- `z_prompts/PROMPT_SECRETARIA_ARQ_JOB_LOG_SECRET_LEAK.md` (raiz de BRAIN, gerado 2026-09-21 via
  `/prompt-generator`) — **segurança, Prioridade 0 de `PLANO_PORTAL_COMO_WHATSAPP.md`**: o código
  OTP do paciente (e o token de `password_reset`) aparecem em texto plano no log do worker, via
  log NATIVO da biblioteca `arq` (`arq/worker.py::Worker.run_job`), não de código deste repo — o
  processor `redact_secrets` de `core/logging.py` não cobre isso porque só atua no pipeline
  `structlog`. Bloqueante para considerar a autenticação do paciente (item 1 acima) fechada.
  **EXECUTADO 2026-09-21 — BUILT, 2385 testes verdes (baseline 2377), UNCOMMITTED, sem migração,
  não deployado (exige o WORKER — é lá que `run_job` loga); ver
  `docs/CHECKPOINT_secretaria_arq_log_secret_leak.md`.** `core/logging.py` ganhou
  `ArqJobArgsRedactionFilter` (instalado por `setup_logging()` em `arq.worker`/`arq.jobs`),
  **genérico** para todo job: mesmo vocabulário de `redact_secrets` + `code`/`otp`/`link`, por
  regex sobre o texto livre, e e-mail posicional pelo formato. Armadilha que o prompt não previa:
  o arq **trunca** os args em 80 chars, então o código pode sair cortado sem aspas de fechamento
  (`'code': '918…`) — o regex termina o valor em fim de string para não vazar o prefixo.
- `z_prompts/PROMPT_PORTAL_PASTA_EXCLUSIVA_E_HANDOFF_PRECHECK.md` (raiz de BRAIN, gerado
  2026-09-20 via `/prompt-generator`) — fecha a peça 3 do TASK-003 (handoff do PreCheck pelo
  Portal, hoje `501`), reaproveitando `POST /internal/brain-message/inbound` do PreCheck com
  `text` vazio (confirmado por leitura de código nesta sessão que isso não fabrica bolha de
  paciente — `PreCheck/app/services/brain_message/conductor.py:260-269`), e cria a pasta
  exclusiva do Portal que o dono pediu. Use quando for terminar o fluxo do Portal antes de
  autorizar merge/deploy das 3 branches do TASK-003. **NÃO EXECUTADO ainda.**
- `z_prompts/PROMPT_BRAIN_MESSAGE_ABERTURA_EMAIL_NOME_2_SECRETARIA.md` (raiz de BRAIN, gerado
  2026-09-20 via `/prompt-generator`, parte 2/2 — parte 1 é `..._1_BRAIN_API.md` no `brain-api`) —
  item 2 da Prioridade 1 de `PLANO_PORTAL_COMO_WHATSAPP.md`: `FlowState.AWAITING_NAME` novo, nos
  DOIS canais, para uma pergunta estilizada de nome ("Prazer! Qual o seu nome?") — no Portal só no
  ramo "e-mail é de fato novo" (entre o e-mail e o LGPD; o ramo "e-mail já é de uma conta" pula a
  pergunta e pede o código direto, com o e-mail mascarado que a parte 1 do brain-api passa a
  devolver), e no WhatsApp SEMPRE no primeiro contato (mesmo com `profile.name` do Meta presente,
  tratado como não confiável), entre `GREETING_FRAME` e o convite de LGPD — decisões do dono
  fechadas na sessão que gerou o prompt, não reabrir. O nome capturado grava em `Patient.name`, o
  MESMO campo que `services/pii_pseudonymization.py::load_pseudonymizer` já mascara antes de
  qualquer turno em modo LLM — o prompt não cria nenhum mecanismo de pseudonimização novo, só
  garante que o campo certo seja usado. **EXECUTADO 2026-09-21 — BUILT, 2364 testes verdes
  (baseline 2331), UNCOMMITTED, sem migração, não deployado (exige o worker); ver
  `docs/CHECKPOINT_abertura_pergunta_nome.md`.** O ramo "e-mail já cadastrado" reaproveita
  `AWAITING_EMAIL_CODE`/`verify_code` (a diferença é decidida por consentimento, não por estado
  novo); skill nova `TECH/.claude/skills/pii-field-capture-pseudonymization/`.
- `z_prompts/PLANO_BRAIN_MESSAGE_ENTRAR_TAMBEM_SESSAO_ATIVA.md` (raiz de BRAIN, gerado 2026-09-24) —
  paciente com sessão de conta ativa no Portal pula e-mail/código ao abrir clínica nova; parte 2/3
  deste repo é `z_prompts/PROMPT_BRAIN_MESSAGE_ENTRAR_TAMBEM_2_SECRETARIA.md` (depende da parte 1,
  brain-api). **Parte 2 EXECUTADA 2026-09-24 — BUILT, uncommitted, não deployada.** `open` →
  probe `verified` → frame + menu, sem e-mail/código. **Nome (decisão do dono, mesma data — a
  clínica precisa dele no evento e no fluxo):** vem do brain-api no `open`/na verificação do código
  quando a conta já tem; senão é perguntado UMA vez (frame → nome → menu, sem LGPD) e reportado ao
  brain-api (`services/pending_identity.py::report_name`). Deploy: migração `0024` → brain-api →
  API + worker. Provas, decisões e a correção do parser (aceitava "Serviços e Custo" como nome; agora recusa o vocabulário do menu e os botões da clínica, nos 2 canais) em
  `docs/CHECKPOINT_portal_conta_ativa_abre_clinica.md`.
- `z_prompts/PROMPT_PORTAL_CALENDARIO_COMPONENTE.md` (raiz de BRAIN, gerado 2026-09-20) —
  calendário clicável só no Portal (WhatsApp continua mês→dia→horário), substituindo a
  sequência de telas de chat na escolha de data. **NÃO EXECUTADO ainda.**
- `z_prompts/PROMPT_WHATSAPP_FLOW_POC_CALENDARIO.md` (raiz de BRAIN, gerado 2026-09-20) —
  prova de conceito (1 clínica de teste, sem produção) de WhatsApp Flow como o mesmo
  calendário dentro do WhatsApp; decide se vale o custo operacional por clínica (chave
  RSA por WABA) antes de abrir um TASK de verdade. **NÃO EXECUTADO ainda.**
- `z_prompts/PROMPT_CONVENIO_CATALOGO_ACEITACAO_1_SECRETARIA.md` (raiz de BRAIN, gerado
  2026-09-23 via `/prompt-generator`) — catálogo canônico global de convênios (pesquisa web:
  Unimed, Amil, Bradesco Saúde, SulAmérica, Hapvida, NotreDame Intermédica, Porto Seguro Saúde,
  Golden Cross, Prevent Senior, CASSI e similares), substituindo `Tenant.insurances` (texto
  livre) por uma tabela canônica compartilhada entre tenants; aceitação de convênio por
  profissional (subconjunto do que a clínica habilitou); reordena o fluxo determinístico de
  agendamento para convênio → profissional (mostrando todos, com marcação de quem aceita) →
  serviço → data → horário — hoje é serviço → profissional (só quando >1 oferece o serviço) →
  confirmação → convênio → dia. Cita `flow_router.py::_enter_insurance`/`_handle_insurance`/
  `_insurance_step_skip_reason`/`_match_insurance_plan` (linhas ~1749-1863) e confirma que
  `PROMPT_FIX_19_SINGLE_PRO_INSURANCE.md` (`z_prompts/debug_secretaria_producao/`) já foi
  executado (o próprio docstring de `_insurance_step_skip_reason` narra a correção). Parte 1/2
  — parte 2 é `..._2_SECRETARIA_FRONTEND.md`, no `secretarIA-frontend`. **EXECUTADO 2026-09-26
  (TASK-006), commit local na branch `task/TASK-006-secretaria` (worktree
  `BRAIN-worktrees/TASK-006`), em cima da TASK-007; não pushado, não deployado** — estado, contrato
  do hub e fontes da pesquisa em `docs/CHECKPOINT_convenio_catalogo.md`. Parte 2 NÃO executada.
- `z_prompts/PROMPT_AGENDAR_PARA_TERCEIRO_SECRETARIA.md` (raiz de BRAIN, gerado 2026-09-23 via
  `/prompt-generator`) — "Essa consulta é pra você?": permite marcar consulta para outra pessoa,
  com a frase de autorização já redigida em `docs/JORNADA_PACIENTE_WHATSAPP_E_PORTAL.md` §2
  ("ao informar os dados de [nome], você confirma que tem autorização para compartilhar essas
  informações com a clínica") exigida antes de coletar/usar os dados de quem vai ser atendido.
  Coluna nova em `Appointment` para o nome do atendido, `ConsentEvent` de auditoria, skill
  `pii-field-capture-pseudonymization` para a captura de PII de terceiro. **NÃO EXECUTADO
  ainda.** Coordenar com o prompt acima antes de rodar (mesma região de `flow_router.py`) —
  prefira rodar este primeiro, a pergunta "pra você?" fica mais externa na ordem final.
- `z_prompts/PROMPT_BRAIN_MESSAGE_SAUDACAO_NOME_PACIENTE_SECRETARIA.md` (raiz de BRAIN, gerado
  2026-09-25 via `/prompt-generator`) — personaliza `GREETING_FRAME` com o nome do paciente
  (`render_greeting(..., patient_name=...)`), só no canal `brain_message` (o nome nunca está
  disponível a tempo no WhatsApp) e só quando a conta já o conhece (via `account_display_name`
  do brain-api). Ponto de atenção: não mexer no cálculo de orçamento de caracteres do WhatsApp
  (`clinic_description_budget`/`FRAME_FIXED_CHARS`), que deve continuar medindo a variante sem
  nome. Sessão única. Irmão de `PROMPT_BRAIN_MESSAGE_COMPOSER_VARIAVEL_NOME_FRONTEND.md`
  (Brain-Message-Frontend) — independentes entre si, sem ordem de execução exigida.
  **NÃO EXECUTADO ainda.**

## graphify

Limpeza administrativa de pacientes (TASK-029): ver `docs/CHECKPOINT_tenant_patient_cleanup.md`; integrado à main local, não publicado em produção.

This project has a knowledge graph at graphify-out/ with god nodes, community structure, and cross-file relationships.

Rules:
- For codebase questions, first run `graphify query "<question>"` when graphify-out/graph.json exists. Use `graphify path "<A>" "<B>"` for relationships and `graphify explain "<concept>"` for focused concepts. These return a scoped subgraph, usually much smaller than GRAPH_REPORT.md or raw grep output.
- If graphify-out/wiki/index.md exists, use it for broad navigation instead of raw source browsing.
- Read graphify-out/GRAPH_REPORT.md only for broad architecture review or when query/path/explain do not surface enough context.
- After modifying code, run `graphify update .` to keep the graph current (AST-only, no API cost).


docs/CHECKPOINT_digitando_backend.md — TASK-033: indicador universal no backend Portal/console; local, sem deploy; validação e provas pendentes registradas.

TASK-034: Portal visit discard on account promotion; local validation and deployment order: `docs/CHECKPOINT_portal_visita_fundida.md`. Not deployed.

`docs/CHECKPOINT_ia_captura_datas.md` — TASK-030: correção aprovada de captura completa no caminho atual, datas explícitas/relativas no fuso da clínica e escolha segura de médico; validação conjunta com TASK-037/avaliações reais, publicação autorizada e deploy pelo dono pendente; ler antes de P4/P5 e novo reteste.

`docs/TESTES_REAIS_p4_posdeploy_2026-10-07.md` — TASK-030: código P4 comprovado em API/worker, Portal cartões/desistência PASS; ai_draft_v2=false, disponibilidade natural/remarcação textual ainda limitadas; P5 antes de ativar, WhatsApp real pendente.

TASK-042: descarte de visita vazia (`POST /internal/brain-message/visits/discard`) e espera de código de conta conhecida que não cai mais no LGPD: `docs/CHECKPOINT_retencao_visitas_portal.md`. Local, não deployado.

TASK-082: listas longas — Portal com rolagem + busca (ponteiro do cartão, rota de opções, toque em linha carregada depois), WhatsApp com páginas de 8 + "Ver mais", limites no cadastro; mesclado no `main` local, sem deploy (API + worker primeiro): `docs/CHECKPOINT_listas_paginadas.md`.

TASK-112: "Nova consulta" da clínica (paciente cadastrado, serviço do profissional, unidade, convênio), pergunta da revisão no Instituto Gicovate, cartão de confirmação para na 1ª resposta em TODAS as clínicas e `is_slot_free` no fuso da clínica: `docs/CHECKPOINT_nova_consulta_e_revisao.md`. Local, não deployado; sem migração; API + worker juntos, depois da brain-api.

TASK-109 (local): ajuda de entrega e pausa por conversa no Portal; o e-mail digitado continua visível para a clínica (dono, 2026-12-22). [Checkpoint](docs/CHECKPOINT_TASK109_ajuda_codigo_portal.md).
