# CHECKPOINT — cobrança por consulta marcada pela secretária (TASK-115 Plano 3, secretarIA)

**Data:** 2026-12-09 · **Branch:** `task/TASK-115-secretaria-charges` (base `main` `3bbf787`, LOCAL, **sem push, sem
deploy**, flag **desligada** por padrão) · **Registro da tarefa:** `tasks/TASK-115/` (workspace BRAIN; SPEC §6.5, §9 e
§10) · **Par:** brain-api Plano 2 (recebe os eventos), brain-frontend Plano 4 e Stripe/lançamento Plano 5.

## 1. Estado

| o quê | situação |
|---|---|
| Código | **LOCAL**, commitado na branch `task/TASK-115-secretaria-charges`; **não enviado ao GitHub** e **não deployado** |
| Migração | `e5c1a9d7b3f8` (sobre `d3a7e1c5b9f2`) — **não aplicada em nenhum banco real** |
| Flag | `APPOINTMENT_BILLING_ENABLED` = `False` por padrão; ligar é decisão do dono (Plano 5) |
| Commits (`git log 3bbf787..HEAD`) | `688fd07` tabela + estado + settings · `0eedbfd` escrita do livro-razão · `ec92f99` IA e fluxo · `ade7287` portão do código e promoção do Pix · `e3e9562` "Manter"/"Marcar outra" · `3748b79` decisão, reivindicação e entrega · `25167b0` cron |

Suíte nova (11 arquivos de teste: `tests/test_migration_appointment_charges.py`,
`tests/test_appointment_billing_settings.py`, `tests/test_appointment_charges_ledger.py`,
`tests/test_appointment_charges_bot_paths.py`, `tests/test_appointment_charges_promotions.py`,
`tests/test_appointment_charges_keep_replace.py`, `tests/test_appointment_charges_writers.py`,
`tests/test_usage_delivery.py`, `tests/test_appointment_charges_decide.py`,
`tests/test_appointment_charges_claim.py` e `tests/test_appointment_billing_cron.py`) com 118 testes, todos verdes na
branch. A suíte completa foi rodada à parte pelo controlador; este checkpoint não a repete.

## 2. O que entrou

Cada consulta **marcada pela secretária** ganha uma linha no livro-razão `appointment_charges`. Um cron do worker lê as
linhas pendentes e relata cada uma ao brain-api (um evento de uso por consulta). O dinheiro em si é da Stripe/brain-api;
aqui só se decide **o que** relatar, **quando** e **sem repetir**.

| peça | onde |
|---|---|
| Tabelas `appointment_charges` e `appointment_billing_state` | `models/appointment_charge.py`; migração `migrations/versions/e5c1a9d7b3f8_appointment_charges.py` (só cria, nada existente é tocado) |
| Escrita (nunca faz commit; roda na transação de quem chama) | `services/appointment_charges.py::record_pending_charge`, `::move_pending_charge`, `::void_pending_charge` |
| Leitura: decidir, reivindicar, concluir | `services/appointment_charges.py::decide`, `::claim_due_charges`, `::finish_delivery`, `::backoff`, `::billing_window_start` |
| Entrega HTTP (cliente novo, classifica o resultado) | `services/usage_events.py::deliver_usage_event` e `UsageDelivery` (o `emit_usage_event` antigo segue como estava) |
| Cron | `workers/appointment_billing_cron.py::report_appointment_charges`, registrado em `workers/arq_worker.py` (`WorkerSettings.cron_jobs`) |
| Configuração | `config.py::Settings.APPOINTMENT_BILLING_ENABLED`, `::APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS`, `::appointment_billing_excluded_tenants` |

## 3. Quem escreve a linha (quatro caminhos, e só eles)

Todos gravam **na mesma transação** da consulta (se a gravação da linha falha, a consulta também volta atrás) e usam
`record_pending_charge`, que é no-op quando a consulta já tem linha (`appointment_id` é UNIQUE): turno repetido ou
promoção repetida nunca cobram duas vezes.

