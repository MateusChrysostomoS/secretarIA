# CHECKPOINT: linha de apresentação própria (TASK-126)

Estado (2026-12-21): LOCAL; sem push, sem deploy. Migração `a7c3e9f1b5d2` (aditiva: `tenants.greeting_intro`,
nula) ANTES do código, e API + worker juntos.

A clínica pode reescrever a linha inteira "Sou a SecretarIA, assistente virtual..." da primeira mensagem. Nula =
texto de sempre. A moldura (aviso de IA e privacidade) continua fixa; o tamanho é limitado pelo espaço da
saudação. Montagem em `services/greeting_template.py`; leitura/gravação em `services/hub_configuration.py`
(`greeting_intro`, `_default`, `_max`). Em `services/context_completeness.py` a linha própria conta como o texto
da saudação, porque a tela deixa de mostrar o campo de descrição.
