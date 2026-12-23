---
paths:
  - "src/secretaria/workers/**"
  - "tests/test_workers_layering.py"
  - "tests/test_channel_branches.py"
---
- `shared/` importa só de `shared/`. `whatsapp/` e `portal/` não se importam. `turn_router.py` e `orchestrator.py` conhecem os dois.
- Código neutro não compara canal: lê `shared/channel_policy.py`. Para mudar um canal, mude o campo da política e o teste que o fixa.
- `tasks.py` só reexporta.
