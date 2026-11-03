# CHECKPOINT — Pix pelo Mercado Pago (TASK-074, fase F3 da TASK F)

> **RISCO ARQUITETURAL ABERTO.** A prova de nível 2 da Parte 0 — criar uma order Pix com o token OAuth
> de um VENDEDOR de teste, sem `application_fee` — NÃO foi executada: nenhuma conta de teste do Mercado
> Pago existe. Todo o desenho (OAuth por clínica com uma única aplicação da plataforma, sem token
> digitado) depende dessa prova. Se o Mercado Pago recusar a order com token de seller conectado, o
> plano B (cada clínica com a própria aplicação e credenciais compartilhadas) contraria a regra 3a do
> plano ("nenhum token digitado") e vira uma tarefa própria. **Nada do lado do Mercado Pago está provado
> sem uma conta de teste VENDEDOR** (só ela é necessária: Pix de teste e OAuth; a conta Comprador não é
> necessária para Pix e o papel da conta Integrador está indefinido na documentação — não dependa dela).

**Data:** 2026-11-03 · **Origem:** `Brain-Message-Frontend/docs/superpowers/specs/2026-09-29-task-f-sinal-pix-confirmacao-design.md`
(§17 F3) + plano `.../plans/2026-09-29-task-f3-pix-mercado-pago.md` (Tasks 2-14; a Task 1 foi pulada) +
prompt de execução `z_prompts/PROMPT_MERCADO_PAGO_1_BACKEND.md` (correções por deriva, itens 1-17) +
guia do dono `z_prompts/REFERENCIA_MERCADO_PAGO_GUIA_DOC_2026-11-02.md` ·
**Estado: BUILT no worktree `C:\TECH\BRAIN-worktrees\TASK-074\secretarIA` (branch
`task/TASK-074-mp-provider`, base `main` 6f5be17), commits LOCAIS, NÃO pushado, NÃO deployado, NÃO mesclado
em `feature/mercado-pago-connection`. UMA migração aditiva (`c4e8a1d6b3f9`, coluna anulável
`oauth_environment`, aprovada pelo dono — decisão R1). A conexão está DESLIGADA
(`MERCADOPAGO_CONNECT_ENABLED=false`) e todos os gates da Parte 0 estão NÃO PROVADOS (`mp_gate.RECORDED_ON =
None`; o teste do release gate continua `xfail`). O Mercado Pago NÃO faz parte do primeiro lançamento.
HEAD final da branch: `123ab81` (inclui a onda de correção da revisão final, §10).**

O Mercado Pago é o segundo `PaymentProvider` do núcleo da F1 (`docs/CHECKPOINT_pix_provider_core.md`).
Nenhum arquivo do núcleo mudou de comportamento para o Asaas: a F3 acrescentou a linha `mercadopago` ao
registro, dois tipos de alerta, dois acessores de segredo em `tenant_config`, um passo diário, textos de
falha por provedor (o texto do Asaas é idêntico byte a byte) e a disponibilidade do provedor condicionada à
flag. Nenhum estorno e nenhum `split` (D15): só se cancela cobrança NÃO paga.

## 1. O que entrou e onde

| Peça | Arquivo (todos em `src/secretaria/` salvo indicação) |
|---|---|
| Provedor `MercadoPagoProvider` (`name="mercadopago"`, Orders API Pix, classificação de erro `reason`/`stage`/`code_hint`, `refunds` só `some`/`absent`, `X-Idempotency-Key = external_reference`, valor pago BRUTO) | `services/payments/mercadopago_provider.py` (novo) |
| Clientes HTTP `MercadoPagoClient` (orders: criar/ler/cancelar) e `MercadoPagoOAuthClient` (troca do código e renovação), `MpError` com `retry_after_seconds`, espera limitada do 429 | `services/payments/mercadopago.py` (novo) |
| Assinatura `x-signature` (função pura, tempo constante, tolerância de replay) | `services/payments/mp_signature.py` (novo) |
| OAuth: início (PKCE S256 + `state` assinado de uso único), conclusão, desconectar | `services/payments/mp_oauth.py` (novo) |
| Rotas do hub + callback público | `api/hub/mp_connect.py` (novo), `schemas/payment_accounts_mercadopago.py` (novo, `MercadoPagoConnectionOut`) |
| Renovação atômica sob `FOR UPDATE` + passo diário `refresh_expiring_mp_accounts` (registrado em `jobs.DAILY_STEPS`) | `services/payments/mp_tokens.py` (novo), `workers/payments_cron.py` (import de efeito colateral) |
| Webhook da aplicação `POST /webhooks/mercadopago-app` (R1 `live_mode` × `oauth_environment`) | `api/webhook_mercadopago_app.py` (novo), `main.py` (dois `include_router`) |
| Portão de liberação e chaves de decisão G2/G3/G4/G5/G10 + `environment()` | `services/payments/mp_gate.py` (novo, `RECORDED_ON = None`) |
| Variáveis `MERCADOPAGO_*` e a propriedade `MERCADOPAGO_POST_OAUTH_REDIRECT_URL` | `config.py` |
| Registro do provedor (uma linha em `_BUILTIN`) | `services/payments/registry.py` |
| Disponibilidade exige `MERCADOPAGO_CONNECT_ENABLED` (R7) | `services/payments/settings.py` (`_provider_available`) |
| Listagem mostra a linha `pending` do Mercado Pago (o filtro "linha pendente sem chave" ficou só do Asaas) | `api/hub/payment_accounts.py` |
| Textos de falha por provedor (R2): `provider=` em `user_text`/`action_text`/`action_links`/`text_for`, `ActionLink.mercadopago_panel`, textos OAuth "Reconecte" para `api_key_invalid`/`permission_denied` | `services/payments/failure_reason.py` |
| E-mail de falha do sinal resolve o link do painel do Mercado Pago | `services/payments/deposit_failure_notice.py` |
| Alertas `mp_token_expiring`, `mp_reauth_required` (+ textos PT) | `services/payments/alerts.py`, `services/email.py` |
| Acessores `get_payment_account_refresh_token`, `get_payment_account_pkce_verifier` (ponto único de decrypt) | `services/tenant_config.py` |
| Coluna `ClinicPaymentAccount.oauth_environment` | `models/clinic_payment_account.py` |
| Migração `c4e8a1d6b3f9` (down `a7c3e9d1f5b2`): `clinic_payment_accounts.oauth_environment VARCHAR(8) NULL` | `migrations/versions/c4e8a1d6b3f9_payment_account_oauth_environment.py` |
| Redator de log por FORMA para tokens do Mercado Pago (`_MP_TOKEN`: `APP_USR-`/`TEST-`/`TG-`) | `core/logging.py` |
| Provas do dono (automático-ou-pula) | `scripts/mp_sandbox_proof.py`, `scripts/mp_capture_server.py` |
| Testes | `tests/mp_support.py` (fakes compartilhados, só acréscimo), `test_mercadopago_provider.py`, `test_mp_client.py`, `test_mp_signature.py`, `test_mp_gate.py`, `test_mp_oauth.py`, `test_hub_mercadopago.py`, `test_mp_tokens.py`, `test_mp_tokens_postgres.py`, `test_mp_webhook_app_route.py`, `test_mp_payment_pipeline.py`, `test_mp_payer_data.py`, `test_mp_hygiene.py`, `test_mp_sandbox_proof_script.py`; modificados: `test_payment_settings.py`, `test_payment_failure_reason.py`, `test_deposit_failure_notice.py`, `test_hub_payment_accounts.py`, `test_payment_arch.py` (guardas D15 agora cobrem `webhook_mercadopago_app.py` e `mp_connect.py`), `test_payment_migration.py` (allowlist da coluna nova) |

