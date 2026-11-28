# Limite de mensagens do Portal — TASK-099

O worker aplica uma janela deslizante em Redis antes de gravar mensagens de texto/toques em cartão e antes de decidir se o turno chama a IA (`ai/graph.py::run_agent` ou `ai/scoped_help.py`). O limite fecha o lado SecretarIA do achado S2-03 da TASK-095; o limite na borda do `brain-api` (`TASK-098`) é independente e complementar.

| Configuração | Padrão | Comportamento com `<= 0` |
|---|---|---|
| `PORTAL_RATE_LIMIT_MAX_MESSAGES` | `10` mensagens por identidade em cada clínica | Desliga o teto individual |
| `PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES` | `60` mensagens somadas por clínica para visitantes não verificados | Desliga o teto coletivo de anônimos |
| `PORTAL_RATE_LIMIT_WINDOW_SECONDS` | Janela móvel de `60` segundos | Desliga o limitador do Portal |
| `PORTAL_RATE_LIMIT_SILENCE_SECONDS` | Silêncio de `60` segundos após exceder a cota | Mantém só a janela móvel, sem chave extra de silêncio |

## Chaves, isolamento por clínica e desempenho

Todas as chaves usam o prefixo `ratelimit:portal:{<tenant_id>}`:

- `ratelimit:portal:{<tenant_id>}:subject:<sha256(external_id)>:{window,silence}` — teto por paciente/visita dentro da clínica; o hash evita gravar o handle cru no Redis.
- `ratelimit:portal:{<tenant_id>}:unverified:{window,silence}` — teto compartilhado da clínica para visitantes que ainda não provaram e-mail.
- `ratelimit:portal:{<tenant_id>}:verified:<sha256(external_id)>` (TTL de 5 min) — cache positivo quando `services/pending_identity.py::probe_identity` confirma `IdentityState.VERIFIED`, evitando uma chamada HTTP interna ao `brain-api` em cada turno subsequente de um paciente já logado.
- `ratelimit:portal:{<tenant_id>}:blocked_unclaimed:<sha256(external_id)>` (TTL igual ao restante do silêncio da clínica) — evita repetir `probe_identity` quando uma visita sem e-mail (`PENDING_UNCLAIMED`/`UNKNOWN`) insiste durante o silêncio coletivo (como o turno não rodou, ela não pode ter registrado e-mail nesse intervalo).

A janela móvel usa o relógio do próprio Redis (`TIME` + `ZREMRANGEBYSCORE` + `ZCARD` + `ZADD`) num único `EVAL` atômico. Tentar enviar durante o silêncio não prorroga o prazo. Apenas `IdentityState.VERIFIED` isenta a identidade da cota coletiva; uma falha em `probe_identity` cai em `UNAVAILABLE` e aplica a cota coletiva.

## Escolha de produto: silêncio e fail-open em falha do Redis

1. **Silêncio ao estourar (sem aviso fixo):** no canal Brain-Message, enviar qualquer mensagem significa gravar uma linha `OUTBOUND` na tabela `messages` (`services/channel_sender.py::BrainMessageSender`), que aparece também no console da equipe. Responder com um aviso fixo a cada excesso permitiria a um atacante encher o banco e poluir o console da clínica. Por isso, igual ao WhatsApp (`workers/whatsapp/inbound.py::_handle_patient_messages`), o excesso retorna antes de `_persist_brain_message_inbound` e de `_send_bot_reply`: nenhuma mensagem de entrada fica pendente de resposta, nenhum turno de IA roda e nenhum texto/identificador do paciente vai para o log (`portal_rate_limited` registra apenas `tenant_id`, `scope` e `count`).
2. **Fail-open se o Redis estiver ausente ou falhar:** como a rota `POST /internal/brain-message/inbound` já respondeu `202 Accepted` antes do worker rodar, descartar em falha transitória do Redis perderia silenciosamente a mensagem de um paciente real sem chance de reenvio automático. Igual a `workers/whatsapp/rate_limit.py::_is_rate_limited` e `services/turn_safety_net.py::fallback_allowed`, uma exceção do Redis registra `portal_rate_limit_check_failed` (`tenant_id` e `error_type`) e deixa o turno seguir.
3. **Anexos e outros caminhos do Portal:** anexos (`attachment is not None`) já passam por consentimento LGPD e cota diária de bytes antes do upload na API e terminam em recibo fixo sem IA (`workers/portal/attachments.py`), portanto não passam por este limitador para não deixar objetos órfãos no R2. As rotas `open`, `enter` e `merge` enviam apenas saudações/cartões determinísticos e nunca acionam a IA.
4. **Fallback Claude → OpenAI:** a escolha de provedor (`ai/chat_model.py::provider`) acontece dentro de `run_agent` e `scoped_help`, ambos a jusante de `workers/portal/inbound.py::process_brain_message_inbound`, portanto todo provedor compartilha o mesmo limite.

## Aplicação e deploy

O controle vive em `workers/portal/inbound.py::process_brain_message_inbound`. Não há migração de banco e a assinatura do job arq não mudou (compatível entre versões durante rollout). Lembrete operacional obrigatório: `secretaria_api` e `secretaria-worker` têm deploys separados, e esta proteção só entra em vigor quando o **`secretaria-worker`** é atualizado (publique os dois juntos quando autorizado para manter `deploy_parity=match`).
