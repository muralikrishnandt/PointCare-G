"""Authoritative Personal field sequencing for live submit_field calls."""

from __future__ import annotations

import re
from typing import Any

# Personal name gate only — later sections reuse last_name completion check.
NAME_FIELDS = frozenset({"first_name", "middle_name", "last_name"})
PRE_HOUSEHOLD_FIELDS = frozenset(
    {"first_name", "middle_name", "last_name", "household_role"}
)
PRE_MEDICAID_FIELDS = frozenset(
    {
        "first_name",
        "middle_name",
        "last_name",
        "household_role",
        "medicaid_subscriber_id",
    }
)
PRE_MRN_FIELDS = frozenset(
    {
        "first_name",
        "middle_name",
        "last_name",
        "household_role",
        "medicaid_subscriber_id",
        "mrn",
    }
)
FIELDS_REQUIRING_LAST_NAME = frozenset(
    {
        "household_role",
        "medicaid_subscriber_id",
        "mrn",
        "dob",
        "sex",
        "preferred_contact_method",
        "home_phone",
        "cell_phone",
        "work_phone",
        "email",
        "is_address_available",
        "street_address",
        "apt_suite",
        "city",
        "state",
        "zip",
        "preferred_language",
        "ethnicity",
        "medicaid_case_number",
        "pcp",
        "patient_primary_facility",
        "patient_type",
        "referred_by",
        "save",
    }
)
FIELDS_REQUIRING_HOUSEHOLD_ACK = frozenset(
    {
        "medicaid_subscriber_id",
        "mrn",
        "dob",
        "sex",
        "preferred_contact_method",
        "home_phone",
        "cell_phone",
        "work_phone",
        "email",
        "is_address_available",
        "street_address",
        "apt_suite",
        "city",
        "state",
        "zip",
        "preferred_language",
        "ethnicity",
        "medicaid_case_number",
        "pcp",
        "patient_primary_facility",
        "patient_type",
        "referred_by",
        "save",
    }
)
FIELDS_REQUIRING_MEDICAID_ACK = frozenset(
    {
        "mrn",
        "dob",
        "sex",
        "preferred_contact_method",
        "home_phone",
        "cell_phone",
        "work_phone",
        "email",
        "is_address_available",
        "street_address",
        "apt_suite",
        "city",
        "state",
        "zip",
        "preferred_language",
        "ethnicity",
        "medicaid_case_number",
        "pcp",
        "patient_primary_facility",
        "patient_type",
        "referred_by",
        "save",
    }
)
FIELDS_REQUIRING_MRN_ACK = frozenset(
    {
        "dob",
        "sex",
        "preferred_contact_method",
        "home_phone",
        "cell_phone",
        "work_phone",
        "email",
        "is_address_available",
        "street_address",
        "apt_suite",
        "city",
        "state",
        "zip",
        "preferred_language",
        "ethnicity",
        "medicaid_case_number",
        "pcp",
        "patient_primary_facility",
        "patient_type",
        "referred_by",
        "save",
    }
)
FIELDS_REQUIRING_DOB = frozenset(
    {
        "sex",
        "preferred_contact_method",
        "home_phone",
        "cell_phone",
        "work_phone",
        "email",
        "is_address_available",
        "street_address",
        "apt_suite",
        "city",
        "state",
        "zip",
        "preferred_language",
        "ethnicity",
        "medicaid_case_number",
        "pcp",
        "patient_primary_facility",
        "patient_type",
        "referred_by",
        "save",
    }
)
FIELDS_REQUIRING_SEX = frozenset(
    {
        "preferred_contact_method",
        "home_phone",
        "cell_phone",
        "work_phone",
        "email",
        "is_address_available",
        "street_address",
        "apt_suite",
        "city",
        "state",
        "zip",
        "preferred_language",
        "ethnicity",
        "medicaid_case_number",
        "pcp",
        "patient_primary_facility",
        "patient_type",
        "referred_by",
        "save",
    }
)
PRE_CONTACT_METHOD_FIELDS = frozenset(
    {
        "first_name",
        "middle_name",
        "last_name",
        "household_role",
        "medicaid_subscriber_id",
        "mrn",
        "dob",
        "sex",
        "preferred_contact_method",
    }
)
FIELDS_REQUIRING_PREFERRED_CONTACT_ACK = frozenset(
    {
        "home_phone",
        "cell_phone",
        "work_phone",
        "email",
        "is_address_available",
        "street_address",
        "apt_suite",
        "city",
        "state",
        "zip",
        "preferred_language",
        "ethnicity",
        "medicaid_case_number",
        "pcp",
        "patient_primary_facility",
        "patient_type",
        "referred_by",
        "save",
    }
)
PRE_CELL_PHONE_FIELDS = frozenset(
    {
        "first_name",
        "middle_name",
        "last_name",
        "household_role",
        "medicaid_subscriber_id",
        "mrn",
        "dob",
        "sex",
        "preferred_contact_method",
        "home_phone",
        "cell_phone",
    }
)
FIELDS_REQUIRING_CELL_PHONE = frozenset(
    {
        "work_phone",
        "email",
        "is_address_available",
        "street_address",
        "apt_suite",
        "city",
        "state",
        "zip",
        "preferred_language",
        "ethnicity",
        "medicaid_case_number",
        "pcp",
        "patient_primary_facility",
        "patient_type",
        "referred_by",
        "save",
    }
)