**Onda de correção da revisão final (§10, commits `14f7e7a`, `994c6db`, `334194a`, `123ab81`)** tocou também:
`api/hub/calendar.py` (texto do sinal dispensado por provedor), `api/hub/mp_connect.py` (409 `open_charges`),
`api/webhook_mercadopago_app.py` (cobranças de diferença), `config.py` (comentário do `USER_ID_CHECK`),
`core/logging.py` (filtro do access log em `/oauth/`), `main.py` (alerta crítico de ambiente na partida),
`services/payments/accounts.py` (texto da saúde por provedor), `services/payments/event_processor.py` (corpo não
confiável), `mercadopago_provider.py`, `mp_gate.py`, `mp_oauth.py`, `mp_tokens.py`; testes `test_appointment_deposit_waived.py`,
`test_hub_mercadopago.py`, `test_mercadopago_provider.py`, `test_mp_gate.py`, `test_mp_hygiene.py`, `test_mp_oauth.py`,
`test_mp_payment_pipeline.py`, `test_mp_tokens.py`, `test_mp_webhook_app_route.py`, `test_payment_account_charge_health.py`.
Nenhuma migração nova.

Rotas novas: `POST /tenants/me/payment-accounts/mercadopago/connect`, `POST .../mercadopago/complete`,
`DELETE /tenants/me/payment-accounts/mercadopago`, `GET /oauth/mercadopago/callback` (público),
`POST /webhooks/mercadopago-app` (público, assinado). A rota da F1 `POST /webhooks/mercadopago/{webhook_slug}`
passa a servir o modo `per_order` (não usado por padrão).

Configuração: todas as `MERCADOPAGO_*` (tabela no §4). O `state` do OAuth é assinado com o
`OAUTH_STATE_SECRET` já existente (o mesmo do Google Calendar — ver "Lacunas").

## 2. Decisões tomadas (com o custo se estiverem erradas)

Regras do controlador (`rulings.md`, R1-R15) e decisões registradas durante a execução (`progress.md`).

| # | Decisão | Custo se errada |
|---|---|---|
| R1 | **Ambiente por conta conectada** (prompt item 9, aprovado pelo dono em 2026-11-02): coluna anulável `oauth_environment` (`test`\|`prod`); `MERCADOPAGO_ENVIRONMENT` (plataforma, padrão `test`, valor inválido cai em `test`) é gravado na conclusão do OAuth, que manda `test_token=true` quando `test`. Webhook com `live_mode` que não bate (`live_mode is True` ⇔ `prod`) é ignorado e não é gravado; conta com `NULL` nunca bate. Nunca se deduz o ambiente pelo prefixo do token (o de teste também começa com `APP_USR`). | A ordem de deploy ganha "migração primeiro" (o prompt dizia "sem migração"). |
| R2 | **Textos de falha por provedor**: `provider="asaas"` padrão; para `mercadopago` as frases dizem "Mercado Pago"/"painel do Mercado Pago" e o link é `ActionLink.mercadopago_panel` (`MERCADOPAGO_PANEL_URL`). Para `api_key_invalid`/`permission_denied` o texto é "Reconecte a conta do Mercado Pago…" (OAuth, não há chave a colar). Asaas byte-idêntico (teste de snapshot). | Só texto. |
| R3 | **Chave de idempotência = `external_reference` (id do depósito), sem contador** (prompt item 10). Conferido na `main`: `booking_charge.begin_payment` e `deposit_lifecycle.maybe_create_deposit` sorteiam um `uuid4()` novo por tentativa lógica (cada QR novo = depósito novo = chave nova); a única repetição com o mesmo id é `_create_with_one_retry` depois de falha transitória (timeout/429/5xx) — exatamente quando a MESMA chave deve ser reusada. Chave vazia é recusada antes de qualquer requisição (`missing_idempotency_key`). | Nenhum, se a semântica do Mercado Pago bater com a doc. |
| R4 | **429 com `Retry-After`** (prompt item 16): o cliente lê o header (ausente = 0), espera `min(Retry-After, MERCADOPAGO_RETRY_AFTER_CAP_SECONDS=5.0)` e repete UMA vez a mesma requisição (mesma chave); acima do teto, `retryable=True` com `rate_limited`, sem esperar. O provedor nunca espera por conta própria. | Até 5 s de latência num 429. |
| R5 | **Valor pago é o BRUTO** (prompt item 11): `paid_amount_cents` = `total_paid_amount`, senão soma de `transactions.payments[].paid_amount`, senão `total_amount` só com a order PAGA (processed/accredited — Pix é tudo-ou-nada). Campos líquidos/de tarifa nunca são lidos (teste). **NÃO PROVADO**: a página de referência do `GET /v1/orders/{id}` devolveu 404 (acesso 2026-11-02); a página do Pix (`https://www.mercadopago.com.br/developers/pt/docs/checkout-api-orders/payment-integration/websites/pix`) mostra só `total_amount`. | Um campo errado abre itens de atenção "valor abaixo" à toa até a prova (G11). |
| R6 | Redirecionamento pós-OAuth: `MERCADOPAGO_POST_OAUTH_REDIRECT` vazio → `{BRAIN_MESSAGE_PUBLIC_URL}/contexto/` (padrão TASK-055); `http://localhost:3000/contexto/` só se os dois estiverem vazios. | Nenhum. |
| R7 | **Disponibilidade condicionada à flag** (prompt item 4): `provider_choices()` marca `mercadopago` disponível só com o wrapper registrado E `MERCADOPAGO_CONNECT_ENABLED=true`; flag off → `available=false` e `PaymentSettingsInvalid("provider_unavailable")` ao escolher. | Nenhum. |
| R8 | **O que é só do Asaas continua só do Asaas** (prompt itens 3 e 6): `probe_charge.py` ("Testar cobrança"), `readiness.py`, `checklist.py`, `onboarding.py`, `charge_health`, `ASAAS_MIN_PIX_CENTS`, `ChargeRequest.notifications_disabled` (o Mercado Pago ignora o campo — teste: corpo igual com ou sem). Nenhum equivalente foi inventado; cada lacuna está na seção "Lacunas". | A tela/sessão de escolha por valor precisa construir cada equivalente. |
| R9 | Teste de corrida em Postgres real com um Postgres 18 descartável (`initdb`, porta 5544, scratchpad). | Nenhum. |
| R10 | **Estorno nunca implementado** (prompt item 15, D15). | Ver §6 (frase para a clínica). |
| R11 | **Sem sandbox**: `scripts/mp_sandbox_proof.py` pula cada verificação com motivo; todos os gates NÃO PROVADOS no ramo mais estrito; "RISCO ARQUITETURAL ABERTO" no topo. | Ver topo. |
| R12 | Ordem por risco arquitetural (prompt item 14): 2,3,5 → 4 → 6 → 7 e 8 → 11 → 9 → 10 → 12 e 13 → 14 (OAuth e rotas por último). | Nenhum. |
| R13 | `tests/mp_support.py` só recebe acréscimos. | Nenhum. |
| R14 | **E-mail do pagador** (prompt item 5): o provedor exige só `payer.email` (`ProviderError("payer_email_required")`); `payer.identification` só quando há documento; nome NÃO é enviado (`first_name` removido na revisão). Reaproveita `payer_email.py`/`payer_data.py` (teste: `provider="mercadopago"` pede só o e-mail, sem CPF). | Nenhum. |
| R15 | Registros em `tasks/TASK-074/` (não TASK-018). | Nenhum. |
| E1 | Renovação que volta sem `refresh_token` não grava nada e é `transient_failure` (nunca sobrescreve um par que funciona com metade de um novo). | Se o Mercado Pago omitir legitimamente o `refresh_token` numa renovação, nada é gravado até a prova G6. |
| E2 | Recusa da renovação = qualquer 4xx exceto 408/429 → `reauth_required`; 408/429/0/5xx são temporários. Renovação bem-sucedida só volta a `connected` uma linha que estava `reauth_required`. | Uma recusa transitória com 4xx atípico exigiria reconexão. |
| E3 | Releitura da linha travada com `populate_existing` (a sessão podia guardar uma cópia velha) e falha de alerta isolada por clínica no passo diário. | Nenhum. |
| E4 | Allowlist da coluna nova no teste de migração aceita sem re-revisão dedicada. | Nenhum além da revisão final. |
| E5 | `first_name` do pagador removido (o brief vence a nota do controlador); texto OAuth "Reconecte" para `api_key_invalid`/`permission_denied`. | Só texto. |
| E6 | Falha temporária da renovação dentro de `_call` vira `provider_unavailable`, com o `stage` da chamada (antes ficava sem classificação e bloqueava o agendamento). | Nenhum. |
| E7 | **Contrato vence o filtro da listagem**: a linha `pending` do Mercado Pago aparece em `GET /tenants/me/payment-accounts` depois do `connect`; a linha `pending` do Asaas sem chave continua escondida. | A tela vê uma linha `pending` (o contrato diz que vê). |
| E8 | Desconectar é recusado com cobrança aberta do Mercado Pago da MESMA clínica (AWAITING, ou PAID com fulfillment `none`/`promoting`); cobrança aberta do Asaas não bloqueia. | Nenhum. |
| E9 | Herdadas do plano: OAuth em DOIS passos (callback só redireciona; `complete` autenticado exige tenant do `state` = tenant autenticado — fixação de OAuth, PKCE não impede); dois caminhos de webhook (`app` padrão, `per_order` = rota da F1); `hint_only` só como saída do G3 negativo; sem `scope` na URL (`offline_access` é permissão da aplicação; token sem `refresh_token` é recusado com `no_refresh_token`); alerta de commit perdido sai no próximo passo diário (até ~24 h). | Ver plano, "Divergências" 1-13. |

