"""arq worker entry point.

Start the worker with:
    arq secretaria.workers.arq_worker.WorkerSettings
"""

import httpx
from arq import cron, func
from arq.connections import RedisSettings

from secretaria.config import get_settings
from secretaria.core.build_info import (
    build_identity,
    check_deploy_parity,
    publish_build_identity,
)
from secretaria.core.database import engine
from secretaria.core.logging import get_logger, setup_logging
from secretaria.plugins import booking_notifications  # noqa: F401
from secretaria.plugins.appointment_change_notifications import notify_appointment_change
from secretaria.plugins.post_booking import run_post_booking_hooks
from secretaria.plugins.professional_notification import retry_professional_notification
from secretaria.plugins.reminders import send_appointment_reminders
from secretaria.services.visit_activity import MERGE_MAX_TRIES, VISIT_JOB_MAX_TRIES
from secretaria.workers.agenda_cron import agenda_reconcile_minutes, run_agenda_reconcile
from secretaria.workers.appointment_billing_cron import (
    APPOINTMENT_BILLING_MINUTES,
    report_appointment_charges,
)
from secretaria.workers.calendar_sync import sync_local_calendar_to_google
from secretaria.workers.confirmation_warnings import process_confirmation_warnings
from secretaria.workers.deploy_parity import check_deploy_parity_cron
from secretaria.workers.onboarding_cron import (
    WHATSAPP_NOTICE_MINUTES,
    retry_whatsapp_connected_notices,
    run_onboarding_nudges,
    run_patient_usage_metering,
)
from secretaria.workers.open_slot_followup import process_open_slot_takeovers
from secretaria.workers.payments_cron import (
    ATTENTION_ALERT_MINUTES,
    DAILY_HOUR,
    DAILY_MINUTE,
    EXPIRY_MINUTES,
    RECONCILE_MINUTES,
    SWEEP_MINUTES,
    run_attention_alerts,
    run_payment_daily,
    run_payment_expiry,
    run_payment_reconciliation,
    run_payment_sweeps,
)
from secretaria.workers.payments_tasks import (
    delete_provider_customer_job,
    fulfill_paid_charge_job,
    process_asaas_event,
    process_payment_event,
)
from secretaria.workers.portal.merge import sweep_portal_visit_merges
from secretaria.workers.price_change import JOB_TIMEOUT as PRICE_SWEEP_TIMEOUT, sweep_price_changes
from secretaria.workers.reminder_engine import (
    process_appointment_reminders,
    reconcile_appointment_reminders,
)
from secretaria.workers.shared.appointment_edit_notification import (
    dispatch_pending_professional_edits,
    send_professional_edit_notification,
)
from secretaria.workers.shared.context_ingestion import ingest_context_source
from secretaria.workers.tasks import (
    check_handover_timeouts,
    merge_brain_message_visit,
    process_brain_message_enter,
    process_brain_message_inbound,
    process_brain_message_open,
    process_message_statuses,
    process_webhook_event,
    send_cancellation_notice,
    send_patient_notification,
    send_staff_welcome_email,
    send_transactional_email,
    transcribe_audio_message,
)

logger = get_logger(__name__)


def registered_function_names() -> list[str]:
    """Job names arq will accept in `enqueue_job`, in registration order.

    Logged at startup so the registry of the DEPLOYED process is verifiable
    from its own log — an enqueue that fails with "unknown job" is otherwise
    indistinguishable from a worker running an older image.
    """
    return [getattr(func, "name", None) or func.__name__ for func in WorkerSettings.functions]


def registered_cron_names() -> list[str]:
    """Cron job names, in registration order. Same purpose as the above."""
    return [
        getattr(job, "name", None) or getattr(job.coroutine, "__name__", "?")
        for job in WorkerSettings.cron_jobs
    ]


async def on_startup(ctx: dict) -> None:
    """Run once when the worker process starts."""
    setup_logging()
    # Shared client for transcribe_audio_message: WhatsApp media download and
    # the OpenAI/Groq STT call both reuse this one connection pool instead of
    # opening a fresh httpx.AsyncClient per job.
    ctx["http_client"] = httpx.AsyncClient()
    # Build identity + registry on the very first line (FIX_01 §5.1): the
    # worker has no HTTP surface, so this log IS its only proof of which
    # commit it is running. Then announce it and compare against the API —
    # `deploy_sha_divergence` here means somebody deployed one service and
    # not the other. Both calls are fail-open.
    identity = build_identity("worker")
    logger.info(
        "worker_started",
        **identity.as_dict(),
        functions=registered_function_names(),
        cron_jobs=registered_cron_names(),
    )
    redis = ctx.get("redis")
    await publish_build_identity(redis, identity)
    await check_deploy_parity(redis, identity)


