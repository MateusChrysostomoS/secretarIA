---
paths:
  - "src/secretaria/ai/**"
  - "tests/golden/**"
---
- Regra de mascaramento muda no `pseudonymize-core`, não aqui. O guard do limite de ferramenta é simétrico (`ai/pii.py`): o que entra mascarado sai desmascarado.
- Prompt sem fato de clínica.
- Mudança de prompt roda os testes golden.