**Notificação por order (prompt item 13):** o guia diz que a `notification_url` informada na criação tem
precedência sobre a do painel (pode se referir à Payments API). Mantido o padrão `app`
(`MERCADOPAGO_ORDER_NOTIFICATION_MODE=app`) e o gate G2; `per_order` só depois de sandbox.

## 3. Contrato congelado ao fim da F3 (a tela da F4 consome)

Erros no formato `{"detail": {"code": ...}}` como os da F1.

Papéis (as três rotas autenticadas, não o callback), antes de qualquer outra resposta (flag, limitador, corpo, SQL):

```json
403 {"detail":{"code":"role_claim_missing","message":"..."}}
403 {"detail":{"code":"forbidden_role","message":"..."}}
```

`POST /tenants/me/payment-accounts/mercadopago/connect` (sem corpo):

```json
200 {"authorization_url":"<url>"}
409 {"detail":{"code":"open_charges"}}   (§10/F3: conta conectada com cobrança do Mercado Pago aberta)
503 {"detail":{"code":"mercadopago_not_enabled"|"mercadopago_not_configured"|"rate_limiter_unavailable"}}
429 {"detail":{"code":"rate_limited"}}
```

O front faz `window.location.assign(authorization_url)`. O `409 open_charges` no `connect` significa "há cobranças do
Mercado Pago abertas na conta atual; reconectar fica recusado até elas serem pagas ou vencerem" (uma linha
`reauth_required` pode reconectar: o token dela já está morto).

`GET /oauth/mercadopago/callback?code=&state=` (`?f=` no canal `redirect_query`; público) → `302` para
`MERCADOPAGO_POST_OAUTH_REDIRECT_URL` com `?pagamento=confirmar&code=<code>&state=<token>` ou
`?pagamento=erro&motivo=denied|invalid_request`. **O callback não troca o código.** O front DEVE apagar a URL
(`history.replaceState`) e chamar `complete`.

`POST /tenants/me/payment-accounts/mercadopago/complete`, corpo EXATAMENTE `{"code": "<string>", "state": "<string>"}`
(lido à mão, ≤ 4096 bytes; qualquer malformação é `invalid_body` fixo, sem eco). O `409 open_charges` no `complete`
significa que a autorização trocada é de OUTRA conta do Mercado Pago e a atual tem cobranças abertas: o par antigo é
mantido, nada é gravado, e a autorização JÁ FOI GASTA — a clínica precisa começar de novo depois:

```json
200 {"provider":"mercadopago","status":"connected","incomplete_reason":null,"capabilities":{"orders":true}}
409 {"detail":{"code":"open_charges"}}   (§10/F3: outra conta do Mercado Pago com cobranças abertas)
422 {"detail":{"code":"invalid_body"|"invalid_state"|"exchange_failed"|"no_refresh_token"}}
429 {"detail":{"code":"rate_limited"}}
503 {"detail":{"code":"mercadopago_not_enabled"|"mercadopago_not_configured"|"rate_limiter_unavailable"}}
```

`DELETE /tenants/me/payment-accounts/mercadopago` (sem portão da flag: a clínica sempre pode esquecer os tokens; só papel + limitador):

```json
200 {"provider":"mercadopago","status":"revoked","incomplete_reason":null,"capabilities":{}}
404 {"detail":{"code":"not_connected"}}
409 {"detail":{"code":"open_charges"}}
429 / 503 (limitador)
```

Listagem `GET /tenants/me/payment-accounts` (contrato `PaymentAccountStatusOut` da F1, congelado): linha
`provider="mercadopago"` com `status` `pending` (fluxo iniciado; `ready_for_before=false`, `capabilities={}`,
`connected_at=null`) | `connected` (`ready_for_before=true`) | `reauth_required` (`incomplete_reason="mp_reauth_required"`;
o botão vira "Reconectar" e chama `connect` de novo) | `revoked`. Não há outro `incomplete_reason`. O vencimento
do token NÃO é exposto: o aviso é o e-mail `mp_token_expiring`.

`GET payment-settings`: `providers[]` com `mercadopago.available=false` enquanto a flag estiver desligada; `PUT`
com Mercado Pago e flag desligada → `PaymentSettingsInvalid("provider_unavailable")`.

Webhook `POST /webhooks/mercadopago-app`: `200 {"status":"ok"|"duplicate"|"ignored"}`, `401` (corpo vazio),
`413`, `415`, `503 {"status":"unavailable"}`.

**Três notas do contrato (revisão da Task 10):**
1. Reconectar sobre uma linha `revoked`/`reauth_required` mantém o status antigo até o `complete`; `pending`
   só aparece na PRIMEIRA conexão.
2. O limitador (`payacct-mp:<tenant>`, 10 por 10 min) é COMPARTILHADO entre `connect`, `complete` e `DELETE`
   (~5 fluxos completos por 10 min).
3. `DELETE` sobre uma linha `pending` que nunca concluiu responde `200 revoked`.

Interfaces congeladas para as próximas fases:

