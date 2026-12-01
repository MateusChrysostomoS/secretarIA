# Portal: junção da visita na conta — fila durável, adoção e "nada desviado antes do commit" — TASK-107 (S1)

## Estado

LOCAL, branch `task/TASK-107-juncao-visita` (worktree `C:/TECH/BRAIN-worktrees/TASK-107/secretarIA`), base `8753eb5`
(= `integracao/103-104`). Sem push, sem deploy. **Com migração aditiva `d3a7e1c5b9f2`** (sobre `b7e2d4f6a8c1`).
Etapa **S1** (núcleo). A etapa **S2** (modo forçado completo + proteções H01/H02/H03/M01/M03) vem depois.
Registro: `C:/TECH/BRAIN/tasks/TASK-107/` (brief `briefs/S1-secretaria-fila-adocao.md`, relatório
`results/implementer-secretaria-S1.md`).

**Ordem de deploy:** migração da secretarIA → secretarIA API + worker (juntos) → brain-api → Portal. O código novo
não depende do brain-api/Portal novos no caminho normal: um brain-api antigo nunca manda `browser_completed` nem
pergunta `merge-state`; o `merge` antigo continua funcionando (a linha é criada e a junção roda).

## O que mudou no produto (decisão do dono, 2026-12-01)

A junção é pedida **já na verificação do código** e de novo no `/pending/complete` (com `browser_completed: true`).
O Portal **não troca para a conta** enquanto a junção não terminou: pergunta o estado a cada 4 s
(`merge-state`) e fica na visita enquanto a resposta for `waiting`.

* **Regra A — adoção.** A conta não tem ficha nesta clínica (ou só uma ficha VAZIA): a ficha da visita vira a ficha
  da conta. Muda só `patients.external_id` (V → A). Nada se move: consulta, sinal, reserva, mensagens, passo da
  conversa e as chaves Redis do pagador são amarradas por UUID e continuam as mesmas. Sem saudação nem menu.
* **Regra B.** A conta tem ficha com conteúdo: a visita só é juntada quando está QUIETA; a junção em si é a levada da
  TASK-103 (`visit_merge.discard_visit`), sem mudança.
* **Nada é desviado antes do commit.** Nenhuma mensagem da visita vai para a conta antes de a junção estar
  commitada.

## Estado durável — `portal_visit_merges` (`models/portal_visit_merge.py`)

Uma linha por `(clínica, visita)`; é a FONTE DA VERDADE de "V foi juntada em A". `state` = `waiting` | `merged`
(`merging` nunca é gravado: é só o que a rota responde). `outcome` = `adopted` | `carried` | `discarded` | `absent`.
`wait_reason` = último motivo de espera (códigos abaixo; numa linha `merged`, `after_pending` = o passo pós-commit —
abertura/menu na conta — ainda está por fazer). `browser_completed_at`, `unreadable_since`, `failed_attempts`,
`next_attempt_at` (recuo após falha), `requested_at`, `updated_at`, `merged_at`. Única `(tenant_id,
visit_external_id)`; índice `(state, next_attempt_at)`. Sem nome, e-mail nem telefone. Entra na limpeza de pacientes
da clínica (`services/tenant_patient_cleanup.py`).

## Rotas internas (`api/internal.py`)

* `POST /internal/brain-message/visits/merge` — corpo aceita `browser_completed: bool = False`. Upsert da linha
  (`visit_merge_queue.ensure_request`: nunca rebaixa `merged`; carimba `browser_completed_at` uma vez; linha ainda
  `waiting` com outra conta segue a nova), enfileira o job (sempre, sem trava), 202 `{"status": "queued"}`.
* `POST /internal/brain-message/visits/merge-state` — corpo `{tenant_id, visit_external_id, into_external_id}`;
  200 `{"state": "none"|"waiting"|"merging"|"merged"}` (`visit_merge_queue.answer_merge_state`): upsert; `merged`;
  ficha da visita ausente → grava `merged/absent`; visita que nunca aceitou a LGPD → `none`; bloqueios →
  `waiting`; quieta → `merging` + empurrão na fila (trava Redis de 5 s para não duplicar em rajada; se a trava não
  puder ser lida/gravada, enfileira mesmo assim); com `failed_attempts >= 3` responde `waiting` (nunca "carregando").
  Só leituras indexadas + uma leitura Redis, sem lock, sem log de identificador.

## "A visita está quieta?" — `visit_merge_queue.visit_merge_blockers` (função única)

