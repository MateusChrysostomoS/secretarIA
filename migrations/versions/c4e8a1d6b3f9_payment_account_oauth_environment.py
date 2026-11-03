"""clinic_payment_accounts: oauth_environment (TASK-074, Mercado Pago)

One nullable VARCHAR(8) column, no backfill and no server default. It holds `test` or `prod`: the
Mercado Pago environment the clinic's account was connected in, written by the OAuth completion
from the platform setting (never inferred from a token prefix). NULL means unknown, and a webhook
for such an account never matches. Asaas rows keep NULL. Purely additive.

Deploy: migration first, then `secretaria_api` + `secretaria-worker` together.

Revision ID: c4e8a1d6b3f9
Revises: a7c3e9d1f5b2
Create Date: 2026-11-02 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c4e8a1d6b3f9"
down_revision: str | None = "a7c3e9d1f5b2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "clinic_payment_accounts",
        sa.Column("oauth_environment", sa.String(length=8), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("clinic_payment_accounts", "oauth_environment")