| Interface | Assinatura / contrato | Consumidor |
|---|---|---|
| Provedor | `MercadoPagoProvider` (`name="mercadopago"`) em `registry._BUILTIN`; `mercadopago_provider.client_for`, `set_token_refresher`; códigos `ProviderError`: `payer_email_required`, `invalid_amount`, `charge_failed`, `charge_missing_id`, `get_charge_failed`, `cancel_failed`, `charge_already_paid`, `mp_unauthorized`, `mp_refresh_unavailable`, `no_access_token`, todos com `reason`/`stage`/`code_hint` | F2 / escolha por valor |
| Webhook | `POST /webhooks/mercadopago-app` e a rota da F1 `POST /webhooks/mercadopago/{webhook_slug}` | operação |
| OAuth (hub) | as quatro rotas acima, `require_clinic_manager` nas três autenticadas | F4 |
| Renovação | `mp_tokens.refresh_account(session, *, tenant_id, now=None, stale_access_token=None, oauth=None) -> (outcome, token)`, `refresh_in_new_session(tenant_id, stale_access_token)`, passo diário `refresh_expiring_mp_accounts` (renova com ≤ 30 dias; alerta com ≤ 15 dias); alertas `mp_token_expiring`, `mp_reauth_required` | operação |
| Portão | `mp_gate.connect_blocker`, `environment`, `state_channel`, `notification_mode`, `signature_mode`, `ts_tolerance_seconds`, `RECORDED_ON` | operação |

## 4. Ordem de deploy (regra `frozen-contract-migration`) — quando o dono autorizar; nada foi deployado

1. **Migração `c4e8a1d6b3f9` primeiro** (aditiva, coluna anulável, sem backfill, sem default; `alembic upgrade head`
   pelo dono, com `alembic current` conferido antes). Depende da `a7c3e9d1f5b2` (Plano 4 do sinal) já aplicada.
2. **`secretaria_api` E `secretaria-worker` no mesmo commit** (`GET /build` → `deploy_parity=match`); o passo
   diário de renovação mora no worker.
3. **Flag desligada**: `MERCADOPAGO_CONNECT_ENABLED=false` é o padrão; com ela desligada nada muda para nenhuma clínica.

Variáveis (só o dono, no Easypanel; nunca lidas por automação):

| Variável | Padrão | Exigida para ligar? |
|---|---|---|
| `MERCADOPAGO_CONNECT_ENABLED` | `false` | sim (é o interruptor; por último) |
| `MERCADOPAGO_CLIENT_ID` | `""` | sim (`connect_blocker`) |
| `MERCADOPAGO_CLIENT_SECRET` | `""` | sim (`connect_blocker`) |
| `MERCADOPAGO_OAUTH_REDIRECT_URI` | `""` | sim (`connect_blocker`); `https://<api>/oauth/mercadopago/callback` |
| `OAUTH_STATE_SECRET` (já existe, Google) | — | sim (`connect_blocker`) |
| `MERCADOPAGO_WEBHOOK_SECRET` | `""` | sim no modo `app_secret` (padrão): `connect_blocker` responde `mercadopago_not_configured` sem ele (§10/F8); o webhook falha fechado (401) |
| `MERCADOPAGO_ENVIRONMENT` | `test` | sim para produção: `prod` (valor inválido cai em `test`) |
| `MERCADOPAGO_POST_OAUTH_REDIRECT` | `""` (→ `{BRAIN_MESSAGE_PUBLIC_URL}/contexto/`) | não |
| `MERCADOPAGO_PANEL_URL` | `https://www.mercadopago.com.br/` | não |
| `MERCADOPAGO_BASE_URL` | `https://api.mercadopago.com` | não |
| `MERCADOPAGO_AUTH_URL` | `https://auth.mercadopago.com/authorization` | não (G12 pode mudar) |
| `MERCADOPAGO_TIMEOUT_SECONDS` | `15.0` | não |
| `MERCADOPAGO_RETRY_AFTER_CAP_SECONDS` | `5.0` | não |
| `MERCADOPAGO_STATE_CHANNEL` | `state` (`redirect_query` se G5 negativo) | não |
| `MERCADOPAGO_ORDER_NOTIFICATION_MODE` | `app` (`per_order` só com G2) | não |
| `MERCADOPAGO_SIGNATURE_MODE` | `app_secret` (`hint_only` se G3 negativo) | não |
| `MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS` | `300` (0 desliga; G10) | não |
| `MERCADOPAGO_USER_ID_CHECK` | `false` (G4) | não |

No painel do Mercado Pago (só o dono; rótulos conforme a pesquisa — conferir na tela): (a) Suas integrações →
criar a APLICAÇÃO com Checkout API/Orders e o modelo OAuth; (b) habilitar PKCE e a permissão `offline_access`;
(c) URL de redirecionamento = o valor de `MERCADOPAGO_OAUTH_REDIRECT_URI` (`https://<api>/oauth/mercadopago/callback`);
(d) Webhooks → URL `https://<api>/webhooks/mercadopago-app`, tópico/evento **Order (Mercado Pago)** ("orders");
(e) copiar a chave secreta do webhook para `MERCADOPAGO_WEBHOOK_SECRET`.

## 5. Provas da Parte 0 (`C:\TECH\BRAIN\tasks\TASK-074\results\mp-sandbox-proof.md`)

Modo padrão (sem prova): nenhuma conta de teste existe; o ramo mais estrito de cada gate está ativo.

| Gate | Linhas de saída (JSON) | Veredito | Decisão aplicada (chave = valor) |
|---|---|---|---|
| G1 Pix com token de seller, `expiration_time`, só e-mail | G1_create_order skipped | NÃO PROVADO (PULADO: no_test_access_token) | — |
| G2 `notification_url` por order | G2_per_order_notification skipped | NÃO PROVADO (PULADO: no_test_access_token) | `MERCADOPAGO_ORDER_NOTIFICATION_MODE` = `app` / `per_order` (sem prova) |
| G3 segredo de assinatura de seller conectado | G3_signature skipped | NÃO PROVADO (PULADO: no_test_access_token) | `MERCADOPAGO_SIGNATURE_MODE` = `app_secret` / `hint_only` (sem prova) |
| G4 `user_id` da notificação | G3_signature skipped | NÃO PROVADO (PULADO: no_test_access_token) | `MERCADOPAGO_USER_ID_CHECK` (sem prova) |
| G5 `state` volta intacto | G5_state skipped | NÃO PROVADO (PULADO: no_test_access_token) | conexão continua DESLIGADA (sem prova) |
| G6 refresh rotativo / `offline_access` / `user_id` no token | G6_exchange skipped | NÃO PROVADO (PULADO: no_test_access_token) | (sem chave; texto do runbook) |
| G7 cancelar order | G7_cancel skipped | NÃO PROVADO (PULADO: no_test_access_token) | (sem chave) |
| G8 Pix pago depois de expirar/cancelar | não simulável | ACEITO COMO RISCO | — |
| G9 | dispensado | — | — |
| G10 retry reassina o `ts` | G10_retry skipped | NÃO PROVADO (PULADO: no_test_access_token) | `MERCADOPAGO_WEBHOOK_TS_TOLERANCE_SECONDS` (sem prova) |
| G11 valor pago no `GET` | G11_get_order skipped | NÃO PROVADO (PULADO: no_test_access_token) | — |
| G12 host de autorização / `redirect_uri` | provado por G5/G6, ambos pulados | NÃO PROVADO (PULADO: no_test_access_token) | `MERCADOPAGO_AUTH_URL` (sem prova) |

Também NÃO PROVADO (doc consultada sem confirmação): formato do corpo de `/oauth/token` (JSON vs. form),
tipo do `test_token` (booleano `true`), rotação do refresh token e nomes dos campos da resposta do token
(páginas de referência do OAuth deram 404 em 2026-11-02; a página de criação
`https://www.mercadopago.com.br/developers/pt/docs/checkout-bricks/additional-content/security/oauth/creation`,
consultada em 2026-11-03, confirma host/caminho, `client_id`/`response_type`/`platform_id`/`state`/`redirect_uri`,
PKCE, `grant_type=authorization_code`, `test_token=true`, `code_verifier`, token de 180 dias + refresh);
nomes `total_paid_amount`/`payments[].paid_amount` (vêm do plano, não de doc lida); estado de estorno lido por
`status`/`status_detail`; nome `payer.identification`; semântica 404/409 do cancelamento.

