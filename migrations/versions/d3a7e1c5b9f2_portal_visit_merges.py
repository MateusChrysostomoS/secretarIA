"""TASK-107 S1: `portal_visit_merges` - the durable queue of Portal visit -> account merges.

(S4, M-13: the same revision also creates `portal_orphaned_media` - the keys of stored files whose
message row was dropped by a join, for the clinic cleanup to delete. Still no existing table or
column is touched.)

Two new tables, purely ADDITIVE: no existing table or column is touched, so the code that
predates this revision (the API or the worker, whichever is deployed first) keeps working
untouched. See models/portal_visit_merge.py for what each column means and why the row (not
a Redis mark) is the source of truth for "visit V was joined into account A".

Deploy order: `alembic upgrade head` BY HAND, then `secretaria_api` + `secretaria-worker`
together, then brain-api, then the Portal. The new secretarIA code does not need the new
brain-api/Portal for its normal path (an old brain-api simply never sends
`browser_completed` nor asks for `merge-state`).

Rollback: `alembic downgrade b7e2d4f6a8c1` drops the tables (losing the merge history; a visit
already joined stays joined - the rows it moved are not touched).
"""

import sqlalchemy as sa
from alembic import op

revision = "d3a7e1c5b9f2"
down_revision = "b7e2d4f6a8c1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "portal_visit_merges",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("visit_external_id", sa.String(length=64), nullable=False),
        sa.Column("into_external_id", sa.String(length=64), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False, server_default="waiting"),
        sa.Column("outcome", sa.String(length=16), nullable=True),
        sa.Column("wait_reason", sa.String(length=32), nullable=True),
        sa.Column("browser_completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("unreadable_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("failed_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "requested_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("merged_at", sa.DateTime(timezone=True), nullable=True),
        # The post-commit step (the account's opening / menu): `pending` | `done` | NULL.
        sa.Column("after_state", sa.String(length=16), nullable=True),
        sa.Column("after_claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint("tenant_id", "visit_external_id", name="uq_portal_visit_merges_visit"),
    )
    op.create_index(
        "ix_portal_visit_merges_sweep", "portal_visit_merges", ["state", "next_attempt_at"]
    )
    op.create_table(
        "portal_orphaned_media",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("object_key", sa.String(length=512), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "object_key", name="uq_portal_orphaned_media_key"),
    )
    op.create_index("ix_portal_orphaned_media_tenant", "portal_orphaned_media", ["tenant_id"])


def downgrade() -> None:
    op.drop_index("ix_portal_orphaned_media_tenant", table_name="portal_orphaned_media")
    op.drop_table("portal_orphaned_media")
    op.drop_index("ix_portal_visit_merges_sweep", table_name="portal_visit_merges")
    op.drop_table("portal_visit_merges")
