# secretarIA

Backend da secretária virtual: conversa, agenda, lembretes e sinal. FastAPI + worker arq + Redis + LangGraph + Postgres. Canal liberado hoje: o Portal. O WhatsApp está construído e travado (`services/operating_channel.py`).

## Comandos
- Instalar: `uv sync`
- Testes: `uv run python -m pytest` (com `BOT_ALLOWLIST_WA_IDS=""`)
- Lint: `uv run ruff check .`. Não rode `ruff format .`: reformata arquivos que já estavam fora do padrão.

## Deploy
- API e worker são dois serviços, implantados à mão. É o worker que responde ao paciente: mudança em `workers/`, `services/` ou `ai/` só vale depois do deploy dele.
- `GET /build` compara os dois (`deploy_parity`). `unknown` não quer dizer igual.
- Migração roda à mão, antes do código novo dos dois serviços. Se travar, procure conexão "idle in transaction".
- Ao endurecer a leitura de uma variável compartilhada, ajuste nos dois serviços. `CORS_ALLOW_ORIGINS` aceita lista JSON ou vírgulas.

## Armadilhas de teste
- A suíte usa SQLite, que não impõe tamanho de `VARCHAR`; o Postgres impõe.
- Alguns testes de horário falham entre 00h e 03h UTC, e dois falham só na suíte longa. Rode isolado antes de culpar a mudança.

## Organização
- `api/` → `workers/` → `services/` e `ai/` → `models/` → `core/`, nessa direção.
- Configuração só por `config.py::Settings`.
- O fluxo com botões resolve primeiro; a IA é o último recurso.
- Regras por parte do código: `.claude/rules/`.

## Decisões
- Nenhum fato de clínica dentro de `ai/prompts.py`: cada clínica se configura pelo Contexto.
- Segredos por clínica só cifrados, decifrados em `services/tenant_config.py`. Nunca logar nem devolver.
- A IA não afirma verificação nem pagamento sem a ferramenta no mesmo turno (`services/sensitive_claim_guard.py`), e não vê dado de outro paciente.
- O sinal faz parte do produto. A plataforma nunca estorna: cobrança paga sem consulta vira item de atenção.
- A conversa de qualquer pessoa fica salva para a clínica, com o e-mail, mesmo sem código. Só o código de 6 dígitos e o dado do pagador são mascarados.
- Ajuda do código: "Não recebi o código" e pausa por conversa de 15 min, 1 h e 6 h (`services/portal_otp.py`).
- Só o Pix segura horário; o código por e-mail não.
- Ordem do Agendar: serviço, médico, unidade, convênio, dia.
- A secretária atende só com pelo menos uma unidade de endereço completo.
- Secretária edita o Contexto, menos pagamentos.
- Clínica sem pagamento: a secretária não conversa; um aviso neutro por dia.
- `ai_draft_v2` fica desligado por padrão.

## Documentação
`docs/` é a fonte; índice em `docs/README.md`. Atualize depois de validar. Contrato do canal: `brain-api/docs/PORTAL_MESSAGING_API.md`.

Texto anterior deste arquivo: `_arquivo/2026-12-22/CLAUDE-antigo.md` (histórico; não seguir).