**Roteiro do dono (automático-ou-pula; variáveis só no terminal, nunca em arquivo nem no chat):**

- **Nível 1** (sem navegador; G1, G11, G7): `MERCADOPAGO_TEST_ACCESS_TOKEN` (token do vendedor de teste) e
  `MP_TEST_PAYER_EMAIL` (qualquer e-mail; o que aprova o Pix de teste é `payer.first_name = "APRO"`, que o script
  põe nas orders que quer pagas). Comando: `uv run python scripts/mp_sandbox_proof.py`.
- **Nível 2** (OAuth e webhook; G5, G6, G12, G2, G3, G4, G10): além do nível 1, `MP_TEST_INTERACTIVE=1`,
  `MP_TEST_CLIENT_ID`, `MP_TEST_CLIENT_SECRET`, `MP_TEST_REDIRECT_URI`, `MP_TEST_APP_WEBHOOK_SECRET`,
  `MP_TEST_CAPTURE_FILE` e, opcionais, `MP_TEST_NOTIFICATION_URL`/`MP_TEST_AUTH_URL`/`MP_TEST_TOKEN_MODE`/
  `MP_TEST_WAIT_SECONDS` (padrão ~17 min, cobre o retry do G10). Antes, num segundo terminal:
  `uv run python scripts/mp_capture_server.py --port 8766 --out capture.jsonl --fail-first 1` atrás de um túnel
  HTTPS (o `--fail-first 1` responde 500 à primeira entrega e força o retry do G10). A URL redirecionada (que
  carrega o `code`) é lida com `getpass`, sem eco. O script nunca imprime token, código, header, corpo ou segredo.
- Registrar: colar as linhas de saída em `tasks/TASK-074/results/mp-sandbox-proof.md`, um veredito por gate;
  aplicar o "modo com prova" (padrões de `Settings` só onde o gate decidiu diferente do estrito; `RECORDED_ON`
  com a data; retirar o `xfail` do release gate em `tests/test_mp_gate.py`), em commit próprio depois da suíte.
  Se G5 der negativo nos dois canais, ou G6 mostrar `has_refresh_token=false`, NÃO registrar `RECORDED_ON`:
  a conexão continua desligada.

## 6. O que NÃO foi feito (de propósito)

- **Estorno** (D15; o guia documenta `POST /v1/orders/{id}/refund`, até 180 dias): não implementado. Frase para a
  clínica, a usar na tela: **"devolver o sinal exige saldo na conta Mercado Pago"** (a devolução é feita pela
  clínica no painel do Mercado Pago).
- **`split`/`application_fee`**: nenhum (guardas AST em `tests/test_payment_arch.py` e `tests/test_mp_hygiene.py`).
- **Tela** de conectar o Mercado Pago (outra sessão; consome o §3).
- **Escolha automática de provedor por valor do sinal** (outra sessão; aguarda decisão do dono).
- **Sonda de chave Pix** da clínica (prompt item 12): não há endpoint documentado para consultar; sem chave Pix
  a conta não cobra por Pix. Fica o texto de ajuda para a sessão da tela.
- **Equivalentes do Mercado Pago** de `probe_charge` ("Testar cobrança"), `readiness`, `checklist`, `onboarding`,
  `charge_health` e do valor mínimo `ASAAS_MIN_PIX_CENTS` (R8): nenhum.
- Tarifas do Mercado Pago (NOT VERIFIED; custo é da TASK-075), revogação da aplicação no Mercado Pago (sem endpoint
  documentado), tópico `mp-connect`.

## Lacunas para a sessão de escolha por valor

- **`probe_charge.py` ("Testar cobrança")**: só Asaas; o Mercado Pago não tem cobrança de teste da clínica nem o
  equivalente de `notifications_disabled` (o provedor ignora o campo).
- **`readiness.py`** (prontidão do sinal): calcula a prontidão a partir da conexão/cadastro do Asaas; para o Mercado
  Pago só existe o `status`/`ready_for_before` da listagem.
- **`checklist.py`**: o checklist do sinal descreve passos do Asaas; não há checklist do Mercado Pago (aplicação,
  chave Pix, reconexão).
- **`onboarding.py`**: o cadastro guiado é do Asaas; o Mercado Pago entra só pelo OAuth.
- **`charge_health`**: a saúde da cobrança (última falha, disjuntor) é alimentada pelos caminhos do Asaas; o e-mail
  de falha já registra a falha na linha do Mercado Pago (Task 11), mas não há leitura/tela equivalente.
- **`ASAAS_MIN_PIX_CENTS`** (sinal < R$ 5 não cobra): não há mínimo do Mercado Pago conhecido; o provedor só recusa
  valor ≤ 0 (`invalid_amount`).
- **Chave Pix**: sem endpoint para consultar; uma conta conectada sem chave Pix falha na criação da order.
- **Rota por slug sem a checagem R1**: `POST /webhooks/mercadopago/{webhook_slug}` (F1, modo `per_order`) não compara
  `live_mode` com `oauth_environment`; um evento de teste para o slug de uma conta de produção seria gravado (o
  `get_charge` com o token da clínica continua a autoridade antes de mover dinheiro). Adicionar antes de ligar `per_order`.
- **E-mail do pagador por texto livre**: o teste R14 entra com o e-mail pelo `remember` (Redis), não pela leitura do
  texto do paciente; a extração do e-mail digitado na conversa não foi exercitada para o Mercado Pago.
- **`OAUTH_STATE_SECRET` compartilhado** com o `state` do Google Calendar; o `state` do Mercado Pago não tem marcador de
  fluxo (não explorável: payloads diferentes e uso único, mas trocar um segredo afeta os dois).
- **Um segredo de plataforma errado afeta todas as clínicas**: depois da §10/F5, uma recusa `invalid_client` /
  `unauthorized_client` é tratada como falha da PLATAFORMA (temporária, linha intocada, `logger.critical(
  "mp_platform_credentials_rejected")`), não como `reauth_required`; outra recusa 4xx com segredo errado ainda pode
  marcar contas `reauth_required` (o passo diário tenta de novo uma vez por dia). Runbook: se várias clínicas caírem
  ao mesmo tempo, conferir o segredo da aplicação antes de pedir reconexão.
- **Cobrança de diferença (troca de serviço) sem e-mail do pagador**: `service_change` cria a cobrança de diferença sem
  `payer_email`; com o Mercado Pago isso dá `payer_email_required`, então hoje NENHUMA cobrança de diferença do Mercado
  Pago nasce. E `mp_oauth.has_open_charges` (predicado de desconectar/reconectar) conta só `pix_deposits`, não
  `deposit_adjustments` abertas: quando a diferença passar a existir, o predicado precisa incluí-las.
- **Validade de 180 dias por padrão**: se a resposta do token não trouxer `expires_in` legível, assume-se 180 dias
  (`DEFAULT_ACCESS_LIFETIME`); um valor real menor faria a renovação chegar tarde.

## 7. Prova

Rodado em 2026-11-03 no HEAD `64aeaf3` (antes deste commit de documentação), worktree da TASK-074.

**Suíte inteira** (`BOT_ALLOWLIST_WA_IDS="" uv run python -m pytest -q -p no:cacheprovider`):

