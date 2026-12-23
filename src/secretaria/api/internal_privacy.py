"""LGPD privacy endpoints — internal service-to-service (`/internal/privacy/*`).

brain-api-owned contract (implemented exactly, per its already-live caller):
  GET    /internal/privacy/tenants/{tenant_id}/subjects/{wa_id}/export
  DELETE /internal/privacy/tenants/{tenant_id}/subjects/{wa_id}

Same `require_internal_api_key` gate as api/internal.py (imported, not
redefined) — every route here is equally internal-only, scoped to the path
tenant_id exactly like the rest of that router. See api/internal.py's module
docstring for the trust-boundary rationale; it applies unchanged here.

Export is an IDEMPOTENT read: an unknown wa_id for a valid tenant returns an
EMPTY bundle (patient=None, every list empty) — NEVER a 404. A "no data"
answer must look identical whether the tenant never talked to this patient
or whether erasure already ran against them.

Erase is a HARD DELETE for the conversational trail — messages, then their
conversations, then this subject's consent events, then the patient row
itself — but ANONYMIZES appointments instead of deleting them: an
appointment is the clinic's own operational/agenda record (what happened,
when, with whom on staff), and losing it would break the clinic's books, not
just the patient's data. "Anonymized" means `patient_id` set NULL (the FK is
already `ON DELETE SET NULL`, so deleting the patient row would eventually
achieve this anyway — it is done explicitly and FIRST here so the `phone`
column, which the FK cascade does NOT touch, is blanked too) and `phone`
cleared. The row itself, its dates/type/status, stays — and is counted under
the `"appointments"` key in the erasure result.

Analytics events are STATED, not filtered: they never carry a patient
reference at all (see models/analytics_event.py) — there is nothing to erase
there, so the erasure result never mentions them and the export bundle's
`analytics_events` list is always `[]`.

`processed_events` (the reminder idempotency ledger, plugins/reminders.py)
is also left untouched on purpose — its keys embed appointment ids, not
wa_ids, and carry no personal data.

Repeat erasure calls are idempotent: once the patient row is gone, the
lookup at the top of `erase_subject` finds nothing and every count is 0.
"""

import hashlib
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Request
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.api.internal import require_internal_api_key
from secretaria.core.database import get_session
from secretaria.core.logging import get_logger
from secretaria.models import (
    Appointment,
    ConsentEvent,
    Conversation,
    Message,
    Patient,
    PatientPaymentCustomer,
    PaymentAttentionItem,
    PixDeposit,
)
from secretaria.schemas.privacy import (
    PrivacyAppointment,
    PrivacyConsentEvent,
    PrivacyConversation,
    PrivacyEraseResult,
    PrivacyExportBundle,
    PrivacyMessage,
    PrivacyPatient,
    PrivacyPixDeposit,
)

logger = get_logger(__name__)

router = APIRouter(
    prefix="/internal/privacy",
    tags=["internal", "internal-privacy"],
    dependencies=[Depends(require_internal_api_key)],
)

_TENANT_PATH = Annotated[UUID, Path(description="Tenant UUID — the only scope.")]
_WA_ID_PATH = Annotated[str, Path(description="The subject's WhatsApp id (wa_id).")]

_EMPTY_ERASE_COUNTS = {
    "patients": 0,
    "conversations": 0,
    "messages": 0,
    "appointments": 0,
    "consent_events": 0,
    # Payment provider core: deposits are ANONYMISED (accounting rows stay), attention items
    # lose their patient link, and the provider-side customer records are asked to be deleted.
    "pix_deposits": 0,
    "payment_attention_items": 0,
    "payment_customers": 0,
}

_INTERNAL_RESPONSES = {
    401: {"description": "Missing or invalid X-Internal-Api-Key."},
    403: {"description": "INTERNAL_API_KEY not configured on the server."},
}


def _hash_wa_id(wa_id: str) -> str:
    """SHA-256 hex digest of a wa_id — logged instead of the raw value, ever."""
    return hashlib.sha256(wa_id.encode("utf-8")).hexdigest()