| `source` | caminho | âncora |
|---|---|---|
| `agent` | ferramenta de agendamento da IA | `ai/tools.py::_persist_appointment` |
| `flow` | fluxo determinístico do bot (marcação) | `workers/shared/flow_runner.py::_apply_flow_result` |
| `code_gate` | consulta do Portal nascida depois do código; o mesmo rótulo cobre a promoção da reserva que `workers/shared/deposit_fallback.py` aciona quando o Pix não pôde ser iniciado/entregue (sem efeito em dinheiro) | `workers/shared/booking_hold.py::_promote_booking_hold` |
| `pix_before` | promoção do pagamento Pix antes da consulta | `services/booking_promotion.py::promote` (só quem venceu a reivindicação chega ao ponto da gravação; `created=False` não grava) |

**Caminhos da equipe (hub, edição, bloqueios) nunca gravam linha.** Os dois casos de equipe que mexem em linha existente:

- **"Manter"** (`services/release_keep.py::accept_keep`): **move** a linha pendente da consulta liberada para a nova
  (`move_pending_charge`). Só move; se a liberada foi criada pela equipe e não tem linha, nada é criado.
- **"Marcar outra"** (`services/appointment_replacement.py::cancel_replaced_appointment`): **anula** a linha da antiga com
  motivo `replaced` (`void_pending_charge`); a nova marcação tem a sua própria linha.
- **Remarcar** a mesma consulta: a linha **fica** (é a mesma consulta). Se ainda não houve tentativa, a data relatada é a
  nova; depois da primeira tentativa a data é a congelada (§4).

`move_pending_charge` e `void_pending_charge` só agem em linha `pending` **com `event_id` ainda vazio**: depois da primeira
tentativa o brain-api pode já ter o evento, então a linha deixa de ser nossa para mudar.

## 4. O livro-razão

Tabela `appointment_charges` (uma linha por consulta):

- `appointment_id` UNIQUE e `ON DELETE SET NULL`: apagar a consulta não apaga o fato de que houve cobrança (várias
  linhas com NULL convivem). `tenant_id` com `ON DELETE CASCADE`.
- `source` ∈ `agent | flow | code_gate | pix_before`; `status` ∈ `pending | sent | void` (checks no banco).
- `event_id` (`appt:<id da consulta>`) e `occurred_at` (início da consulta, UTC) são **congelados na primeira tentativa** e
  nunca recalculados: toda repetição manda o mesmo par, mesmo que a consulta seja remarcada depois.
- `attempts`, `next_attempt_at`, `claim_token` + `claimed_until` (reivindicação), `last_error` (código curto, nunca corpo
  de resposta), `sent_at`, `voided_at`, `void_reason`.
- Índice parcial `ix_appointment_charges_pending` (`WHERE status = 'pending'`).

Transição: `pending -> sent | void` (não há volta).

### Motivos de `void_reason`

| motivo | quando |
|---|---|
| `cancelled` | consulta cancelada na hora do relato (e ainda sem tentativa) |
| `replaced` | "Marcar outra": a antiga foi substituída (anulada na hora, na transação que cria a nova) |
| `block` | a "consulta" é um bloqueio de agenda |
| `deleted` | a consulta foi apagada antes da primeira tentativa |
| `excluded_tenant` | clínica da lista de exclusão (QA) |
| `billing_disabled` | o início da consulta é anterior a `enabled_since` (passou com a cobrança desligada) |
| `expired` | a data efetiva do relato tem mais de 35 dias (fora da janela da Stripe); também grava `last_error = expired` e loga em nível erro |

`appointment_billing_state` é uma tabela de **uma linha** (`id = 1`, semeada pela migração com `enabled_since = NULL`).

## 5. Como o cron decide (`decide`, primeira regra que casar)

1. `event_id` já congelado (houve tentativa; o brain-api pode ter o evento) -> **relata** de novo.
2. Consulta apagada -> void `deleted`.
3. Sem início, ou início no futuro -> **espera** (`wait`; a linha nem entra na fila do lote).
4. Clínica excluída -> void `excluded_tenant`.
5. Bloqueio -> void `block`.
6. Cancelada -> void `cancelled`.
7. Início anterior a `enabled_since` -> void `billing_disabled`.
8. Qualquer outra (agendada, confirmada, remarcada, compareceu, faltou) -> **relata**. Isso inclui consulta cujo
   `patient_id` virou NULL por apagamento LGPD: paciente ausente nunca é tratado como bloqueio.