```
4 failed, 7973 passed, 86 skipped, 2 xfailed, 72 warnings in 2192.33s (0:36:32)
FAILED tests/test_payment_attention_hub.py::test_awaiting_payment_lists_only_live_payable_reservations_without_pii
FAILED tests/test_portal_context_opening.py::test_a_consult_still_in_progress_is_not_followed_up
FAILED tests/test_service_change_agenda.py::test_a_paid_difference_that_also_moved_the_time_replans_and_tells_once
FAILED tests/test_service_change_agenda.py::test_a_clinic_initiated_paid_move_replans_but_sends_no_patient_change_notice
```

**Baseline** (HEAD 6f5be17, antes de qualquer edição): `3 failed, 7615 passed, 84 skipped, 1 xfailed in 1826.61s
(0:30:26)`, com as três últimas falhas acima (pré-existentes na `main`). +358 passed e +1 xfailed (o release gate
`test_release_gate_sandbox_outcomes_recorded`, esperado sem prova); +2 skipped (os de Postgres sem
`PAYMENTS_TEST_PG_URL`).

**Falha fora do baseline — `test_payment_attention_hub.py::test_awaiting_payment_lists_only_live_payable_reservations_without_pii`**
(`ValueError: not enough values to unpack (expected 1, got 0)`, linha 508: a lista veio vazia). Evidência de que NÃO
é comportamento novo do Mercado Pago: (a) rodado sozinho, o arquivo inteiro passa (`57 passed in 41.30s`); (b) nem o
teste nem o código que ele exercita (`api/hub/calendar.py`, reservas `BookingHold`) foram tocados nesta branch; (c)
mecanismo: o módulo fixa `NOW = datetime.now(UTC)` na IMPORTAÇÃO (coleta) e cria a reserva com
`expires_at = NOW + 20 min`, enquanto a rota filtra pelo relógio real — quando o teste roda mais de 20 min depois da
coleta, a reserva já venceu. A suíte passou de 30 para 36 min (os ~358 testes novos `test_mercadopago_*`/`test_mp_*`
rodam antes, em ordem alfabética), o que empurrou este teste para além dos 20 min. É fragilidade de tempo pré-existente
do teste, exposta pela suíte maior. **ACEITA pelo controlador (2026-11-03) como teste
pré-existente dependente de tempo, não regressão**; mitigação: rodar o arquivo sozinho no HEAD final (correção sugerida, fora desta task:
calcular `NOW` por teste ou `minutes_left` relativo ao relógio no momento do teste). Os 3 testes de
`tests/test_agent_tool_enforcement.py` (falha conhecida dependente de ordem, `ANTHROPIC_API_KEY missing`) PASSARAM
nesta execução.

**Alembic** (`uv run python -m alembic heads`): `c4e8a1d6b3f9 (head)` — uma cabeça só.

**Lint** (`uv run ruff check` nos 45 arquivos `.py` de `git diff --name-only 6f5be17..HEAD`): `All checks passed!`

**Prova de sandbox** (`BOT_ALLOWLIST_WA_IDS="" uv run python scripts/mp_sandbox_proof.py`, código de saída 0):

```
{"check": "G1_create_order", "verdict": "skipped", "reason": "no_test_access_token"}
{"check": "G11_get_order", "verdict": "skipped", "reason": "no_test_access_token"}
{"check": "G7_cancel", "verdict": "skipped", "reason": "no_test_access_token"}
{"check": "G5_state", "verdict": "skipped", "reason": "no_test_access_token"}
{"check": "G6_exchange", "verdict": "skipped", "reason": "no_test_access_token"}
{"check": "G2_per_order_notification", "verdict": "skipped", "reason": "no_test_access_token"}
{"check": "G3_signature", "verdict": "skipped", "reason": "no_test_access_token"}
{"check": "G10_retry", "verdict": "skipped", "reason": "no_test_access_token"}
```

**Postgres real** (Task 13): `tests/test_mp_tokens_postgres.py` — `2 passed` contra Postgres 18 local descartável
(porta 5544) e `2 failed` com `.with_for_update()` removido (mutação provada); na suíte acima, sem
`PAYMENTS_TEST_PG_URL`, `2 skipped`.

**Suíte completa no HEAD final 123ab81: 4 failed, 8023 passed, 86 skipped, 2 xfailed em 34:40 (2026-11-03, saída em scratchpad/fullsuite-task074-final.txt). As 4 falhas são EXATAMENTE as mesmas de 64aeaf3: as 3 do baseline (`test_portal_context_opening::test_a_consult_still_in_progress_is_not_followed_up`, `test_service_change_agenda::test_a_paid_difference_that_also_moved_the_time_replans_and_tells_once`, `::test_a_clinic_initiated_paid_move_replans_but_sends_no_patient_change_notice`) + o teste dependente do relógio `test_payment_attention_hub::test_awaiting_payment_lists_only_live_payable_reservations_without_pii`, que rodado sozinho no mesmo HEAD passa (57 passed em 33 s). Nenhuma regressão.**

Contagens por task (relatórios): provedor 87 testes (14 do `ProviderContract` sem mudança); `test_mp_webhook_app_route`
23; `test_mp_tokens` 30; `test_mp_oauth` 27 casos; `test_hub_mercadopago` 48+; `test_mp_payment_pipeline` 11;
`test_mp_payer_data` 3; `test_mp_hygiene` 26; `test_mp_sandbox_proof_script` 9.

## 8. Pendências e riscos conhecidos (minors adiados, por task)

- **Task 2 (scripts)**: `parse_expires_days` não pega `OverflowError`; o teste de regressão do `expires_in` não
  executa `exchange()`; o ramo `no_payer_email` do script não tem teste.
- **Task 3 (config/gate)**: `test_mp_gate` com `Settings(_env_file=None)` ainda lê o ambiente do processo;
  ~~`connect_blocker` não confere `MERCADOPAGO_WEBHOOK_SECRET`~~ (resolvido na §10/F8);
  não há acessor em `mp_gate` para `MERCADOPAGO_USER_ID_CHECK`.
- **Task 4 (assinatura)**: docstring sobre tolerância ≤ 0; o teste de tempo constante não fixa o laço sobre todos os
  candidatos; fronteira `10**11` (ts em ms × s) sem teste.
- **Task 5 (clientes)**: `getattr` com padrão no `RETRY_AFTER_CAP` ficou obsoleto (a setting existe); testes trocam o
  `Settings` inteiro (falta um teste com o `Settings` real); `ACCESS`/`REFRESH`/`CODE` copiados em vez de importados de
  `mp_support`; sem teste em `Retry-After == teto`. (A chave de idempotência vazia já é recusada — Task 12.)
- **Task 6 (provedor)**: `parse_webhook` aceita `type` ausente; ~~o fallback `ImportError` de `_default_refresher`~~
  (removido na §10/F9); `charge_already_paid` com `reason=unknown` no cancelamento; tipo de documento sempre
  CPF; possível teste instável `test_mp_tokens::test_the_recheck_under_the_lock_never_trusts_a_copy_the_session_already_holds`
  (falhou uma vez numa execução paralela; passa ao repetir; PASSOU na suíte inteira do §7).
- **Fora das tasks**: `test_payment_attention_hub.py::test_awaiting_payment_lists_only_live_payable_reservations_without_pii`
  depende do relógio (ver §7); falha quando a suíte leva mais de 20 min até chegar nele.
- **Task 7 (registro/webhook)**: docstring diz um SELECT (são dois: clínica + conta, por causa do R1); nome velho
  `test_a_provider_without_a_wrapper_cannot_be_selected` (passa porque a flag está desligada); checagem fraca de
  assinatura forjada no teste da rota por slug; `live_mode` inteiro sem teste; ramo 413 com corpo chunked sem teste;
  ramo 404 morto quando `impl is None`; rota por slug sem a checagem R1 (ver "Lacunas").
