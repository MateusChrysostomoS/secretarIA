# CHECKPOINT — TASK-101 "horário em aberto" (servidor)

Estado: **LOCAL**, branch `task/TASK-101-horario-em-aberto` (worktree
`C:\TECH\BRAIN-worktrees\TASK-101\secretarIA`), base `origin/main` 694c6ef. Sem push, sem deploy.
Decisões do dono e contrato: `BRAIN/tasks/TASK-101/TASK.md` e
`BRAIN/z_prompts/PROMPT_TASK101_HORARIO_EM_ABERTO.md` (secção "Contrato", congelada).

## O que mudou

"Liberar horário" deixou de cancelar. A consulta fica **em aberto**: continua na agenda da
clínica, o horário é oferecido a outros pacientes, nada é enviado. Se alguém marcar por cima, a
consulta em aberto é cancelada na mesma transação e a paciente é avisada depois.

| Peça | Onde |
|---|---|
| Colunas `appointments.open_until`, `appointments.open_taken_at`, `deposit_release_offers.origin` | migração `b7e2d4f6a8c1` (sobre `ac6a0f8102de`) |
| Predicado único "em aberto" = vivo + `open_until > agora`; eventos ocultos das leituras de ocupado | `services/open_slot_state.py` |
| Linhas em aberto não ocupam o horário (buffer, agendas irmãs, manter, trocas de pagamento) | `adjustment_suspension.occupies_slot_clause` (+ `not_open_clause`) |
| Eventos em aberto fora das leituras de ocupado (Google e agenda própria, escrita exclusiva) | `CalendarService.check_availability` / `_own_overlap`, `LocalCalendarService.check_availability`, `local_calendar._overlap_exists`, `agenda.shared_busy` |
| `list_events` (agenda da clínica) **não** filtra | sem mudança |
| Liberar / desfazer | `api/hub/calendar.py::release_appointment`, `::undo_release`; `services/open_slot.py::release`/`undo` |
| Tomada da vaga (cancela a em aberto na transação da marcação) | `services/open_slot.py::take_slot` / `take_window` |
| Pós-tomada: tirar o evento + avisar a paciente | `services/open_slot.py::finish_takeover`, cron `workers/open_slot_followup.py` (todo minuto) |
| Sinal pago tomado: oferta sem "Manter" | `release_offer.ORIGIN_OPEN_SLOT`, `keep_allowed`, `offer_buttons_for`, `request_keep`, `open_slot_offer_body` |
| Confirmação / remarcação voltam ao normal | `reminder_schedule.register_confirmation`, `reset_confirmation`, `take_slot` |
| Clínica não é mais avisada de "não confirmada" para consulta em aberto | `workers/confirmation_warnings.py::_appointment_conditions` |
| E-mails à paciente do Portal | `services/email.py` `open_slot_taken_patient` / `open_slot_taken_paid_patient` |
| Texto do aviso no WhatsApp sem "O médico X desmarcou" | `send_cancellation_notice(..., body_override=)` |

Pontos que chamam `open_slot.take_slot` (criam ou movem consulta): hub criar / remarcar / remarcar
horário perdido; `workers/shared/flow_runner.py` (marcar e remarcar, inclusive "Outro horário");
`workers/shared/booking_hold.py` (Portal após o código); `services/booking_promotion.py` (Pix
antes); `ai/tools.py` (IA); `services/release_keep.py`; `services/appointment_edit_write.py`
(Alterar Dados do paciente, edição da clínica, troca aplicada pelo pagamento). O teste
`tests/test_open_slot.py::test_every_appointment_construction_site_takes_the_open_slot` falha se
alguém criar `Appointment(...)` sem passar por ele (exceção: bloqueio da clínica).

## Contrato (como implementado)

- `POST /tenants/me/calendar/appointments/{id}/release`: mesmo corpo; grava `open_until = início`;
  resposta = consulta com `open_until`, `patient_notice="not_attempted"`. 409 de sempre (`not_live`,
  `already_confirmed`, `retention_ack_required` com texto novo, suspensa) + `already_open` +
  **`already_started`** (início já passou — extensão: estado em aberto terminaria antes de começar).
  `notify_outside_window` e `justification` ignorados.
- `POST .../release/undo`: 200 com a consulta; 409 `not_open`.
- `GET /events`: `open_until` (ISO) por consulta em aberto; `null` caso contrário; status inalterado.
- Conflito no "Nova consulta" do Portal: o Portal calcula a partir da própria lista de `/events`,
  então o campo `open_until` do item conflitante basta (nenhuma leitura nova no servidor).
- `AppointmentRead` (todas as respostas de consulta) ganhou `open_until` também.

## Decisões tomadas nesta sessão

