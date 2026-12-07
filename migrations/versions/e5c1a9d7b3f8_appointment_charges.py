"""TASK-115 Plano 3: `appointment_charges` (billing ledger) + `appointment_billing_state`.

Two new tables, purely ADDITIVE: no existing table or column is touched, so the code that
predates this revision (the API or the worker, whichever is deployed first) ignores them and
keeps working. See models/appointment_charge.py for what each column means.

`appointment_billing_state` is a single-row table; this revision seeds the row
`id=1, enabled_since=NULL` (billing never turned on yet).

Deploy order: `alembic upgrade head` BY HAND, then `secretaria_api` + `secretaria-worker`
together, after brain-api (Plano 2). `APPOINTMENT_BILLING_ENABLED` stays off until the owner
turns it on (Plano 5).

Rollback: `alembic downgrade d3a7e1c5b9f2` drops both tables (losing the ledger: charges
already reported to brain-api stay there, but pending ones would never be sent).
"""

import sqlalchemy as sa
from alembic import op

revision = "e5c1a9d7b3f8"
down_revision = "d3a7e1c5b9f2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "appointment_charges",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column(
            "appointment_id",
            sa.Uuid(),
            sa.ForeignKey("appointments.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("void_reason", sa.String(length=32), nullable=True),
        sa.Column("event_id", sa.String(length=64), nullable=True),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claimed_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claim_token", sa.Uuid(), nullable=True),
        sa.Column("last_error", sa.String(length=32), nullable=True),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("voided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("appointment_id", name="uq_appointment_charges_appointment_id"),
        sa.CheckConstraint(
            "status IN ('pending', 'sent', 'void')", name="ck_appointment_charges_status"
        ),
        sa.CheckConstraint(
            "source IN ('agent', 'flow', 'code_gate', 'pix_before')",
            name="ck_appointment_charges_source",
        ),
    )
    op.create_index("ix_appointment_charges_tenant_id", "appointment_charges", ["tenant_id"])
    op.create_index(
        "ix_appointment_charges_pending",
        "appointment_charges",
        ["next_attempt_at"],
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )
    billing_state = op.create_table(
        "appointment_billing_state",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=False),
        sa.Column("enabled_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )
    op.bulk_insert(billing_state, [{"id": 1, "enabled_since": None}])


def downgrade() -> None:
    op.drop_table("appointment_billing_state")
    op.drop_index("ix_appointment_charges_pending", table_name="appointment_charges")
    op.drop_index("ix_appointment_charges_tenant_id", table_name="appointment_charges")
    op.drop_table("appointment_charges")
