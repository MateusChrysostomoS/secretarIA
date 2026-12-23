"""Wire shapes of the agenda's "Nova consulta" (TASK-112)."""

from datetime import datetime
from typing import Annotated, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from secretaria.schemas.contact_email import normalise_contact_email
from secretaria.services.event_notes import NOTES_MAX_LENGTH

# TASK-133: what the clinic types for a consultation nobody is linked to yet.
ContactName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)
]
ContactEmail = Annotated[str | None, BeforeValidator(normalise_contact_email)]


class ConsultationUnitOption(BaseModel):
    id: str
    name: str


class ConsultationTermsRead(BaseModel):
    """What a service means WITH this professional (and at this unit, when one is chosen).

    Everything the form derives instead of asking: `duration_min` and `price` are the
    professional's own (with the unit's exception), `units` the places this professional does this
    service, `insurances` the convênios accepted for exactly that combination - "Particular" is
    never listed, the form always offers it. `unit_required` = a unit must be chosen first;
    `duration_min`/`price` are then the professional's base values.
    """

    duration_min: int
    price: str | None = None
    units: list[ConsultationUnitOption]
    unit_required: bool
    insurances: list[str]


class ConsultationCreate(BaseModel):
    """POST /tenants/me/calendar/consultations.

    No `end` and no title: the duration and the event's text come from the service, so the
    consultation can never disagree with what the clinic configured.
    """

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    # The patient's handle at Brain (`patient_ref` of brain-api's GET /doctor/portal-patients).
    # Without one, `contact_name` says who it is for and the clinic links the patient later.
    patient_ref: UUID | None = None
    contact_name: ContactName | None = None
    contact_email: ContactEmail = None
    service: str = Field(min_length=1, max_length=120)
    professional_id: UUID | None = None
    start: AwareDatetime
    unit_id: UUID | None = None
    insurance: str | None = Field(default=None, max_length=120)
    notes: str | None = Field(default=None, max_length=NOTES_MAX_LENGTH)
    # The clinic insists on a time that is taken, past or outside the hours ("encaixe").
    allow_overlap: bool = False

    @field_validator("service")
    @classmethod
    def _named(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("service must not be blank")
        return value.strip()

    @field_validator("insurance", "notes")
    @classmethod
    def _blank_is_none(cls, value: str | None) -> str | None:
        return (value or "").strip() or None

    @model_validator(mode="after")
    def _one_person(self) -> Self:
        if (self.patient_ref is None) == (self.contact_name is None):
            raise ValueError("send either patient_ref or contact_name")
        if self.contact_email is not None and self.contact_name is None:
            raise ValueError("contact_email needs contact_name")
        return self


class ContactUpdate(BaseModel):
    """PUT /tenants/me/calendar/consultations/{id}/contact. Both keys are required, so a missing
    one never silently clears the e-mail; `null` or blank clears it."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: ContactName
    email: ContactEmail


class PatientLink(BaseModel):
    """POST /tenants/me/calendar/consultations/{id}/link."""

    model_config = ConfigDict(extra="forbid")

    patient_ref: UUID


class UnlinkedConsultationRead(BaseModel):
    appointment_id: UUID
    contact_name: str
    contact_email: str | None = None
    service: str | None = None
    start: datetime | None = None
    end: datetime | None = None
    professional_name: str | None = None
    unit_name: str | None = None
    status: str


class UnlinkedConsultationsRead(BaseModel):
    """`total` may exceed `items`: the list is capped (services/unlinked_consultation.py)."""

    items: list[UnlinkedConsultationRead]
    total: int
