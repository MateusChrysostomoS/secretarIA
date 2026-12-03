"""A patient the clinic registered, as rows of this service (TASK-112, "Nova consulta").

Registering someone (brain-api) and booking for them (services/staff_consultation.py) must leave
the very rows the patient's first Portal visit would leave (workers/portal/open.py): the chat they
open later is this one, and the clinic already sees them in its Chat. Nothing is sent from here.
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from secretaria.models import ConsentEvent, Conversation, Patient, Tenant
from secretaria.services.channel_sender import CHANNEL_BRAIN_MESSAGE
from secretaria.workers.shared.db import _get_or_create_conversation


async def known_patient(session: AsyncSession, tenant_id: UUID, external_id: str) -> Patient | None:
    return await session.scalar(
        select(Patient).where(
            Patient.tenant_id == tenant_id,
            Patient.channel == CHANNEL_BRAIN_MESSAGE,
            Patient.external_id == external_id,
        )
    )


async def link_registered_patient(
    session: AsyncSession,
    tenant: Tenant,
    *,
    external_id: str,
    name: str | None,
    email: str | None,
) -> Patient:
    """The patient's row at this clinic, created when they have none.

    Fills name and e-mail only where they are missing: what the patient told the clinic's chat is
    never overwritten from here.
    """
    patient = await known_patient(session, tenant.id, external_id)
    if patient is None:
        try:
            async with session.begin_nested():
                patient = Patient(
                    tenant_id=tenant.id,
                    channel=CHANNEL_BRAIN_MESSAGE,
                    external_id=external_id,
                    name=name,
                    email=email,
                )
                session.add(patient)
                await session.flush()
                session.add(
                    ConsentEvent(
                        tenant_id=tenant.id,
                        wa_id=external_id,
                        kind="first_contact_service",
                        legal_basis=(
                            "TODO_LAWYER: execução de contrato vs consentimento — "
                            "pendencias_advogado.md item pendente"
                        ),
                    )
                )
        except IntegrityError:
            # The patient opened the chat at this very moment: their row is the one to use.
            patient = await known_patient(session, tenant.id, external_id)
            if patient is None:
                raise
    if not patient.name:
        patient.name = name
    if not patient.email:
        patient.email = email
    return patient


async def patient_conversation(
    session: AsyncSession, tenant: Tenant, patient: Patient
) -> Conversation:
    """The patient's conversation, created empty when there is none.

    Registering and booking happen seconds apart, so both may try to create it: the one that loses
    uses the other's instead of failing.
    """
    try:
        async with session.begin_nested():
            return await _get_or_create_conversation(session, tenant, patient)
    except IntegrityError:
        return await _get_or_create_conversation(session, tenant, patient)
