"""Read a Portal patient's booking contact from the identity authority.

The caller may refresh Patient.email, which is registered in the pseudonymizer.
The result interface distinguishes an authoritative empty contact from an
unavailable lookup. Only unavailable lookups permit the stored-copy fallback.
Never log the address, response payload or exception text.
"""

from dataclasses import dataclass
from uuid import UUID

import httpx

from secretaria.config import get_settings
from secretaria.core.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class PatientEmailResult:
    """Availability refers to a valid authority answer, including email=null."""

    available: bool = False
    email: str | None = None


async def fetch_patient_email(tenant_id: UUID, external_id: str) -> str | None:
    """Compatibility interface; callers needing authority use the result variant."""
    return (await fetch_patient_email_result(tenant_id, external_id)).email


async def fetch_patient_email_result(tenant_id: UUID, external_id: str) -> PatientEmailResult:
    """Fetch one clinic-scoped contact; external_id is the Portal UUID string."""
    settings = get_settings()
    if not settings.BRAIN_API_BASE_URL or not settings.INTERNAL_API_KEY:
        logger.info("patient_email_fetch_unconfigured")
        return PatientEmailResult()
    try:
        async with httpx.AsyncClient(
            base_url=settings.BRAIN_API_BASE_URL,
            headers={"X-Internal-Api-Key": settings.INTERNAL_API_KEY},
            timeout=settings.BRAIN_API_TIMEOUT_SECONDS,
        ) as client:
            response = await client.post(
                "/internal/brain-message/patient-contact",
                json={"tenant_id": str(tenant_id), "external_id": external_id},
            )
    except httpx.HTTPError as exc:
        logger.warning(
            "patient_email_fetch_failed", reason="network_error", error_type=type(exc).__name__
        )
        return PatientEmailResult()
    if response.status_code != 200:
        logger.info("patient_email_fetch_unavailable", status=response.status_code)
        return PatientEmailResult()
    try:
        body = response.json()
    except ValueError:
        return PatientEmailResult()
    if not isinstance(body, dict):
        return PatientEmailResult()
    if "email" not in body:
        return PatientEmailResult()
    email = body["email"]
    if email is None:
        return PatientEmailResult(available=True)
    if isinstance(email, str):
        return PatientEmailResult(available=True, email=email.strip() or None)
    return PatientEmailResult()


@dataclass(frozen=True)
class RegisteredPatient:
    """A patient registered at the clinic, as the identity authority knows them."""

    external_id: UUID
    name: str | None
    email: str | None


@dataclass(frozen=True)
class RegisteredPatientResult:
    """`available` = brain-api answered; `patient` None then means "not registered here"."""

    available: bool = False
    patient: RegisteredPatient | None = None


def _text(value: object) -> str | None:
    return (value.strip() or None) if isinstance(value, str) else None


async def fetch_registered_patient(tenant_id: UUID, external_id: UUID) -> RegisteredPatientResult:
    """Is this handle a patient REGISTERED at this clinic, and who is it? (TASK-112)

    The handle reaches secretarIA from a browser, so a staff booking asks the authority before
    linking anyone. Only brain-api's own `patient_not_found` means "no": any other 404 (a
    brain-api older than the route) or failure is "cannot tell now", never "not registered".
    """
    settings = get_settings()
    if not settings.BRAIN_API_BASE_URL or not settings.INTERNAL_API_KEY:
        logger.info("registered_patient_fetch_unconfigured")
        return RegisteredPatientResult()
    try:
        async with httpx.AsyncClient(
            base_url=settings.BRAIN_API_BASE_URL,
            headers={"X-Internal-Api-Key": settings.INTERNAL_API_KEY},
            timeout=settings.BRAIN_API_TIMEOUT_SECONDS,
        ) as client:
            response = await client.post(
                "/internal/brain-message/registered-patient",
                json={"tenant_id": str(tenant_id), "external_id": str(external_id)},
            )
        body = response.json()
    except httpx.HTTPError as exc:
        logger.warning("registered_patient_fetch_failed", error_type=type(exc).__name__)
        return RegisteredPatientResult()
    except ValueError:
        body = None
    if response.status_code == 404 and isinstance(body, dict):
        if body.get("detail") == "patient_not_found":
            return RegisteredPatientResult(available=True)
    if response.status_code != 200 or not isinstance(body, dict) or "name" not in body:
        logger.warning("registered_patient_fetch_unavailable", status=response.status_code)
        return RegisteredPatientResult()
    return RegisteredPatientResult(
        available=True,
        patient=RegisteredPatient(
            external_id=external_id, name=_text(body["name"]), email=_text(body.get("email"))
        ),
    )
