# TASK-109 — Ajuda e pausa no código do Portal

O pedido de código e o cartão de ajuda oferecem Mudar e-mail, Reenviar código e Não recebi o código. O Portal passa pela mesma validação de botões das outras mensagens. Cartões já gravados ainda aceitam Voltar.

Ao pedir ajuda ou atingir três falhas de entrega ou de digitação, a conversa recebe a orientação sobre endereço e spam. O texto anuncia o reenvio quando a entrega foi aceita. O terceiro pedido de reenvio após a orientação abre uma pausa sem mandar mensagem nem e-mail. A visita pode pedir outro código após a expiração. A pausa não interfere em outra clínica nem muda as saídas da verificação oferecida no fluxo de visita.

## Contrato

- `GET /internal/brain-message/otp-silence` é autenticado entre serviços e responde `{"paused": bool}` para o par clínica e visita.
- `POST /internal/brain-message/inbound` responde `{"status":"paused"}` com 202, sem agendar trabalho, para texto e anexo durante a pausa. As entradas já enfileiradas e a abertura da conversa passam pela mesma proteção.
- O retorno da leitura de mensagens ganhou `paused`. O cartão do reenvio que abriu a pausa permanece disponível quando ela termina.
- A autoridade de identidade mantém o teto de emissão por destinatário e por visita. O limite da origem HTTP fica no brain-api.
- `workers/portal/identity.py::_send_otp_help` grava o cartão determinístico com um marcador constante no campo de endereço. O endereço entregue para exibição usa Fernet com expiração e chaves por clínica, visita e mensagem. Só a leitura do próprio paciente o apresenta, com `Cache-Control: no-store`. O histórico de IA e o console da clínica leem a versão persistida.
- A recuperação da cópia expirada consulta `GET /internal/brain-message/pending-otp/address` apenas ao compor o cartão. O envelope Fernet leva clínica e visita autenticadas e vence em 60 segundos. O endereço é novamente cifrado antes de guardar a cópia do cartão.
- O assistente livre e a ajuda de escolha retiram também os endereços do histórico Portal anterior à mudança. O texto preserva o restante da mensagem e menções sem domínio. A máscara cobre caracteres aceitos pelo formulário antigo, como asteriscos no endereço.
- `services/portal_otp.py::seal_queue_text` cifra o texto quando contém arroba antes de entrar no ARQ. O worker só mantém o texto legível pelo tempo da validação e do envio à autoridade de identidade. A coluna local do paciente deixa de espelhar uma digitação sem prova. Os contatos de conta confirmada continuam regidos pelo contrato de notificações já existente.
- Depois que o paciente recebeu os botões do código, uma recusa temporária de reenvio mantém o cartão disponível e conta para as três falhas. A mensagem só informa um reenvio depois do aceite. A falha na primeira emissão preserva as saídas existentes da visita.
- O job pós-agendamento do Portal e os turnos do chat usam o mesmo bloqueio temporário. O job aguarda em fila quando encontra um turno ativo e preserva a proteção da visita durante a espera pela junção. Os chamados já admitidos pela rota pública legada continuam sujeitos aos limites do emissor. O bloqueio dura 60 segundos e é renovado enquanto o turno roda: se o worker morrer no meio, a conversa destrava em até um minuto, e quem espera tem tentativas para mais que o turno mais longo (`VISIT_JOB_MAX_TRIES`).
- O envelope cifrado espera na fila até 24 horas, como qualquer outra mensagem.

## Configuração

| Ajuste | Valor padrão |
| --- | --- |
| `PORTAL_OTP_FAILURES_BEFORE_HELP` | 3 |
| `PORTAL_OTP_RESENDS_AFTER_HELP` | 3 |
| `PORTAL_OTP_PAUSE_SECONDS` | `[900,3600,21600]` |
| `PORTAL_OTP_RECURRENCE_TTL_SECONDS` | 86400 |
| `PORTAL_OTP_STATE_TTL_SECONDS` | 3600 |
| `PORTAL_OTP_EMAIL_TTL_SECONDS` | 900 |
| `PORTAL_OTP_PRESENTATION_KEY` | Chave Fernet dedicada, compartilhada entre o worker e o brain-api |

O worker e a API precisam da mesma chave Fernet que o serviço já usa. Se a cópia de exibição estiver indisponível, o cartão usa o marcador. Quando a autoridade confirma que o endereço da visita venceu, tocar em reenvio, ajuda ou retomar reabre a pergunta de e-mail na mesma conversa. A confirmação limpa contadores e a cópia do endereço que serve para novos cartões.

## Rollout

Sem migração na secretarIA. Subir o worker primeiro, pois ele aceita os argumentos antigos e o novo envelope cifrado. Em seguida, subir a API que produz o envelope. O brain-api e o Portal passam a usar o novo contrato depois da disponibilidade da API. No rollback do worker, retirar o produtor novo e drenar as mensagens cifradas que ainda estiverem na fila.

## TASK-111: resposta à pergunta do e-mail nunca fica em claro

No Portal, tudo o que é DIGITADO enquanto a conversa está em `FlowState.AWAITING_EMAIL` (também depois de "Mudar e-mail", no turno em que a espera vence e na resposta à oferta "quer continuar?"), aceito ou recusado, é gravado como `EMAIL_ANSWER_MASK` (`services/answer_masks.py`). A decisão é pelo estado, nunca pelo formato: o filtro de endereço não reconhece e-mail mal digitado. O texto real vive só na memória do turno (`parse_email`). Dessa resposta (e da resposta do pagador do sinal) não se extrai nome. Toques e o Sim/Não da oferta continuam legíveis. Código em `workers/turn_router.py`, testes em `tests/test_brain_message_email_capture_privacy.py`.

Publicação: o Portal precisa conhecer o marcador novo. Publique o Portal antes ou junto da secretarIA.

Limites conhecidos: e-mail mal digitado na etapa do código ou solto em outra conversa continua gravado; legenda de arquivo enviado durante a pergunta não é mascarada; texto sem "@" passa pela fila do arq sem cifra (os argumentos não vão para o log); linhas gravadas antes desta mudança não são reescritas.

## TASK-130: rejunção com o main de 2026-12-22

As TASK-109 e TASK-111 foram reaplicadas sobre o main atual. A primeira entrada de um paciente cadastrado saúda dentro do próprio turno (`workers/portal/open.py`, `_greet_visitor`), porque chamar o job de abertura esperaria pelo bloqueio que ela mesma segura.

O brain-api aceita três códigos por minuto por visita. Acima disso (429), a conversa continua esperando o código e o horário escolhido permanece, tanto em Reenviar código quanto depois de Mudar e-mail (`_continue_after_email_change`). Testes em `tests/test_booking_code_gate.py`.