MIDDLE_SKIP_TOKENS = frozenset(
    {
        "skip",
        "none",
        "no",
        "n",
        "nope",
        "nothing",
        "no middle",
        "no middle name",
        "don't have one",
        "dont have one",
        "do not have one",
        "doesn't have one",
        "doesnt have one",
        "does not have one",
        "i don't have any",
        "i dont have any",
        "i don't have one",
        "i dont have one",
        "i don't have",
        "i dont have",
        "don't have any",
        "dont have any",
        "do not have any",
        "no thank you",
        "na",
        "n/a",
    }
)

# Reserved skip marker for optional MRN (never written to the form).
MRN_SKIP_MARKER = "__SKIP__"
MRN_SKIP_TOKENS = frozenset(
    {
        MRN_SKIP_MARKER.lower(),
        "skip",
        "none",
        "no",
        "n",
        "nope",
        "nothing",
        "no mrn",
        "don't have one",
        "do not have one",
        "doesn't have one",
        "does not have one",
        "na",
        "n/a",
    }
)

# Caller-facing only — natural spoken script (no tool jargon).
LAST_NAME_QUESTION = "And what's the member's last name?"

LAST_NAME_RETRY = (
    "Sorry, I didn't catch the last name. Could you say it again?"
)

FIRST_NAME_QUESTION = "What's the member's first name?"

FIRST_NAME_RETRY = (
    "Sorry, I didn't catch the first name. Could you say it again?"
)

MIDDLE_NAME_QUESTION = (
    "Do they have a middle name? Please say yes or no."
)

MIDDLE_NAME_VALUE_QUESTION = (
    "Okay — what's the middle name? "
    "I'll repeat it back with the spelling so we can confirm before I enter it."
)

MIDDLE_NAME_RETRY = (
    "I just need a yes or no — do they have a middle name?"
)

MIDDLE_NAME_VALUE_RETRY = (
    "Sorry, could you say the middle name again?"
)

HOUSEHOLD_ROLE_QUESTION = (
    "How is the member related to the household? "
    "Are they a child, spouse, head of household, domestic partner, "
    "non-dependent, or other dependent? "
    "You can also say skip if you're not sure."
)

HOUSEHOLD_ROLE_RETRY = (
    "Which of those best describes them? "
    "You can say skip if you're unsure."
)

MEDICAID_SUBSCRIBER_QUESTION = (
    "Do you have the member's Medicaid Subscriber ID?"
)

MEDICAID_SUBSCRIBER_VALUE_QUESTION = (
    "Sure. Please read the ID to me at a comfortable pace. "
    "You can say it in short groups if that's easier. "
    "I'll repeat it back to make sure I heard it correctly."
)

MEDICAID_SUBSCRIBER_RETRY = (
    "Just checking, do you have their Medicaid Subscriber ID?"
)

