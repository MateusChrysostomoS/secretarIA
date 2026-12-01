"""Remember the stored files whose message reference a join dropped (TASK-107 S4, M-13).

`record` runs in the SAME transaction that drops the reference; the clinic cleanup
(`tenant_patient_cleanup`) deletes the objects and then these rows. See
`models/portal_orphaned_media.py`.
"""

from collections.abc import Iterable
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.models.portal_orphaned_media import PortalOrphanedMedia


async def record(
    session: AsyncSession, tenant_id: UUID, object_keys: Iterable[str | None], reason: str
) -> int:
    """Add one row per distinct key not yet recorded. The caller commits. Returns how many."""
    keys = {key for key in object_keys if isinstance(key, str) and key}
    if not keys:
        return 0
    known = set(
        await session.scalars(
            select(PortalOrphanedMedia.object_key).where(
                PortalOrphanedMedia.tenant_id == tenant_id,
                PortalOrphanedMedia.object_key.in_(keys),
            )
        )
    )
    fresh = keys - known
    for key in sorted(fresh):
        session.add(PortalOrphanedMedia(tenant_id=tenant_id, object_key=key, reason=reason))
    return len(fresh)


async def forget(session: AsyncSession, tenant_id: UUID, object_key: str) -> None:
    """Remove the row of a key whose object deletion the storage CONFIRMED. The caller commits."""
    await session.execute(
        delete(PortalOrphanedMedia).where(
            PortalOrphanedMedia.tenant_id == tenant_id,
            PortalOrphanedMedia.object_key == object_key,
        )
    )
