"""post_booking dispatch: react to a freshly committed appointment, off the hot path.

Wires `plugins/base.py`'s `post_booking` extension point (declared since the
addon plugins existed, but never called — see `PluginSpec`'s docstring) to
BOTH booking commit points: `ai/tools.py:_persist_appointment` (the agent
path) and `workers/tasks.py:_apply_flow_result` (the deterministic-flow
path). Neither commit path runs plugin hooks inline — a slow or misbehaving
hook (an EHR push, a Pix send) must never delay the patient's booking
confirmation. Instead each commit site calls `enqueue_post_booking_hooks`
right after its OWN transaction has already committed successfully — a
fire-and-forget arq enqueue, not an await of the hook itself.

The job body lives HERE (not workers/tasks.py), mirroring the addon-plugin
split already established by `plugins/reminders.py` (see that module's
docstring): `workers/arq_worker.py` just imports and registers
`run_post_booking_hooks` as an arq job function.

Fail-open at every layer:
  - `enqueue_post_booking_hooks` swallows a missing/unreachable arq pool
    (no Redis reachable — e.g. unit tests, or a dev script that invokes the
    agent directly without one) and logs instead of raising. The booking
    itself is NEVER blocked, delayed, or rolled back by this.
  - `run_post_booking_hooks` (the job itself) does ONE `get_entitlements`
    read, then delegates to `registry.run_post_booking`, which wraps EACH
    plugin's hook in its own try/except — one failing hook never stops a
    later one from running.
"""

from uuid import UUID, uuid4

from arq import Retry

from secretaria.core.database import async_session_factory
from secretaria.core.logging import get_logger
from secretaria.models import Appointment, Patient, Tenant
from secretaria.plugins.base import PostBookingContext
from secretaria.plugins.registry import run_post_booking
from secretaria.services import visit_activity
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.services.entitlements_client import get_entitlements
from secretaria.services.portal_otp import OtpConversation
from secretaria.services.tenant_config import get_waba_token

logger = get_logger(__name__)


def portal_ref_for(channel: str | None, patient_ref: str | None) -> str | None:
    """The Portal handle a booking turn hands its hooks job (TASK-104), else None."""
    return patient_ref if channel == CHANNEL_BRAIN_MESSAGE and patient_ref else None


async def enqueue_post_booking_hooks(
    redis,
    tenant_id: UUID,
    appointment_id: UUID,
    source: str,
    *,
    portal_ref: str | None = None,
) -> None:
    """Fire-and-forget enqueue of `run_post_booking_hooks`. Never raises.

    `redis` is the arq Redis pool — `ctx["redis"]` inside an arq job, or
    `app.state.arq_pool` from the API process; both are `ArqRedis` instances
    exposing the same `enqueue_job`. `redis=None` (no pool reachable — e.g.
    unit tests, or a dev script invoking the agent directly) is a deliberate
    silent no-op logged at INFO: the booking already succeeded, and
    post_booking hooks are best-effort extras, never a precondition for a
    successful booking reply.

    TASK-104: `portal_ref` is the Portal handle of the conversation that booked
    (`portal_ref_for`). The job then holds that handle "busy" from BEFORE it is
    enqueued - the booking turn still holds it, so there is no gap - until it
    finishes, and a merge of the visit waits for the Pix "after" and the cards it
    writes. A failed enqueue lets the handle go at once.
    """
    if redis is None:
        logger.info(
            "post_booking_enqueue_skipped_no_redis",
            tenant_id=str(tenant_id),
            appointment_id=str(appointment_id),
        )
        return
    busy: dict[str, str] = {}
    if portal_ref is not None:
        busy = {"portal_ref": portal_ref, "busy_member": f"hooks:{uuid4().hex}"}
        await visit_activity.mark_busy(
            redis,
            tenant_id,
            portal_ref,
            busy["busy_member"],
            ttl=visit_activity.QUEUED_BUSY_TTL_SECONDS,
        )
    try:
        await redis.enqueue_job(
            "run_post_booking_hooks", str(tenant_id), str(appointment_id), source, **busy
        )
    except Exception as exc:
        if busy:
            await visit_activity.clear_busy(redis, tenant_id, portal_ref, busy["busy_member"])
        logger.warning(
            "post_booking_enqueue_failed",
            error=str(exc),
            tenant_id=str(tenant_id),
            appointment_id=str(appointment_id),
        )


