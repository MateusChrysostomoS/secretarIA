# CHECKPOINT — ligar/desligar o cadastro de agenda de um médico (TASK-124)

Estado em 2026-12-14, branch `task/TASK-124-profissional-oculto` (a partir de `83fdd0d`): **LOCAL**, commits `7fe6483` (rota) e `45ab30d` (este checkpoint) mais os testes do
testador independente (commit seguinte), sem push, sem deploy. Decisão e desenho: `C:\TECH\BRAIN\tasks\TASK-124\SPEC.md` (aprovada pelo dono).
**Só a API muda**: sem migração, sem mudança no worker.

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
  `workers/shared/greeting.py` (nome na consulta existente). Exceção medida pelo testador: remarcar pelo botão do lembrete/IA, substituir e editar uma consulta procuram o médico no roster
  **ativo** (ver "Limites conhecidos").
- Escopo "todos" de propósito, não é escolha do paciente: `services/service_catalog.py`, `workers/shared/context_ingestion.py`, `services/tenant_config.py` (ambos já filtram).
- Cache de roster: nenhum (os "snapshots" são montados por turno a partir do banco).
- As consultas futuras do desligado ficam na agenda (decisão do dono; o desligamento não cancela nada).

## Limites conhecidos (testador independente, 2026-12-14)

Medidos por teste: `tests/test_tester_professional_active.py` (74) e `tests/test_tester_professional_hidden_patient_paths.py` (32). Os `test_observation_*` **fixam o comportamento
de hoje**: se o dono mudar a regra, inverta a asserção no mesmo commit (a docstring de cada um diz o quê). Tudo isto já valia quando o Hub desativa um médico; a TASK-124 só passa a
usar o mesmo desligamento para revogado/removido.

- **Único médico desligado e a clínica tem lista de serviços própria:** a secretária segue atendendo no **nível da clínica** (agenda geral, sem médico; "Pronto! Seu agendamento está
  confirmado." sem citar médico). Sem lista da clínica (serviços só no médico) responde "No momento não há serviços disponíveis para agendamento." Causa: `professional_units.clinic_servable`
  devolve True com roster ativo vazio (pensado para clínica que nunca teve médico). Por isso o aviso do Portal só promete que "os pacientes não terão médico para escolher".
- **Marcação em andamento com o médico que é desligado fica parada:** as mensagens seguintes caem na IA (nada é marcado com ele) e só a palavra "menu" destrava. Não é "segue pela consulta
  por id" (redação anterior deste documento): o id fica gravado mas o médico não está no roster ativo.
- **Marcação com código por e-mail (Portal) e médico desligado antes do código:** a conta é ativada, a marcação não é criada (conversa vai para uma pessoa; a reserva fica guardada).
- **"Remarcar" uma consulta já marcada com o médico desligado:** pelo menu funciona e o horário novo cai na agenda dele; pelo botão do lembrete e pela IA a conversa vai para uma pessoa.
  Cancelar funciona nos três caminhos. Falta uma política única (decisão do dono).
- **Substituir/editar uma consulta dele** não apaga o evento antigo da agenda dele (só log). Toque antigo em cartão/linha do médico cai na IA (seguro). Sinal Pix já pago para ele ainda vira
  consulta com ele (protege o dinheiro do paciente).
- `active` aceita `"false"`/`0`/`1` (conversão frouxa do Pydantic); inofensivo, `StrictBool` seria o endurecimento.

## Deploy (só com autorização do dono)

Ordem da TASK-124: migração `0050` (brain-api) → **secretarIA (só a API)** → brain-api → Portal. Se o brain-api subir antes desta API, revogar/remover recusam com `502` (falham fechado, nada muda).

## Validação

`BOT_ALLOWLIST_WA_IDS="" uv run python -m pytest tests/test_internal_provisioning.py` → 61 passam; `uv run ruff check` limpo nos 4 arquivos tocados (o `make lint` está vermelho no HEAD por formatação
antiga em `services/provisioning.py::connect_whatsapp`, fora desta tarefa). Testador independente: 106 testes novos (ver acima), mais 6 arquivos vizinhos = 250 passam; `ruff check` limpo.
Suíte inteira: ver `tasks/TASK-124/results/baseline.md` (base) e `results/final-validation.md` (depois).
