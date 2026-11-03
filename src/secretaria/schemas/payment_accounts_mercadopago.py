"""Response schema of the Mercado Pago connection endpoints (api/hub/mp_connect.py).

A WHITELIST by construction (tenant-secrets-encryption skill): nothing here can carry a token, a
code, a state or a ciphertext, and the endpoints build it field by field - never
`model_validate` from an ORM row.
"""

from pydantic import BaseModel, ConfigDict


class MercadoPagoConnectionOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider: str = "mercadopago"
    status: str  # connected | revoked
    incomplete_reason: str | None = None
    capabilities: dict[str, bool] = {}
