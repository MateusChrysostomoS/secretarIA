"""appointments.contact_name / contact_email: a consultation nobody is linked to yet (TASK-133).

Nullable, no default: every existing consultation keeps NULL and reads exactly as before.
Run BEFORE the API and the worker that map the columns.

Revision ID: c5e8a2f4d7b1
Revises: a7c3e9f1b5d2
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c5e8a2f4d7b1"
down_revision: str | Sequence[str] | None = "a7c3e9f1b5d2"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("appointments", sa.Column("contact_name", sa.String(length=120), nullable=True))
    op.add_column("appointments", sa.Column("contact_email", sa.String(length=254), nullable=True))


def downgrade() -> None:
    op.drop_column("appointments", "contact_email")
    op.drop_column("appointments", "contact_name")
