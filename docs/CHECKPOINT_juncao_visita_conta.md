# Portal: junção da visita na conta — fila durável, adoção e "nada desviado antes do commit" — TASK-107 (S1)

## Estado

LOCAL, branch `task/TASK-107-juncao-visita` (worktree `C:/TECH/BRAIN-worktrees/TASK-107/secretarIA`), base `8753eb5`
(= `integracao/103-104`). Sem push, sem deploy. **Com migração aditiva `d3a7e1c5b9f2`** (sobre `b7e2d4f6a8c1`).
Etapa **S1** (núcleo), etapa **S2** (modo forçado completo + proteções H01/H02/H03/H04/M01/M03/L01) e etapa **S3**
(correções da revisão independente da S1: H1, M1-M5, L1-L4, L6) e etapa **S7** (4ª rodada: H-17, H-18, M-23; seção "Correções da 4ª rodada (S7)") e etapa **S6** (3ª rodada: H-14, H-15, M-19, M-20; seção "Correções da 3ª rodada (S6)") e etapa **S5** (2ª rodada: H-10, H-11, H-13, M-16, M-17, M-18, L-06; seção "Correções da 2ª rodada (S5)") e etapa **S4** (correções da 1ª rodada da revisão
final do Codex: H-07/H-08/H-09, M-07…M-11, M-13, M-14, L-03, L-04; ver "Correções da revisão final (S4)" abaixo).
**A migração `d3a7e1c5b9f2` é uma só** (nunca foi aplicada em ambiente real): as colunas `after_state`/
`after_claimed_at` da S3 e a tabela `portal_orphaned_media` da S4 entraram nela.
Registro: `C:/TECH/BRAIN/tasks/TASK-107/` (brief `briefs/S1-secretaria-fila-adocao.md`, relatório
`results/implementer-secretaria-S1.md`).

**Ordem de deploy:** migração da secretarIA → secretarIA API + worker (juntos) → brain-api → Portal. O código novo
não depende do brain-api/Portal novos no caminho normal: um brain-api antigo nunca pergunta `merge-state` e pede a
junção só DEPOIS do `/pending/complete`, sem a chave `browser_completed` - a secretarIA lê a ausência como "o
navegador já trocou" (S4, H-08).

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

* `POST /internal/brain-message/visits/merge` — corpo aceita `browser_completed: bool | None` com TRÊS significados
  (S4, H-08): AUSENTE = corpo legado do brain-api antigo, que só pede depois do `/pending/complete` = "o navegador já
  trocou" (carimba `browser_completed_at`); `false` explícito = pedido ANTECIPADO da verificação do código; `true` =
  o complete do brain-api novo. Upsert da linha (`visit_merge_queue.ensure_request`: nunca rebaixa `merged`; carimba
  `browser_completed_at` uma vez; linha ainda `waiting` com outra conta segue a nova) GRAVADO ANTES de tentar
  enfileirar; enfileira o job (sempre, sem trava); 202 `{"status": "queued"}` mesmo sem pool do arq ou com o pool
  recusando o job (S4, M-08): a linha fica e a varredura a executa.
* `POST /internal/brain-message/visits/merge-state` — corpo `{tenant_id, visit_external_id, into_external_id}`;
  200 `{"state": "none"|"waiting"|"merging"|"merged"}` (`visit_merge_queue.answer_merge_state`): upsert; `merged`;
  visita "simples" (seção abaixo) → `none`; ficha da visita ausente → `merging` + empurrão (ou `waiting` se uma
  tarefa da visita está escrevendo): a ROTA NUNCA publica `merged/absent`, quem decide e grava `absent` é o job, dentro
  do aperto de mão (S4, M-09); bloqueios → `waiting`; quieta → `merging` + empurrão na fila (trava Redis de 5 s para não duplicar em rajada; se a trava não
  puder ser lida/gravada, enfileira mesmo assim); com `failed_attempts >= 3` responde `waiting` (nunca "carregando").
  Só leituras indexadas + uma leitura Redis, sem lock, sem log de identificador.