async def on_shutdown(ctx: dict) -> None:
    """Run once when the worker process stops."""
    client = ctx.get("http_client")
    if client is not None:
        await client.aclose()
    await engine.dispose()
    logger.info("worker_stopped")


class WorkerSettings:
    """arq worker configuration.

    arq reads these as plain class attributes, so `redis_settings` must be a
    RedisSettings instance (not a classmethod / callable).
    """

    functions = [
        process_webhook_event,
        # The second inbound channel; same worker, same job discipline.
        # TASK-107: the three jobs of a Portal VISIT step back (arq Retry, a couple of seconds)
        # while a merge of that visit is starting, so they need more tries than arq's default 5:
        # enough to outlast the merge's short "starting" mark if its job died holding it.
        func(process_brain_message_inbound, max_tries=VISIT_JOB_MAX_TRIES, keep_result=0),
        # The one turn that is NOT a reply: the Portal link was opened and the
        # automation greets first, with no inbound message behind it. Enqueued
        # by POST /internal/brain-message/open. See workers/tasks.py.
        func(process_brain_message_open, max_tries=VISIT_JOB_MAX_TRIES),
        # A known patient entered a conversation that already has history: the
        # context-aware opening, when it is due. Enqueued by the same route.
        func(process_brain_message_enter, max_tries=VISIT_JOB_MAX_TRIES),
        # The queue worker of a Portal visit -> account merge (TASK-107: runs the durable row;
        # only the few-second wait for a turn that just ended uses arq Retry, so a handful of
        # tries is plenty - the sweep below owns every longer wait).
        func(merge_brain_message_visit, max_tries=MERGE_MAX_TRIES),
        # The one deferred second look at WhatsApp delivery receipts that overtook
        # their message's row; enqueued only from process_webhook_event.
        process_message_statuses,
        send_cancellation_notice,
        send_patient_notification,
        # Dedicated voice-note job, enqueued directly by the webhook handler
        # alongside process_webhook_event (not dispatched from within it).
        # See workers/tasks.py:transcribe_audio_message.
        transcribe_audio_message,
        # post_booking plugin hooks (EHR push, Pix ask, analytics event, ...) —
        # enqueued off both booking commit points, never run inline. See
        # plugins/post_booking.py.
        # S4 (H-09): it too steps back while a merge of its visit is starting (arq Retry), so it
        # gets the same number of tries as the other jobs of a visit.
        func(run_post_booking_hooks, max_tries=VISIT_JOB_MAX_TRIES),
        # Resend of the professional's "nova consulta marcada" email after a
        # transient failure. A separate job because run_post_booking_hooks
        # cannot retry a single hook: registry.run_post_booking contains hook
        # exceptions by contract. See plugins/professional_notification.py.
        retry_professional_notification,
        send_professional_edit_notification,
        # The clinic / doctor / Portal patient mails after the PATIENT cancelled or
        # moved (A7). Enqueued after the commit of every patient path; never from
        # the hub. See plugins/appointment_change_notifications.py.
        notify_appointment_change,
        # Onboarding transactional email (contract v1 §4 endpoint 6), enqueued
        # by POST /internal/notifications/email. See workers/tasks.py and
        # services/email.py.
        send_transactional_email,
        send_staff_welcome_email,
        # Pix deposit (sinal) webhook processing, enqueued by
        # POST /webhooks/asaas. See workers/payments_tasks.py and
        # services/payments/deposit_lifecycle.py.
        process_asaas_event,
        # Per-clinic payment webhook events (any provider): enqueued by
        # POST /webhooks/{provider}/{webhook_slug} with the durable row id ONLY, and by the
        # sweeps. See workers/payments_tasks.py and services/payments/event_processor.py.
        process_payment_event,
        # Post-payment step of one deposit (idempotent, retryable from the deposit's state).
        fulfill_paid_charge_job,
        # LGPD erasure: ask the provider to delete a patient's customer record.
        delete_provider_customer_job,
        # Native agenda (2026-10-20): push a clinic's future secretarIA-agenda events to
        # Google once it connects; enqueued by the OAuth callback. See
        # workers/calendar_sync.py and services/calendar_sync.py.
        sync_local_calendar_to_google,
        # Context sources (TASK-026): fetch/read the clinic's material, propose, erase the input.
        # Enqueued by POST /tenants/me/context-sources[/file]; see workers/shared/context_ingestion.
        ingest_context_source,
        # TASK-085 R (D-R14): the clinic changed a price - e-mail the patients whose sinal it
        # changes. Enqueued after the commit of a hub price save, one job per clinic per 5-minute
        # window (+ its own follow-ups). Explicit timeout: see workers/price_change.JOB_TIMEOUT.
        # See workers/price_change.py and services/payments/price_change.py.
        func(sweep_price_changes, timeout=PRICE_SWEEP_TIMEOUT),
    ]
    # Sweep stale human-handover conversations back to the bot every 15 min;
    # sweep upcoming appointments for due lead-window reminders every 5 min
    # (plugins/reminders.py — entitlement-gated, silent no-op per tenant/
    # appointment when not entitled).
    # run_onboarding_nudges (hourly at :10) and run_patient_usage_metering
    # (daily at 03:30 UTC) — contract v1 §11. See workers/onboarding_cron.py.
    # check_deploy_parity_cron (hourly at :07) re-announces this worker's build
    # identity and WARNs when the API is running different code — FIX_01 §5.2.
    # process_appointment_reminders (TASK-032 R2 engine) runs every minute and
    # reconcile_appointment_reminders at minutes 4,14,...,54. The parity check's
    # minute (:07) is offset from every other cron except the every-minute
    # engine, so it shares a tick only with that cheap cron, never with the
    # other real work.
    cron_jobs = [
        cron(check_handover_timeouts, minute={0, 15, 30, 45}),
        cron(
            send_appointment_reminders,
            minute={0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55},
        ),
        # TASK-032 R2: the reminder engine for clinics with reminders_v2_enabled
        # (the cron above skips them). Every minute - the atomic claim makes an
        # overlapping tick harmless. The reconcile plans rows a crash or a fresh
        # switch-ON left missing (the backfill), offset from every other minute.
        cron(process_appointment_reminders, minute=set(range(60))),
        cron(dispatch_pending_professional_edits, minute=set(range(60))),
        cron(reconcile_appointment_reminders, minute={4, 14, 24, 34, 44, 54}),
        # TASK-032 R4: warn the clinic about reminded-but-unconfirmed appointments
        # (sets `warned_at`, which turns the agenda red, and e-mails the alert
        # address). Every minute; the atomic claim makes an overlapping tick harmless.
        cron(process_confirmation_warnings, minute=set(range(60))),
        # TASK-101: an open slot another booking took - remove its event, tell its patient
        # (workers/open_slot_followup.py). Every minute; idempotent, a bounded batch per tick.
        cron(process_open_slot_takeovers, minute=set(range(60))),
        # TASK-107: the Portal visit -> account merges that wait (a back-off passed, a quiet
        # moment came) and the follow-up step of merged rows that still owe it. Every 15 s; a
        # small batch, a push is never repeated inside a few seconds.
        cron(sweep_portal_visit_merges, second={0, 15, 30, 45}),
        cron(run_onboarding_nudges, minute={10}),
        # TASK-093 Plano 3: resend "WhatsApp connected" to brain-api when the notice right
        # after a connection failed (workers/onboarding_cron.py). No-op with the flag off.
        cron(retry_whatsapp_connected_notices, minute=WHATSAPP_NOTICE_MINUTES),
        cron(run_patient_usage_metering, hour={3}, minute={30}),
        cron(check_deploy_parity_cron, minute={7}),
        # Payment provider core (services/payments/jobs.py): void expired `before` charges,
        # reconcile paid-but-unheard charges, re-enqueue stuck events/fulfillments, and the
        # daily key recheck + payload pruning. Minutes are disjoint from every non-every-minute
        # cron above.
        cron(run_payment_expiry, minute=EXPIRY_MINUTES),
        cron(run_payment_reconciliation, minute=RECONCILE_MINUTES),
        cron(run_payment_sweeps, minute=SWEEP_MINUTES),
        cron(run_payment_daily, hour={DAILY_HOUR}, minute={DAILY_MINUTE}),
        # One e-mail per item when a patient cancels a paid consultation (TASK-017, answer 13).
        cron(run_attention_alerts, minute=ATTENTION_ALERT_MINUTES),
        # TASK-083: link professionals brain-api bound to an account after the attach
        # (workers/agenda_cron.py). Interval/bound come from Settings; bounded, idempotent.
        cron(run_agenda_reconcile, minute=agenda_reconcile_minutes()),
        # TASK-115 Plano 3: report the secretary's bookings to brain-api (one usage event per
        # appointment). Claims in a short transaction, POSTs with none open; a no-op with
        # APPOINTMENT_BILLING_ENABLED off (workers/appointment_billing_cron.py).
        cron(report_appointment_charges, minute=APPOINTMENT_BILLING_MINUTES),
    ]
    on_startup = on_startup
    on_shutdown = on_shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().REDIS_URL)
