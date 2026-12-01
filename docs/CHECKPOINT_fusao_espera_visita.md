# Portal: a fusão da visita espera a visita terminar — TASK-104

> **SUBSTITUÍDO pela TASK-107 (2026-12-01):** a marca `visit_merged` só nasce DEPOIS do commit, a leitura ilegível da marca "ocupada" agora ESPERA, o claim em `processed_events` e o `Retry` de até 330 s saíram (fila durável + varredura) — ver [CHECKPOINT_juncao_visita_conta.md](CHECKPOINT_juncao_visita_conta.md). A marca "ocupada" (`VisitWork`) continua.

## Estado

LOCAL, branch `task/TASK-104-fusao-serializada` (worktree `C:/TECH/BRAIN-worktrees/TASK-104/secretarIA`), parte da
TASK-103 (`f1359d1`). Sem merge em main, sem push, sem deploy. Sem migração. Deploy: API + worker JUNTOS (o worker
precisa do novo registro do job de fusão; a API não muda de comportamento, mas importa os mesmos módulos).
Registro: `C:/TECH/BRAIN/tasks/TASK-104/` (investigação, desenho, resultado, prova).

## Problema (M6 da revisão da TASK-103)

No caminho "código no fim" (o código não saiu no início; a pessoa marca como visitante e prova o código depois), o
próprio turno que verifica o código faz o Portal trocar de tela, chamar `/pending/complete` e o brain-api enfileirar
`merge_brain_message_visit` — enquanto esse turno ainda pede o Pix, marca a consulta e grava a confirmação. A fusão
rodava no meio: com a trava da TASK-103 as gravações do turno falham na chave estrangeira e consulta, Pix,
confirmação e cartão do Pix se perdem (provado em Postgres, ver "Prova"); o job de avisos pós-agendamento podia
perder o Pix "depois"; uma mensagem ainda na fila recriava a visita pelo identificador antigo.

## Comportamento

- `services/visit_activity.py` — duas marcas no Redis por (clínica, identificador do Portal), chave com hash do
  identificador (nunca o identificador cru):
  - "ocupada": conjunto ordenado, um membro por trabalho, prazo pelo relógio do Redis (`BUSY_TTL_SECONDS = 300`, o
    tempo máximo de um job do arq), mesmo Lua do "digitando…" (`services/typing_indicator.py`), mas sem encurtar a
    vida da chave abaixo de um membro mais longo;
  - "fundida": `visita → conta`, 3 dias.
  - Tudo falha ABERTO: Redis ausente/erro/lento = "livre"/"não fundida" = comportamento anterior (a trava da TASK-103
    faz o escritor concorrente falhar explícito). Loga só o tipo do erro (`visit_activity_redis_failed`).
  - `VisitWork`: marca "ocupada", SÓ DEPOIS lê "fundida"; solta ao sair (inclusive em exceção) ou antes, por `release()`.
- Aperto de mão sem buraco: a fusão grava "fundida" e SÓ DEPOIS lê "ocupada"; o trabalho da visita marca "ocupada" e
  SÓ DEPOIS lê "fundida". Ou o trabalho começou antes (a fusão o vê e espera) ou a fusão começou antes (o trabalho a
  vê e vai para a conta / não faz nada).
- Quem segura a visita:
  - `workers/portal/inbound.py::process_brain_message_inbound` — o turno inteiro (depois do limite de mensagens). Se a
    visita já está sendo fundida, a mensagem é tratada como digitada na CONTA (onde a tela já está) e a marca da visita
    é solta na hora (`brain_message_inbound_merged_visit_redirected`); nenhuma ficha de visita é recriada.
  - `workers/portal/open.py::process_brain_message_open` / `process_brain_message_enter` — visita fundida: não faz
    nada (`brain_message_open_merged_visit` / `brain_message_enter_merged_visit`), sem gastar a chave do livro-razão.
    O corpo antigo virou `_greet_visitor` / `_enter_conversation`, sem mudança.
  - `plugins/post_booking.py` — `enqueue_post_booking_hooks(..., portal_ref=...)` marca `hooks:<uuid>` ANTES de
    enfileirar (o turno ainda segura a visita: sem buraco) e passa `portal_ref`/`busy_member` ao job;
    `run_post_booking_hooks` solta no fim (finally). Enfileirar falhou → solta na hora. Argumentos opcionais: jobs
    antigos na fila continuam válidos. `portal_ref_for(channel, patient_ref)` só devolve o identificador no canal
    Portal; passado pelos três pontos de agendamento: `workers/shared/booking_hold.py::_promote_booking_hold` (código
    no fim), `workers/shared/flow_runner.py::_apply_flow_result`, `ai/tools.py::_persist_appointment`.