1. **Mesma agenda** = regra já existente do repo (`release_keep._consultation_overlaps`,
   `agenda.consultation_windows`): mesma clínica + mesmo profissional (sem profissional = linhas da
   clínica), mais as linhas da mesma pessoa em clínicas irmãs (agenda compartilhada).
2. **Ordem / recuperação do evento**: a linha é cancelada junto com a marcação (uma transação: nunca
   duas consultas vivas); o evento sai depois, pelo cron de todo minuto. Enquanto o evento ainda
   existe, `open_taken_at` o mantém fora de toda leitura de ocupado. Falha ao apagar → nova
   tentativa a cada minuto; após 24 h, `open_slot_event_removal_given_up` (erro no log) e o
   acompanhamento fecha (fica um evento morto de consulta cancelada, nunca uma segunda consulta viva).
3. **Aviso uma vez**: chave `opentaken:<id>` no ledger `processed_events`; WhatsApp ainda passa pela
   chave `cancelnotice:<id>` do job de hoje. Pago fora da janela de 24 h: só com a autorização
   permanente da clínica (`paid_notices_auto_approved`), como no cancelamento.
4. **Corrida**: as travas de escrita exclusiva de hoje deixam só um paciente escrever no horário; o
   cancelamento da em aberto é um `UPDATE` guardado (só quem ainda a acha em aberto cancela).
5. **Sinal pago tomado**: `open_offer(origin="open_slot")` com prazos e avisos à clínica de hoje; sem
   "Manter" em nenhum ponto (cartão, template, lembretes da oferta, toque antigo em "Manter" →
   "a clínica não pôde manter este horário"). Botão "relcancel" aparece como "Receber o sinal".
   `has_secretary` não é consultado (prazo B pelo horário do médico).
6. **Sinal não pago** tomado: o gancho de cancelamento de hoje (`on_appointment_cancelled`) e o
   registro na lista "Consultas liberadas" (`not_offered`, origem `open_slot`).
7. **Buffer** (intervalo entre consultas) não conta consulta em aberto; só sobreposição real cancela
   (decisão do dono 6). Se a em aberto voltar ao normal, o intervalo com uma marcação vizinha pode
   ficar menor que o configurado.
8. Bloqueio da clínica (`/blocks`) sobre um horário em aberto não cancela a consulta (não é consulta).
9. **Só o dono da agenda vê o horário livre** (revisão, achado 1): o evento de uma consulta em aberto
   só some da leitura da agenda do MESMO profissional da consulta (sem profissional = da clínica).
   Numa agenda Google compartilhada, a leitura de outro médico continua vendo o horário ocupado
   (não oferece; nunca marca por cima sem cancelar). Linha legada com profissional diferente da
   agenda em que está: fica ocupada (lado seguro). O hub, ao criar consulta sem médico na agenda da
   clínica (que numa clínica de um médico é a dele), toma também as em aberto desse médico.
10. **Corrida confirmação/desfazer × marcação** (revisão, achado 2) — limite conhecido: se a paciente
   confirma (ou a clínica desfaz) nos segundos entre a leitura e o commit de outra marcação, as duas
   ficam vivas; o servidor registra `open_slot_take_lost_race` (erro) para a clínica resolver.
11. **Aviso refeito em falha** (achado 4): se a entrega falha (fila fora, erro no Portal), a chave é
   devolvida e o cron tenta de novo a cada minuto (até 24 h, depois `open_slot_notice_given_up`).
   WhatsApp fora da janela de 24 h sem autorização permanente: o job de hoje não envia e só registra
   `cancellation_notice_not_sent` — a clínica não recebe link `wa.me` como no cancelamento manual
   (pendência para o integrador).
12. **Restaurar horário antigo** (pagamento de troca, "Manter a antiga") também toma a vaga (achado 3).
13. **"Marcar outra"**: a tomada roda depois de a consulta substituída ser cancelada e a exclui — a
   própria consulta do paciente nunca vira "tomada por outro paciente" (achado 5).
14. Menores aceitos: anular um Pix não pago da consulta tomada chama o provedor dentro da transação
   da nova marcação (como no cancelamento); botões de reserva das ofertas (`keep_fallback_buttons`)
   ainda dizem "Cancelar" nas ofertas de horário em aberto.

## Ordem de deploy

1. `alembic upgrade head` à mão (`b7e2d4f6a8c1`).
2. `secretaria_api` + `secretaria-worker` **juntos** (o cron novo e o `body_override` vivem no worker).
3. Portal (Brain-Message-Frontend, sessão B) por último.

## Não provado aqui

- Google real (só agenda própria e Google com leitura simulada nos testes).
- Postgres real (suíte em SQLite); a migração não foi aplicada em banco nenhum.
- Envio real de e-mail/WhatsApp; template Meta de oferta continua pendente como antes.
