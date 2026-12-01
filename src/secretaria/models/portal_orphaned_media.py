"""A stored file that no `messages` row points at any more (TASK-107 S4, M-13).

The API stores a Portal attachment in the bucket BEFORE the job writes its message. Two moments of
the visit -> account join abandon the reference while the object stays in the bucket: the message
with a file is deleted with the visit (Rule B), and the message of a turn redirected to the account
whose file the worker cannot move (it holds no storage credentials by design) is written WITHOUT
the file. The clinic's patient cleanup enumerates files from the `messages` rows only, so it would
never find them: each abandoned reference is recorded here, in the SAME transaction that drops it,
and `services/tenant_patient_cleanup.py` (which holds the storage client) deletes the objects and
only then the rows.

The row carries the object key (`brain-message/<tenant>/<patient uuid>/<random>`: ids and a random
name - never the file's own name) and a closed-vocabulary reason; nothing else.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from secretaria.core.database import Base

REASON_VISIT_DELETED = "visit_deleted"  # a message with a file was deleted with its visit
REASON_RESCOPE_UNAVAILABLE = "rescope_unavailable"  # the file could not be moved to the account
REASON_COPIED_ORIGINAL = (
    "copied_original"  # the file was copied; its original awaits a confirmed delete
)
REASON_NOT_WRITTEN = "message_not_written"  # the turn was dropped before its row was written


class PortalOrphanedMedia(Base):
    __tablename__ = "portal_orphaned_media"
    __table_args__ = (
        UniqueConstraint("tenant_id", "object_key", name="uq_portal_orphaned_media_key"),
        Index("ix_portal_orphaned_media_tenant", "tenant_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    object_key: Mapped[str] = mapped_column(String(512))
    reason: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