MEDICAID_SUBSCRIBER_VALUE_RETRY = (
    "No problem. Could you read the ID again? I'll check it once more."
)

MEDICAID_SUBSCRIBER_CONFIRM_RETRY = (
    "I didn't catch a clear ID. Could you read it again?"
)

_YES_TOKENS = frozenset(
    {
        "yes",
        "y",
        "yeah",
        "yep",
        "yup",
        "sure",
        "i do",
        "they do",
        "we do",
        "have one",
        "i have one",
        "they have one",
        "yes i do",
        "yes they do",
        "yes we do",
    }
)

MRN_QUESTION = (
    "Do you have the member's medical record number, or MRN?"
)

MRN_VALUE_QUESTION = (
    "Sure. Please read the number to me at a comfortable pace. "
    "You can say the digits one at a time or in small groups. "
    "I'll repeat it back to make sure I heard it correctly."
)

MRN_RETRY = "Just checking, do you have their medical record number?"

MRN_VALUE_RETRY = (
    "No problem. Could you read the number again? I'll check it once more."
)

MRN_CONFIRM_RETRY = (
    "I didn't catch a clear number. Could you read the digits again?"
)

DOB_QUESTION = (
    "What's the member's date of birth? Please include the month, day and "
    "full year. For example, October twenty-second, two thousand three."
)

DOB_RETRY = (
    "Sorry, I didn't catch the full date. "
    "Could you say the month, day and four-digit year?"
)

SEX_QUESTION = (
    "What should I enter for the member's sex: female, male, or other?"
)

SEX_RETRY = "Sorry, I didn't catch that. Is it female, male, or other?"

PREFERRED_CONTACT_QUESTION = (
    "What's their preferred contact method? "
    "Email, SMS, cell phone, home phone, mail delivery, or not available — "
    "or skip if you're not sure."
)

PREFERRED_CONTACT_RETRY = (
    "Which contact method works best? "
    "Email, SMS, cell phone, home phone, mail delivery, not available, or skip."
)

HOME_PHONE_QUESTION = (
    "What's their home phone number? "
    "Say the digits at a comfortable pace — I'll repeat them back. "
    "You can also say skip."
)

HOME_PHONE_RETRY = (
    "No problem. Could you say the full home phone again?"
)

CELL_PHONE_QUESTION = (
    "What's their cell phone number? "
    "This one is required. "
    "Say the digits at a comfortable pace — I'll repeat them back."
)

CELL_PHONE_RETRY = (
    "No problem. Could you say the full cell phone again?"
)

CELL_PHONE_REQUIRED_RETRY = (
    "Cell phone is required and can't be skipped. "
    "Please say the full 10-digit cell phone number."
)

WORK_PHONE_QUESTION = (
    "What's their work phone number? "
    "Say the digits at a comfortable pace — I'll repeat them back. "
    "You can also say skip."
)

WORK_PHONE_RETRY = (
    "No problem. Could you say the full work phone again?"
)

EMAIL_QUESTION = (
    "What's their email address? "
    "Say it at a comfortable pace — I'll repeat it back. "
    "You can also say skip."
)

EMAIL_REQUIRED_QUESTION = (
    "Preferred contact method is Email, so I need their email address. "
    "Say it at a comfortable pace — I'll repeat it back."
)

EMAIL_RETRY = (
    "Sorry, I didn't catch the email. "
    "Could you say it again — for example name at gmail dot com — or skip?"
)

EMAIL_REQUIRED_RETRY = (
    "Email can't be skipped when preferred contact is Email. "
    "Please say the email address — for example name at gmail dot com."
)

DIGITAL_APPLICATION_SENT = (
    "I've sent the digital application link to the phone number. "
    "Thank you for your time. Goodbye."
)

DIGITAL_APPLICATION_SEND_FAILED = (
    "I saved the member, but I could not send the digital application yet. "
    "Would you like me to try again?"
)


