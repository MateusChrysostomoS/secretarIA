"""Wire shapes of the agenda's "Nova consulta" (TASK-112)."""

from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

from secretaria.services.event_notes import NOTES_MAX_LENGTH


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

    model_config = ConfigDict(extra="forbid")

    # The patient's handle at Brain (`patient_ref` of brain-api's GET /doctor/portal-patients).
    patient_ref: UUID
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
