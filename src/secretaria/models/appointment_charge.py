"""Per-appointment billing ledger (TASK-115 Plano 3).

One `AppointmentCharge` row per appointment BOOKED BY THE SECRETARY (the LLM agent tool, the
deterministic bot flow, the Portal code-gate promotion, the Pix-before-payment promotion).
Staff-created appointments and blocks never get a row. A worker cron reads the pending rows
and reports each one to brain-api (`POST /internal/usage-events`, feature
`booked_appointments`, amount 1, `event_id = "appt:<appointment_id>"`).

The row is a ledger, not a mirror of the appointment: `appointment_id` is UNIQUE (one charge
per appointment, however many times a turn is replayed) and `ON DELETE SET NULL` (deleting the
appointment must not erase the fact that a charge was or will be reported). `event_id` and
`occurred_at` are frozen on the row when it is first prepared for reporting, so every retry
sends the identical pair even if the appointment is rescheduled in between.

`AppointmentBillingState` is a single-row table (`id` always 1): `enabled_since` records when
billing was first turned on, so appointments whose start passed while it was off are never
reported.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from secretaria.core.database import Base

# What happened to the row. `pending` = still to be reported; `sent` = brain-api accepted it
# (or already held the event_id); `void` = never to be reported (cancelled, expired, moved).
CHARGE_STATUS_PENDING = "pending"
CHARGE_STATUS_SENT = "sent"
CHARGE_STATUS_VOID = "void"
CHARGE_STATUSES: tuple[str, ...] = (
    CHARGE_STATUS_PENDING,
    CHARGE_STATUS_SENT,
    CHARGE_STATUS_VOID,
)

# Which secretary path wrote the row.
CHARGE_SOURCE_AGENT = "agent"
CHARGE_SOURCE_FLOW = "flow"
CHARGE_SOURCE_CODE_GATE = "code_gate"
CHARGE_SOURCE_PIX_BEFORE = "pix_before"
CHARGE_SOURCES: tuple[str, ...] = (
    CHARGE_SOURCE_AGENT,
    CHARGE_SOURCE_FLOW,
    CHARGE_SOURCE_CODE_GATE,
    CHARGE_SOURCE_PIX_BEFORE,
)


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class AppointmentCharge(Base):
    __tablename__ = "appointment_charges"
    __table_args__ = (
        CheckConstraint(_in_list("status", CHARGE_STATUSES), name="ck_appointment_charges_status"),
        CheckConstraint(_in_list("source", CHARGE_SOURCES), name="ck_appointment_charges_source"),
        # The cron's work queue: only pending rows, ordered by when they are next due. Both
        # dialect kwargs are set so the in-memory SQLite test engine honors it too (see
        # models/tenant.py for the same pattern).
        Index(
            "ix_appointment_charges_pending",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    # UNIQUE: one charge per appointment. NULL once the appointment row is deleted (several
    # NULLs may coexist: UNIQUE does not collide on NULL).
    appointment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("appointments.id", ondelete="SET NULL"), nullable=True, unique=True
    )
    source: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(
        String(16), default=CHARGE_STATUS_PENDING, server_default=CHARGE_STATUS_PENDING
    )
    void_reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Frozen identity of the usage event ("appt:<appointment_id>") and the appointment start
    # it was reported with; set on the first attempt and never recomputed.
    event_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Cron claim (safe with two workers / overlapping ticks): the row belongs to whoever holds
    # `claim_token` until `claimed_until`.
    claimed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_token: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    # Short enum-like code only (e.g. "http_409", "expired", "timeout"): never a response body.
    last_error: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class AppointmentBillingState(Base):
    """Single-row table (`id` is always 1): when per-appointment billing was first enabled."""

    __tablename__ = "appointment_billing_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    enabled_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
