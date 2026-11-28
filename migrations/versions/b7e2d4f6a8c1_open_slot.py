"""TASK-101: "Liberar horário" leaves the consultation OPEN ("horário em aberto").

* `appointments.open_until` (timestamptz, NULL): set to the consultation's start when the clinic
  releases it; while it is in the future the live row is "em aberto" - it stays on the clinic's
  agenda but no longer blocks the slot for a new booking (services/open_slot_state.py, the one
  predicate). NOT a new `appointment_status` value: the native enum is read in many places.
* `appointments.open_taken_at` (timestamptz, NULL): another booking took the open slot and this
  row was cancelled in that booking's transaction; the follow-up (remove the event, tell the
  patient) is pending while it is set (workers/open_slot_followup.py clears it).
* `deposit_release_offers.origin` (varchar 16, NULL): `open_slot` for the offer opened when an
  open slot with a PAID deposit was taken - "Manter horário" is never offered on it. NULL = the
  release offers of TASK-052 (unchanged).

Partial indexes keep the two new reads cheap (only the few rows with a value are indexed).

Deploy order: `alembic upgrade head` BY HAND, then `secretaria_api` + `secretaria-worker`
together. Additive and nullable: the old code ignores the columns.

Rollback: `alembic downgrade ac6a0f8102de` drops the columns (losing which rows are open).
"""

import sqlalchemy as sa
from alembic import op

revision = "b7e2d4f6a8c1"
down_revision = "ac6a0f8102de"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "appointments", sa.Column("open_until", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "appointments", sa.Column("open_taken_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "deposit_release_offers", sa.Column("origin", sa.String(length=16), nullable=True)
    )
    op.create_index(
        "ix_appointments_open_until",
        "appointments",
        ["tenant_id", "open_until"],
        postgresql_where=sa.text("open_until IS NOT NULL"),
    )
    op.create_index(
        "ix_appointments_open_taken_at",
        "appointments",
        ["open_taken_at"],
        postgresql_where=sa.text("open_taken_at IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_appointments_open_taken_at", table_name="appointments")
    op.drop_index("ix_appointments_open_until", table_name="appointments")
    op.drop_column("deposit_release_offers", "origin")
    op.drop_column("appointments", "open_taken_at")
    op.drop_column("appointments", "open_until")