def digital_application_sent_spoken(call_id: str = "") -> str:
    """Closing line after Send Digital Application — mention phone when known."""
    phone = ""
    try:
        from app.live_session import get_phone_value, resolve_prior_phone

        phone = get_phone_value(call_id, "cell_phone")
        if not phone:
            prior = resolve_prior_phone(call_id, "cell_phone")
            if prior:
                phone = prior[1]
    except Exception:
        phone = ""

    digits = "".join(ch for ch in (phone or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10:
        spoken_phone = f"{digits[:3]}-{digits[3:6]}-{digits[6:]}"
        return (
            f"I've sent the digital application link to the phone number "
            f"{spoken_phone}. Thank you for your time. Goodbye."
        )
    return DIGITAL_APPLICATION_SENT

SAVE_NOT_CONFIRMED = (
    "I clicked Save, but PointCare did not confirm the record was saved. "
    "Would you like me to try again?"
)

SAVE_CLICK_FAILED = (
    "I could not click Save on the form. Would you like me to try again?"
)

CALL_END_THANK_YOU = "Thank you for your time. Goodbye."


def _normalize_skip_text(value: str) -> str:
    """Lowercase, strip punctuation so ASR 'No.' / 'No!' still skip."""
    text = (value or "").strip().lower()
    text = re.sub(r"[^\w\s'/]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def spoken_advance(spoken_next: str) -> str:
    """Next-field speech without a repeated 'Got it' ack."""
    return (spoken_next or "").strip()


def is_clarification_request(value: str) -> bool:
    """True when the caller is confused / wants the question repeated — not an answer.

    Examples: \"can you repeat\", \"come again\", \"what are you asking\",
    \"which one\", \"ask me that again\", \"huh\", \"pardon\".
    """
    text = _normalize_skip_text(value)
    if not text:
        return False

    exact = {
        "what",
        "huh",
        "hm",
        "hmm",
        "eh",
        "pardon",
        "pardon me",
        "sorry",
        "excuse me",
        "come again",
        "say again",
        "say that again",
        "one more time",
        "once more",
        "repeat",
        "repeat that",
        "repeat please",
        "please repeat",
        "which one",
        "which",
        "what one",
        "what was that",
        "what's that",
        "whats that",
        "what do you mean",
        "i don't understand",
        "i dont understand",
        "don't understand",
        "dont understand",
        "i'm confused",
        "im confused",
        "confused",
        "clarify",
        "can you clarify",
    }
    if text in exact:
        return True

    phrases = (
        "can you repeat",
        "could you repeat",
        "please repeat",
        "repeat the question",
        "repeat that question",
        "say that again",
        "say it again",
        "ask me again",
        "ask me that again",
        "ask again",
        "ask that again",
        "come again",
        "one more time",
        "what are you asking",
        "what are we asking",
        "what did you ask",
        "what was the question",
        "what's the question",
        "whats the question",
        "which one",
        "which question",
        "what do you mean",
        "i didn't catch",
        "i didnt catch",
        "didn't catch that",
        "didnt catch that",
        "didn't hear",
        "didnt hear",
        "say what",
        "sorry what",
        "sorry come again",
        "can you say that again",
        "could you say that again",
        "can you ask again",
        "could you ask again",
        "remind me",
        "what was that again",
    )
    if any(p in text for p in phrases):
        return True

    if re.search(
        r"\b(?:repeat|rephrase|clarify)\b.*\b(?:question|that|please|again)?\b",
        text,
    ) and not re.search(r"\b(?:don't|dont|do not|never)\s+repeat\b", text):
        return True
    if re.search(r"\bwhat\s+(?:are|were)\s+you\s+ask", text):
        return True
    if re.search(r"\bwhich\s+one\b", text):
        return True
    return False


def is_middle_skip(value: str) -> bool:
    text = _normalize_skip_text(value)
    if not text:
        return False
    if text in MIDDLE_SKIP_TOKENS:
        return True
    if text.startswith("skip"):
        return True
    # Common spoken declines Retell may send as a short phrase.
    phrases = (
        "no middle",
        "don't have",
        "dont have",
        "do not have",
        "doesn't have",
        "doesnt have",
        "does not have",
        "no thanks",
        "nah",
        "nope",
        "nothing",
        "without middle",
        "have any",  # "i don't have any" / "don't have any"
        "not have a middle",
        "no middle name",
    )
    if any(p in text for p in phrases):
        return True
    # "i don't have any" / "we dont have a middle name"
    if re.search(r"\b(don'?t|do not|doesn'?t|does not)\s+have\b", text):
        return True
    if re.search(r"\b(no|without)\s+(a\s+)?middle\b", text):
        return True
    return False


def is_household_skip(value: str) -> bool:
    text = _normalize_skip_text(value)
    if not text:
        return False
    if text in MIDDLE_SKIP_TOKENS or text == MRN_SKIP_MARKER.lower():
        return True
    if text.startswith("skip"):
        return True
    # "I want to skip" / "just skip" / "can we skip" / "skipped" / "skipping"
    if re.search(r"\bskip(?:ped|ping)?\b", text):
        return True
    phrases = (
        "not sure",
        "don't know",
        "dont know",
        "do not know",
        "no idea",
        "no role",
        "no household",
        "pass",
        "next question",
        "move on",
        "leave it",
        "leave blank",
        "blank",
        "none of those",
        "none of the above",
        "i'll skip",
        "ill skip",
        "let's skip",
        "lets skip",
        "we can skip",
        "can skip",
    )
    if any(p in text for p in phrases):
        return True
    return False


def is_preferred_contact_skip(value: str) -> bool:
    """Optional Preferred Contact Method uses the same skip language as household."""
    return is_household_skip(value)


def is_contact_detail_skip(value: str) -> bool:
    """Optional phone/email skip."""
    # "same as home" is reuse — never treat as skip.
    if parse_same_phone_source(value) is not None or is_same_phone_request(value):
        return False
    return is_household_skip(value)


def is_same_phone_request(value: str) -> bool:
    """Caller wants to reuse a phone already collected this call."""
    text = _normalize_skip_text(value)
    if not text:
        return False
    if text in {"same", "same number", "same phone", "same one", "the same"}:
        return True
    if re.search(
        r"\b(?:same|identical)\b.*\b(?:number|phone|one)?\b",
        text,
    ) and not re.search(r"\b(?:not|different|new)\b", text):
        return True
    if re.search(
        r"\b(?:use|copy|keep)\s+(?:the\s+)?same\b",
        text,
    ):
        return True
    return parse_same_phone_source(value) is not None


def parse_same_phone_source(value: str) -> str | None:
    """If speech names a source phone (home/cell/work), return that field_id."""
    text = _normalize_skip_text(value)
    if not text:
        return None
    # Require a "same/use/copy" cue OR explicit "as home phone".
    same_cue = bool(
        re.search(r"\b(?:same|identical|use|copy|keep)\b", text)
        or re.search(r"\bas\s+(?:the\s+)?(?:home|cell|mobile|work)\b", text)
    )
    if not same_cue:
        return None
    if re.search(r"\b(?:home(?:\s*phone)?)\b", text):
        return "home_phone"
    if re.search(r"\b(?:cell(?:\s*phone)?|mobile(?:\s*phone)?)\b", text):
        return "cell_phone"
    if re.search(r"\b(?:work(?:\s*phone)?)\b", text):
        return "work_phone"
    return None


def is_mrn_skip(value: str) -> bool:
    text = (value or "").strip()
    if text == MRN_SKIP_MARKER:
        return True
    lowered = _normalize_skip_text(text)
    if lowered in MRN_SKIP_TOKENS:
        return True
    if lowered.startswith("skip"):
        return True
    if re.search(r"\bskip\b", lowered):
        return True
    return False


def is_medicaid_subscriber_skip(value: str) -> bool:
    """Optional Medicaid Subscriber ID uses the same skip language as MRN."""
    return is_mrn_skip(value) or is_household_skip(value)


def is_yes_answer(value: str) -> bool:
    """Affirmative gate answer (yes / yeah / I do / …)."""
    text = _normalize_skip_text(value)
    if not text:
        return False
    if text in _YES_TOKENS:
        return True
    if text.startswith("yes"):
        return True
    return False


def is_medicaid_yes(value: str) -> bool:
    """Gate answer: caller confirms they have a Medicaid Subscriber ID."""
    return is_yes_answer(value)


def is_middle_yes(value: str) -> bool:
    """Gate answer: caller confirms they have a middle name."""
    return is_yes_answer(value)


def is_mrn_yes(value: str) -> bool:
    """Gate answer: caller confirms they have an MRN."""
    return is_yes_answer(value)


def looks_like_mrn(value: str) -> bool:
    """True when the utterance already looks like an MRN (digits / spoken digits)."""
    text = (value or "").strip()
    if not text:
        return False
    if is_mrn_yes(text) or is_mrn_skip(text):
        return False
    if re.search(r"\d", text):
        return True
    from app.spoken_digits import spoken_id_to_digits

    return bool(spoken_id_to_digits(text))


def match_household_role_utterance(value: str) -> str | None:
    """Return exact Household Role catalog label when the utterance is a role."""
    from app.catalog_match import match_catalog_option
    from app.form_options import HOUSEHOLD_ROLES

    return match_catalog_option(value, HOUSEHOLD_ROLES)


def looks_like_medicaid_id(value: str) -> bool:
    """True when the utterance already contains an ID (digits or alnum token).

    Household Role answers (e.g. ``non dependent``) must never look like an ID.
    """
    text = (value or "").strip()
    if not text:
        return False
    if is_medicaid_yes(text) or is_medicaid_subscriber_skip(text):
        return False
    # "Non-Dependent" / "spouse" / etc. are roles, not Medicaid IDs.
    if match_household_role_utterance(text):
        return False
    if re.search(r"\d", text):
        return True
    token = re.sub(r"[^A-Za-z0-9\-]", "", text)
    return len(token) >= 4


def question_for_field(field_id: str, call_id: str = "") -> str:
    """Spoken prompt to re-ask a Personal/Contact field (go-back / retry)."""
    fid = (field_id or "").strip().lower()
    if fid == "email" and call_id:
        from app.live_session import email_required_for_call

        if email_required_for_call(call_id):
            return EMAIL_REQUIRED_QUESTION
    mapping = {
        "first_name": FIRST_NAME_QUESTION,
        "middle_name": MIDDLE_NAME_QUESTION,
        "last_name": LAST_NAME_QUESTION,
        "household_role": HOUSEHOLD_ROLE_QUESTION,
        "medicaid_subscriber_id": MEDICAID_SUBSCRIBER_QUESTION,
        "mrn": MRN_QUESTION,
        "dob": DOB_QUESTION,
        "sex": SEX_QUESTION,
        "preferred_contact_method": PREFERRED_CONTACT_QUESTION,
        "home_phone": HOME_PHONE_QUESTION,
        "cell_phone": CELL_PHONE_QUESTION,
        "work_phone": WORK_PHONE_QUESTION,
        "email": EMAIL_QUESTION,
    }
    return mapping.get(fid, f"Let's redo the {fid.replace('_', ' ')}.")


def id_value_complete_enough(value: str, *, minimum: int = 3) -> bool:
    """True when an ID looks finished enough to type (not a 1–2 char partial)."""
    token = re.sub(r"[^A-Za-z0-9]", "", value or "")
    return len(token) >= minimum


def next_after_first_name() -> dict[str, Any]:
    return {
        "next_field_id": "middle_name",
        "next_required": False,
        "spoken_next": MIDDLE_NAME_QUESTION,
    }


def next_after_middle_or_skip() -> dict[str, Any]:
    return {
        "next_field_id": "last_name",
        "next_required": True,
        "spoken_next": LAST_NAME_QUESTION,
    }


def next_after_last_name() -> dict[str, Any]:
    return {
        "next_field_id": "household_role",
        # The value is optional, but a fill/skip tool acknowledgment is required.
        "next_required": True,
        "spoken_next": HOUSEHOLD_ROLE_QUESTION,
    }


def next_after_household_role() -> dict[str, Any]:
    return {
        "next_field_id": "medicaid_subscriber_id",
        "next_required": True,
        "spoken_next": MEDICAID_SUBSCRIBER_QUESTION,
    }


def next_after_medicaid_subscriber() -> dict[str, Any]:
    return {
        "next_field_id": "mrn",
        "next_required": True,
        "spoken_next": MRN_QUESTION,
    }


def next_after_mrn() -> dict[str, Any]:
    return {
        "next_field_id": "dob",
        "next_required": True,
        "spoken_next": DOB_QUESTION,
    }


def next_after_dob() -> dict[str, Any]:
    return {
        "next_field_id": "sex",
        "next_required": True,
        "spoken_next": SEX_QUESTION,
    }


def next_after_sex() -> dict[str, Any]:
    return {
        "next_field_id": "preferred_contact_method",
        "next_required": True,
        "spoken_next": PREFERRED_CONTACT_QUESTION,
    }


def next_after_preferred_contact() -> dict[str, Any]:
    return {
        "next_field_id": "home_phone",
        "next_required": False,
        "spoken_next": HOME_PHONE_QUESTION,
    }


def next_after_home_phone() -> dict[str, Any]:
    return {
        "next_field_id": "cell_phone",
        "next_required": False,
        "spoken_next": CELL_PHONE_QUESTION,
    }


def next_after_cell_phone() -> dict[str, Any]:
    return {
        "next_field_id": "work_phone",
        "next_required": False,
        "spoken_next": WORK_PHONE_QUESTION,
    }


def next_after_work_phone() -> dict[str, Any]:
    return {
        "next_field_id": "email",
        "next_required": False,
        "spoken_next": EMAIL_QUESTION,
    }


def next_after_email() -> dict[str, Any]:
    return {
        "next_field_id": "save",
        "next_required": False,
        "spoken_next": "Want me to save the member now, or wrap up?",
    }


def sequence_redirect(
    field_id: str,
    completed: set[str],
) -> dict[str, Any] | None:
    """Block advancing past Last Name, Household Role, or unacknowledged MRN.

    Soft gates: only enforce after the prior required step was completed in
    this live session so isolated unit tests (e.g. DOB-only) keep working.
    """
    fid = (field_id or "").strip().lower()
    if "first_name" not in completed:
        return None

    # --- Last name gate ---
    if fid in NAME_FIELDS:
        pass  # name fields handled below / allowed
    elif "last_name" not in completed:
        if fid in FIELDS_REQUIRING_LAST_NAME or fid not in NAME_FIELDS:
            return {
                "ok": False,
                "spoken": LAST_NAME_RETRY,
                "field_id": fid,
                "next_field_id": "last_name",
                "next_required": True,
                "error": "sequence_blocked_missing_last_name",
            }

    # --- Household Role acknowledgment gate (fill or explicit skip) ---
    if "last_name" in completed and "household_role" not in completed:
        if fid in PRE_HOUSEHOLD_FIELDS:
            return None
        if fid in FIELDS_REQUIRING_HOUSEHOLD_ACK:
            return {
                "ok": False,
                "spoken": HOUSEHOLD_ROLE_RETRY,
                "field_id": fid,
                "next_field_id": "household_role",
                "next_required": True,
                "error": "sequence_blocked_missing_household_role",
            }

    # --- Optional Medicaid Subscriber ID acknowledgment ---
    if "household_role" in completed and "medicaid_subscriber_id" not in completed:
        if fid in PRE_MEDICAID_FIELDS:
            return None
        if fid in FIELDS_REQUIRING_MEDICAID_ACK:
            return {
                "ok": False,
                "spoken": MEDICAID_SUBSCRIBER_RETRY,
                "field_id": fid,
                "next_field_id": "medicaid_subscriber_id",
                "next_required": True,
                "error": "sequence_blocked_missing_medicaid_subscriber_id",
            }

    # --- MRN acknowledgment gate (fill or explicit skip) ---
    if "medicaid_subscriber_id" in completed and "mrn" not in completed:
        if fid in PRE_MRN_FIELDS:
            return None
        if fid in FIELDS_REQUIRING_MRN_ACK:
            return {
                "ok": False,
                "spoken": MRN_RETRY,
                "field_id": fid,
                "next_field_id": "mrn",
                "next_required": True,
                "error": "sequence_blocked_missing_mrn",
            }

    # --- DOB gate before Sex / later fields ---
    if "mrn" in completed and "dob" not in completed:
        if fid in PRE_MRN_FIELDS or fid == "dob":
            return None
        if fid in FIELDS_REQUIRING_DOB:
            return {
                "ok": False,
                "spoken": DOB_RETRY,
                "field_id": fid,
                "next_field_id": "dob",
                "next_required": True,
                "error": "sequence_blocked_missing_dob",
            }

    # --- Sex gate before Contact and later sections ---
    if "dob" in completed and "sex" not in completed:
        if fid in PRE_MRN_FIELDS or fid in {"dob", "sex"}:
            return None
        if fid in FIELDS_REQUIRING_SEX:
            return {
                "ok": False,
                "spoken": SEX_RETRY,
                "field_id": fid,
                "next_field_id": "sex",
                "next_required": True,
                "error": "sequence_blocked_missing_sex",
            }

    # --- Preferred Contact Method acknowledgment (fill or skip) ---
    if "sex" in completed and "preferred_contact_method" not in completed:
        if fid in PRE_CONTACT_METHOD_FIELDS:
            return None
        if fid in FIELDS_REQUIRING_PREFERRED_CONTACT_ACK:
            return {
                "ok": False,
                "spoken": PREFERRED_CONTACT_RETRY,
                "field_id": fid,
                "next_field_id": "preferred_contact_method",
                "next_required": True,
                "error": "sequence_blocked_missing_preferred_contact_method",
            }

    # --- Cell Phone required before later Contact / save ---
    if "preferred_contact_method" in completed and "cell_phone" not in completed:
        if fid in PRE_CELL_PHONE_FIELDS:
            return None
        if fid in FIELDS_REQUIRING_CELL_PHONE:
            return {
                "ok": False,
                "spoken": CELL_PHONE_REQUIRED_RETRY,
                "field_id": fid,
                "next_field_id": "cell_phone",
                "next_required": True,
                "error": "sequence_blocked_missing_cell_phone",
            }
    return None


def already_completed_response(
    field_id: str,
    completed: set[str],
    *,
    skipped: set[str] | None = None,
) -> dict[str, Any] | None:
    """Idempotent success when the same field is submitted again."""
    fid = (field_id or "").strip().lower()
    skipped = skipped or set()
    if fid not in completed:
        return None
    if fid == "first_name":
        nxt = next_after_first_name()
        if "mrn" in completed:
            nxt = next_after_mrn()
        elif "medicaid_subscriber_id" in completed:
            nxt = next_after_medicaid_subscriber()
        elif "household_role" in completed:
            nxt = next_after_household_role()
        elif "last_name" in completed:
            nxt = next_after_last_name()
        elif "middle_name" in completed:
            nxt = next_after_middle_or_skip()
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "middle_name":
        nxt = next_after_middle_or_skip()
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "last_name":
        nxt = next_after_last_name()
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "household_role":
        nxt = next_after_household_role()
        was_skip = fid in skipped
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "skipped": was_skip,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "medicaid_subscriber_id":
        nxt = next_after_medicaid_subscriber()
        was_skip = fid in skipped
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "skipped": was_skip,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "mrn":
        nxt = next_after_mrn()
        was_skip = fid in skipped
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "skipped": was_skip,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "dob":
        nxt = next_after_dob()
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "sex":
        nxt = next_after_sex()
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "preferred_contact_method":
        nxt = next_after_preferred_contact()
        was_skip = fid in skipped
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "skipped": was_skip,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "home_phone":
        nxt = next_after_home_phone()
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "skipped": fid in skipped,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "cell_phone":
        nxt = next_after_cell_phone()
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "skipped": fid in skipped,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "work_phone":
        nxt = next_after_work_phone()
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "skipped": fid in skipped,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    if fid == "email":
        nxt = next_after_email()
        return {
            "ok": True,
            "spoken": spoken_advance(nxt["spoken_next"]),
            "field_id": fid,
            "already_completed": True,
            "skipped": fid in skipped,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }
    return {
        "ok": True,
        "spoken": "That field is already on the form. Please continue with the next question.",
        "field_id": fid,
        "already_completed": True,
    }


def attach_next_fields(payload: dict[str, Any], **next_meta: Any) -> dict[str, Any]:
    out = dict(payload)
    out.update(next_meta)
    return out
