# Portal: visita descartada ao entrar na conta — TASK-034

> **TASK-107 (2026-12-01):** a junção agora é uma fila durável (`portal_visit_merges`) com adoção da ficha quando a conta não tem ficha com conteúdo; o descarte/levada aqui descrito vale só para a Regra B e para a visita "simples" — ver [CHECKPOINT_juncao_visita_conta.md](CHECKPOINT_juncao_visita_conta.md).

## Estado

Implementação local em worktrees `C:/TECH/BRAIN-worktrees/TASK-034/`, branch
`task/TASK-034-portal-visita` em cada repositório. Sem merge, push, deploy ou SQL remoto.
Um commit local por repositório, conforme o plano; SHAs no registro da TASK-034.
Fonte: plano `docs/superpowers/plans/2026-10-01-portal-visita-fundida-na-conta.md`,
L2 de `docs/LACUNAS_PORTAL_2026-10-01.md` e decisão do dono de 2026-10-01.

## Comportamento e contrato

- `services/visit_merge.py::discard_visit` apaga somente a identidade da visita no escopo
  `tenant_id + channel=brain_message + external_id`. Remove mensagens, mapa de pseudônimos,
  reservas, conversa e paciente. O chamador controla o commit. Mantém `consent_events` e
  `processed_events`, além de todo o histórico da conta.
- `POST /internal/brain-message/visits/merge` exige `X-Internal-Api-Key`, aceita
  `{tenant_id: UUID, visit_external_id: str(1..64), into_external_id: str(1..64)}` e responde
  `202 {"status":"queued"}`. Campos extras/identidades iguais são recusados com 422;
  fila ausente é 503. Sem migração de banco.
- `workers/portal/merge.py::merge_brain_message_visit` usa ledger por clínica/visita,
  comita o descarte antes de enviar e apresenta apenas o menu na conversa existente da
  conta. Se a conta nunca teve conversa, usa a abertura normal. Sem entitlement válido,
  o descarte ocorre e o bot fica em silêncio. O job também recusa fusão consigo mesmo.
- `brain-api` agenda o aviso após `pending/complete` somente quando `superseded_by`
  aponta para identidade diferente. A falha do aviso não interrompe o login; 404 durante
  rollout mantém o comportamento anterior. Primeira visita não dispara fusão.
- `Brain-Message-Frontend` recebe `switched` no resultado da promoção e limpa o estado
  local da conversa somente se a identidade mudou. `PortalChatScreen` altera a geração
  da key da conversa: a instância da visita é desmontada, os uploads são abortados e
  seus polls atrasados não podem repopular a instância da conta. Identidade igual
  conserva a instância e o rascunho do paciente.

## TASK-103 (2026-11-30) — visita que já marcou é levada para a conta

A decisão de 2026-10-01 ("visita que se funde nunca marcou") só vale quando o código sai no início. Se o envio
falha (serviço de e-mail, limite de códigos, brain-api fora por instantes), o ramo `account_exists` de
`workers/portal/identity.py::_continue_after_email_claim` segue para a LGPD, a pessoa marca como visitante e prova o
código no fim; o descarte deixava a consulta sem paciente (`ON DELETE SET NULL`), fora de "Gerenciar consulta" e sem
confirmação. Decisão do dono (2026-11-30): levar para a conta.

- `discard_visit` abre com `SELECT ... FOR UPDATE` na ficha e nas conversas da visita. Quem grava uma linha nova
  apontando para elas (ex.: Pix pago promovendo a consulta) ou terminou antes (e é visto e levado) ou espera a fusão
  e falha na chave estrangeira, refazendo com os dados já movidos (prova em Postgres: `tasks/TASK-103/evidence/07`).