@router.get(
    "/tenants/{tenant_id}/subjects/{wa_id}/export",
    response_model=PrivacyExportBundle,
    summary="LGPD data export for one subject (internal)",
    description=(
        "Everything secretaria holds for (tenant_id, wa_id): patient, appointments, "
        "conversations, messages, consent events. Unknown wa_id -> an EMPTY bundle, "
        "never 404 (idempotent read). Requires the X-Internal-Api-Key header."
    ),
    responses=_INTERNAL_RESPONSES,
)
async def export_subject(
    tenant_id: _TENANT_PATH,
    wa_id: _WA_ID_PATH,
    session: AsyncSession = Depends(get_session),
) -> PrivacyExportBundle:
    patient = await session.scalar(
        select(Patient).where(Patient.tenant_id == tenant_id, Patient.wa_id == wa_id)
    )
    if patient is None:
        logger.info("privacy_export_empty_bundle", tenant_id=str(tenant_id))
        return PrivacyExportBundle(
            tenant_id=tenant_id,
            wa_id=wa_id,
            patient=None,
            appointments=[],
            conversations=[],
            messages=[],
            consent_events=[],
            analytics_events=[],
        )

    appointments = (
        await session.scalars(
            select(Appointment).where(
                Appointment.tenant_id == tenant_id, Appointment.patient_id == patient.id
            )
        )
    ).all()
    conversations = (
        await session.scalars(
            select(Conversation).where(
                Conversation.tenant_id == tenant_id, Conversation.patient_id == patient.id
            )
        )
    ).all()
    conv_ids = [c.id for c in conversations]
    messages = []
    if conv_ids:
        messages = (
            await session.scalars(select(Message).where(Message.conversation_id.in_(conv_ids)))
        ).all()
    consent_events = (
        await session.scalars(
            select(ConsentEvent).where(
                ConsentEvent.tenant_id == tenant_id, ConsentEvent.wa_id == wa_id
            )
        )
    ).all()
    deposits = (
        await session.scalars(
            select(PixDeposit).where(
                PixDeposit.tenant_id == tenant_id, PixDeposit.patient_id == patient.id
            )
        )
    ).all()

    logger.info("privacy_export_bundle_built", tenant_id=str(tenant_id))
    return PrivacyExportBundle(
        tenant_id=tenant_id,
        wa_id=wa_id,
        patient=PrivacyPatient.model_validate(patient),
        appointments=[PrivacyAppointment.model_validate(a) for a in appointments],
        conversations=[PrivacyConversation.model_validate(c) for c in conversations],
        messages=[PrivacyMessage.model_validate(m) for m in messages],
        consent_events=[PrivacyConsentEvent.model_validate(e) for e in consent_events],
        analytics_events=[],
        pix_deposits=[PrivacyPixDeposit.model_validate(d) for d in deposits],
    )


