# CHECKPOINT — ligar/desligar o cadastro de agenda de um médico (TASK-124)

Estado em 2026-12-14, branch `task/TASK-124-profissional-oculto` (a partir de `83fdd0d`): **LOCAL**, commit `7fe6483`, sem push, sem deploy. Decisão e desenho:
`C:\TECH\BRAIN\tasks\TASK-124\SPEC.md` (aprovada pelo dono). **Só a API muda**: sem migração, sem mudança no worker.

## Por que existe

Na Equipe do Portal, quem teve o acesso **revogado** ou foi **removido da clínica** não pode ser oferecido ao paciente. A fonte única do que o paciente escolhe é a
tabela de profissionais da secretarIA (`Professional.is_active`, lida por `list_active_professionals`); o brain-api, que decide revogar/remover, precisa de uma chamada
interna para desligar (e depois religar) esse cadastro. **Falha fechada** no brain-api: se esta chamada não responde, revogar/remover recusam (`502 secretaria_unavailable`) e nada muda.

## Contrato (interno, chave interna como as outras rotas de `api/internal_provisioning.py`)

`PUT /internal/tenants/{tenant_id}/professionals/{professional_id}/active`

- Corpo: `{"active": bool, "only_if_unconfigured_invitee": bool = false}` (`ProfessionalActiveIn`).
- Resposta `200`: `{"professional_id", "is_active", "was_active", "changed"}` (`ProfessionalActiveOut`).
- **Desligar** (`active=false`): o médico sai de toda lista que o paciente escolhe; **nada é apagado** (consultas, horários, serviços, conversas ficam); não consulta o plano;
  idempotente (`changed=false` na segunda vez).
- **Ligar** (`active=true`): só quando estava desligado pede a vaga ao plano e **devolve a recusa como veio** — `403 multi_professional_not_entitled`, `409 professional_limit_reached`,
  `503` se o plano não pôde ser verificado; depois do commit prepara a agenda compartilhada da pessoa (só se mudou, mesmo caminho do primeiro cadastro).
- `only_if_unconfigured_invitee` (só com `active=false`): desliga **apenas** quem é convidado sem preparo (`requires_self_setup` e ainda não pronto); proprietário, médico antigo e
  convidado já pronto ficam intocados (resposta com `changed=false`). Serve ao brain-api para linhas de convite antigas, cuja origem do cadastro não foi gravada.
- Cadastro de **outra clínica** ou inexistente → `404 Unknown professional`, nada tocado. Só ids no log (nunca nome nem e-mail).

## Onde está

`schemas/internal_provisioning.py` (`ProfessionalActiveIn/Out`) · `services/provisioning.py` (`ProfessionalActiveResult`, `set_professional_active`) ·
`api/internal_provisioning.py` (`internal_set_professional_active`) · testes em `tests/test_internal_provisioning.py` (61 passam; inclui autenticação, outra clínica, plano recusando e a
regra do convidado sem preparo).

## Auditoria dos caminhos do paciente (2026-12-14)

Critério: nenhum caminho que **apresenta lista de escolha** ao paciente ignora `Professional.is_active`, e nenhum cache de roster fica entre o cadastro e a lista.

- Oferecem médico ao paciente — todos passam por `list_active_professionals` (filtra `is_active`; marca `booking_blocked` para convidado ainda sem preparo): `plugins/multi_professional.py`,
  `workers/orchestrator.py`, `workers/tasks.py`, `workers/shared/*` (ações, edição, reserva, sinal, rascunho, simulação, saudação, troca, sentinelas, mudança de serviço),
  `services/revision_offer.py`, `services/professional_units.py`.
- Só consultam por id (consulta já marcada; o médico desligado continua achável **de propósito**): lembretes, notificações, `calendar_sync`, `agenda_linking`, edição pela equipe,
  `workers/shared/greeting.py` (nome na consulta existente).
- Escopo "todos" de propósito, não é escolha do paciente: `services/service_catalog.py`, `workers/shared/context_ingestion.py`, `services/tenant_config.py` (ambos já filtram).
- Cache de roster: nenhum (os "snapshots" são montados por turno a partir do banco).
- **Limite conhecido:** o paciente que já está no meio de uma reserva com um médico desligado nesse minuto segue pela consulta por id — igual ao que acontece hoje quando um médico é
  desativado no Hub. As consultas futuras do desligado ficam na agenda (decisão do dono; o desligamento não cancela nada).

## Deploy (só com autorização do dono)

Ordem da TASK-124: migração `0050` (brain-api) → **secretarIA (só a API)** → brain-api → Portal. Se o brain-api subir antes desta API, revogar/remover recusam com `502` (falham fechado, nada muda).

## Validação

`BOT_ALLOWLIST_WA_IDS="" uv run python -m pytest tests/test_internal_provisioning.py` → 61 passam; `uv run ruff check` limpo nos 4 arquivos tocados (o `make lint` está vermelho no HEAD por formatação
antiga em `services/provisioning.py::connect_whatsapp`, fora desta tarefa). Suíte inteira: ver `tasks/TASK-124/results/baseline.md` (base) e `results/final-validation.md` (depois).
