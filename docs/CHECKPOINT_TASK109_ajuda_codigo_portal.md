# TASK-109 — Ajuda e pausa no código do Portal

O pedido de código e o cartão de ajuda oferecem Mudar e-mail, Reenviar código e Não recebi o código. O Portal passa pela mesma validação de botões das outras mensagens. Cartões já gravados ainda aceitam Voltar.

Ao pedir ajuda ou atingir três falhas de entrega ou de digitação, a conversa recebe a orientação sobre endereço e spam. O texto anuncia o reenvio quando a entrega foi aceita. O terceiro pedido de reenvio após a orientação abre uma pausa sem mandar mensagem nem e-mail. A visita pode pedir outro código após a expiração. A pausa não interfere em outra clínica nem muda as saídas da verificação oferecida no fluxo de visita.

## Contrato

- `GET /internal/brain-message/otp-silence` é autenticado entre serviços e responde `{"paused": bool}` para o par clínica e visita.
- `POST /internal/brain-message/inbound` responde `{"status":"paused"}` com 202, sem agendar trabalho, para texto e anexo durante a pausa. As entradas já enfileiradas e a abertura da conversa passam pela mesma proteção.
- O retorno da leitura de mensagens ganhou `paused`. O cartão do reenvio que abriu a pausa permanece disponível quando ela termina.
- A autoridade de identidade mantém o teto de emissão por destinatário e por visita. O limite da origem HTTP fica no brain-api.
- `workers/portal/identity.py::_send_otp_help` monta o cartão com o endereço que está na ficha do paciente (`Patient.email`), gravado assim que ele digita (`_remember_claimed_email`). Sem ele, usa a máscara devolvida pelo brain-api. A clínica e o paciente leem o mesmo cartão. O histórico que vai para a IA continua pseudonimizado como em qualquer conversa.
- Depois que o paciente recebeu os botões do código, uma recusa temporária de reenvio mantém o cartão disponível e conta para as três falhas. A mensagem só informa um reenvio depois do aceite. A falha na primeira emissão preserva as saídas existentes da visita.
- O job pós-agendamento do Portal e os turnos do chat usam o mesmo bloqueio temporário. O job aguarda em fila quando encontra um turno ativo e preserva a proteção da visita durante a espera pela junção. Os chamados já admitidos pela rota pública legada continuam sujeitos aos limites do emissor. O bloqueio dura 60 segundos e é renovado enquanto o turno roda: se o worker morrer no meio, a conversa destrava em até um minuto, e quem espera tem tentativas para mais que o turno mais longo (`VISIT_JOB_MAX_TRIES`).

## Configuração

| Ajuste | Valor padrão |
| --- | --- |
| `PORTAL_OTP_FAILURES_BEFORE_HELP` | 3 |
| `PORTAL_OTP_RESENDS_AFTER_HELP` | 3 |
| `PORTAL_OTP_PAUSE_SECONDS` | `[900,3600,21600]` |
| `PORTAL_OTP_RECURRENCE_TTL_SECONDS` | 86400 |
| `PORTAL_OTP_STATE_TTL_SECONDS` | 3600 |

Quando a autoridade responde que a visita não tem endereço, tocar em reenvio, ajuda ou retomar reabre a pergunta de e-mail na mesma conversa. A confirmação limpa os contadores.

## Rollout

Sem migração, sem chave nova. API e worker na mesma versão, antes do brain-api, que passa a consultar `otp-silence`.

## TASK-130: rejunção com o main de 2026-12-22

As TASK-109 e TASK-111 foram reaplicadas sobre o main atual. A primeira entrada de um paciente cadastrado saúda dentro do próprio turno (`workers/portal/open.py`, `_greet_visitor`), porque chamar o job de abertura esperaria pelo bloqueio que ela mesma segura.

O brain-api aceita três códigos por minuto por visita. Acima disso (429), a conversa continua esperando o código e o horário escolhido permanece, tanto em Reenviar código quanto depois de Mudar e-mail (`_continue_after_email_change`). Testes em `tests/test_booking_code_gate.py`.

## Decisão do dono (2026-12-22): o e-mail digitado fica na conversa

A TASK-109 e a TASK-111 escondiam o e-mail da clínica até o código e o apagavam em 24 horas. O dono recusou: a conversa de quem fala com a clínica fica salva inteira. Saíram a máscara do e-mail, a cifra na fila, a cópia temporária no Redis e a chave de apresentação. Continuam mascarados só o código de 6 dígitos e o dado do pagador (`services/answer_masks.py`). A pausa ficou como estava.