async def run_post_booking_hooks(
    ctx: dict,
    tenant_id: str,
    appointment_id: str,
    source: str = "agent",
    portal_ref: str | None = None,
    busy_member: str | None = None,
) -> None:
    """arq job: see `_run_post_booking_hooks`. Lets go of the visit it holds (TASK-104).

    `portal_ref`/`busy_member` are optional so a job enqueued by an older process still runs.

    TASK-107 (H04): the mark taken at enqueue time is RENEWED when the job starts, so the time
    it spent in the queue does not count against it: the visit stays held for as long as the job
    can run (`BUSY_TTL_SECONDS` = arq's job timeout, counted from this moment). Before, a job
    that waited in the queue past the mark's life ran with the visit already free.
    """
    if portal_ref is not None and busy_member is not None:
        await visit_activity.mark_busy(
            ctx.get("redis"),
            UUID(tenant_id),
            portal_ref,
            busy_member,
            ttl=visit_activity.BUSY_TTL_SECONDS,
        )
        # S4 (H-09): the same handshake as the visit's other jobs. The mark is written FIRST (above)
        # and only then is the merge's "starting" mark read: either the merge saw this job (and
        # waits) or this job sees the merge (and steps back, before it did anything).
        if await visit_activity.merge_starting(ctx.get("redis"), UUID(tenant_id), portal_ref):
            await visit_activity.clear_busy(
                ctx.get("redis"), UUID(tenant_id), portal_ref, busy_member
            )
            logger.info("post_booking_merge_starting_retry", tenant_id=tenant_id)
            raise Retry(defer=visit_activity.VISIT_JOB_RETRY_SECONDS)
    retrying = False
    try:
        await _run_post_booking_hooks(ctx, tenant_id, appointment_id, source)
    except Retry:
        # A live chat turn still owns this visit. The queued hooks must stay
        # visible to the merge while waiting for the next attempt.
        retrying = True
        raise
    finally:
        if not retrying and portal_ref is not None and busy_member is not None:
            await visit_activity.clear_busy(
                ctx.get("redis"), UUID(tenant_id), portal_ref, busy_member
            )


async def _run_post_booking_hooks(
    ctx: dict, tenant_id: str, appointment_id: str, source: str = "agent"
) -> None:
    """arq job: run every entitled plugin's `post_booking` hook for one appointment.

    Registered in `workers/arq_worker.py`. Loads the tenant + appointment (+
    patient, when the appointment has one) fresh — the enqueueing call site
    only hands over ids — reads entitlements ONCE, then fans out via
    `registry.run_post_booking` (no short-circuit; every entitled plugin with
    a hook runs, each independently wrapped in its own try/except by the
    registry).
    """
    redis = ctx.get("redis")
    async with async_session_factory() as session:
        appointment = await session.get(Appointment, UUID(appointment_id))
        if appointment is None:
            logger.warning("post_booking_appointment_not_found", appointment_id=appointment_id)
            return
        tenant = await session.get(Tenant, UUID(tenant_id))
        if tenant is None:
            logger.warning("post_booking_tenant_not_found", tenant_id=tenant_id)
            return
        patient = (
            await session.get(Patient, appointment.patient_id)
            if appointment.patient_id is not None
            else None
        )
        # Decrypted inside the session (single seam) — see services/tenant_config.py.
        waba_token = await get_waba_token(session, tenant.id)

    summary = await get_entitlements(tenant.id, redis)
    if summary is None:
        logger.info("post_booking_skipped_unresolvable_entitlements", tenant_id=tenant_id)
        return

    context = PostBookingContext(
        tenant=tenant,
        patient=patient,
        appointment=appointment,
        waba_token=waba_token,
        source=source,  # type: ignore[arg-type]
        redis=redis,
    )
    portal_ref = (
        portal_ref_for(patient.channel, patient.external_id) if patient is not None else None
    )
    if portal_ref is None:
        await run_post_booking(summary, context)
        return

    # The pending-identity hook checks for silence and requests the code as
    # one operation relative to the inbound turn that can begin that silence.
    # Hooks are queued, so the originating booking turn can finish first.
    async with OtpConversation(redis, tenant.id, portal_ref).turn_lock() as acquired:
        if not acquired:
            raise Retry(defer=visit_activity.VISIT_JOB_RETRY_SECONDS)
        await run_post_booking(summary, context)
