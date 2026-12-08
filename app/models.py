"""Request / response models for Add Member fill."""

from pydantic import BaseModel, Field


class HealthOut(BaseModel):
    status: str = "ok"
    app: str
    version: str
    form_spec_pdf: bool


class FillMemberIn(BaseModel):
    """Payload for New Health System Member fill."""

    first_name: str
    last_name: str
    dob: str = Field(..., description="mm-dd-yyyy")
    middle_name: str | None = None
    household_role: str | None = None
    # Accepted on model for compatibility but rejected when non-empty (Phase 4).
    medicaid_subscriber_id: str | None = None
    mrn: str | None = None
    ssn: str | None = Field(None, description="Prohibited for live/batch fill")
    sex: str | None = None
    deceased: bool = False
    deceased_date: str | None = None

    preferred_contact_method: str | None = None
    home_phone: str | None = None
    cell_phone: str | None = None
    work_phone: str | None = None
    email: str | None = None

    is_address_available: str | None = "Yes"
    street_address: str | None = None
    apt_suite: str | None = None
    city: str | None = None
    state: str | None = None
    zip: str | None = None

    preferred_language: str | None = None
    ethnicity: list[str] = Field(default_factory=list)
    medicaid_case_number: str | None = None
    pcp: str | None = None
    patient_primary_facility: str | None = None
    patient_type: str | None = None
    referred_by: str | None = None

    dry_run: bool = True
    save: bool = False
    skip_navigation: bool = False
    call_id: str | None = None


class FillStep(BaseModel):
    step: str
    ok: bool
    detail: str = ""


class FillMemberOut(BaseModel):
    status: str
    dry_run: bool
    message: str
    steps: list[FillStep] = Field(default_factory=list)
    member: dict | None = None
    screenshot: str | None = None
    url: str | None = None
