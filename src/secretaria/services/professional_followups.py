"""The best-effort follow-ups of a professional registration, run AFTER the answer (TASK-125).

`POST /internal/tenants/{id}/professionals` used to hold its answer until two slow, best-effort
steps had finished: preparing the shared-account Google calendar and linking the professional to
the person's agenda (a callback to brain-api). The invitation flow waits on that answer, so a team
invite paid for both. With `defer_followups` the route commits the registration, answers, and
hands this job to `BackgroundTasks`; it does exactly what the inline path did, a moment later.

Nothing here is needed for the registration to be valid, and a job that never got to run (the
process restarted in those few seconds) leaves what a failed best-effort step always left:
the agenda LINK is made again by `POST /tenants/me/agendas/sync`, `scripts/reconcile_agendas.py`
and the reconcile cron; the shared Google calendar is prepared again whenever the professional is
created or switched on (`prepare_shared_professional_calendar`), and not by the cron.
"""

from collections.abc import Callable
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.core.logging import get_logger
from secretaria.models import Professional, Tenant
from secretaria.services.agenda_linking import try_link_professional
from secretaria.services.professional_calendar_setup import prepare_shared_professional_calendar

logger = get_logger(__name__)


def _failed(step: str, tenant_id: UUID, professional_id: UUID, exc: Exception) -> None:
    # The exception type only: its text may carry names or e-mail addresses (LGPD).
    logger.warning(
        "professional_followup_failed",
        step=step,
        tenant_id=str(tenant_id),
        professional_id=str(professional_id),
        code=type(exc).__name__,
    )


async def finish_professional_registration(
    factory: Callable[[], AsyncSession], tenant_id: UUID, professional_id: UUID
) -> None:
    """Prepare the shared calendar, then link the agenda, for one committed registration.

    Opens sessions of its own through `factory` (the request's session is not this job's to use)
    and re-reads the professional UNDER its clinic, so a stale or foreign id does nothing. A
    professional switched off in the meantime gets no calendar (the calendar step checks it).
    Each step is independent of the other, and nothing here ever raises: it runs where nobody is
    left to hear about it."""
    try:
        async with factory() as session:
            professional = await session.scalar(
                select(Professional).where(
                    Professional.id == professional_id, Professional.tenant_id == tenant_id
                )
            )
            tenant = await session.get(Tenant, tenant_id)
            if professional is None or tenant is None:
                return
            try:
                await prepare_shared_professional_calendar(session, tenant, professional)
            except Exception as exc:  # noqa: BLE001 - the agenda link below must still be tried
                _failed("calendar", tenant_id, professional_id, exc)
        async with factory() as session:
            await try_link_professional(session, tenant_id, professional_id)
    except Exception as exc:  # noqa: BLE001 - a job that runs after the answer must never raise
        _failed("registration", tenant_id, professional_id, exc)
