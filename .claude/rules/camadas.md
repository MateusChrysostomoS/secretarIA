---
paths:
  - "src/secretaria/**"
---
- `api/`: valida, chama um serviço e responde. Sem regra de negócio.
- `services/`: regra de negócio, usada pelo fluxo e pela IA. Disponibilidade vive só em `services/calendar.py` e `services/local_calendar.py`.
- `core/` não importa de `api/`, `services/` nem `ai/`.
- Prefira função pura que devolve o resultado, como `flow_router.route()`, e deixe quem chamou gravar e enviar.
- Subpasta só quando um domínio chega a 3 ou mais arquivos. Mudança de estrutura não vai junto com mudança de comportamento.