- `workers/portal/merge.py::_wait_until_the_visit_is_quiet` — antes da chave do livro-razão: grava "fundida", lê
  "ocupada"; ocupada → `Retry(defer=3)` (`brain_message_merge_waiting_busy_visit`). Para de esperar e segue como antes
  (`brain_message_merge_forced_busy`) quando passou de `MERGE_WAIT_CEILING_SECONDS = 330` desde que o brain-api
  enfileirou (`ctx["enqueue_time"]` do arq) ou quando `job_try` chega a `MERGE_MAX_TRIES - 10`.
- `workers/arq_worker.py` — o job é registrado com `func(merge_brain_message_visit, max_tries=MERGE_MAX_TRIES)`
  (150): as esperas gastam tentativas do arq (padrão 5); as últimas 10 ficam para falhas de verdade.
- Fora do escopo (inalterado): pagamento confirmado no meio da fusão (`services/payments/fulfillment.py`, TASK-103
  H1/N1); a ordem na tela "menu da conta antes da confirmação levada" quando o gatilho de entrada da conta fala
  primeiro (a confirmação fica na conversa da conta, acima).

## Testes e prova

- `tests/test_visit_busy_merge.py` (23): serviço (marca/solta, prazo vencido, escopo, hash, falha aberta), espera,
  teto, tentativas, Redis fora, registro no arq, o caso de aceite (fusão no meio do turno do código: consulta, Pix,
  confirmação e cartão na conta), turno sempre solta, mensagem depois/durante a fusão vai para a conta sem recriar a
  visita, abertura/entrada de visita fundida não fazem nada, avisos pós-agendamento seguram a visita e soltam.
  `tests/test_booking_code_gate.py::test_the_verified_code_is_what_creates_the_appointment` verifica que a promoção
  do código no fim passa o identificador da visita aos avisos.
- Prova em Postgres + Redis reais (contêineres descartáveis, dados sintéticos, sem `.env`):
  `C:/TECH/BRAIN-worktrees/TASK-104/_local-test/race_proof.py` (saída em `race_proof_output.txt` e em
  `C:/TECH/BRAIN/tasks/TASK-104/evidence/`). Turno lento (Pix 2 s + agenda 1 s), fusão aos 0,3 s:
  - com a TASK-104: a fusão espera (tentativa 1), roda depois do turno (tentativa 2); consulta e Pix na ficha da conta,
    confirmação e cartão do Pix na conversa da conta; mensagem atrasada respondida na conta, visita não recriada;
  - sem as marcas (= antes): a fusão roda aos 0,4 s e as três gravações do turno falham (`IntegrityError`): consulta,
    Pix, confirmação e cartão perdidos; mensagem atrasada recria a visita.

## Riscos que ficam

- Redis fora: volta exatamente ao comportamento anterior.
- Turno travado além do teto (~5,5 min): a fusão segue como antes, com log.
- Fila do worker cheia por mais de 5 min entre o turno e o job de avisos: a marca vence, a fusão segue e o job de
  avisos roda depois sobre a consulta já levada para a conta (lê a consulta pelo id).
- Cada job do Portal (inclusive de quem já tem conta) faz 3 operações Redis a mais (marca, leitura, solta), cada uma
  com orçamento de 0,2 s.