- **Task 8 (renovação)**: `_mark_lost_rotation` relê travado (corrigido); tipo de alerta errado na falha de commit;
  segredo de plataforma errado derruba todas (ver "Lacunas"); chamada ao Mercado Pago com a linha travada (docstring);
  estabilidade da chave de debounce sem teste; docstring de `alerts.py` desatualizada.
- **Task 9 (OAuth)**: sem marcador de fluxo no `state` (ver "Lacunas"); `exchange_code` do fake trocado por atribuição;
  linha `revoked` continua `revoked` depois de um `start` (ver nota 1 do §3); canal lido duas vezes (falha segura).
- **Task 10 (rotas)**: as três notas do contrato no §3; o teste de introspecção percorre só `APIRoute`; a listagem usa
  `require_clinic_clinician` (o fixture sobrescreve).
- **Task 11 (pipeline)**: teste de evento expirado só confere o status; teste de pago não conta as linhas de evento;
  R14 pelo `remember`, não por texto (ver "Lacunas"); rota por slug sem R1.
- **Task 12 (higiene)**: regex do token com piso `{10,}` permissivo (`TEST-CASE-NUMBER-01` seria apagado; subir para ~20
  ou exigir grupo de dígitos); `redact_secrets` não desce em dict/list (escopo pré-existente da F1); OAuth e refresher
  falsificados uma camada acima do HTTP no teste de fluxo inteiro; loggers de `accounts`/`tenant_config` fora do gravador.
- **Task 13 (Postgres)**: `PG_URL.rpartition` quebra com query string (usar `make_url`); sobreposição por atraso, não
  por barreira (não gera falso negativo).
- O vencimento do token não é exposto na API (o aviso é o e-mail `mp_token_expiring`, só com SMTP).
- A tolerância de replay de 300 s pode rejeitar retries tardios se o G10 mostrar que o `ts` é reusado.
- Um `hint_only` (G3 negativo) troca a assinatura pela URL-capacidade e pelo id da cobrança.

## Divergências

Além das 13 divergências do plano (seção "Divergências e contradições" da Task 14 do plano — OAuth em dois passos,
`offline_access` como permissão da aplicação, alerta do commit perdido no passo diário, `expiration_time` dentro do
pagamento, cancelamento documentado só fora do BR, refresh "6 meses" × "renova a cada uso", webhook por aplicação,
acessores de refresh/PKCE, alertas novos fora da tabela congelada, redator por forma, vencimento não exposto,
limitador próprio, `payer_email` obrigatório), esta execução registrou:

| # | Onde | Contradição | O que foi feito |
|---|---|---|---|
| D1 | Prompt item 7 ("não há migração") × item 9 (ambiente por conta) | Não havia campo existente para o ambiente por conta | Migração aditiva `c4e8a1d6b3f9`, aprovada pelo dono (R1) |
| D2 | Plano (idempotência = `external_reference`) × guia (chave nova por QR) | Precisava saber se a 2ª tentativa reusa o id | Conferido: cada QR novo é um depósito novo (`uuid4`); sem contador (R3) |
| D3 | Plano (só marca `retryable` no 429) × prompt item 16 | — | Espera limitada pelo `Retry-After` no cliente (R4) |
| D4 | Plano (`provider_choices` = todo registrado) × prompt item 4 | Com o Mercado Pago registrado, a clínica escolheria com a conexão desligada | Disponibilidade exige a flag (R7) |
| D5 | Plano (`payer.first_name` do nome) × brief/R14 | Dado pessoal desnecessário | Removido; só e-mail (+ documento, se houver) |
| D6 | Filtro da listagem da F1 × contrato da Task 10 | A linha `pending` do Mercado Pago ficava escondida | Filtro só para o Asaas (E7) |
| D7 | Texto R2 por troca de nome × OAuth | "Gere uma chave nova…" não se aplica ao Mercado Pago | Texto "Reconecte a conta do Mercado Pago" para os dois motivos |
| D8 | Referências da doc (OAuth token, GET order) | Páginas devolveram 404 em 2026-11-02 | Campos ficam NÃO PROVADOS (§5) |

## Auto-revisão

- **Aceite do prompt → onde:** contrato do provedor com fakes (`test_mercadopago_provider.py`, 14 da suíte
  `ProviderContract` sem mudança); assinatura forjada/replay (`test_mp_signature.py`, `test_mp_webhook_app_route.py`);
  `state` reutilizado/de outra clínica (`test_mp_oauth.py`, `test_hub_mercadopago.py`); rotação + corrida
  (`test_mp_tokens.py`, `test_mp_tokens_postgres.py`: 2 passed em Postgres 18 local, 2 failed com o `FOR UPDATE`
  removido — mutação provada; sem `PAYMENTS_TEST_PG_URL` fica `skipped`); webhook duplicado e valor/referência
  divergentes (`test_mp_payment_pipeline.py`); token expirado renova uma vez e tenta uma vez (pipeline + provedor);
  cancelar order paga nunca é sucesso (`charge_already_paid`); hold < 30 min vira 30 (provedor); flag off impede
  conectar/usar (`test_hub_mercadopago.py`, `test_payment_settings.py`, `test_mp_oauth.py`); nenhum refund/split
  (`test_payment_arch.py`, `test_mp_hygiene.py`); regressão do Asaas = suíte inteira × baseline (§7).
- **Segredos:** nenhum token/código/verifier/segredo em log, resposta ou exceção (`test_mp_hygiene.py`, com mutação
  provada); decrypt só em `tenant_config`.
- **Isolamento:** tenant pelo id da cobrança gravado em `pix_deposits`, nunca pelo corpo; `user_id`/`live_mode` só
  podem fazer um evento ser ignorado.
- **Sem código novo nesta task:** a Task 14 só escreveu este checkpoint e o ponteiro no `CLAUDE.md`; `RECORDED_ON`
  continua `None` (sem prova).

## Pendências não bloqueantes (ação do dono)

Nada abaixo bloqueia a mescla; o Mercado Pago sai DESLIGADO e fora do primeiro lançamento. Para ligar, na ordem:

1. **Criar a conta de teste VENDEDOR do Mercado Pago** e, no painel: criar uma APLICAÇÃO DE TESTE (Checkout API/Orders,
   modelo OAuth); habilitar PKCE e `offline_access`; cadastrar a URL de redirecionamento (a do túnel de teste ou
   `https://<api>/oauth/mercadopago/callback`); em Webhooks, evento "Order (Mercado Pago)", copiar a chave secreta.
2. **Rodar a prova nível 1** (`MERCADOPAGO_TEST_ACCESS_TOKEN` + `MP_TEST_PAYER_EMAIL`; `uv run python scripts/mp_sandbox_proof.py`).
3. **Rodar a prova nível 2** (servidor de captura + túnel HTTPS + `MP_TEST_INTERACTIVE=1` e as `MP_TEST_*` do §5). É a
   que fecha o RISCO ARQUITETURAL ABERTO.
4. **Registrar os vereditos** em `tasks/TASK-074/results/mp-sandbox-proof.md` e aplicar o "modo com prova" (ajustar
   padrões de `Settings` onde o gate decidiu diferente, `RECORDED_ON`, tirar o `xfail`), em commit próprio, com a suíte.
5. **Configurar a produção** (Easypanel, só o dono): a aplicação REAL no Mercado Pago (PKCE, `offline_access`, redirect,
   webhook `https://<api>/webhooks/mercadopago-app`); as variáveis do §4 (`MERCADOPAGO_CLIENT_ID`, `_CLIENT_SECRET`,
   `_OAUTH_REDIRECT_URI`, `_WEBHOOK_SECRET`, `MERCADOPAGO_ENVIRONMENT=prod`, opcional `_POST_OAUTH_REDIRECT`).
