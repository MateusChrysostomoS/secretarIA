# CHECKPOINT — "Nova consulta" da clínica e oferta de revisão (TASK-112)

**Estado (2026-12-04):** construído, testado e na `main`. Deploy feito pelo dono; ainda não confirmado em produção.
**Não tem migração** (a brain-api tem duas: 0043 e 0044). API e worker sobem juntos, depois da brain-api da mesma task.
Registro completo: `C:\TECH\BRAIN\tasks\TASK-112\TASK.md`.

## 1. A clínica cria a consulta (`api/hub/consultations.py` → `services/staff_consultation.py`)

- `GET /tenants/me/calendar/consultation-terms?service=&professional_id=&unit_id=` →
  `{duration_min, price, units, unit_required, insurances}`: o que aquele serviço é com aquele profissional naquela
  unidade. Duração e preço nunca vêm da tela.
- `POST /tenants/me/calendar/consultations` `{patient_ref, service, professional_id?, start, unit_id?, insurance?,
  notes?, allow_overlap}`. `patient_ref` é o id do paciente na brain-api, que é perguntada **a cada** marcação
  (`brain_patients.fetch_registered_patient`): só paciente cadastrado naquela clínica é aceito.
- Recusas em `detail:{code,message}`, com a frase em português. `allow_overlap` ("Marcar mesmo assim") só vence
  `slot_unavailable`: horário ocupado, passado ou fora do expediente. Nunca vence um horário com Pix em aberto.
- Primeiro o evento na agenda, depois todas as linhas numa transação; se as linhas falham, o evento é desfeito. Dois
  cliques ao mesmo tempo criam uma consulta só (trava na linha do paciente).
- `POST /tenants/me/calendar/appointments` continua para consoles antigos.

**Observação da clínica.** Sem coluna nova: fica na descrição do evento, depois de "Observações:"
(`services/event_notes.py`, até 1000 caracteres). Acompanha o evento em toda troca de agenda (médico, remarcação do
paciente, da equipe e por pagamento). Se o evento antigo não puder ser lido, a troca segue sem a observação. A leitura
de disponibilidade usada pela IA nunca a traz.

**Convênio, clínica sem modo escolhido:** o médico que nunca personalizou aceita os planos da clínica, igual ao chat
(a equipe não pode ser mais restrita que o paciente).

## 2. A pergunta da revisão (`services/revision_offer.py`, `workers/shared/revision_offer.py`)

- Só na clínica cujo nome guardado é exatamente `Instituto Gicovate`, com os serviços `Primeira Consulta` e `Revisão`.
- Vale depois do **fim** da consulta, sem prazo máximo, quando o paciente entra no Portal ou escreve depois de um
  silêncio. Não é envio espontâneo e não interrompe uma marcação em curso.
- Repete até haver resposta. "Respondida" = existe a mensagem do paciente com o botão da oferta, tocado ou digitado;
  nada é gravado para isso. Uma resposta encerra também as primeiras consultas mais antigas da mesma pessoa.
- **Sim** → marcação com Revisão, o mesmo médico e a mesma pessoa já escolhidos: faltam unidade (se houver várias),
  convênio, dia e hora. Desistir no meio conta como respondida. **Não** → "Como posso te ajudar?" com Agendar / Outro.
- Consulta para outra pessoa: o nome dela vai na mensagem. A IA recebe o histórico já pseudonimizado
  (`pii_pseudonymization.load_pseudonymizer`).
- Não conta: consulta cancelada, falta, ou quem já tem revisão marcada ou feita (inclusive suspensa por um Pix).

**Para outra clínica ganhar isto** troque a comparação de nome por uma configuração: hoje renomear a clínica desliga a
pergunta em silêncio.

## 3. O cartão de confirmação para na 1ª resposta — TODAS as clínicas

`MAX_ENTRY_CARD_CONFIRMATIONS` passou de 3 para 1 (decisão do dono, 2026-12-03). Os lembretes de 1 dia e de 1 hora não
mudaram.

## 4. Correção que veio junto: horário de atendimento no fuso da clínica

`CalendarService.is_slot_free` comparava um instante em UTC com o expediente como se fosse a hora local. Pela clínica,
9h era recusado e 12h (almoço) aceito. A falha é anterior à task e, pelo código, atingia também a **edição de consulta
pela equipe** (`staff_appointment_edit`) e a troca de serviço paga (`payments/service_change`). O chat do paciente já
usava a hora local. Teste: `test_calendar_edit_methods.py` (mesmo horário, nos dois fusos).

## 5. Paciente cadastrado aparece no Chat, e o aceite fica pendente

- `POST /internal/brain-message/registered-patients {tenant_id, external_id, name, email}` (chamada pela brain-api) cria
  paciente e conversa **vazia** (`services/clinic_patients.py`). Nada é enviado. O que o paciente já contou nunca é
  sobrescrito. O hub devolve `created_at` para o console ordenar a conversa sem mensagem.
