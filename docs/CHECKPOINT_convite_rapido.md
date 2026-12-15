# CHECKPOINT — Convite da Equipe mais rápido: agenda e ligação depois da resposta (TASK-125, secretarIA)

Estado em 2026-12-15: **no `main`** (commit `c660730`, a partir de `bcf8767`; enviado a pedido do dono), **sem deploy** — o deploy é do dono. Registro da tarefa: `tasks/TASK-125/TASK.md` (workspace BRAIN). Lado do brain-api: `docs/CHECKPOINT_convite_rapido.md` do brain-api.

## Ordem de deploy (só com autorização do dono)

**secretarIA (só a API — o worker não muda)** → brain-api → Portal. Sem migração, sem variável nova. Qualquer ordem funciona: o brain-api novo diante de uma secretarIA antiga manda um campo que ela ignora (o convite fica lento como era, porém correto); esta secretarIA diante do brain-api antigo nunca recebe o campo e responde como sempre.

## O que muda

- **`POST /internal/tenants/{tenant_id}/professionals`** (`api/internal_provisioning.py::attach_professional`) aceita **`defer_followups`** em `ProfessionalAttachIn` (`schemas/internal_provisioning.py`), opcional, padrão `false`.
  - **Sem a flag** (onboarding, auto-vínculo, tudo que existia): idêntico a antes — registra, prepara a agenda secundária do Google (clínica de conta compartilhada) e tenta ligar à agenda da pessoa **antes** de responder.
  - **Com a flag** (só o convite de médico da Equipe, vindo do brain-api): registra, faz `commit`, **responde** (`ProfessionalAttachOut`: `professional_id`, `created`, sem campo novo) e só então roda `services/professional_followups.py::finish_professional_registration` pelo `BackgroundTasks`.
- **`finish_professional_registration`** (novo) faz exatamente o que o caminho síncrono fazia, um instante depois: relê o cadastro **dentro da clínica** (id velho ou de outra clínica não faz nada), `prepare_shared_professional_calendar` numa sessão e `try_link_professional` em outra; um passo falhar não impede o outro; **nunca levanta** e só registra `professional_followup_failed` com `step`, ids e `code=<tipo do erro>` (o texto do erro pode carregar nome/e-mail: LGPD).
- **`core/database.py::session_factory_of(session)`**: fábrica de sessões na mesma base da requisição (`session.bind`, `expire_on_commit=False`) — o FastAPI só fecha a sessão da requisição **depois** das tarefas de fundo; aqui ela já fez o `commit` e não guarda transação, e o job usa sessões próprias (revisão independente, 2026-12-15).

## Limites conhecidos

- O Google e a ligação da agenda passam a acontecer **depois** do aviso de "cadastrado": por alguns segundos o médico novo ainda não tem agenda secundária nem ligação. Se o processo cair nesse intervalo, os dois passos não rodam para esse cadastro. Eles já eram "melhor esforço" (falha neles nunca derrubou o cadastro): a ligação é retomada por `POST /tenants/me/agendas/sync`, por `scripts/reconcile_agendas.py` e pelo cron de reconciliação da agenda; a agenda secundária do Google, quando o Google falhava, já podia ficar sem ser criada e é preparada de novo quando o cadastro é ativado outra vez.
- O job pode rodar antes ou depois de o brain-api gravar o convite — tanto faz para a ligação: `sync_tenant_agendas` só liga quem o brain-api **lista**, e o brain-api só lista quem aceitou (convite pendente não entra), então o resultado é o mesmo nas duas ordens. Se o convite for cancelado antes de a agenda secundária ser criada, o passo não cria nada (confere `is_active`); cancelar durante a chamada ao Google pode deixar uma agenda secundária sobrando, que é reaproveitada se a pessoa for convidada de novo.
- Ganho esperado (a confirmar em produção depois do deploy): o registro do médico deixa de custar ≈ 3–4 s dentro do convite.

## Testes

`tests/test_internal_provisioning.py`, seção "TASK-125: defer_followups" (8 testes): responde primeiro e só depois roda agenda + ligação; sem a flag continua inline e sem tarefa agendada; por HTTP a agenda compartilhada continua sendo preparada; falha do Google mantém o cadastro; cadastro/clínica desconhecidos ou de outra clínica não fazem nada; o passo da agenda estourar não impede a ligação; o job nunca levanta (nem se a fábrica de sessões falhar); `session_factory_of` usa o mesmo banco e `expire_on_commit=False`.
