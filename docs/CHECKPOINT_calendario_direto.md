# Calendário direto com os horários de cada dia (2026-12-04)

Pedido do dono, testando o Portal: a escolha da data não deve ser uma lista de dias. O paciente abre direto o calendário, navega, e ao tocar em um dia já vê os horários daquele dia no mesmo lugar, sem esperar outra mensagem e sem voltar ao calendário quando o horário que queria não existe.

Estado: aprovado pelo dono no ambiente local em 2026-12-04 e enviado para a `main`. Deploy pendente, não feito nesta sessão.

Continua `docs/CHECKPOINT_calendario_outra_data.md`, que explica o calendário de "Outra data".

## O que mudou

- O cartão de dias leva as duas formas ao mesmo tempo. `SlotsBubble.rows` continua sendo a lista curta (WhatsApp igual a antes, até 10 linhas). O mesmo cartão carrega o calendário de 180 dias e os horários de cada dia (`calendar_days`, `calendar_slots`, `calendar_held`) para o canal que declara `SUPPORTS_CALENDAR` (só o Portal). Quem escolhe é o remetente (`workers/shared/bubbles.py::_send_bubble`); o roteador não compara canal.
- No Portal o botão do cartão passa a ser "Ver datas" já no primeiro cartão de dias, nos três ramos: agendar, remarcar e "Alterar Dados".
- Leitura nova da agenda: `CalendarService.list_free_slots_by_day` (uma chamada ao Google para a janela inteira, horários por dia). `services/availability.py::free_slots_by_day` aplica as mesmas regras do seletor de horário: horário do médico, dias do serviço, antecedência mínima (só consulta nova), intervalo entre consultas e reservas de outras conversas.
- Um horário reservado por outra conversa vai em `calendar_held`: aparece riscado e não pode ser escolhido.
- Toque em um horário do calendário: responde a etapa do DIA com `slot|<dia>T<HH:MM>`, o mesmo id de uma linha da lista de horários. `calendar_slot_tap` reconhece, `_handle_day_step` confere de novo com uma leitura de um dia e segue para a confirmação do ramo. Horário que deixou de existir: "Esse horário não está mais disponível." e o cartão de dias de novo.
- Toque só no dia (cartão antigo, WhatsApp, Portal antigo): tudo como antes, a lista de horários vem na mensagem seguinte.

## Contrato

`interactive.calendar` ganha dois campos opcionais, ambos `{ "<dia ISO>": ["HH:MM", ...] }` e só com dias de `days`:

- `slots`: horários livres do dia.
- `held`: horários reservados por outra conversa (mostrar, não deixar escolher).

Sem horários, as chaves não são escritas e o cartão é byte a byte o de antes. `offered_reply_ids` aceita `slot|<dia>T<hora>` só para horário que o cartão ofereceu. O brain-api repassa `interactive` sem filtrar e não muda. Par do Portal: `Brain-Message-Frontend/docs/CHECKPOINT_calendario_direto.md`.

## Custo e limites

- Uma leitura a mais do Google por cartão de dias (a lista curta mantém a leitura de 20 dias dela).
- `DAY_CALENDAR_MAX_SLOTS = 2000` horários por cartão. Dias além do teto continuam clicáveis como dia simples.
- O calendário é um acréscimo: qualquer falha ao montá-lo é registrada (`flow_calendar_offer_failed`) e o cartão sai só com a lista.
- A leitura longa traz até 2.500 eventos (`DAY_SCAN_MAX_EVENTS`, o mesmo teto de "Outra data"). Uma agenda com mais do que isso em 180 dias mostraria como livres horários já ocupados nos dias finais; o toque é recusado pela conferência de um dia.
- Os horários são os do momento em que o cartão foi enviado. Por isso todo toque é conferido de novo, e a confirmação mantém a checagem que já existia.
- Feriados continuam não bloqueados (pendência antiga).
- "Testar a secretarIA" (simulador do gestor) continua mostrando a lista: `_bubble_interactive` não leva o calendário.

## Decisões sem consulta

- O paciente toca no horário e confirma em "Responder"; não há envio automático no toque.
- A linha "Outra data" some no Portal novo (o calendário já está aberto) e continua no WhatsApp.

## Deploy

Sem migração. API e worker juntos, depois o Portal. Portal antigo com backend novo: calendário só com dias, como hoje em "Outra data". Backend antigo com Portal novo: nada muda.

## Validação

- `tests/test_flow_calendar_slots.py` (43 testes): leitura da agenda, regras, cartão, toque, remarcar, "Alterar Dados", contrato e envio por canal. `tests/test_confirm_recheck_slot.py` ajustado para a leitura a mais.
- Navegador, 1280 e 390 px: Portal local contra um servidor de teste que roda `flow_router.route` e o `BrainMessageSender` reais com clínica e agenda em memória (`C:\dev\brain\teste-calendario-direto\`, fora dos repositórios). Agendar do início ao fim, trocar de dia, mudar de mês, horário já ocupado.
- Não provado: Google real, identificação por e-mail e código, LGPD, sinal (Pix) e texto livre com a IA, que não existem no ambiente local.