Worker (segundos): `busy` (marca "visita ocupada"), `busy_unknown` (marca ilegível: **espera**, ao contrário da
TASK-104; teto `UNREADABLE_CEILING_SECONDS` = 330 s contados de `unreadable_since`, e loga), `paid_unconfirmed` (sinal
`PAID` com `fulfillment_status` `none`/`promoting`, ou `confirmed` sem `paid_notice_sent_at`),
`adjustment_restoring`.
Paciente (só Regra B): `flow` (passo de fluxo fora de IDLE/MENU/LLM e dos estados de identidade, dentro de
`reactivation_gap_minutes`), `human`, `deposit_open`, `hold_payment` (reserva de fase `payment`; a de fase `code` não
bloqueia), `adjustment_pending`.
Forçado (`browser_completed_at` preenchido ou `requested_at` > 24 h = `FORCED_AFTER`): os de paciente são ignorados;
os de worker valem até `FORCED_WORKER_CEILING_SECONDS` (330 s) contados desse instante. Constantes nomeadas em
`services/visit_merge_queue.py` e `services/visit_activity.py`.

## O job (`workers/portal/merge.py::merge_brain_message_visit`) e a varredura

1. lê/faz upsert da linha; `merged` = fim (exceto `after_pending`); respeita `next_attempt_at`;
2. olhada barata sem lock; bloqueado → grava `wait_reason` e termina. Só `busy`/`busy_unknown` usam `Retry(defer=3)`,
   até `MERGE_BUSY_RETRIES`; o resto é da varredura e do empurrão da rota (`MERGE_MAX_TRIES` = 6);
3. aperto de mão: grava a marca curta "junção começando" (`visit_merge_starting`, 60 s), relê "ocupada"; ocupada/
   ilegível → remove a marca e espera;
4. UMA transação: trava a linha (`FOR UPDATE SKIP LOCKED` — única serialização), reavalia os bloqueios de banco sob o
   lock, adota/leva/descarta E grava a linha `merged`. Só depois do commit grava a marca `visit_merged V→A` (cache) e
   remove a marca curta. Exceção: rollback, `failed_attempts += 1`, `next_attempt_at` (15 s, 60 s, 5 min, depois
   15 min), log `error` só com o tipo da exceção; a linha continua `waiting`, nada é desviado;
5. depois de descartar/levar (não adoção): abertura/menu na conta como antes, com retentativa própria
   (`after_pending`).

Varredura `sweep_portal_visit_merges` (cron a cada 15 s no `arq_worker`): empurra as linhas `waiting` cujo recuo
passou, as menos recentemente avaliadas primeiro (lote 20), e termina o `after_pending` de linhas `merged`.

## Trabalho da visita (inbound/open/enter)

Marcam "ocupada" e, se a marca "junção começando" existe, soltam a própria marca e fazem `Retry(defer=2)` antes de
gravar qualquer coisa (`VISIT_JOB_MAX_TRIES` = 40 tentativas). Onde hoje CRIAM a ficha da visita
(`_persist_brain_message_inbound`, `_open_brain_message_conversation`) consultam a linha: V `merged` em A → a entrada é
mensagem da conta A / open e enter não fazem nada. Falha de chave estrangeira no meio da gravação → `Retry`
(`VisitRecordGone`), não "duplicada". A marca Redis `visit_merged` é só atalho.

## Marca "ocupada" (H04)

`run_post_booking_hooks` renova a marca `hooks:<consulta>` ao COMEÇAR (o tempo de fila não conta; TTL = timeout do
job). A promoção por pagamento (`fulfillment._enqueue_hooks`) passa o identificador do Portal quando o paciente é do
Portal.

## O que ficou para a S2

Modo forçado completo (S1 usa a levada da TASK-103), H01/H02/H03/M01/M03. Há um teste `xfail` estrito
(`tests/test_visit_merge_queue.py::test_an_attachment_for_a_visit_joined_by_rule_b_is_not_handed_over_with_a_foreign_prefix`)
apontando para o M01: anexo que chega para visita juntada pela Regra B. Na adoção o anexo funciona (o prefixo é o
UUID do paciente, que não muda).

## Testes

`tests/test_visit_merge_queue.py` (estado, rotas, adoção, Regra B, forçado, nada desviado, varredura, H04, migração),
`tests/test_visit_merge_continuation.py` (continuação real: toque no Pix, CPF, promoção real + junção quieta),
`tests/test_visit_merge_queue_postgres.py` (opt-in `PAYMENTS_TEST_PG_URL`: UPDATE de `external_id` × INSERT
concorrente; duas execuções → uma junção). Ajustados: `test_visit_merge*.py`, `test_visit_busy_merge.py` (o protocolo
mudou; ver o relatório), `test_before_fulfillment.py`/`test_before_postgres_concurrency.py` (dublê do enfileirador
aceita `portal_ref`), `test_migrations_chain.py`, `test_build_identity.py` (cron novo).
