# CHECKPOINT — "Nova consulta" da clínica e oferta de revisão (TASK-112)

**Estado (2026-12-03):** construído, testado e commitado na branch `task/TASK-112-consulta-revisao`. Sem push,
sem deploy. **Não tem migração.** API e worker sobem juntos, depois da brain-api da mesma task.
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

## 5. Testes e prova

`tests/test_staff_consultation.py`, `test_revision_offer.py`, `test_brain_patients.py`, e casos novos nos de agenda e de
trocas com sinal. No navegador, com dados sintéticos: criar, recusar, insistir, Sim, Não, repetir até responder, e outra
clínica sem a pergunta. **Só por teste automático:** consulta para outra pessoa, WhatsApp e Google Agenda.

## 6. Pendências

- Conferir em produção a grafia exata do nome da clínica e dos dois serviços (o banco de produção não foi consultado).
- Texto legal do consentimento de quem é cadastrado pela clínica.