## O que é uma visita "simples" (S4, A1 - M-07)

`visit_merge_queue.is_simple_visit` (assíncrona, usa a sessão): a visita é jogada fora sem adoção nem levada quando
valem as TRÊS coisas juntas: (1) NÃO deu aceite PRÓPRIO - `lgpd_accepted` falso, ou verdadeiro só por causa do
ESPELHO da conta (existe `ConsentEvent kind="account_terms_verified"` para o identificador dela e NÃO existe
`kind="terms_accepted"` - o aceite real dado na conversa, `greeting_template.CONSENT_EVENT_KIND`; uma ficha aceita por
caminho desconhecido, sem nenhum dos dois eventos, conta como aceite próprio); (2) nada de valor: nenhuma consulta,
Pix, reserva viva, cliente de pagamento nem anexo; (3) conversa parada ou em identidade (`SIMPLE_FLOW_STATES` =
`IDLE`, `MENU`, `AWAITING_EMAIL`, `AWAITING_EMAIL_CODE`, `AWAITING_NAME`). O caminho normal (código no INÍCIO de quem
já tem conta) espelha o consentimento e abre o menu / pergunta o nome: continua simples, a rota responde `none` mesmo
ocupada e o descarte só acontece depois de `browser_completed_at`. Uma visita com aceite próprio (código no FIM)
segue as regras de adoção / Regra B, inclusive `waiting` no meio de um turno.

## "A visita está quieta?" — `visit_merge_queue.visit_merge_blockers` (função única)

Worker (segundos): `busy` (marca "visita ocupada"), `account_busy` (S4, A11: um job da CONTA marca "ocupada" sob o
identificador dela e a adoção apagaria a ficha vazia da conta; a adoção também grava a marca "começando" sob o
identificador da conta, para os jobs dela recuarem), `busy_unknown` (marca ilegível: **espera**, ao contrário da
TASK-104; teto `UNREADABLE_CEILING_SECONDS` = 330 s contados de `unreadable_since`, e loga), `paid_unconfirmed` (sinal
`PAID` com `fulfillment_status` `none`/`promoting`, ou `confirmed` sem `paid_notice_sent_at`),
`adjustment_restoring`.
Paciente (só Regra B): `flow` (passo de fluxo fora de IDLE/MENU/LLM e dos estados de identidade, dentro de
`reactivation_gap_minutes`), `human`, `deposit_open`, `hold_payment` (reserva de fase `payment`; a de fase `code` não
bloqueia), `adjustment_pending`.
Forçado (`browser_completed_at` preenchido ou `requested_at` > 24 h = `FORCED_AFTER`): os de paciente são ignorados;
os de worker valem até `FORCED_WORKER_CEILING_SECONDS` (330 s) contados desse instante - EXCETO uma marca "ocupada"
LEGÍVEL (`busy`, `account_busy`), que sempre vale (os membros têm prazo próprio; S4, H-09), e `account_paying`
(abaixo), que vale mesmo forçado e no teto de 24 h. Só `busy_unknown` e os bloqueios de banco são soltos pelo teto. Constantes nomeadas em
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
gravar qualquer coisa (`VISIT_JOB_MAX_TRIES` = 160 tentativas). Onde hoje CRIAM a ficha da visita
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

## Correções da revisão final do Codex - rodada 1 (S4)

* **A1 (M-07)** - "visita simples" redefinida (seção acima); a visita do caminho normal (código no início) deixa de
  passar pela fila e a adoção nunca deixa uma pergunta de nome sem o passo que recebe a resposta.
* **A2 (H-08)** - `browser_completed` ausente (corpo legado) = `true`; `false` = pedido antecipado (rota `merge`).
* **A3 (H-07)** - (a) `deposit_wait.current_deposit` prefere a cobrança ABERTA (`AWAITING`, janela não vencida) mais
  recente da conversa e só então cai na mais recente de qualquer estado; (b) novo bloqueio `account_paying`
  (`visit_merge_queue._account_paying_blocker`): visita com pagamento vivo E conta com pagamento vivo
  (`visit_merge.payment_blockers` nos dois lados) → a junção espera, inclusive forçada e no teto de 24 h (a exceção
  `HUMAN_ACTIVE` valia na S4; a S5 a removeu para conta com pagamento vivo); (c) o cartão do Pix e o toque usam ids genéricos
  (`deposit_paid`/`deposit_change`/`deposit_cancel`) que NÃO carregam o id da cobrança, e o toque do WhatsApp chega só
  pelo título - fica (a)+(b), sem mudar o formato dos cartões.