@router.delete(
    "/tenants/{tenant_id}/subjects/{wa_id}",
    response_model=PrivacyEraseResult,
    summary="LGPD erasure for one subject (internal)",
    description=(
        "Hard-deletes messages, conversations and consent events for (tenant_id, wa_id), "
        "then the patient row. Appointments are ANONYMIZED (patient_id + phone cleared), "
        "not deleted — kept as the clinic's own agenda record. Idempotent: repeat -> zero "
        "counts. Requires the X-Internal-Api-Key header."
    ),
    responses=_INTERNAL_RESPONSES,
)
async def erase_subject(
    tenant_id: _TENANT_PATH,
    wa_id: _WA_ID_PATH,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> PrivacyEraseResult:
    patient = await session.scalar(
        select(Patient).where(Patient.tenant_id == tenant_id, Patient.wa_id == wa_id)
    )
    if patient is None:
        # Idempotent: unknown or already-erased subject -> zero counts, no error.
        logger.warning(
            "privacy_erasure_executed",
            tenant_id=str(tenant_id),
            wa_id_sha256=_hash_wa_id(wa_id),
            counts=_EMPTY_ERASE_COUNTS,
        )
        return PrivacyEraseResult(erased=dict(_EMPTY_ERASE_COUNTS))

    counts = dict(_EMPTY_ERASE_COUNTS)

    # Appointments: ANONYMIZE, never delete — see module docstring.
    appt_result = await session.execute(
        update(Appointment)
        .where(Appointment.tenant_id == tenant_id, Appointment.patient_id == patient.id)
        .values(patient_id=None, phone=None)
    )
    counts["appointments"] = appt_result.rowcount or 0
    if patient.email:
        # TASK-133: a consultation nobody linked yet may still carry this person's e-mail and name.
        contact_result = await session.execute(
            update(Appointment)
            .where(
                Appointment.tenant_id == tenant_id,
                Appointment.patient_id.is_(None),
                func.lower(Appointment.contact_email) == patient.email.strip().lower(),
            )
            .values(contact_name=None, contact_email=None, phone=None, attendee_name=None)
        )
        counts["appointments"] += contact_result.rowcount or 0

    # Payments: read the provider-side customer ids FIRST (the mapping rows go with the
    # patient), anonymise the deposits and attention items (the money rows are an accounting
    # obligation and stay, minus the identity), then ask each provider to delete its customer.
    remote_customers = await _remote_customers(session, tenant_id, patient)
    counts["payment_customers"] = len(remote_customers)
    deposit_result = await session.execute(
        update(PixDeposit)
        .where(PixDeposit.tenant_id == tenant_id, PixDeposit.patient_id == patient.id)
        .values(patient_id=None)
    )
    counts["pix_deposits"] = deposit_result.rowcount or 0
    item_result = await session.execute(
        update(PaymentAttentionItem)
        .where(
            PaymentAttentionItem.tenant_id == tenant_id,
            PaymentAttentionItem.patient_id == patient.id,
        )
        .values(patient_id=None)
    )
    counts["payment_attention_items"] = item_result.rowcount or 0
    await session.execute(
        delete(PatientPaymentCustomer).where(
            PatientPaymentCustomer.tenant_id == tenant_id,
            PatientPaymentCustomer.patient_id == patient.id,
        )
    )

    conv_ids = (
        await session.scalars(
            select(Conversation.id).where(
                Conversation.tenant_id == tenant_id, Conversation.patient_id == patient.id
            )
        )
    ).all()
    if conv_ids:
        msg_result = await session.execute(
            delete(Message).where(Message.conversation_id.in_(conv_ids))
        )
        counts["messages"] = msg_result.rowcount or 0
        conv_result = await session.execute(
            delete(Conversation).where(Conversation.id.in_(conv_ids))
        )
        counts["conversations"] = conv_result.rowcount or 0

    consent_result = await session.execute(
        delete(ConsentEvent).where(
            ConsentEvent.tenant_id == tenant_id, ConsentEvent.wa_id == wa_id
        )
    )
    counts["consent_events"] = consent_result.rowcount or 0

    await session.execute(delete(Patient).where(Patient.id == patient.id))
    counts["patients"] = 1

    await session.commit()

    await _enqueue_customer_deletions(request, tenant_id, remote_customers)

    logger.warning(
        "privacy_erasure_executed",
        tenant_id=str(tenant_id),
        wa_id_sha256=_hash_wa_id(wa_id),
        counts=counts,
    )
    return PrivacyEraseResult(erased=counts)


async def _remote_customers(
    session: AsyncSession, tenant_id: UUID, patient: Patient
) -> set[tuple[str, str]]:
    """Every (provider, provider customer id) held for this patient: the mapping rows plus the
    legacy `patients.asaas_customer_id` column (deduplicated). Opaque ids, not personal data."""
    rows = (
        await session.execute(
            select(
                PatientPaymentCustomer.provider, PatientPaymentCustomer.provider_customer_id
            ).where(
                PatientPaymentCustomer.tenant_id == tenant_id,
                PatientPaymentCustomer.patient_id == patient.id,
            )
        )
    ).all()
    found = {(provider, customer_id) for provider, customer_id in rows}
    if patient.asaas_customer_id:
        found.add(("asaas", patient.asaas_customer_id))
    return found


async def _enqueue_customer_deletions(
    request: Request, tenant_id: UUID, customers: set[tuple[str, str]]
) -> None:
    """Ask each provider to delete its customer record. Best-effort AFTER the local erasure
    committed: a queue outage must never undo or block it, so a failure is logged with the
    (non-personal) provider ids an operator needs to retry by hand."""
    pool = getattr(request.app.state, "arq_pool", None)
    for provider, customer_id in sorted(customers):
        try:
            if pool is None:
                raise RuntimeError("arq pool unavailable")
            await pool.enqueue_job(
                "delete_provider_customer_job", str(tenant_id), provider, customer_id
            )
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "privacy_customer_delete_enqueue_failed",
                tenant_id=str(tenant_id),
                provider=provider,
                provider_customer_id=customer_id,
                error_type=type(exc).__name__,
            )
