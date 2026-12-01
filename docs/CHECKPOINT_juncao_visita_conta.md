# Portal: junção da visita na conta — fila durável, adoção e "nada desviado antes do commit" — TASK-107 (S1)

## Estado

LOCAL, branch `task/TASK-107-juncao-visita` (worktree `C:/TECH/BRAIN-worktrees/TASK-107/secretarIA`), base `8753eb5`
(= `integracao/103-104`). Sem push, sem deploy. **Com migração aditiva `d3a7e1c5b9f2`** (sobre `b7e2d4f6a8c1`).
Etapa **S1** (núcleo), etapa **S2** (modo forçado completo + proteções H01/H02/H03/H04/M01/M03/L01) e etapa **S3**
(correções da revisão independente da S1: H1, M1-M5, L1-L4, L6). **A migração `d3a7e1c5b9f2` é uma só** (nunca foi
aplicada em ambiente real): as colunas `after_state`/`after_claimed_at` da S3 entraram nela.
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
`wait_reason` = último motivo de espera (códigos abaixo; só vale em linha `waiting`). `after_state` (`NULL` |
`pending` | `done`) e `after_claimed_at` = o passo pós-commit (abertura/menu na conta) de uma linha `merged`, com
reivindicação própria (S3, M3). `browser_completed_at`, `unreadable_since`, `failed_attempts`,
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

1. lê/faz upsert da linha; `merged` = fim (exceto o passo pós-commit `pending`, que é reivindicado); respeita o recuo
   (`queue.due`: só uma linha que FALHOU espera `next_attempt_at`);
2. olhada barata sem lock; bloqueado → grava `wait_reason` e termina. Só `busy`/`busy_unknown` usam `Retry(defer=3)`,
   até `MERGE_BUSY_RETRIES`; o resto é da varredura e do empurrão da rota (`MERGE_MAX_TRIES` = 6);
3. aperto de mão: grava a marca curta "junção começando" (60 s; um membro POR JOB, com o token do próprio job — cada
   job remove só o seu, S3 M1), relê "ocupada"; ocupada/ilegível → espera;
4. UMA transação, numa SESSÃO NOVA aberta depois da pré-checagem (S3 H1: nada do que a pré-checagem leu é reaproveitado):
   trava a linha (`FOR UPDATE SKIP LOCKED` — única serialização), RELÊ a linha, a ficha de V, as de A e as conversas e
   decide tudo (ainda `waiting`? qual regra? bloqueios? passo a levar? fatos a copiar?) com esses valores; linha já
   `merged` = sai sem tocar em nada. Adota/leva/descarta E grava a linha `merged`. Só depois do commit grava a marca
   `visit_merged V→A` (cache) e remove a marca curta;
5. QUALQUER exceção do job (pré-checagem e aperto de mão inclusos, S3 M2): `failed_attempts += 1`, `next_attempt_at` (15 s,
   60 s, 5 min, depois 15 min), log `error` só com o tipo da exceção; a linha continua `waiting`, nada é desviado.
   Deadlock/serialização do Postgres (`40P01`/`40001`) = `Retry` curto (3 s, até 5 seguidos) SEM somar (S3 M4). Um pedido
   novo do navegador (`browser_completed`) ou troca de conta zera `next_attempt_at` (a tentativa é imediata);
6. depois de descartar/levar (não adoção): abertura/menu na conta como antes. É um estado PRÓPRIO da linha: quem vai
   executar REIVINDICA (`claim_after`, UPDATE condicional, reivindicação some em 120 s); só o que reivindicou e enviou (ou
   viu que já estava enviado) grava `done` (`finish_after`); falha solta a reivindicação (`release_after`) e o passo
   continua `pending` (Retry curto, depois a varredura). Uma execução que não reivindicou não grava nada (S3 M3).

Varredura `sweep_portal_visit_merges` (cron a cada 15 s no `arq_worker`): empurra as linhas `waiting` cujo recuo
passou, as menos recentemente avaliadas primeiro (lote 20), e termina o passo `pending` de linhas `merged`. O ritmo da
varredura (S3 L6) é o `next_attempt_at` que o job grava ao estacionar: espera do paciente (`flow`, `human`,
`deposit_open`, `hold_payment`, `adjustment_pending`) = 60 s; `awaiting_browser` = 1 h; espera de worker = todo tick. O
recuo NUNCA segura um empurrão (rota `merge-state`, pedido do navegador): só linha com falha real espera.

## Trabalho da visita (inbound/open/enter)

Marcam "ocupada" e, se a marca "junção começando" existe, soltam a própria marca e fazem `Retry(defer=2)` antes de
gravar qualquer coisa (`VISIT_JOB_MAX_TRIES` = 40 tentativas). Onde hoje CRIAM a ficha da visita
(`_persist_brain_message_inbound`, `_open_brain_message_conversation`) consultam a linha: V `merged` em A → a entrada é
mensagem da conta A / open e enter não fazem nada. Falha de chave estrangeira no meio da gravação → `Retry`
(`VisitRecordGone`), não "duplicada". A marca Redis `visit_merged` é só atalho.