- Um aceite por **conta**: `IdentityState.VERIFIED_TERMS_PENDING` = e-mail provado, "Concordo" nunca dado em clínica
  nenhuma. Ordem: saudação → termos → (tocou "Concordo") agradecimento + o que cabe ao paciente: cartão da consulta,
  pergunta da revisão ou menu. Nada com botão fica sem resposta acima dos termos. Só Portal; o WhatsApp não mudou.
- O aceite vai para a brain-api (`report_terms_acceptance`); se ela não responder, o paciente segue e a conta será
  perguntada de novo em outra clínica.
- Uma conversa "começou" (`portal/open.py::_BEGUN`) quando o paciente escreveu ou uma pessoa da clínica assumiu. Lembrete
  e aviso automático da agenda (assinado como a clínica) não contam: não escondem mais a saudação e os termos.
- Pessoa da clínica atendendo: o robô não saúda por cima (`open` e `merge`). Quando ela devolve a conversa, a próxima
  entrada saúda.
- "📩 Mudar e-mail" só é oferecido enquanto o e-mail não foi provado (`_email_can_change`).

## 6. Testes e prova

`tests/test_portal_terms_and_registered_patients.py` cobre a seção 5. Visto no navegador: cadastrar → aparece no Chat;
entrar → termos → "Concordo" → cartão da consulta (futura) ou pergunta da revisão (passada); segunda clínica sem termos;
aviso "a clínica alterou sua consulta" antes da primeira entrada. Só por teste automático: clínica atendendo em pessoa
antes da primeira entrada.


`tests/test_staff_consultation.py`, `test_revision_offer.py`, `test_brain_patients.py`, e casos novos nos de agenda e de
trocas com sinal. No navegador, com dados sintéticos: criar, recusar, insistir, Sim, Não, repetir até responder, e outra
clínica sem a pergunta. **Só por teste automático:** consulta para outra pessoa, WhatsApp e Google Agenda.

### Bloquear vários dias e todos os profissionais

`POST /tenants/me/calendar/blocks/batch` (`services/clinic_blocks.py`) com `windows` (1 a 31), `professional_id` ou
`everyone`: um bloqueio por dia em cada agenda, tudo ou nada. As agendas são escritas ao mesmo tempo, cada uma um dia por
vez. Uma recusou: as outras param, o já escrito é desfeito e a resposta (502 `block_all_failed`) diz de quem foi; se
alguma não pôde ser desfeita, diz para conferir a agenda. Rota própria de propósito: um servidor antigo responde 404 em vez
de bloquear só um dia ou só a agenda da clínica. Quem só vê a própria agenda recebe 403 ao pedir todos ou outro
profissional. Consultas já marcadas ficam.
Testes em `tests/test_hub_calendar_owner_agenda.py`.

### Remover bloqueio

`POST /tenants/me/calendar/blocks/remove` com `{appointment_ids}` (`clinic_blocks.remove_blocks`): apaga o evento de cada
agenda e marca a linha como cancelada, sem avisar ninguém. Antes de tocar em qualquer agenda confere todos os ids: de outra
clínica ou fora da visão de quem pede, 404; de consulta, 409 `not_a_block`. Não é tudo ou nada: cada agenda liberada fica
liberada, a resposta (502 `block_remove_failed`) diz de quem falhou e repetir o pedido só mexe no que sobrou.

### Consulta sem paciente vinculado (TASK-133)

`appointments.contact_name` / `contact_email` (migração `c5e8a2f4d7b1`), só com `patient_id` nulo. `POST` de criação aceita
`patient_ref` ou `contact_name`, nunca os dois. `services/unlinked_consultation.py`: `GET /consultations/unlinked`,
`PUT /consultations/{id}/contact`, `POST /consultations/{id}/link`. O vínculo só aceita paciente cadastrado na clínica
(conferido na brain-api), apaga os dois campos e então planeja os lembretes. As três rotas ignoram de propósito a visão
restrita do médico (pedido do dono). O e-mail guardado não é verificado: não usar para enviar nada. A exclusão de dados do
paciente apaga também os contatos com o e-mail dele. No vínculo, o nome da brain-api vale em todos os
lugares (paciente, agenda e título do evento), acima do digitado e de um nome antigo daqui: a clínica nunca renomeia o
paciente. Só quem não tem nome na Brain fica com o que a clínica deu. Testes em `tests/test_unlinked_consultation.py`.

## 7. Pendências

- Entre o deploy da brain-api e o do worker, um aceite pode não ser repassado e ser pedido de novo em outra clínica: manter
  o intervalo curto.

- Conferir em produção a grafia exata do nome da clínica e dos dois serviços (o banco de produção não foi consultado).
- Texto legal do consentimento de quem é cadastrado pela clínica.