Onde o resultado seria "relata" (regras 1 e 8), uma data efetiva com mais de 35 dias vira void `expired`. Consequência
para a revisão: cancelada **antes** da primeira tentativa = anulada; cancelada **depois** = ainda é relatada (o evento
pode já existir no brain-api).

### Janela `appointment_billing_state.enabled_since`

`billing_window_start` roda a cada tick. Ligada: o primeiro tick ligado grava `enabled_since = agora` (UPDATE
condicional, dois workers não a movem). Desligada: volta a NULL. Assim, **consulta cujo início passou com a flag
desligada nunca é relatada** (vira `billing_disabled`), e desligar e religar abre uma janela nova. Linhas continuam sendo
gravadas com a flag desligada.

### Reivindicação (lease) e entrega

- `claim_due_charges`, **uma transação curta**: decide cada linha vencida, anula as que não devem ser cobradas, congela
  `event_id`/`occurred_at` (só na primeira vez), grava `claim_token` novo e `claimed_until = agora + 10 min`
  (`CLAIM_LEASE`). Até 200 linhas por tick (`limit`). Consulta com `FOR UPDATE OF appointment_charges SKIP LOCKED`.
- A chamada HTTP acontece **sem nenhuma sessão aberta** (`deliver_usage_event`); depois `finish_delivery` roda uma
  segunda transação curta, cada escrita guardada por `id AND claim_token AND status = 'pending'`: quem perdeu a
  reivindicação (lease vencida e retomada por outro tick) não altera nada (`lost`).
- Qualquer 2xx -> `sent`. O brain-api de hoje responde `event_id` repetido com **200 `recorded=false`**, que também conta
  como enviado (qualquer 2xx é sucesso). **HTTP 409** (o brain-api já tem esse `event_id`) é tratado de forma defensiva,
  conforme a SPEC §9 -> `sent` com `last_error = http_409`.
- Qualquer outra falha (rede, timeout, 4xx, 5xx, não configurado) -> `attempts += 1`, `last_error` (`network`,
  `unconfigured` ou `http_<status>`), `next_attempt_at = agora + backoff(attempts)` e a reivindicação é solta.
- **Backoff** (`backoff`): `min(5 min * 2^(tentativas-1), 6 h)`, ou seja 5, 10, 20, 40, 80, 160, 320 min e depois 6 h.
  A partir da 10ª tentativa a repetição é logada em nível erro (alguém deve olhar).
- Linha corrompida (evento sem data) é separada como `unreportable` e logada em erro; não derruba o tick.

### Cron

`report_appointment_charges` roda nos minutos **9, 19, 29, 39, 49 e 59** de cada hora (um `set`, porque o arq rejeita
`frozenset`). **Orçamento por tick: 240 s** (`REPORT_BUDGET`; o timeout padrão do arq é 300 s): passado o orçamento, o
tick para de **iniciar** entregas e devolve o restante em `deferred`. Linhas reivindicadas e não iniciadas ficam como
estão; a lease vence e um tick posterior as retoma com o mesmo par congelado. O retorno do tick é
`{claimed, sent, retry, lost, deferred}`. Falha numa linha é logada (só o tipo da exceção) e não para o lote; falha ao
reivindicar devolve zeros e o próximo tick tenta de novo. Com a flag desligada o tick só mantém a janela e não reivindica
nada.

## 6. Configuração (só nomes; nunca valores)

| variável | efeito |
|---|---|
| `APPOINTMENT_BILLING_ENABLED` | liga/desliga o relato. Padrão desligado |
| `APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS` | clínicas de QA que nunca são cobradas (a secretarIA não tem marca de clínica de teste; o `Tenant.is_test` do brain-api não é visível aqui). Aceita **lista JSON** (`["<uuid>","<uuid>"]`, valor começando com `[`) ou **separado por vírgula**; espaços e aspas em volta são ignorados |
| `BRAIN_API_BASE_URL`, `INTERNAL_API_KEY` | já existentes; usados na entrega. Sem eles a entrega falha como `unconfigured` e a linha segue pendente com backoff |