## Marca "ocupada" (H04)

`run_post_booking_hooks` renova a marca `hooks:<consulta>` ao COMEÇAR (o tempo de fila não conta; TTL = timeout do
job). A marca posta no ENFILEIRAMENTO dura 900 s (`QUEUED_BUSY_TTL_SECONDS`, S3 L4): fila de até 15 min não a deixa
vencer antes de o job começar. A promoção por pagamento (`fulfillment._enqueue_hooks`) passa o identificador do Portal quando o paciente é do
Portal.

## Modo forçado e proteções (S2)

O modo forçado (`browser_completed_at` preenchido, ou `requested_at` > 24 h) junta uma visita que tem
pagamento/pergunta em andamento. Os bloqueios de paciente são ignorados; a levada
(`visit_merge._carry_into_account`) agora leva o fluxo em andamento inteiro. Nada abaixo muda a Regra A
(adoção): lá nada se move.

* **H01 - a pergunta e a escolha guardada vão junto** (`visit_merge.flow_in_flight`, `CARRY_TRIGGER_STATES`,
  `_carry_holds`). Uma visita sem consulta e sem sinal é "levável" quando a conversa está em
  `AWAITING_PAYER_DATA` ou `SERVICE_CATALOG` (qualquer passo: confirmação, "escolher outro horário" depois de
  Pix vencido, seletor de dia/horário aberto depois de "horário tomado") ou quando tem reserva viva (fase
  `code` ou `payment`). `AWAITING_DEPOSIT` não dispara sozinho: o Pix em espera é levado pela cobrança viva; uma
  espera cuja única cobrança morreu (vencida, não paga) continua sendo só "a cobrança vai, nada mais". Vai junto:
  o passo completo (todos os `flow_*`), as reservas vivas (conversa e ficha da conta; nunca duas reservas vivas
  na conversa da conta - se ela já tem a sua, a solta da visita não vai, a de um Pix sempre vai) e as mensagens
  de saída do robô: a partir da consulta/sinal (como na TASK-103), senão a partir da reserva viva mais antiga,
  senão SÓ a última mensagem de saída do robô. Filtros da TASK-103 mantidos. Com o fluxo levado não se empilha
  abertura/menu por cima (`VisitDiscard.carried_in_flight`).
* **H02 - o lembrete "esta resposta é da consulta X" vai junto** (`payer_data.ConversationKeyMove`,
  `merge._transaction`). As chaves `payer_pending:*` e `payer_data:document|email:*` da conversa da visita são
  COPIADAS para a da conta antes do commit (TTL restante preservado); depois do commit apaga-se as antigas
  (`finish`); se o commit falhar, apagam-se as novas (`undo`). Só quando o passo é herdado. Redis que não copia
  (`PayerKeyMoveFailed`) = falha real da tentativa: `failed_attempts`, recuo, nada é movido nem apagado.
* **H03 - a conta herda a etapa do pagamento mesmo "em uso"** (`visit_merge._inherit_step`,
  `account_in_payment_flow`, `payment_blockers`). Um passo de `IN_FLIGHT_STATES` (`AWAITING_DEPOSIT`,
  `AWAITING_PAYER_DATA`, `SERVICE_CATALOG`) é herdado mesmo que a conversa da conta pareça em uso (a abertura
  depois da troca de tela é o que a faz parecer); NÃO é herdado (as linhas vão, o passo não, log
  `brain_message_merge_step_not_inherited` com `reason`) se a conta está em `HUMAN_ACTIVE` ou já está em
  pagamento vivo dela (passo vivo dentro da janela de reativação, Pix aberto, reserva de pagamento, ajuste
  pendente - o mesmo critério dos bloqueios da visita, avaliado ANTES de mover as linhas da visita). Fora do
  fluxo de pagamento vale a regra antiga de "em uso". (Desvio do brief: o conjunto de passos é o do H01, inclusive
  `SERVICE_CATALOG` em qualquer passo, para o seletor de horário também funcionar numa conta "em uso".)
* **H04 - o trabalho que pede o sinal não desiste quando a ficha mudou** (`plugins/pix_deposit.py::_post_booking`,
  `_current_patient`). Relê a consulta pelo id e segue com a ficha ATUAL dela (a da conta); só sai com
  `pix_deposit_post_booking_row_missing` se a consulta em si não existe. Os outros hooks que escrevem na conversa
  (`plugins/pending_identity.py`) já saem em silêncio com ficha/conversa ausente, e a visita juntada responde
  `NOT_PENDING` ao pedido do código: nada a reler lá.
* **M01 - anexo não herda a chave da visita** (`workers/portal/inbound.py::_rescope_attachment`,
  `media_storage.copy_object`). Uma mensagem com anexo redirecionada para a conta (marca ou linha da fila) tem o
  objeto copiado para o prefixo da ficha da conta e o original apagado depois do commit. O worker NÃO tem
  credenciais do armazenamento por desenho: sem poder copiar, a mensagem é gravada SEM o arquivo
  (`attachment_lost`) e o paciente recebe `ATTACHMENT_RESEND_MESSAGE` pedindo para reenviar - na prática, em
  produção, este é o caminho. A limpeza da clínica não devolve `attachment_scope_invalid`.