* **A4 (H-09)** - (a) o teto do modo forçado solta só marca ILEGÍVEL e bloqueios de banco, nunca `busy` legível; (b)
  `run_post_booking_hooks` faz o mesmo aperto de mão dos jobs da visita (marca "ocupada" renovada, depois lê
  "junção começando": se existe, solta a própria marca e `Retry` de 2 s; o job passou a `max_tries=VISIT_JOB_MAX_TRIES`);
  (c) `maybe_create_deposit`: se gravar a linha do Pix falhar por chave estrangeira DEPOIS de o provedor criar a
  cobrança, relê a consulta e a ficha ATUAIS e grava de novo uma vez (num savepoint); se falhar de novo CANCELA a
  cobrança no provedor (`pix_deposit_orphan_charge_cancelled`) - nunca cobrança sem linha local.
* **A5 (M-08, lado secretarIA)** - ver a rota `merge` acima; a rota `merge-state` grava/lê a linha antes de usar o pool.
* **A6 (M-09)** - a rota nunca publica `merged/absent` (ver `merge-state` acima).
* **A7 (M-10)** - a marca "junção começando" que não pôde ser GRAVADA (Redis lê, não escreve) é falha real da
  tentativa (`HandshakeNotWritten`: `failed_attempts`, recuo; com 3 falhas a rota responde `waiting`); a idade de
  "ilegível" não recomeça mais a cada tentativa (só vale para Redis que não responde a nada).
* **A8 (M-11)** - `ConversationKeyMove.copy` grava "só se não existe" (`nx`); `undo` apaga só as chaves que ESTA cópia
  criou; se a conta já tem a sua `payer_pending` o passo da visita não é herdado (log `account_payer_pending`).
* **A9 (M-13)** - tabela `portal_orphaned_media` (id, tenant_id com cascade, object_key, reason, created_at; única por
  clínica+chave) na MESMA migração; recebe uma linha, na mesma transação, quando uma referência de anexo é abandonada:
  mensagem com anexo apagada na junção (`delete_patient_trail`, `visit_deleted`), anexo original do reenvio pedido
  (`rescope_unavailable`) e turno descartado antes da gravação (`message_not_written`). `tenant_patient_cleanup`
  apaga os objetos (mesmo cliente de armazenamento) e só então as linhas; sem armazenamento configurado a limpeza
  fica bloqueada como já ficava para anexos.
* **A10 (M-14)** - o filtro do logger do arq suprime os argumentos dos jobs do Portal (junção, inbound, open, enter),
  de `run_post_booking_hooks`, `send_patient_notification` e `send_cancellation_notice` (a linha mantém o nome do job
  e a duração); `external_id` saiu dos eventos de log de `workers/portal/open.py`; o log do anexo descartado perdeu a
  chave (ela vai para a tabela de A9); `_release_event` não loga mais a chave da reivindicação.
* **A11 (L-03)** - os jobs open/enter/inbound JÁ marcam "ocupada" sob o identificador de quem eles atendem (também o
  da conta): a adoção passa a respeitar essa marca (`account_busy`) e dá à conta o mesmo aperto de mão (marca
  "começando" sob o identificador da conta, removida só pelo dono).
* **A12 (L-04)** - `_after_merge`: o livro-razão de abertura em mãos de outro executor NÃO marca `done`
  (`OpeningInProgress`): solta a reivindicação e a varredura tenta de novo (a tentativa conta em `failed_attempts`,
  então uma chave deixada por um executor morto acaba em `AFTER_MAX_FAILURES`, sem laço).
