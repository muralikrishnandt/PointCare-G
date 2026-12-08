"""Field-id → UI label / section / fill kind for live per-answer filling."""

from __future__ import annotations

from dataclasses import dataclass

from app.form_options import (
    ADDRESS_AVAILABLE,
    CONTACT_METHODS,
    ETHNICITIES,
    FACILITIES,
    HOUSEHOLD_ROLES,
    LANGUAGES,
    PATIENT_TYPES,
    REFERRED_BY,
    SEX_OPTIONS,
    US_STATES,
)


@dataclass(frozen=True)
class FieldDef:
    field_id: str
    label: str
    section: str  # Personal | Contact | Home Address | Additional | action
    kind: str  # text | masked | date | dropdown | checkbox | ethnicity | save
    catalog: tuple[str, ...] = ()


# Live/tool fill must never accept these (enforced in fill + tool schemas).
# Medicaid Subscriber ID is optional on the live path; SSN stays blocked.
PROHIBITED_LIVE_FIELD_IDS = frozenset({"ssn"})

FIELDS: dict[str, FieldDef] = {
    "first_name": FieldDef("first_name", "First Name", "Personal", "text"),
    "middle_name": FieldDef("middle_name", "Middle Name", "Personal", "text"),
    "last_name": FieldDef("last_name", "Last Name", "Personal", "text"),
    "household_role": FieldDef(
        "household_role", "Household Role", "Personal", "dropdown", tuple(HOUSEHOLD_ROLES)
    ),
    "medicaid_subscriber_id": FieldDef(
        "medicaid_subscriber_id", "Medicaid Subscriber ID", "Personal", "text"
    ),
    "mrn": FieldDef("mrn", "MRN", "Personal", "text"),
    "ssn": FieldDef("ssn", "SSN", "Personal", "masked"),
    "dob": FieldDef("dob", "DOB", "Personal", "date"),
    "sex": FieldDef("sex", "Sex", "Personal", "dropdown", tuple(SEX_OPTIONS)),
    "deceased": FieldDef("deceased", "Deceased", "Personal", "checkbox"),
    "deceased_date": FieldDef("deceased_date", "Deceased Date", "Personal", "date"),
    "preferred_contact_method": FieldDef(
        "preferred_contact_method",
        "Preferred Contact Method",
        "Contact",
        "dropdown",
        tuple(CONTACT_METHODS),
    ),
    "home_phone": FieldDef("home_phone", "Home Phone", "Contact", "masked"),
    "cell_phone": FieldDef("cell_phone", "Cell Phone", "Contact", "masked"),
    "work_phone": FieldDef("work_phone", "Work Phone", "Contact", "masked"),
    "email": FieldDef("email", "Email", "Contact", "text"),
    "is_address_available": FieldDef(
        "is_address_available",
        "Is Address Available",
        "Home Address",
        "dropdown",
        tuple(ADDRESS_AVAILABLE),
    ),
    "street_address": FieldDef("street_address", "Street Address", "Home Address", "text"),
    "apt_suite": FieldDef("apt_suite", "Apt / Suite", "Home Address", "text"),
    "city": FieldDef("city", "City", "Home Address", "text"),
    "state": FieldDef("state", "State", "Home Address", "dropdown", tuple(US_STATES)),
    "zip": FieldDef("zip", "Zip", "Home Address", "text"),
    "preferred_language": FieldDef(
        "preferred_language", "Preferred Language", "Additional", "dropdown", tuple(LANGUAGES)
    ),
    "ethnicity": FieldDef(
        "ethnicity", "Ethnicity", "Additional", "ethnicity", tuple(ETHNICITIES)
    ),
    "medicaid_case_number": FieldDef(
        "medicaid_case_number", "Medicaid Case Number", "Additional", "text"
    ),
    "pcp": FieldDef("pcp", "PCP", "Additional", "text"),
    "patient_primary_facility": FieldDef(
        "patient_primary_facility",
        "Patient Primary Facility",
        "Additional",
        "dropdown",
        tuple(FACILITIES),
    ),
    "patient_type": FieldDef(
        "patient_type", "Patient Type", "Additional", "dropdown", tuple(PATIENT_TYPES)
    ),
    "referred_by": FieldDef(
        "referred_by", "Referred by", "Additional", "searchable", tuple(REFERRED_BY)
    ),
    "save": FieldDef("save", "Save", "action", "save"),
}

FIELD_IDS = [fid for fid in FIELDS.keys() if fid not in PROHIBITED_LIVE_FIELD_IDS]


def get_field(field_id: str) -> FieldDef | None:
    key = (field_id or "").strip().lower()
    if key in PROHIBITED_LIVE_FIELD_IDS:
        return None
    return FIELDS.get(key)


def is_prohibited_field(field_id: str) -> bool:
    return (field_id or "").strip().lower() in PROHIBITED_LIVE_FIELD_IDS