* **M03 - o aviso de pagamento não se perde entre duas execuções** (`fulfillment._tell_patient`,
  `fulfillment.resend_unsent_confirmation`, `payments/jobs.py::recover_paid_notices`). O envio relê o sinal antes
  de enviar e usa o paciente/conversa ATUAIS; se falhar e o sinal agora nomeia outra conversa, tenta UMA vez ali
  antes de devolver a reivindicação. A recuperação passou a ver sinal `before` pago, `confirmed`, sem aviso, de
  paciente do Portal (antes só `after`) e reenvia a confirmação na conversa atual. Evidência de que faltava: a
  consulta do recuperador era restrita a `deposit_timing = after`, e a promoção `before` só reenvia enquanto o
  sinal não está `confirmed`.
* **L01** (`visit_merge._IDENTITY_NOTICES`): `EMAIL_REQUEST_MESSAGE` e as outras perguntas de identidade em texto
  simples (`EMAIL_INVALID_MESSAGE`, `EMAIL_CLAIM_RETRY_MESSAGE`, `EMAIL_PAUSED_MESSAGE`, `CODE_NOTICE_MESSAGE`)
  não vão para a conta.

## Correções da revisão independente da S1 (S3)

* **H1** — a transação da junção abre sessão nova depois da pré-checagem e decide só com o que lê depois do lock (vale
  também para a levada forçada: passo, reservas, mensagens e chaves do pagador). Testes: `test_visit_merge_review_fixes.py`
  (`test_h1_*`) + versão Postgres (`test_a_second_job_whose_precheck_preceded_the_first_commit_changes_nothing`).
* **M1** marca "junção começando" com dono; **M2** toda exceção do job conta; **M3** `after_state`/`after_claimed_at`;
  **M4** pedido do navegador zera o recuo, deadlock = retry curto; **M5** adoção de visita parada em passo de identidade
  volta a `IDLE`; **L1** a rota `merge-state` só escreve UPDATE condicional (`WHERE state='waiting'`) e só quando o valor
  muda; **L2** `merged/absent` só se a visita não está ocupada; **L3** ficha com mensagem de saída de humano ou
  `reminder_opt_out` não é vazia; **L4** marca do job de avisos na fila dura 900 s; **L6** ritmo da varredura por tipo de espera.
* **Aceitos sem mudança:** **L3 (parte)** — trabalho em voo do lado da CONTA (aberta em outra aba) quando a ficha vazia
  dela é apagada na adoção: o job da conta falha por chave estrangeira e é reexecutado; baixa probabilidade, sem perda de
  dado do paciente. **L5** — `max_tries=40` nos três jobs da visita: o arq só reexecuta em `Retry` ou morte do worker, uma
  exceção comum não é reexecutada. **L7** — pedido de estado para OUTRA conta com a linha já `merged` responde `merged` (a
  visita não existe mais).
* **Anexo (M01) em produção:** o worker NÃO tem credenciais do armazenamento por desenho, então o caminho real é "a
  mensagem fica sem o arquivo e o paciente é pedido para reenviar"; mover o arquivo só funcionaria se o worker ganhasse as
  variáveis `ATTACHMENTS_R2_*` (decisão de infraestrutura, fora desta tarefa).
* Limpeza: `visit_activity.is_busy` removida (sem chamador); `_Done` e `Executed` unificadas; `lock_visit`/`IDENTITY_STATES`
  públicos em `visit_merge`.

## O que NÃO foi feito / ficou diferente

Ver o relatório `tasks/TASK-107/results/implementer-secretaria-S2.md`. Resumo: o anexo só é movido se o worker tiver
credenciais do armazenamento (hoje: reenvio); `test_visit_merge_queue.py` tinha o `xfail`
estrito do M01, agora um teste normal.

## Testes

`tests/test_visit_merge_queue.py` (estado, rotas, adoção, Regra B, forçado, nada desviado, varredura, H04, migração),
`tests/test_visit_merge_continuation.py` (continuação real: toque no Pix, CPF, promoção real + junção quieta),
`tests/test_visit_merge_forced.py` (S2: continuações reais do modo forçado - CPF, outro horário, ponteiro do Pix "depois", botões do Pix, hook do Pix, anexo, aviso de pagamento, "Mudar e-mail", teto de 24 h),
`tests/test_visit_merge_review_fixes.py` (S3: um teste por achado da revisão),
`tests/test_visit_merge_queue_postgres.py` (opt-in `PAYMENTS_TEST_PG_URL`: UPDATE de `external_id` × INSERT
concorrente; duas execuções → uma junção). Ajustados: `test_visit_merge*.py`, `test_visit_busy_merge.py` (o protocolo
mudou; ver o relatório), `test_before_fulfillment.py`/`test_before_postgres_concurrency.py` (dublê do enfileirador
aceita `portal_ref`), `test_migrations_chain.py`, `test_build_identity.py` (cron novo).