* **A13** - `tests/test_unit_gate_wiring.py`: o dublê do `reply` ganhou `attachment_lost=False` (campo novo do
  `_ReplyContext` da S2); era a única regressão da suíte inteira em `8f185e9`.

## Pagamento vivo dos dois lados - regra inteira (S9, H-19)

`account_paying` fechava "cobrança x cobrança" e "pergunta x pergunta", mas deixava passar a combinação cruzada (a conta com
um Pix aberto e a visita parada na pergunta de CPF com a escolha guardada no passo: a junção mantinha o `AWAITING_DEPOSIT` da
conta, copiava a pergunta e apagava a conversa que guardava a escolha). Agora há UMA definição de "pagamento vivo" de um lado,
usada para os DOIS lados (`visit_merge.has_live_payment`): cobrança aberta, reserva de pagamento viva, ajuste de sinal pendente
(`payment_blockers`), pergunta do pagador viva (`payer_question_alive`) ou passo de pagamento vivo (`_flow_is_live`:
`AWAITING_DEPOSIT`, `SERVICE_CATALOG` dentro da janela de reativação, `AWAITING_PAYER_DATA` pela regra do pagador). Se os DOIS
lados têm pagamento vivo, em QUALQUER combinação, a junção espera (`account_paying`) em todos os modos (normal, forçado pelo
navegador, teto de 24 h); a rota responde `waiting` no mesmo estado. `account_in_payment_flow` é essa mesma função para a conta.
O bloqueio de um passo parado dura, no máximo, a janela de reativação (6 h por padrão) contada da última mensagem do lado.

## Canal (S8)

As decisões "só no Portal" do Pix (botão com a cobrança no id; toque recusado/legado nunca executa) NÃO comparam o canal no
código neutro: são os atributos `names_the_charge_in_pix_buttons` e `refuses_stale_pix_taps` de
`workers/shared/channel_policy.py` (regra do repo, `tests/test_channel_branches.py` com o `ALLOWED` original).

## Correções da 4ª rodada da revisão do Codex (S7)

Os três achados eram resíduos nas BORDAS de correções anteriores; cada um ganhou um teste de INVARIANTE.

* **A1 (H-17) - toque rejeitado nunca vira comando com Pix aberto.** `turn_router._route_inbound_turn` intercepta
  `tap_rejected` (Portal) logo depois da checagem de atendimento humano e dos anexos, ANTES de `/menu`/`is_menu_command`
  (o título "Voltar" de um cartão antigo de gerenciamento abria o menu e anulava o Pix) e de qualquer caminho que chame
  `_void_waiting_deposit`: com uma cobrança aberta (ou conversa em `AWAITING_DEPOSIT`) a resposta é `stale_card` (aviso
  + cartão atual da cobrança), sem executar nada. Sem cobrança aberta o título continua valendo como texto; digitado e
  WhatsApp não mudam. Invariante: `test_h17_no_rejected_tap_runs_anything_while_a_pix_is_open` percorre TODOS os títulos
  `LABEL_*` do produto (coletados dos módulos, 70+, "Voltar" incluído) - cobrança, reserva e passo ficam como estavam.
* **A2 (H-18) - uma só regra para "a pergunta do pagador ainda vale".** `visit_merge.payer_question_alive` (ponteiro
  `payer_pending` presente, ou passo `AWAITING_PAYER_DATA` com a conversa ativa dentro de `DATA_TTL_SECONDS` = 15 min) é
  usada pelo bloqueio `account_paying` e por `_flow_is_live`/`account_in_payment_flow` (que antes usavam a janela de
  reativação, de horas) e, por consequência, por `_inherit_step`. A conta com passo `AWAITING_PAYER_DATA` VENCIDO
  (passo antigo gravado, ponteiro expirado, conversa quieta) não é fluxo vivo: a junção herda o passo e o ponteiro da
  visita. Invariante: `test_h18_whenever_the_visits_payer_question_is_carried_the_cpf_issues_its_pix[none|live|
  expired_by_itself]` - depois de qualquer junção que leva a pergunta, o CPF respondido como a conta emite o Pix da
  consulta DA VISITA (o estado "vencido" é montado como fica de verdade: passo antigo, mensagem de 40 min, sem ponteiro).
