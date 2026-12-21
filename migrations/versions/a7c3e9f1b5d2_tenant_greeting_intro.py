"""tenants.greeting_intro: the clinic's own presentation line in the greeting (TASK-126).

Nullable, no default: NULL is the product's default line, so no clinic changes what it says.
Run BEFORE the API and the worker that map the column.

Revision ID: a7c3e9f1b5d2
Revises: e5c1a9d7b3f8
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c3e9f1b5d2"
down_revision: str | Sequence[str] | None = "e5c1a9d7b3f8"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tenants", sa.Column("greeting_intro", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("tenants", "greeting_intro")