- `discard_visit(..., into_external_id=...)` (só o job de fusão passa o argumento) chama `_carry_into_account` quando
  a visita tem consulta (`appointments`) ou qualquer sinal (`pix_deposits`), por `patient_id` OU `conversation_id`.
  TODO sinal da visita vai para a conta, qualquer status (N3, dono 2026-11-30): o provedor aceita Pix depois do
  vencimento (`event_processor._claim_paid` leva EXPIRED → PAID) e a promoção cria a consulta com o paciente e o
  `booking_snapshot` do sinal. Um Pix EXPIRED sozinho (sem consulta nem sinal vivo) leva só ele mesmo e os itens de
  atenção dele (`payment_attention_items` com aquele `deposit_id`), criando ficha/conversa da conta se faltarem — sem
  etapa, aceite LGPD nem mensagens (M4). A transferência completa abaixo exige consulta ou sinal VIVO (aguardando,
  pago, ou já ligado a consulta). O status lido pela fusão pode estar velho (o webhook não trava a visita): as linhas
  vão do mesmo jeito, e a escrita da fusão só toca paciente/conversa/snapshot, nunca o status (prova em Postgres:
  `tests/test_visit_merge_late_pix.py`, opt-in `PAYMENTS_TEST_PG_URL`). Move para a ficha/conversa da conta:
  consultas, sinais (inclusive `booking_snapshot.conversation_id`, lido pela promoção paga), `deposit_release_offers`,
  `appointment_reminders`, `payment_attention_items`, `patient_payment_customers` (o da visita só se a conta não
  tiver um do mesmo provedor), o paciente de TODAS as reservas (a de ajuste de serviço não tem conversa) e, para a
  conversa da conta, só a reserva viva que um sinal vivo ainda sem consulta protege (`pix_deposits.hold_id`:
  aguardando o Pix, ou pago à espera da promoção); outras reservas da visita vão com ela. A conta herda o
  consentimento LGPD se não tiver (com `consent_events` próprio, `kind="visit_terms_carried"`, citando a visita) e
  nome/e-mail/`asaas_customer_id` vazios. Os campos `flow_*` da conversa da visita (e `reactivation_origin = None`)
  só passam se a conversa da conta não estiver em uso — mesma regra da entrada do Portal (`workers/portal/open.py`):
  `HUMAN_ACTIVE`, mensagem dentro de `PORTAL_ENTRY_QUIET_MINUTES`, ou fluxo aberto (nem IDLE nem MENU) dentro de
  `reactivation_gap_minutes` da clínica — e a visita não estiver num estado de identidade. Mensagens levadas: só as
  do robô, de saída, sem anexo, sem cartão de código (`identity_*`) e sem os avisos de código em texto
  (`CODE_INVALID_MESSAGE`, `CODE_GIVE_UP_*`), criadas a partir da primeira consulta/sinal — a confirmação e o cartão
  do Pix. Saudação, e-mail, código e arquivos continuam apagados (a chave de um anexo é do paciente da visita e
  travaria a limpeza da clínica). Ficha e conversa da conta são criadas aqui se a conta nunca falou com a clínica
  (só no canal Portal e só nesta clínica).
- `discard_empty_visit` (retenção, TASK-042) trava a visita ANTES de contar se ela está vazia: a checagem e o
  descarte veem a mesma visita.
- Visita sem consulta nem sinal (de qualquer status): comportamento idêntico ao de 2026-10-01 (nada criado, nada
  movido).
- No job, se mensagens foram levadas, nenhuma abertura é empilhada, qualquer que seja a idade delas
  (`brain_message_merge_opening_carried`): a paciente cai na confirmação ou no Pix, e uma espera de Pix não vira menu.
- Log: `visit_discarded carried_appointments=N carried_deposits=D carried_messages=M` e
  `brain_message_merge_discarded carried_appointments=N` (sem dados pessoais).
- Testes: `tests/test_visit_merge_carry.py` (21) e `tests/test_visit_merge_late_pix.py` (Pix vencido pago depois da
  fusão: consulta criada na conta, ou `slot_taken` com o item de atenção na conta; corrida em Postgres). Prova local (kit sintético, e-mail desligado no início): consulta
  na ficha da conta, listada em "Suas consultas", confirmação na conversa da conta, agenda com o nome —
  `C:/TECH/BRAIN/tasks/TASK-103/`. Revisão Codex e respostas: `tasks/TASK-103/REVIEW.md`.
- Não coberto / risco aceito (detalhe e veredito do revisor em `tasks/TASK-103/REVIEW.md`):
  - o caminho com sinal Pix só foi provado em teste automatizado (sem provedor de pagamento local);
  - um poll incremental do Portal já adiantado durante a transação da fusão pode não trazer a confirmação até
    recarregar (a mensagem está gravada na conta);
  - trabalhos ainda rodando na conversa da visita quando ela some (ganchos pós-agendamento, mensagem na fila) podem
    perder um aviso ou recriar a visita — corrida anterior a esta tarefa; não há trava por conversa no processamento
    das mensagens para a fusão esperar. Resolver pede serializar a fusão com o turno em andamento da visita (melhoria
    separada) → TASK-104: a fusão espera a visita ficar quieta ([checkpoint](CHECKPOINT_fusao_espera_visita.md));
  - a trava pode entrar em impasse com o webhook de pagamento (ordens de trava opostas); o Postgres aborta um lado e
    os dois repetem (Retry do job, varredura de pagamentos);
  - (resolvido, N3) um Pix expirado que o provedor confirma DEPOIS da fusão ficava com o vínculo antigo; agora o sinal
    já está na conta e a promoção cria a consulta ali (ou pede à clínica, com a paciente identificada). Resta: uma
    conta criada aqui só por esse sinal (nunca tinha falado com a clínica) não herda nome nem aceite da visita (M4);
    se o dinheiro chegar antes de a paciente informar o nome na conta, o evento da consulta tardia pode sair sem nome;
  - a falha de chave que a trava provoca numa promoção concorrente sai no log do worker com os parâmetros do INSERT
    (o motor do banco não esconde parâmetros) — risco de nome do atendido em log, anterior a esta tarefa; corrigir é
    `hide_parameters` no motor (mudança global, separada);
  - duas reservas vivas na mesma conversa se visita e conta aguardavam Pix ao mesmo tempo.