* **A3 (M-23) - a rota nunca responde `merging` quando o worker vai estacionar.** `account_busy_blocker` agora devolve o
  motivo: `account_busy` (job da conta escrevendo) ou `busy_unknown` (a marca ocupada da conta não pode ser LIDA: nada
  avisa os jobs dela, o job não apaga a ficha às cegas, nem depois do teto). É acrescentado DEPOIS do teto do modo
  forçado em `visit_merge_blockers`, então a rota e o job leem o mesmo bloqueio. Invariante:
  `test_m23_the_route_never_says_merging_when_the_worker_will_park[...]` (17 estados: tranquilo, ocupada, paga sem
  confirmar, ajuste restaurando, fluxo, humano, cobrança aberta, reserva, ajuste pendente, ilegível antes/depois do teto,
  adoção sem coordenação da conta antes/depois do teto, `account_busy`, `account_paying`, `awaiting_browser`) + `failing`
  e `account_changed` em teste à parte. Nenhuma outra divergência rota x worker apareceu.

## Correções da 3ª rodada da revisão do Codex (S6)

* **A1 (H-14) - toque de cartão antigo não cancela nem troca o Pix (só Portal).** `inbound._persist_brain_message_inbound`
  guarda `tap_rejected` quando a entrada trazia `interactive_reply_id` e a validação o recusou (cartão fora da janela dos
  últimos 10 / desconhecido) e o passa a `_route_inbound_turn`. No ramo `AWAITING_DEPOSIT` com uma cobrança aberta: toque
  recusado, ou toque VÁLIDO de cartão legado (id genérico `deposit_paid|change|cancel`, sem cobrança) = ação `stale_card`:
  NADA é executado (o título do botão não vira comando), o paciente recebe `BEFORE_STALE_CARD_TEXT` e um cartão NOVO (ids
  com a cobrança) da cobrança aberta (`deposit_turn._resend_wait_card`). Texto realmente digitado (sem
  `interactive_reply_id`) segue como antes; WhatsApp não muda. O aviso `ambiguous_card` da S5 foi absorvido por este.
  Custo aceito: quem tem um Pix aberto no deploy toca uma vez a mais, no cartão novo.
* **A2 (H-15) - duas perguntas do pagador ao mesmo tempo.** `account_paying` (`_account_paying_blocker`) também vale
  quando AMBOS os lados têm uma pergunta do pagador viva (`AWAITING_PAYER_DATA` com a conversa ativa dentro dos 15 min
  da pergunta, ou ponteiro `payer_pending` no Redis), sem Pix nem reserva; vale forçado e no teto de 24 h. Nunca se leva
  a pergunta da visita para uma conversa com o ponteiro da conta. Quando a da conta resolve/vence, junta e o CPF
  respondido como a conta emite o Pix da consulta da visita.
* **A3 (M-19) - REVERSÃO parcial da S5 (ordem do envio do código do Pix "depois").** Voltou à ordem de produção
  (`f830cfd`): `maybe_create_deposit` grava e envia dentro da mesma sessão, o hook faz um único commit no fim.
  `PendingDepositSend` e o parâmetro `outbox` saíram (o envio guardado em memória não tem recuperação se o worker para
  entre o commit e o envio). FICAM: releitura da ficha/consulta atuais + segunda gravação (S4), cancelamento da cobrança
  no provedor quando a gravação falha (inclusive por qualquer exceção) e o item durável `unseen_charge_to_void` quando
  o cancelamento falha. Registrado em "Limitações" abaixo.
* **A4 (M-20) - a ficha da conta só é apagada com coordenação confirmada.** `coordinated_account` só é preenchido quando
  a gravação da marca "começando" do lado da conta foi CONFIRMADA; adoção com ficha vazia da conta e marca não gravada
  (Redis ilegível, mesmo além do teto da visita) → a tentativa é abandonada (`busy_unknown`, sem falha) e refeita depois.
  A adoção sem ficha de destino a apagar e a levada (Regra B) não mudam.

