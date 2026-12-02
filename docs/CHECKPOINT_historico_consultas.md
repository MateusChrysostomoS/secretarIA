# CHECKPOINT — histórico de consultas da paciente para o painel do console (TASK-110, secretarIA)

**Data:** 2026-12-02 · **Branch:** `task/TASK-110-historico-consultas` (base `748091a`, LOCAL, sem push/deploy) ·
**Par no front:** `Brain-Message-Frontend/docs/CHECKPOINT_historico_consultas.md` · **Registro da tarefa:**
`tasks/TASK-110/TASK.md` (workspace BRAIN).

## 1. Por que existe

O painel "Contexto da paciente" do console de atendimento (Brain-Message-Frontend) precisa mostrar **todas** as
consultas da paciente — em qualquer situação, passadas e futuras — e, separadas, as que ela marcou **para outras
pessoas**. O hub não tinha nenhuma fonte por conversa para isso (o painel real só mostrava a identidade). Esta rota
é essa fonte. **Só leitura**: nada aqui grava.

## 2. O que entrou

| arquivo | papel |
|---|---|
| `src/secretaria/api/hub/conversations.py::list_conversation_appointments` | `GET /tenants/me/conversations/{conversation_id}/appointments`. Usa `_get_conversation` (404 com escopo de clínica, igual às outras rotas do roteador) e `get_agenda_viewer`; divide as linhas em `own` (`attendee_name` nulo) e `for_others`; loga **só contagens**. |
| `src/secretaria/services/patient_appointment_history.py::load_patient_history` | a consulta: `Appointment` da paciente da conversa, todas as situações, `start_at` mais novo primeiro (`id` só desempata), no máximo `HISTORY_LIMIT` (200) — lê 201 para saber se cortou. Nomes de profissional, unidade e convênio lidos **com filtro de clínica**. |
| `src/secretaria/schemas/conversation.py::ConversationAppointmentRead` / `ConversationAppointmentsRead` | o formato (§3). |
| `tests/test_hub_conversation_appointments.py` | 32 testes (algumas parametrizadas): contrato, divisão própria/outras, escopo por papel (inclusive o corte `truncated` de quem só vê a própria agenda e a linha sem profissional), isolamento de clínica, convênio, horário em aberto, sem token = 401. |

## 3. Contrato

`GET /tenants/me/conversations/{conversation_id}/appointments` (token do hub, como o resto de `/tenants/me/...`):

```json
{
  "own":        [ Row, ... ],
  "for_others": [ Row, ... ],
  "restricted": false,
  "truncated":  false
}
```

`Row = { id, status, service, start, end, professional_name, unit_name, insurance, attendee_name, open_until }`

- `status`: `scheduled | confirmed | rescheduled | cancelled | attended | no_show` (valor de
  `AppointmentStatus`; a tela é que dá a palavra). **Não há transição automática** para `attended`/`no_show`: uma
  consulta viva pode ter início no passado.
- `start` com fuso (UTC); `end` pode ser `null`. `service` vem de `appointment_type`; vazio vira `null`.
- `insurance`: o nome do convênio **da clínica** quando a marcação o resolveu (por id, então um convênio renomeado
  depois mostra o nome atual; inclui a linha de convênio do próprio médico), senão o texto que a paciente digitou;
  vazio = `null`. Convênio de outra clínica nunca dá nome.
- `attendee_name`: preenchido só nas marcadas **para outra pessoa** (`Appointment.attendee_name`, ver
  `services/attendee.py`); `null` = a própria paciente. Nome em branco conta como `null`.
- `open_until`: preenchido (com o próprio início da consulta, em UTC) **só enquanto a clínica mantém o horário "em
  aberto"** — TASK-101, "Liberar horário": a consulta continua viva (`status` segue `scheduled`/`confirmed`/
  `rescheduled`), mas o horário é oferecido a outras pacientes e a marcação é cancelada se alguém o pegar. É o mesmo
  predicado da agenda (`services/open_slot_state.py::open_until_of`: situação viva e `open_until` no futuro); `null`
  em consulta comum, em consulta que já começou e em toda situação encerrada. Sem ele o painel mostraria
  "Confirmada" para um horário que a clínica já pôs à venda (apontado na revisão independente).
- Ordem: `start` mais novo primeiro dentro de cada grupo (quem quiser "próximas primeiro" reordena no cliente — o
  console faz).
- Linha sem `start_at` fica de fora (nenhum escritor de consulta grava sem ele).
- Paciente sem consulta = `200` com listas vazias, não erro.

