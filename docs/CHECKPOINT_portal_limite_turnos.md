# Limite de mensagens do Portal — TASK-099

O worker aplica uma janela deslizante em Redis antes de gravar texto ou ações de cartão e antes de decidir se o turno precisa de IA. O limite fecha a parte da SecretarIA do achado S2-03. O controle de tráfego na borda do brain-api é independente.

| Configuração | Padrão |
|---|---|
| `PORTAL_RATE_LIMIT_MAX_MESSAGES` | 10 mensagens por identidade em cada clínica |
| `PORTAL_RATE_LIMIT_UNVERIFIED_MAX_MESSAGES` | 60 mensagens somadas por clínica para identidades ainda sem verificação |
| `PORTAL_RATE_LIMIT_WINDOW_SECONDS` | Janela móvel de 60 segundos |
| `PORTAL_RATE_LIMIT_SILENCE_SECONDS` | Silêncio de 60 segundos após exceder a cota |

Cada chave contém o UUID da clínica. A cota individual usa também um hash do identificador usado pelo Portal. Redis atualiza cada janela atomicamente com o próprio relógio. O primeiro excesso ativa o silêncio. Mensagens recusadas durante o silêncio não prorrogam seu prazo.

Depois da cota individual, o worker consulta o estado da identidade no brain-api. Só a verificação explícita dispensa a cota coletiva. Uma consulta indisponível aplica a cota coletiva. Uma falha no limitador Redis interrompe o turno antes da gravação. A consulta de identidade adiciona uma chamada interna aos turnos dentro da cota individual, inclusive quando a clínica já atingiu a cota coletiva.

## Comportamento para o paciente

O pedido aceito pela fila mantém o comportamento assíncrono da API. Se o worker recusar por excesso, fica em silêncio e não cria mensagem pendente de resposta. Isso segue o comportamento do WhatsApp ao exceder sua própria cota e evita gerar uma enxurrada de avisos. O registro do bloqueio contém clínica e contagem, sem conteúdo ou identificador do paciente.

Anexos mantêm a cota pré-upload. O ramo de anexos e legendas termina com um recibo fixo antes da execução da IA, e preservar esse caminho evita abandonar arquivos já enviados pela API. Abrir o Portal gera uma saudação fixa. A seleção entre Claude e OpenAI acontece dentro do agente, depois da admissão do turno.

## Aplicação

O código roda em `workers/portal/inbound.py::process_brain_message_inbound`, no contexto que o arq injeta nos jobs. O formato da fila e o contrato HTTP são compatíveis entre versões. A proteção entra em vigor quando a nova versão do **worker** estiver ativa. API e worker são serviços separados e devem receber a mesma versão em uma publicação autorizada. A mudança dispensa migração.

## Validação

Os testes cobrem o bloqueio da terceira mensagem quando o limite é dois, com um agente simulado e conferência das mensagens persistidas. Também cobrem visitas distintas somadas na clínica, isolamento de chaves, conta verificada sob excesso de visitas anônimas, expiração da janela e do silêncio, falha do Redis e preservação do caminho de anexos.

A suíte completa teve 10.938 aprovações, 132 pulados e uma falha esperada. As três falhas inesperadas da suíte, em remarcação paga e cobrança por unidade, foram reproduzidas no checkout limpo do `main` de base. O lint geral apresentou os mesmos erros do baseline. O `ruff check` passou nos arquivos Python da mudança.