## Revisão independente e correções

A revisão final apontou dois achados Important, reproduzidos antes das correções:

1. Claim do ledger consumido antes de falha transitória: agora falhas de claim,
   descarte, abertura e menu solicitam `arq.Retry`; claims incompletos são liberados.
   Um menu não enviado também libera o claim. A abertura é confirmada por mensagem
   outbound persistida; conversa vazia após falha ainda é primeira abertura.
   `_handle_show_main_menu` retorna o resultado de envio; outros consumidores podem
   continuar ignorando o retorno. Clínica sem entitlement permanece em silêncio.
2. Poll antigo restaurando a visita: remount condicional aposenta toda a instância
   anterior, incluindo estados de erros/reveal/anexos. Identidade igual não remonta.

Nenhum achado Critical ou Minor; nenhum comportamento excluído da avaliação.
Correções verificadas em uma única rodada, sem segunda revisão por agente.

## Validação local

Testes novos executados antes da implementação: ausência de módulo, rota/job, chamada
de fusão e função de comparação foram observadas em RED. Depois passaram em GREEN.

- SecretarIA: 101 testes da mudança e vizinhos passaram. Cobertura adicional de
  auditoria, reservas, mapa de pseudônimos, rollback, ledger real, entitlement e
  autodescarte. Registro do job e log de startup: 37 testes focados passaram.
- Brain-api: 98 testes de promoção/acesso passaram; 5 testes finais incluem callback,
  primeira visita, recusa HTTP, transporte inválido e configuração ausente.
- Frontend: 1.504 testes passaram; TypeScript e build passaram.
- Ruff dos arquivos Python afetados passou. A fachada de reexports não foi reformatada.
- Resultado consolidado das suítes completas e revisão: ver `C:/TECH/BRAIN/tasks/TASK-034/TASK.md`.

Validação final da correção: secretarIA **2.875 passed, 10 skipped** (20 testes de fusão);
brain-api **1.255 passed, 3 skipped**, mais os 5 testes de fusão executados novamente
após ampliar a cobertura de erro/configuração; frontend **1.504 passed**, TypeScript e
build verdes. Ruff amplo de `src/secretaria` e Ruff dos arquivos tocados no brain-api
verdes. Avisos de depreciação do status 422 seguem o padrão existente do projeto.
Graphify atualizado via AST nos três repositórios; zero duplicatas ou arestas pendentes.
A provenance aponta para o commit-base do rebuild, portanto não afirmar FRESH após commit.

Prova Chrome local contra build estático, com fixture `tasks/TASK-034/qa-promotion.js`:
antes da correção, liberar um poll da visita após promoção substituiu `ACCOUNT_HISTORY`
por `VISIT_ONLY`; depois, o histórico da conta permaneceu intacto. Na identidade igual,
`DRAFT_PRESERVE` permaneceu no composer antes e depois da promoção/poll atrasado.
Capturas `race-red.png`, `race-green.png`, `same-identity-green.png` em `tasks/TASK-034/`.
Esta prova local não substitui a prova de produção pendente abaixo.

## Ordem de deploy (ainda não autorizado)

1. SecretarIA **API e worker**, ambos na mesma revisão.
2. Brain-api.
3. Brain-Message-Frontend.

Nenhuma migração. A ausência temporária da rota não bloqueia o login.

## Prova em produção — pendente

Executar somente depois de deploy autorizado, com conta de QA e navegador sem cookies:

1. Abrir link da clínica; confirmar e-mail e código dentro do chat.
2. Conferir histórico antigo com um menu novo e nenhuma apresentação nova; F5 preserva.
3. Repetir duas vezes; confirmar uma conversa na conta e descarte das visitas.
4. Verificar `brain_message_merge_discarded status=discarded` e `visit_discarded` no worker.
5. Registrar evidências sem e-mail, código, tokens ou outros dados pessoais.

Nenhuma prova em produção foi executada nesta tarefa.