## 4. Quem vê o quê (a mesma regra da agenda)

- **Quem enxerga a clínica toda** (dono/gestor e secretária, segundo o brain-api): todas as consultas da paciente,
  inclusive as sem profissional.
- **Quem só enxerga a própria agenda** (`AgendaViewer.restricted`, `services/agenda_visibility.py`: os demais
  médicos): só as do **seu** profissional, e `restricted: true` avisa que a lista é parcial. Se esse usuário não é
  profissional desta clínica, não vê nenhuma (também com `restricted: true`).
- A **conversa** continua aberta a todos da clínica (como no resto do roteador); só o histórico é filtrado.
- `truncated: true` quando existem consultas mais antigas além do limite.

## 5. Segurança e privacidade

- Toda leitura filtra por `tenant_id` (consultas, profissionais, unidades, convênios): um id que aponte para outra
  clínica (linha corrompida/forjada) não resolve para nada, nunca para o nome de lá. Conversa de outra clínica ou id
  malformado → 404 (testado).
- Consulta é contexto de saúde e `attendee_name` é nome de terceiro: o serviço não loga nada; a rota loga só
  `own`/`for_others`/`restricted`/`truncated` em contagem.
- Sem dados de pagamento, lembrete ou contato no corpo.

## 6. Validação (worktree TASK-110, `BOT_ALLOWLIST_WA_IDS=""`)

- `uv run python -m pytest tests/test_hub_conversation_appointments.py` → 32 aprovados.
- Com as vizinhas (`test_hub_conversations.py`, `test_hub_conversations_my_patients.py`, `test_hub_role_gates.py`,
  `test_agenda_viewer.py`, `test_hub_events_visibility.py`, `test_hub_agenda_scope_actions.py`, `test_hub_deps.py`):
  **196 aprovados** (os 8 avisos são `DeprecationWarning` da constante 422 em `calendar.py` e no `fastapi`,
  anteriores a esta tarefa).
- Revisão independente (agente só de leitura, sem editar): nenhum defeito crítico ou alto. O médio (o teste do corte
  "sem profissional" passava pelo motivo errado) e o baixo-médio (horário "em aberto" lido como "Confirmada" — virou
  o campo `open_until`) foram corrigidos; os baixos viraram testes (sem token = 401, `truncated` de quem só vê a
  própria agenda, `end` nulo) ou documentação (consultas antigas sem `start_at`). O endurecimento de `patient_id`
  nulo ficou de fora de propósito: a coluna é `NOT NULL`. Registro em `tasks/TASK-110/REVIEW.md` (workspace BRAIN).
- `uv run ruff check` e `ruff format --check` nos 4 arquivos tocados: limpos. (Não rodei o `make lint` inteiro: o
  registro do workspace o dá como vermelho no HEAD por motivo anterior — não rodar `ruff format .`.)
- Não rodei a suíte completa do repo: a rota é aditiva, não toca modelo, migração, worker nem caminho de escrita.

## 7. Deploy

**Só a API.** Sem migração, sem mudança no worker, sem variável nova. Ordem: **esta API antes**, depois o
Brain-Message-Frontend. Enquanto a rota não existir, o painel do console diz "não foi possível carregar o histórico de
consultas agora" (o resto do painel não muda).

## 8. Pendências

- O limite de 200 e o corte por data são decisão minha (nenhuma paciente real chega perto); se um dia houver
  paginação, o envelope ganha cursor — `truncated` já sinaliza o corte.
- Nada marca `attended`/`no_show` sozinho: o histórico mostra a situação **gravada**, não deduzida.
- Consultas de antes da migração `e1a2b3c4d5e6` (2026-06-09) não têm `start_at` (a coluna entrou nula, sem
  preenchimento) e **não aparecem**; todos os escritores gravam a janela desde então. Se houver consulta dessa época
  num ambiente real, o painel diz "Nenhuma consulta até agora." sem ela. Sem clínica pagante hoje, não tratado.
- **Decisão minha, sem especificação:** quem só enxerga a própria agenda (médico) abre qualquer conversa, mas o
  histórico traz só as consultas do profissional dele e o painel avisa (`restricted`). É a leitura da regra da
  agenda (TASK-044 R7); se o dono quiser outra (ver tudo, ou bloquear a conversa), muda só `load_patient_history`.
- Só SQLite foi exercitado nos testes; no Postgres de produção (datas com fuso, enum, plano da ordenação por
  `start_at`; o filtro por paciente usa `ix_appointments_patient_id`) a rota ainda não rodou.
