"""The durable queue of Portal "visit -> account" merges (TASK-107 S1).

A Portal VISIT is a conversation held before the clinic knows who the person is. When the code
proves an address the clinic already knows, brain-api asks this service to join the visit (V)
into the account's identity (A). The request used to live only in arq (Redis, volatile) and in
two Redis marks; this table is the single source of truth: "was V joined into A, and if not,
why is it waiting?" - answered to brain-api by `POST /internal/brain-message/visits/merge-state`
and read by the visit's own jobs before they create anything under V's handle.

One row per (clinic, visit). `state` is `waiting` or `merged` only - "merging" is never stored:
it is what the route answers when nothing blocks and the job has been nudged. The row carries
NO name, e-mail or phone: the two handles are the Portal's own identifiers (brain-api's
`message_patients` ids), the same strings every Portal table of this service already keys on.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from secretaria.core.database import Base

STATE_WAITING = "waiting"
STATE_MERGED = "merged"

OUTCOME_ADOPTED = "adopted"  # the visit's record became the account's (Rule A)
OUTCOME_CARRIED = "carried"  # the visit's consultation/payment moved to the account (Rule B)
OUTCOME_DISCARDED = "discarded"  # the visit had nothing to keep and was thrown away
OUTCOME_ABSENT = "absent"  # the visit had no record here (nothing to join)

# The post-commit step of a join that threw the visit away (the account's opening / menu): a
# state of its OWN, never borrowed from `wait_reason` (S3, M3). NULL = nothing to do.
AFTER_PENDING = "pending"
AFTER_DONE = "done"


class PortalVisitMerge(Base):
    __tablename__ = "portal_visit_merges"
    __table_args__ = (
        UniqueConstraint("tenant_id", "visit_external_id", name="uq_portal_visit_merges_visit"),
        # The sweep: the `waiting` rows whose back-off has passed.
        Index("ix_portal_visit_merges_sweep", "state", "next_attempt_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    visit_external_id: Mapped[str] = mapped_column(String(64))
    into_external_id: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(
        String(16), default=STATE_WAITING, server_default=STATE_WAITING
    )
    outcome: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The last reason the merge is waiting (a code of services/visit_merge_queue.py - never
    # personal data). Meaningful on a `waiting` row only.
    wait_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Set when the request arrives with `browser_completed: true`: the Portal already switched
    # screens, so waiting for the patient is pointless ("forced" mode).
    browser_completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Since when the "visit busy" mark could not be read (Redis absent/erroring).
    unreadable_since: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Real failures of the merge (an exception), not waits.
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    merged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The follow-up step of a MERGED row (S3, M3): NULL (none) | `pending` | `done`. Whoever
    # runs it CLAIMS it first (`after_claimed_at`, conditional UPDATE) and only the claimant that
    # sent (or confirmed it had been sent) writes `done`; a failure lets the claim go.
    after_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    after_claimed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
