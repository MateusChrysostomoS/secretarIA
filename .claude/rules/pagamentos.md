---
paths:
  - "src/secretaria/services/payments/**"
  - "src/secretaria/api/webhook*.py"
---
- Grave o evento do provedor antes de responder 200.
- Um pagamento conta uma vez, mesmo com o webhook repetido.
- Nenhum caminho estorna. Na dúvida sobre a cobrança, consulte o provedor e registre item de atenção.