6. **Deploy**: migração `c4e8a1d6b3f9` → API + worker no mesmo commit.
7. **Só então `MERCADOPAGO_CONNECT_ENABLED=true`** (por ambiente). Antes disso a tela deve mostrar "em breve" (o
   provedor vem `available=false` e o `connect` responde 503).
8. Se algum gate der o resultado ruim (G5 sem `state`, G6 sem `refresh_token`, G2/G3 sem entrega/assinatura), a conexão
   fica desligada e a alternativa vira tarefa própria.

## 10. Revisão final da branch e onda de correção (2026-11-03)

Revisão da branch inteira (base 6f5be17, head 64aeaf3). Veredito: **With fixes** → onze itens corrigidos (F1-F11,
regras do controlador em `.superpowers/sdd/.../final-fix-wave.md`) e **re-revisão limpa**. Commits: `14f7e7a` (F1, F8,
F9, F10), `994c6db` (F4, F2), `334194a` (F3), `123ab81` (F5, F6, F7, F11). TDD: cada teste novo falhou antes no código
antigo. `ruff check` limpo; `alembic heads` = `c4e8a1d6b3f9` (sem migração nova).

| # | O que mudou | Onde |
|---|---|---|
| F1 | No modo `app_secret`, o `data.id` da query (que entra na assinatura) é OBRIGATÓRIO e tem de ser igual ao `data.id` do corpo (sem diferenciar maiúsculas); ausente ou diferente → recusado | `mercadopago_provider.verify_webhook` |
| F2 | Corpo de webhook do Mercado Pago não é confiável para eventos não-PAID: atributo `webhook_body_trusted` (`False` no Mercado Pago; ausente = `True`, Asaas igual). EXPIRED só expira depois de `get_charge` dizer EXPIRED (ou order sumida/404); REFUNDED só abre item depois de `get_charge` dizer REFUNDED ou `refunds == "some"`; senão o evento é gravado com o desfecho novo `ignored_not_confirmed_at_provider` e nada muda. Mesma regra aplicada às cobranças de diferença | `services/payments/event_processor.py` (`OUTCOME_NOT_CONFIRMED_AT_PROVIDER`), provedor |
| F3 | Reconectar não abandona dinheiro: `start_connect` recusa (`ConnectBlocked("open_charges")`) uma conta `connected` com cobrança aberta (`reauth_required` pode); `complete_connect` recusa (`open_charges`) quando o `user_id` trocado é de outro vendedor e há cobrança aberta (par antigo mantido, nada gravado, log só booleano `mp_oauth_seller_change_refused`). Rotas: 409 nos dois | `mp_oauth.py` (`has_open_charges`), `api/hub/mp_connect.py` |
| F4 | Webhook da aplicação acha a clínica também por `DepositAdjustment` (cobrança de diferença do Mercado Pago) quando nenhum `PixDeposit` casa | `api/webhook_mercadopago_app.py` (`_tenant_of_charge`) |
| F5 | `invalid_client`/`unauthorized_client` na renovação = falha da PLATAFORMA: temporária, linha intocada, `logger.critical("mp_platform_credentials_rejected")` sem segredo; o passo diário tenta UMA renovação forçada por dia nas linhas `reauth_required` com `mp_reauth_required` (sucesso volta a `connected`) | `mp_tokens.py` (`force=`) |
| F6 | Textos por provedor também na saúde da cobrança e no sinal dispensado da agenda | `accounts.charge_health_view`, `api/hub/calendar.py` |
| F7 | Filtro no logger `uvicorn.access` apaga a query string de caminhos `/oauth/` (o `code` do callback não vai para o access log) | `core/logging.py` (`OAuthAccessLogQueryFilter`, `install_access_log_oauth_filter`) |
| F8 | `connect_blocker` exige `MERCADOPAGO_WEBHOOK_SECRET` no modo `app_secret` (inclusive no fallback de valor desconhecido) → `mercadopago_not_configured` | `mp_gate.py` |
| F9 | Sem fallback de `ImportError` no refresher padrão: um módulo quebrado é erro alto, nunca token morto silencioso | `mercadopago_provider._default_refresher` |
| F10 | Cancelamento 2xx ambíguo é confirmado por `get_charge` (EXPIRED/404 → sucesso; PAID/REFUNDED → `charge_already_paid`; aberta → `cancel_failed` retentável); 2xx "refunded" nunca é sucesso | `mercadopago_provider.cancel_charge` |
| F11 | Comentário de por que `MERCADOPAGO_USER_ID_CHECK=False` (G4 não provado; um descompasso derrubaria toda notificação real); alerta crítico na partida da API `mercadopago_test_environment_in_production` (produção + conexão ligada + ambiente efetivo `test`) | `config.py`, `mp_gate.test_environment_in_production`, `main.warn_on_risky_payment_settings` (no `lifespan`) |

**Mudança de contrato para a tela:** `connect` e `complete` ganharam `409 {"detail":{"code":"open_charges"}}` (mesmo
código do `DELETE`); no `complete` a autorização já foi gasta e a clínica precisa começar de novo. Dois logs novos de
operação: `mercadopago_test_environment_in_production` (crítico, na partida) e `mp_platform_credentials_rejected`
(crítico, na renovação). Desfecho novo do processador: `ignored_not_confirmed_at_provider`. Regra nova do portão: o
segredo do webhook é obrigatório no modo `app_secret`.

**Fora do escopo da onda (minors da re-revisão, podem esperar):**
- Um corpo EXPIRED não autenticado sobre uma consulta JÁ cancelada com sinal pago ainda pode abrir o item
  `PAID_THEN_CANCELLED` (a decisão lê só o nosso estado — depósito pago + consulta cancelada —, nunca o status do corpo).
- O filtro do access log supõe que o callback chega ao uvicorn como `/oauth/...` (um prefixo de proxy mudaria isso).
- `has_open_charges` ignora cobranças de diferença (nenhuma pode nascer hoje: ver "Lacunas").
- F1 supõe que o Mercado Pago SEMPRE manda o `data.id` na query da notificação — **NÃO PROVADO** (G3).

## Resumo em linguagem simples

**O que ficou pronto.** O sistema já sabe cobrar o sinal por Pix também pelo Mercado Pago: a clínica conecta a conta
dela com um clique (sem copiar senha nem chave), o paciente recebe o Pix, e o pagamento é confirmado direto com o Mercado
Pago antes de valer. Tudo foi testado com simulações e nada mudou para quem usa o Asaas hoje. Uma revisão final
reforçou as proteções: avisos falsos de "venceu" ou "devolvido" são conferidos com o Mercado Pago antes de valer, e
a clínica não consegue trocar de conta enquanto houver Pix em aberto.

**O que não foi provado.** Nada foi testado com o Mercado Pago de verdade, porque ainda não existe uma conta de teste.
O ponto mais importante — o Mercado Pago aceitar cobrar em nome da clínica pela nossa aplicação — continua sem prova; se
ele recusar, será preciso outro caminho. Por isso a opção está desligada e não entra no primeiro lançamento. Devolver
um sinal continua fora do sistema: a clínica faz isso no painel do Mercado Pago, e para isso precisa ter saldo lá.

**O que depende do dono.** Criar a conta de teste de vendedor no Mercado Pago, rodar a prova (há um roteiro pronto),
cadastrar a aplicação e as configurações no servidor, autorizar a publicação e só então ligar a opção. A tela para a
clínica conectar e a escolha automática entre Asaas e Mercado Pago por valor são as próximas etapas, em outras sessões.