## Correções da 2ª rodada da revisão do Codex (S5)

* **A1 (H-10) - o toque age sobre a cobrança DAQUELE cartão.** No Portal os botões do cartão de espera do Pix levam a
  cobrança no próprio id (`deposit_paid|<id>`, `deposit_change|<id>`, `deposit_cancel|<id>`; mesmo carregador dos cartões
  de lembrete e de oferta de liberação; `deposit_lifecycle.wait_buttons`, `deposit_wait.split_tap_id`). O id é validado
  como sempre contra os cartões recentes da conversa (id exato nas opções do cartão); no WhatsApp nada muda (ids
  genéricos, o toque chega pelo título). `turn_router`: id com cobrança → age SÓ sobre ela, se é desta clínica, desta
  conversa e ainda aberta; encerrada (paga: aviso de pagamento; cancelada/vencida) enquanto OUTRA está aberta → aviso
  `BEFORE_STALE_CARD_TEXT` e nenhuma cobrança tocada; id antigo sem cobrança (cartões já enviados) → como antes
  (`current_deposit`), mas com MAIS DE UMA aberta na conversa (Portal) → `BEFORE_AMBIGUOUS_CARD_TEXT` pedindo o cartão
  mais recente. `account_paying` agora vale também com a conta em `HUMAN_ACTIVE` (a exceção "leva as linhas sem herdar o
  passo" fica só para atendimento humano SEM pagamento vivo da conta).
* **A2 (H-11) - cópia das chaves do pagador coordenada.** `ConversationKeyMove.copy`: se o `SET NX` do PONTEIRO
  (`payer_pending`) não grava, a tentativa inteira falha (`PayerKeyMoveFailed`: rollback, nada movido, recuo; a próxima
  vê o conflito pelo caminho normal e não herda o passo). `undo`/`finish` apagam por comparação atômica (script Lua
  `_DELETE_IF_EQUAL`: só apaga se o valor ainda é o que a tentativa escreveu / leu na origem).
* **A3 (H-13) - [ordem REVERTIDA na S6, ver abaixo; ficam o cancelamento e o item durável]** `plugins/pix_deposit.py::_post_booking`
  passava um `outbox` a `maybe_create_deposit`: a mensagem NÃO saía ali; `PendingDepositSend` ficava na caixa de saída e o
  hook a enviava DEPOIS do commit. Commit que falha → rollback, a cobrança é cancelada no provedor e o paciente não vê
  código; cancelamento que também falha → item durável `unseen_charge_to_void` (clínica cancela no painel; sem linha de
  depósito, sem paciente, só provedor/id da cobrança/valor). Qualquer outra falha ao gravar a linha também cancela.
  Os outros chamadores de `maybe_create_deposit` (sem `outbox`) e o Pix "antes" não mudaram.
* **A4 (M-18) - nenhum log com o identificador inteiro.** `core.logging.short_ref` (8 hex do SHA-256, campo `ref`) é
  a função única; `brain_message_inbound_queued` (JSON e multipart), `brain_message_open_exists` e
  `brain_message_open_queued` passaram a logar `ref`.
* **A5 (M-16) - aviso do Pix "depois" pago durante a junção.** `_notify_paid` relê o vínculo da cobrança (`refresh`)
  antes de enviar (duas leituras se o vínculo muda no meio; se nunca assentar, levanta e o marcador NÃO é gravado);
  `paid_notice_sent_at` só depois de a entrega não ter levantado (Portal: mensagem gravada).
* **A6 (M-17) - a adoção só apaga a ficha da conta que participou do aperto de mão.** O job passa à transação o id da
  ficha marcada (`coordinated_account`); se a ficha encontrada sob o lock é outra, a tentativa é abandonada (`account_changed`,
  sem falha real, a varredura refaz). Marca do lado da conta que não pôde ser gravada (Redis lê, não escreve) = falha real.
* **A7 (L-06) - original de anexo copiado.** O original entra em `portal_orphaned_media` (`copied_original`) na MESMA
  transação que troca a referência; a linha sai só depois de `delete_object_required` confirmar; se falhar, a limpeza da
  clínica o apaga.
* **Isolamento de testes:** `test_visit_merge_queue.py::test_the_migration_only_adds_the_table` rodava o `env.py` do
  alembic, que chama `logging.config.fileConfig` e DESABILITA os loggers existentes (arq inclusive): 5 testes de
  `test_arq_log_secret_redaction.py` falhavam se rodassem depois. A fixture `_logging_untouched` restaura o estado.

## Limitações registradas (S4)

* **M-12 - não corrigida nesta tarefa:** a reivindicação do aviso de pagamento (`paid_notice_sent_at` gravado antes de
  entregar) fica abandonada se o processo morre entre "reivindicar" e "enviar"; a varredura de recuperação só vê
  `confirmed` com marcador nulo. É o desenho anterior do envio de avisos (reivindica antes de entregar), independente da
  junção; vira tarefa própria (distinguir reivindicação com prazo de entrega confirmada).
* **A3 (c):** resolvido na S5 (A1): o cartão do Portal agora carrega o id da cobrança; cartões já enviados (ids
  genéricos) seguem como antes, com o aviso de ambiguidade quando há mais de uma aberta.
* **A4 (c):** se o cancelamento no provedor também falhar, fica só o log `pix_deposit_orphan_charge_cancel_failed`
  (sem dado pessoal) para o operador.
* **Ordem "gravar e só então publicar o código do Pix" (H-16 + M-19) - tarefa própria:** nos dois chamadores - o hook de
  pós-agendamento (`plugins/pix_deposit.py::_post_booking`) e a resposta do CPF
  (`services/payments/payer_data_after.py::resume_after_booking`) - `maybe_create_deposit` envia o código ANTES do commit
  (ordem de produção, `f830cfd`): um commit que falha pode deixar o código no transcript sem a linha de conciliação.
  Corrigir exige persistir a obrigação de publicar o código junto ao depósito e retomá-la de forma idempotente após falha
  ou reinício do worker (a S5 tentou com um envio em memória e foi revertida por M-19). `recover_paid_notices` só
  recupera depósitos PAGOS.
* **M-13:** o objeto só é apagado quando a limpeza da clínica roda (o worker continua sem credenciais do armazenamento).

## O que NÃO foi feito / ficou diferente

Ver o relatório `tasks/TASK-107/results/implementer-secretaria-S2.md`. Resumo: o anexo só é movido se o worker tiver
credenciais do armazenamento (hoje: reenvio); `test_visit_merge_queue.py` tinha o `xfail`
estrito do M01, agora um teste normal.

## Testes

`tests/test_visit_merge_queue.py` (estado, rotas, adoção, Regra B, forçado, nada desviado, varredura, H04, migração),
`tests/test_visit_merge_continuation.py` (continuação real: toque no Pix, CPF, promoção real + junção quieta),
`tests/test_visit_merge_forced.py` (S2: continuações reais do modo forçado - CPF, outro horário, ponteiro do Pix "depois", botões do Pix, hook do Pix, anexo, aviso de pagamento, "Mudar e-mail", teto de 24 h),
`tests/test_visit_merge_review_fixes.py` (S3: um teste por achado da revisão),
`tests/test_visit_merge_s4.py` (S4: um bloco por achado; A3/A4c/A8/A9 também em `test_visit_merge_forced.py`),
`tests/test_visit_merge_queue_postgres.py` (opt-in `PAYMENTS_TEST_PG_URL`: a linha do Pix refusada pela chave
estrangeira real (A4c); UPDATE de `external_id` × INSERT
concorrente; duas execuções → uma junção). Ajustados: `test_visit_merge*.py`, `test_visit_busy_merge.py` (o protocolo
mudou; ver o relatório), `test_before_fulfillment.py`/`test_before_postgres_concurrency.py` (dublê do enfileirador
aceita `portal_ref`), `test_migrations_chain.py`, `test_build_identity.py` (cron novo).