**Valor malformado na lista de exclusão** (JSON inválido, JSON válido que não seja uma lista, por exemplo um objeto, ou
qualquer item que não seja UUID): `appointment_billing_excluded_tenants`
devolve `None` e o tick **não relata nem anula nada** (falha fechada: nunca cobrar uma clínica de QA por engano); a janela
`enabled_since` continua acompanhando a flag real. Lista vazia é válida (nenhuma exclusão).

## 7. Contrato com o brain-api

`POST {BRAIN_API_BASE_URL}/internal/usage-events`, cabeçalho `X-Internal-Api-Key`, corpo exato:

```json
{
  "tenant_id": "<uuid da clínica>",
  "feature": "booked_appointments",
  "amount": 1,
  "event_id": "appt:<id da consulta>",
  "occurred_at": "<ISO-8601 UTC do início da consulta>"
}
```

`amount` é sempre `1`. Sucesso = qualquer 2xx; o corpo da resposta nunca é lido nem logado. Depende do brain-api Plano 2
já ter `booked_appointments` e `occurred_at` (antes disso ele responde 422: a linha fica pendente, com backoff, mandando
sempre o mesmo par).

## 8. Ordem de deploy e reversão

1. **brain-api (Plano 2) primeiro.**
2. `alembic upgrade head` **à mão** (revisão `e5c1a9d7b3f8`, sobre `d3a7e1c5b9f2`). Só cria tabelas; o código anterior
   (API ou worker, o que subir primeiro) as ignora. **ATENÇÃO: o código novo (API ou worker) NUNCA pode rodar antes de
   essa migração estar aplicada**, porque os caminhos do bot gravam o livro-razão mesmo com a flag desligada; sem a
   tabela, toda marcação da secretária volta atrás (o caminho da IA diz à paciente que está marcado sem linha no banco;
   fluxo, portão do código e Pix falham). Depois do deploy, conferir o `alembic_head` que o worker loga na subida.
3. `secretaria_api` + `secretaria-worker` **juntos** (a gravação das linhas é do worker, e o `release_keep` roda na API).
4. **Flag ligada por último** (Plano 5), por decisão do dono. Definir `APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS` com as
   clínicas de QA **antes** de ligar.

Reversão: a alavanca mais rápida é **desligar `APPOINTMENT_BILLING_ENABLED`** (o cron para de relatar no próximo tick;
as linhas continuam sendo gravadas). Só depois, se preciso, `alembic downgrade d3a7e1c5b9f2` (apaga as duas tabelas: o
que já foi relatado fica no brain-api, mas o que estava pendente nunca seria enviado). Há uma **segunda chave do outro
lado**: o brain-api só repassa à Stripe quando o seu próprio `USAGE_METER_DELIVERY_ENABLED=true` (SPEC §9).

## 9. Pontos em aberto

- **Horário em aberto (TASK-101)**: a consulta liberada ("Liberar horário") continua viva (`scheduled`/`confirmed`) e, se
  ninguém tomar o horário, **é cobrada**. A SPEC §10 item 2 assume que sim; confirmar com o dono. Se alguém tomar, a em
  aberto é cancelada, e a linha é anulada (`cancelled`) **na hora do relato** (o tick do cron depois do início da
  consulta), não no momento da tomada.
- **Clínicas de QA**: aqui são excluídas pela lista de ambiente; o brain-api também precisa recusar clínica com
  `Tenant.is_test` (SPEC §9). Confirmar no Plano 2.

## 10. Limites conhecidos

- `SKIP LOCKED` e a concorrência real do Postgres foram verificados **só pelo SQL compilado** (a suíte roda em SQLite, que
  ignora o `FOR UPDATE`); não houve teste com dois workers num Postgres de verdade.
- Linha **adiada** (`deferred`) ou cuja conclusão falhou fica com a lease de 10 min, igual ao intervalo entre ticks (10 min):
  pode esperar **um tick a mais** para ser retomada.
- O backoff mínimo (5 min) é menor que o intervalo do cron (10 min), então na prática a repetição só ocorre no tick
  seguinte.
- Nenhum log leva nome, e-mail, telefone, chave interna ou corpo de resposta: só ids, enums, contagens, código de status e
  nome do tipo da exceção.
