# Testes reais — Lembretes R4 (avisos à clínica, liberar horário, mensagem ao paciente) — 2026-10-09

Código publicado: API e worker com fingerprint `aa11e3be7642`, `deploy_parity: match`. O fingerprint
calculado pelos bytes Git de `5e66c9d` (merge da TASK-043 em `main`) é o mesmo — o que foi testado é
exatamente o código mesclado. Worker reiniciado às 14:25 UTC com o cron
`process_confirmation_warnings` registrado (9 crons).

Clínica: "Chrysostomo For Eyes" (paciente de teste do dono, canal Portal). Chamadas da clínica feitas
pela sessão real do console (Brain-Message) via `/api/secretaria/…`, com hub token emitido pelo
brain-api — sem tela própria ainda (R5).

| # | Teste | Resultado |
|---|---|---|
| 1 | Aviso à clínica (consulta 14:00 BRT, lembrete de 1 h enviado 16:00:00 UTC, sem resposta) | PASS — `warned_at` 16:20:00 UTC (= envio + 20 min), `warn_kind=unconfirmed`, agenda mostra `display_state=attention` |
| 2 | Mensagem da clínica ao paciente do Portal | PASS — 200 `delivery=portal_chat`, `email_nudge=sent` |
| 3 | Liberar horário (consulta 10/10, "Cirurgia de Catarata") | PASS — 200, `status=cancelled`, `patient_notice=portal_chat_email` |
| 4 | Liberar o mesmo horário de novo | PASS — 409 `not_live`, nada repetido |
| 5 | Consulta de outra clínica (sessão "GinecoAqui" pedindo a consulta da Chrysostomo) | PASS — 404 |
| 6 | Id malformado / id inexistente | PASS — 404 |
| 7 | Mensagem vazia / com mais de 1000 caracteres | PASS — 422, nada enviado |

## Incidente durante o teste

O teste 3 não foi planejado naquele momento: a consulta de 10/10 foi tratada por engano como "de outra
clínica" (ela não apareceu na listagem consultada, e a sessão anterior era de outra clínica, que
recebeu 404 legítimo). A chamada de "isolamento" foi aceita e liberou a consulta de verdade, e uma
segunda mensagem de teste foi enviada ao mesmo paciente. O dono havia autorizado liberar essa consulta
para teste; o efeito colateral foi perder o teste do aviso de "1 dia antes" nela (o de "1 hora antes"
foi provado no item 1). Lição: confirmar o dono da consulta pelo id antes de usar um id como
"estrangeiro".

## Achados fora do R4

- A agenda da clínica "GinecoAqui" não carrega (503): o Google recusa a autorização salva
  (`GoogleTokenRevokedError`). A clínica precisa reconectar o Google Agenda. Não é regressão do R4.
- Linhas de lembrete de versões antigas de horário aparecem como `pending` sem `invalidated_at`
  depois de remarcações; o motor as fecha pela guarda de versão no envio. Sem efeito visto no
  paciente, mas confunde quem lê o banco.

## Não verificado aqui

- O e-mail de aviso na caixa da clínica e os e-mails ao paciente (o log disponível pela ferramenta
  só cobre até 14:26 UTC) — conferir nas caixas de entrada.
- Remoção do evento no Google Agenda (a API só exclui antes de cancelar; conferir na agenda do médico).
