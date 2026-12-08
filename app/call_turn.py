"""In-process conversation turns for Retell Custom LLM (no HTTP tool hop)."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from app.field_sequence import (
    CELL_PHONE_QUESTION,
    CELL_PHONE_REQUIRED_RETRY,
    CELL_PHONE_RETRY,
    EMAIL_QUESTION,
    EMAIL_REQUIRED_QUESTION,
    EMAIL_REQUIRED_RETRY,
    EMAIL_RETRY,
    FIRST_NAME_QUESTION,
    FIRST_NAME_RETRY,
    HOME_PHONE_QUESTION,
    HOME_PHONE_RETRY,
    HOUSEHOLD_ROLE_QUESTION,
    HOUSEHOLD_ROLE_RETRY,
    LAST_NAME_QUESTION,
    LAST_NAME_RETRY,
    MEDICAID_SUBSCRIBER_CONFIRM_RETRY,
    MEDICAID_SUBSCRIBER_QUESTION,
    MEDICAID_SUBSCRIBER_VALUE_QUESTION,
    MEDICAID_SUBSCRIBER_VALUE_RETRY,
    MIDDLE_NAME_QUESTION,
    MIDDLE_NAME_RETRY,
    MIDDLE_NAME_VALUE_QUESTION,
    MIDDLE_NAME_VALUE_RETRY,
    DOB_RETRY,
    MRN_CONFIRM_RETRY,
    MRN_QUESTION,
    MRN_RETRY,
    MRN_VALUE_QUESTION,
    MRN_VALUE_RETRY,
    CALL_END_THANK_YOU,
    DIGITAL_APPLICATION_SENT,
    PREFERRED_CONTACT_QUESTION,
    PREFERRED_CONTACT_RETRY,
    SEX_QUESTION,
    SEX_RETRY,
    WORK_PHONE_QUESTION,
    WORK_PHONE_RETRY,
    is_clarification_request,
    is_contact_detail_skip,
    is_household_skip,
    is_preferred_contact_skip,
    is_medicaid_subscriber_skip,
    is_medicaid_yes,
    is_middle_skip,
    is_middle_yes,
    is_mrn_skip,
    is_mrn_yes,
    is_same_phone_request,
    is_yes_answer,
    looks_like_medicaid_id,
    looks_like_mrn,
    match_household_role_utterance,
    parse_same_phone_source,
    question_for_field,
)
from app.catalog_match import match_catalog_option
from app.fields import get_field
from app.fill import run_submit_field
from app.live_session import (
    clear_field_completed,
    email_required_for_call,
    get_completed_fields_for_call,
    get_skipped_fields_for_call,
    resolve_prior_phone,
    set_middle_awaiting_name,
    set_phone_value,
    set_preferred_contact_method,
)
from app.name_sanitize import (
    extract_spoken_person_name,
    looks_like_letter_spelling,
    normalize_spoken_email,
    sanitize_medicaid_subscriber_id,
    sanitize_mrn,
    spoken_identifier_chars,
    spoken_spelling,
)
from app.prompt import ADD_MEMBER_GREETING
from app.spoken_digits import spoken_id_to_digits

logger = logging.getLogger(__name__)

# Live path — Personal then Contact (expand Contact accordion on first Contact fill).
_PERSONAL_ORDER = (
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
    "work_phone",
    "email",
)
_CONTACT_PHONE_FIELDS = frozenset({"home_phone", "cell_phone", "work_phone"})

# Fields where ASR often revises the same tip (digits / spelling) — allow re-fill.
_REVISION_FIELDS = frozenset(
    {"mrn", "medicaid_subscriber_id", "dob", "first_name", "middle_name", "last_name"}
)
_NAME_FIELDS = frozenset({"first_name", "middle_name", "last_name"})

_SAVE_YES = frozenset(
    {"yes", "y", "yeah", "yep", "sure", "ok", "okay", "save", "please save", "yes save"}
)
_END_TOKENS = frozenset(
    {"no", "n", "nope", "end", "done", "bye", "goodbye", "hang up", "that's all", "thats all"}
)
_NAME_WRONG = frozenset(
    {
        "no",
        "n",
        "nope",
        "wrong",
        "incorrect",
        "not right",
        "that's wrong",
        "thats wrong",
        "no that's wrong",
        "spell",
        "respell",
        "re spell",
    }
)


@dataclass
class TurnController:
    call_id: str
    next_field_id: str = "first_name"
    last_speech: str = ""
    phase: str = "personal"  # personal | save_offer | done
    last_response_id: int = -1
    last_user_index: int = -1
    last_utterance: str = ""
    last_field_id: str = ""
    # Two-step optional fields: False = yes/no gate; True = waiting for value.
    medicaid_awaiting_id: bool = False
    middle_awaiting_name: bool = False
    mrn_awaiting_value: bool = False
    # Name confirm: spell back before typing into the form.
    name_confirm_field: str = ""
    name_pending: str = ""
    name_awaiting_spell: bool = False
    # ID confirm: read back characters/digits before typing into the form.
    id_confirm_field: str = ""
    id_pending: str = ""


@dataclass
class TurnResult:
    speech: str
    end_call: bool = False
    field_id: str = ""
    ok: bool = True


_controllers: dict[str, TurnController] = {}


def get_controller(call_id: str) -> TurnController:
    cid = (call_id or "").strip()
    if cid not in _controllers:
        _controllers[cid] = TurnController(call_id=cid)
    return _controllers[cid]


def clear_controller(call_id: str) -> None:
    cid = (call_id or "").strip()
    _controllers.pop(cid, None)


def begin_speech(call_id: str) -> str:
    ctrl = get_controller(call_id)
    ctrl.next_field_id = "first_name"
    ctrl.phase = "personal"
    ctrl.medicaid_awaiting_id = False
    ctrl.middle_awaiting_name = False
    ctrl.mrn_awaiting_value = False
    ctrl.name_confirm_field = ""
    ctrl.name_pending = ""
    ctrl.name_awaiting_spell = False
    ctrl.id_confirm_field = ""
    ctrl.id_pending = ""
    ctrl.last_speech = ADD_MEMBER_GREETING
    return ctrl.last_speech


def _clear_name_confirm(ctrl: TurnController) -> None:
    ctrl.name_confirm_field = ""
    ctrl.name_pending = ""
    ctrl.name_awaiting_spell = False


def _clear_id_confirm(ctrl: TurnController) -> None:
    ctrl.id_confirm_field = ""
    ctrl.id_pending = ""


def _name_spell_prompt(field_id: str) -> str:
    return "No problem. How should I spell it?"


def _name_confirm_speech(field_id: str, name: str) -> str:
    spelled = spoken_spelling(name)
    if spelled:
        return f"I heard {name}. Is that {spelled}?"
    return f"I heard {name}. Did I get that right?"


def _name_spell_confirm_speech(name: str) -> str:
    spelled = spoken_spelling(name)
    if spelled:
        return f"Thanks. I have {spelled}. Is that right?"
    return f"Thanks. I have {name}. Is that right?"


_PHONE_MIN_DIGITS = 10
_PHONE_MAX_DIGITS = 10


def _looks_like_id_digits_not_date(utterance: str) -> bool:
    """True when speech is ID/phone digits with no date wording (stale MRN tip)."""
    text = (utterance or "").strip()
    if not text:
        return False
    lowered = text.lower()
    date_hints = (
        "january", "february", "march", "april", "may", "june", "july",
        "august", "september", "october", "november", "december",
        "jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept",
        "oct", "nov", "dec", "birthday", "born", "year", "month", "day",
        "/", "-",
    )
    if any(h in lowered for h in date_hints):
        return False
    # Numeric dates like "5 5 2006" or "05-05-2006" are dates, not IDs.
    if re.search(r"\b(?:19|20)\d{2}\b", text):
        return False
    if not looks_like_mrn(text):
        return False
    digits = re.sub(r"\D", "", spoken_id_to_digits(text) or text)
    # Pure digit strings without a year are almost never a spoken DOB.
    return bool(digits) and len(digits) >= 3


def _normalize_phone_digits(utterance: str) -> str | None:
    """Return up to 10 phone digits from speech (oh/double/triple still parse)."""
    text = (utterance or "").strip()
    if not text:
        return None
    # Prefer spoken words first so "oh" / "double four" survive in parsing.
    digits = re.sub(r"\D", "", spoken_id_to_digits(text) or "")
    if not digits:
        digits = re.sub(r"\D", "", text)
    if not digits:
        return None
    # Drop leading country code 1 when 11 digits.
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) > _PHONE_MAX_DIGITS:
        digits = digits[:_PHONE_MAX_DIGITS]
    return digits or None


def _id_confirm_speech(
    field_id: str,
    value: str,
    *,
    same_as_field: str = "",
) -> str:
    fid = (field_id or "").strip().lower()
    chars = spoken_identifier_chars(value)
    heard = chars or value
    if fid in _CONTACT_PHONE_FIELDS:
        src = (same_as_field or "").strip().lower()
        if src in _CONTACT_PHONE_FIELDS:
            label = src.replace("_", " ")
            return (
                f"Same as the {label} — I heard {heard}. "
                "Should I use that number here too?"
            )
        return f"I heard {heard}. Is that the full phone number?"
    if fid == "email":
        return f"I heard {value}. Is that right?"
    if fid == "mrn":
        return f"I heard {heard}. Did I get the full number right?"
    return f"I heard {heard}. Did I get the whole ID right?"


def _start_name_confirm(
    ctrl: TurnController,
    field_id: str,
    name: str,
    *,
    from_spell: bool = False,
) -> TurnResult:
    ctrl.name_confirm_field = field_id
    ctrl.name_pending = name
    ctrl.name_awaiting_spell = False
    ctrl.next_field_id = field_id
    ctrl.last_field_id = field_id
    ctrl.last_speech = (
        _name_spell_confirm_speech(name)
        if from_spell
        else _name_confirm_speech(field_id, name)
    )
    return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=True)


def _start_id_confirm(
    ctrl: TurnController,
    field_id: str,
    value: str,
    *,
    same_as_field: str = "",
) -> TurnResult:
    ctrl.id_confirm_field = field_id
    ctrl.id_pending = value
    ctrl.next_field_id = field_id
    ctrl.last_field_id = field_id
    if field_id == "medicaid_subscriber_id":
        ctrl.medicaid_awaiting_id = True
    elif field_id == "mrn":
        ctrl.mrn_awaiting_value = True
    ctrl.last_speech = _id_confirm_speech(
        field_id, value, same_as_field=same_as_field
    )
    return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=True)


_FIELD_ALIASES: tuple[tuple[str, str], ...] = (
    ("first name", "first_name"),
    ("firstname", "first_name"),
    ("middle name", "middle_name"),
    ("middlename", "middle_name"),
    ("last name", "last_name"),
    ("lastname", "last_name"),
    ("surname", "last_name"),
    ("household role", "household_role"),
    ("household", "household_role"),
    ("medicaid subscriber id", "medicaid_subscriber_id"),
    ("medicaid subscriber", "medicaid_subscriber_id"),
    ("medicaid id", "medicaid_subscriber_id"),
    ("medicaid", "medicaid_subscriber_id"),
    ("medical record number", "mrn"),
    ("medical record", "mrn"),
    ("date of birth", "dob"),
    ("birthday", "dob"),
    ("dob", "dob"),
    ("mrn", "mrn"),
    ("sex", "sex"),
    ("gender", "sex"),
    ("preferred contact method", "preferred_contact_method"),
    ("preferred contact", "preferred_contact_method"),
    ("contact method", "preferred_contact_method"),
    ("home phone", "home_phone"),
    ("cell phone", "cell_phone"),
    ("mobile phone", "cell_phone"),
    ("work phone", "work_phone"),
    ("email", "email"),
    ("email address", "email"),
)


def _match_field_alias(text: str) -> str | None:
    lowered = _normalize_skip_nav(text)
    # Longest alias first.
    for alias, fid in sorted(_FIELD_ALIASES, key=lambda x: len(x[0]), reverse=True):
        if alias in lowered or lowered == alias.replace(" ", ""):
            return fid
    # Bare tokens.
    tokens = set(lowered.split())
    if "first" in tokens and "name" in tokens:
        return "first_name"
    if "middle" in tokens and "name" in tokens:
        return "middle_name"
    if "last" in tokens and "name" in tokens:
        return "last_name"
    if "first" in tokens and "name" not in tokens and len(tokens) <= 3:
        if any(w in tokens for w in ("go", "change", "update", "correct", "back")):
            return "first_name"
    return None


def _normalize_skip_nav(value: str) -> str:
    text = (value or "").strip().lower()
    text = re.sub(r"[^\w\s'/]+", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_navigation(utterance: str, current_field_id: str) -> str | None:
    """If the caller wants to go back / change a field, return that field_id."""
    text = _normalize_skip_nav(utterance)
    if not text:
        return None

    nav_verbs = (
        "go back",
        "go to",
        "back to",
        "previous",
        "change",
        "update",
        "correct",
        "edit",
        "redo",
        "fix",
        "re enter",
        "reenter",
        "i want to change",
        "i want to update",
        "i need to change",
        "i need to update",
        "let's go back",
        "lets go back",
        "return to",
    )
    if not any(v in text for v in nav_verbs):
        return None

    # Explicit field target.
    target = _match_field_alias(text)
    if target:
        return target

    # "go back" / "previous question" / "change that" → previous field.
    if any(
        p in text
        for p in (
            "go back",
            "previous",
            "last question",
            "prior question",
            "change that",
            "update that",
            "change it",
            "update it",
            "fix that",
            "the previous",
        )
    ):
        current = (current_field_id or "first_name").strip().lower()
        if current not in _PERSONAL_ORDER:
            return "first_name"
        idx = _PERSONAL_ORDER.index(current)
        if idx <= 0:
            return "first_name"
        return _PERSONAL_ORDER[idx - 1]
    return None


def _reopen_from_field(call_id: str, ctrl: TurnController, target: str) -> str:
    """Clear target and later fields; point controller at target; return question."""
    fid = (target or "").strip().lower()
    if fid not in _PERSONAL_ORDER:
        fid = "first_name"
    idx = _PERSONAL_ORDER.index(fid)
    for later in _PERSONAL_ORDER[idx:]:
        clear_field_completed(later, call_id=call_id)
    ctrl.next_field_id = fid
    ctrl.phase = "personal"
    ctrl.medicaid_awaiting_id = False
    ctrl.middle_awaiting_name = False
    ctrl.mrn_awaiting_value = False
    _clear_name_confirm(ctrl)
    _clear_id_confirm(ctrl)
    ctrl.last_field_id = fid
    return question_for_field(fid, call_id=call_id)


def _restated_prompt(call_id: str, ctrl: TurnController) -> tuple[str, str]:
    """Re-ask the current question/confirm with brief acknowledgment.

    Returns ``(speech, field_id)``.
    """
    if ctrl.name_confirm_field and ctrl.name_pending:
        fid = ctrl.name_confirm_field
        speech = (
            _name_spell_confirm_speech(ctrl.name_pending)
            if ctrl.name_awaiting_spell
            else _name_confirm_speech(fid, ctrl.name_pending)
        )
        return f"Sure — {speech}", fid

    if ctrl.id_confirm_field and ctrl.id_pending:
        fid = ctrl.id_confirm_field
        speech = _id_confirm_speech(fid, ctrl.id_pending)
        return f"Sure — {speech}", fid

    if ctrl.phase == "save_offer":
        q = "Would you like me to save this member, or shall we wrap up?"
        return f"Sure — {q}", "save"

    fid = (ctrl.next_field_id or ctrl.last_field_id or "first_name").strip().lower()
    if fid == "middle_name" and ctrl.middle_awaiting_name:
        q = MIDDLE_NAME_VALUE_QUESTION
    elif fid == "medicaid_subscriber_id" and ctrl.medicaid_awaiting_id:
        q = MEDICAID_SUBSCRIBER_VALUE_QUESTION
    elif fid == "mrn" and ctrl.mrn_awaiting_value:
        q = MRN_VALUE_QUESTION
    else:
        q = question_for_field(fid, call_id=call_id)
    return f"Sure — {q}", fid


def _latest_user_utterance(transcript: list) -> tuple[str, int]:
    """Return (utterance, user_index) for the latest user tip."""
    last_text = ""
    last_idx = -1
    if not isinstance(transcript, list):
        return "", -1
    for idx, item in enumerate(transcript):
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or item.get("speaker") or "").strip().lower()
        if role not in ("user", "human", "caller"):
            continue
        content = item.get("content") or item.get("utterance") or item.get("text") or ""
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict):
                    parts.append(str(block.get("text") or block.get("content") or ""))
                else:
                    parts.append(str(block))
            content = " ".join(parts)
        text = str(content or "").strip()
        if text:
            last_text = text
            last_idx = idx
    return last_text, last_idx


def classify_dedupe(
    ctrl: TurnController,
    transcript: list,
    *,
    response_id: int,
) -> tuple[str, str, int]:
    """Return (dedupe_reason, utterance, user_index). process = handle turn."""
    if response_id == ctrl.last_response_id and ctrl.last_speech:
        return "duplicate_response_id", ctrl.last_utterance, ctrl.last_user_index
    utterance, user_index = _latest_user_utterance(transcript)
    if (
        user_index >= 0
        and user_index == ctrl.last_user_index
        and utterance
        and utterance == ctrl.last_utterance
        and ctrl.last_speech
    ):
        return "stale_tip", utterance, user_index
    # Same tip grew longer (ASR finished more digits) — re-process.
    if (
        user_index >= 0
        and user_index == ctrl.last_user_index
        and utterance
        and ctrl.last_utterance
        and utterance != ctrl.last_utterance
        and (
            utterance.lower().startswith(ctrl.last_utterance.lower())
            or ctrl.last_utterance.lower() in utterance.lower()
        )
        and len(utterance) > len(ctrl.last_utterance)
    ):
        return "asr_extension", utterance, user_index
    return "process", utterance, user_index


def mark_turn_handled(
    ctrl: TurnController,
    *,
    response_id: int,
    utterance: str,
    user_index: int,
) -> None:
    ctrl.last_response_id = response_id
    ctrl.last_utterance = utterance or ""
    ctrl.last_user_index = user_index


def _normalize_value(field_id: str, utterance: str) -> str | None:
    text = (utterance or "").strip()
    if not text:
        return None
    fid = field_id
    if fid in _NAME_FIELDS:
        if fid == "middle_name" and is_middle_skip(text):
            return "skip"
        return extract_spoken_person_name(text)
    if fid == "household_role":
        if is_household_skip(text):
            return "skip"
        spec = get_field(fid)
        return match_catalog_option(text, spec.catalog if spec else ())
    if fid == "preferred_contact_method":
        if is_preferred_contact_skip(text):
            return "skip"
        spec = get_field(fid)
        return match_catalog_option(text, spec.catalog if spec else ())
    if fid in _CONTACT_PHONE_FIELDS:
        if is_contact_detail_skip(text):
            return "skip"
        return _normalize_phone_digits(text)
    if fid == "email":
        if is_contact_detail_skip(text):
            return "skip"
        return normalize_spoken_email(text)
    if fid == "medicaid_subscriber_id":
        # Gate tokens are handled in process_user_turn — never treat "yes" as an ID.
        if is_medicaid_yes(text):
            return None
        if is_medicaid_subscriber_skip(text):
            return "__SKIP__"
        # Household roles must never normalize into a Medicaid ID.
        if match_household_role_utterance(text):
            return None
        # Keep letters + digits (do NOT use MRN digit-only sanitize).
        cleaned, _ = sanitize_medicaid_subscriber_id(text)
        return cleaned
    if fid == "mrn":
        if is_mrn_skip(text):
            return "__SKIP__"
        cleaned, _ = sanitize_mrn(text)
        if cleaned:
            return cleaned
        digits = spoken_id_to_digits(text)
        if digits:
            return digits
        token = re.sub(r"[^A-Za-z0-9\-]", " ", text).split()
        return token[0] if token else None
    if fid == "sex":
        spec = get_field(fid)
        return match_catalog_option(text, spec.catalog if spec else ())
    if fid == "dob":
        return text
    return text


async def process_user_turn(
    call_id: str,
    utterance: str,
    *,
    response_id: int = 0,
    dedupe: str = "process",
) -> TurnResult:
    ctrl = get_controller(call_id)
    text = (utterance or "").strip()

    if ctrl.phase == "done":
        return TurnResult(speech=CALL_END_THANK_YOU, end_call=True, ok=True)

    if ctrl.phase == "save_offer":
        if is_clarification_request(text):
            speech, fid = _restated_prompt(call_id, ctrl)
            ctrl.last_speech = speech
            return TurnResult(speech=speech, field_id=fid, ok=True)
        nav_target = parse_navigation(text, ctrl.last_field_id or "sex")
        if nav_target:
            speech = _reopen_from_field(call_id, ctrl, nav_target)
            ctrl.last_speech = f"Okay — going back. {speech}"
            return TurnResult(
                speech=ctrl.last_speech, field_id=nav_target, ok=True
            )
        lowered = text.lower().strip()
        if lowered in _SAVE_YES or "save" in lowered:
            result = await run_submit_field("save", "true", call_id=call_id)
            ok = bool(result.get("ok"))
            # End only after save + Send Digital Application succeeded.
            dig_ok = (
                bool(result.get("end_call"))
                or str(result.get("digital_application_status") or "") == "clicked"
            )
            if dig_ok:
                from app.field_sequence import digital_application_sent_spoken

                speech = digital_application_sent_spoken(call_id)
            else:
                speech = str(result.get("spoken") or DIGITAL_APPLICATION_SENT)
            end = bool(dig_ok)
            ctrl.phase = "done" if end else "save_offer"
            ctrl.last_speech = speech
            return TurnResult(
                speech=ctrl.last_speech,
                end_call=end,
                field_id="save",
                ok=ok or end,
            )
        if lowered in _END_TOKENS or not text:
            ctrl.phase = "done"
            ctrl.last_speech = CALL_END_THANK_YOU
            return TurnResult(speech=ctrl.last_speech, end_call=True, ok=True)
        ctrl.last_speech = (
            "Would you like me to save this member, or shall we wrap up?"
        )
        return TurnResult(speech=ctrl.last_speech, ok=True)

    if not text:
        ctrl.last_speech = ctrl.last_speech or "Sorry, I missed that — one more time?"
        return TurnResult(speech=ctrl.last_speech, ok=False)

    # Confused / "can you repeat?" / "which one?" — restate context; never treat as answer.
    if is_clarification_request(text):
        speech, fid = _restated_prompt(call_id, ctrl)
        ctrl.last_speech = speech
        ctrl.last_field_id = fid
        logger.info(
            "custom_llm clarification call_id=%s field_id=%s",
            call_id[:12],
            fid,
        )
        return TurnResult(speech=speech, field_id=fid, ok=True)

    # Go back / change / update a prior field (not while confirming name/ID).
    if not ctrl.name_confirm_field and not ctrl.id_confirm_field:
        nav_target = parse_navigation(text, ctrl.next_field_id or "first_name")
        if nav_target:
            speech = _reopen_from_field(call_id, ctrl, nav_target)
            ctrl.last_speech = f"Okay — going back. {speech}"
            logger.info(
                "custom_llm navigate call_id=%s target=%s",
                call_id[:12],
                nav_target,
            )
            return TurnResult(speech=ctrl.last_speech, field_id=nav_target, ok=True)

    # ---- Name confirmation (first / middle / last) before form fill ----
    if ctrl.name_confirm_field:
        fid = ctrl.name_confirm_field
        lowered = re.sub(r"[^\w\s']+", " ", text.lower())
        lowered = re.sub(r"\s+", " ", lowered).strip()

        if ctrl.name_awaiting_spell or looks_like_letter_spelling(text):
            spelled_name = extract_spoken_person_name(text)
            if not spelled_name:
                ctrl.last_speech = (
                    "I didn't catch the spelling. How should I spell it?"
                )
                return TurnResult(speech=ctrl.last_speech, field_id=fid, ok=False)
            return _start_name_confirm(ctrl, fid, spelled_name, from_spell=True)

        if is_yes_answer(text) and ctrl.name_pending:
            value = ctrl.name_pending
            field_id = fid
            _clear_name_confirm(ctrl)
            # Already confirmed in-call — fill immediately (skip fill.py re-stage).
            result = await run_submit_field(
                field_id, value, call_id=call_id, confirmed=True
            )
            speech = str(result.get("spoken") or "").strip()
            ok = bool(result.get("ok"))
            ctrl.last_field_id = field_id
            if ok:
                if field_id == "middle_name":
                    ctrl.middle_awaiting_name = False
                nxt = str(result.get("next_field_id") or "").strip()
                if nxt:
                    ctrl.next_field_id = nxt
                elif field_id in _PERSONAL_ORDER:
                    idx = _PERSONAL_ORDER.index(field_id)
                    if idx + 1 < len(_PERSONAL_ORDER):
                        ctrl.next_field_id = _PERSONAL_ORDER[idx + 1]
            if not speech:
                speech = "Sorry, one more time?"
            ctrl.last_speech = speech
            return TurnResult(speech=speech, end_call=False, field_id=field_id, ok=ok)
        if lowered in _NAME_WRONG or is_middle_skip(text) or lowered.startswith("no"):
            ctrl.name_pending = ""
            ctrl.name_awaiting_spell = True
            ctrl.last_speech = _name_spell_prompt(fid)
            return TurnResult(speech=ctrl.last_speech, field_id=fid, ok=False)
        # New name spoken instead of yes/no — re-confirm that.
        new_name = extract_spoken_person_name(text)
        if new_name:
            return _start_name_confirm(ctrl, fid, new_name)
        ctrl.last_speech = (
            _name_confirm_speech(fid, ctrl.name_pending)
            if ctrl.name_pending
            else _name_spell_prompt(fid)
        )
        return TurnResult(speech=ctrl.last_speech, field_id=fid, ok=False)

    # ---- ID confirmation (Medicaid / MRN) before form fill ----
    if ctrl.id_confirm_field:
        fid = ctrl.id_confirm_field
        lowered = re.sub(r"[^\w\s']+", " ", text.lower())
        lowered = re.sub(r"\s+", " ", lowered).strip()

        if is_yes_answer(text) and ctrl.id_pending:
            value = ctrl.id_pending
            field_id = fid
            _clear_id_confirm(ctrl)
            result = await run_submit_field(
                field_id, value, call_id=call_id, confirmed=True
            )
            speech = str(result.get("spoken") or "").strip()
            ok = bool(result.get("ok"))
            ctrl.last_field_id = field_id
            if ok:
                if field_id in _CONTACT_PHONE_FIELDS:
                    set_phone_value(call_id, field_id, value)
                if field_id == "medicaid_subscriber_id":
                    ctrl.medicaid_awaiting_id = False
                if field_id == "mrn":
                    ctrl.mrn_awaiting_value = False
                nxt = str(result.get("next_field_id") or "").strip()
                if nxt:
                    ctrl.next_field_id = nxt
                elif field_id in _PERSONAL_ORDER:
                    idx = _PERSONAL_ORDER.index(field_id)
                    if idx + 1 < len(_PERSONAL_ORDER):
                        ctrl.next_field_id = _PERSONAL_ORDER[idx + 1]
            if not speech:
                speech = "Sorry, one more time?"
            ctrl.last_speech = speech
            return TurnResult(speech=speech, end_call=False, field_id=field_id, ok=ok)

        if (
            lowered in _NAME_WRONG
            or lowered.startswith("no")
            or is_medicaid_subscriber_skip(text)
            or is_mrn_skip(text)
            or is_contact_detail_skip(text)
        ):
            # Cell phone is required — "skip" during confirm must not clear the ask.
            if fid == "cell_phone" and is_contact_detail_skip(text):
                ctrl.last_speech = CELL_PHONE_REQUIRED_RETRY
                return TurnResult(speech=ctrl.last_speech, field_id=fid, ok=False)
            _clear_id_confirm(ctrl)
            if fid == "medicaid_subscriber_id":
                ctrl.medicaid_awaiting_id = True
                ctrl.last_speech = MEDICAID_SUBSCRIBER_VALUE_RETRY
            elif fid == "mrn":
                ctrl.mrn_awaiting_value = True
                ctrl.last_speech = MRN_VALUE_RETRY
            elif fid == "home_phone":
                ctrl.last_speech = HOME_PHONE_RETRY
            elif fid == "cell_phone":
                ctrl.last_speech = CELL_PHONE_RETRY
            elif fid == "work_phone":
                ctrl.last_speech = WORK_PHONE_RETRY
            elif fid == "email":
                ctrl.last_speech = EMAIL_RETRY
            else:
                ctrl.last_speech = MRN_VALUE_RETRY
            ctrl.next_field_id = fid
            return TurnResult(speech=ctrl.last_speech, field_id=fid, ok=False)

        # New ID / phone / email spoken instead of yes/no — re-confirm that.
        if fid == "medicaid_subscriber_id":
            cleaned, _ = sanitize_medicaid_subscriber_id(text)
            retry = MEDICAID_SUBSCRIBER_CONFIRM_RETRY
        elif fid in _CONTACT_PHONE_FIELDS:
            cleaned = _normalize_phone_digits(text)
            if cleaned and len(cleaned) < _PHONE_MIN_DIGITS:
                ctrl.last_speech = (
                    f"I only caught {len(cleaned)} digits. "
                    "Please say the full 10-digit phone number."
                )
                return TurnResult(speech=ctrl.last_speech, field_id=fid, ok=False)
            retry = (
                HOME_PHONE_RETRY
                if fid == "home_phone"
                else CELL_PHONE_RETRY
                if fid == "cell_phone"
                else WORK_PHONE_RETRY
            )
        elif fid == "email":
            cleaned = normalize_spoken_email(text)
            retry = EMAIL_RETRY
        else:
            cleaned, _ = sanitize_mrn(text)
            retry = MRN_CONFIRM_RETRY
        if cleaned:
            return _start_id_confirm(ctrl, fid, cleaned)
        ctrl.last_speech = (
            _id_confirm_speech(fid, ctrl.id_pending) if ctrl.id_pending else retry
        )
        return TurnResult(speech=ctrl.last_speech, field_id=fid, ok=False)

    field_id = ctrl.next_field_id or "first_name"

    # ASR tip grew longer — re-open ONLY while still on that same field.
    # After we advance (MRN→DOB, DOB→sex), ignore tip growth entirely so leftover
    # digits are not parsed as the next field (e.g. MRN tip → "unrecognized DOB").
    if dedupe == "asr_extension":
        still_on_field = (ctrl.next_field_id or "") == (ctrl.last_field_id or "")
        completed = get_completed_fields_for_call(call_id)
        already_done = bool(ctrl.last_field_id) and ctrl.last_field_id in completed
        if (
            ctrl.last_field_id in _REVISION_FIELDS
            and still_on_field
            and not already_done
        ):
            field_id = ctrl.last_field_id
            ctrl.next_field_id = field_id
        elif not still_on_field or already_done:
            speech = ctrl.last_speech or question_for_field(
                ctrl.next_field_id or field_id, call_id=call_id
            )
            return TurnResult(
                speech=speech,
                field_id=ctrl.next_field_id or field_id,
                ok=True,
            )

    # Spelling while on middle yes/no gate → correct first name (never type into middle).
    if (
        field_id == "middle_name"
        and not ctrl.middle_awaiting_name
        and looks_like_letter_spelling(text)
        and not is_middle_skip(text)
        and not is_middle_yes(text)
    ):
        spelled = extract_spoken_person_name(text)
        if spelled:
            completed = get_completed_fields_for_call(call_id)
            if "first_name" in completed:
                clear_field_completed("first_name", call_id=call_id)
            if "middle_name" in completed:
                clear_field_completed("middle_name", call_id=call_id)
            ctrl.middle_awaiting_name = False
            return _start_name_confirm(ctrl, "first_name", spelled)
        ctrl.last_speech = MIDDLE_NAME_RETRY
        return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)

    value: str | None = None

    # Household role — prefer a clear role match; skip only when no role heard.
    if field_id == "household_role":
        spec = get_field(field_id)
        matched = match_catalog_option(text, spec.catalog if spec else ())
        if matched:
            value = matched
        elif is_household_skip(text):
            value = "skip"
        else:
            ctrl.last_speech = HOUSEHOLD_ROLE_RETRY
            return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)

    # Preferred contact method — same dropdown pattern as household role.
    elif field_id == "preferred_contact_method":
        spec = get_field(field_id)
        matched = match_catalog_option(text, spec.catalog if spec else ())
        if matched:
            value = matched
            set_preferred_contact_method(call_id, matched)
        elif is_preferred_contact_skip(text):
            value = "skip"
            set_preferred_contact_method(call_id, "")
        else:
            ctrl.last_speech = PREFERRED_CONTACT_RETRY
            return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)

    # Optional Contact phones — full 10 digits, then read-back confirm (like MRN).
    elif field_id in _CONTACT_PHONE_FIELDS:
        if is_same_phone_request(text) or parse_same_phone_source(text):
            preferred = parse_same_phone_source(text) or ""
            prior = resolve_prior_phone(
                call_id, field_id, preferred_source=preferred
            )
            if not prior:
                ctrl.last_speech = (
                    "I don't have another phone number saved yet. "
                    "Please say the 10-digit number"
                    + (
                        "."
                        if field_id == "cell_phone"
                        else ", or say skip."
                    )
                )
                return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)
            source_fid, digits = prior
            return _start_id_confirm(
                ctrl, field_id, digits, same_as_field=source_fid
            )
        if is_contact_detail_skip(text):
            if field_id == "cell_phone":
                ctrl.last_speech = CELL_PHONE_REQUIRED_RETRY
                return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)
            value = "skip"
        else:
            digits = _normalize_phone_digits(text)
            if not digits:
                ctrl.last_speech = (
                    HOME_PHONE_RETRY
                    if field_id == "home_phone"
                    else CELL_PHONE_RETRY
                    if field_id == "cell_phone"
                    else WORK_PHONE_RETRY
                )
                return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)
            if len(digits) < _PHONE_MIN_DIGITS:
                ctrl.last_speech = (
                    f"I only caught {len(digits)} digits. "
                    "Please say the full 10-digit phone number."
                )
                return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)
            return _start_id_confirm(ctrl, field_id, digits)

    # Email — same capture → read-back confirm → fill as first_name.
    # Required (no skip) when preferred contact method is Email.
    elif field_id == "email":
        if is_contact_detail_skip(text):
            if email_required_for_call(call_id):
                ctrl.last_speech = EMAIL_REQUIRED_RETRY
                return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)
            value = "skip"
        else:
            email = normalize_spoken_email(text)
            if not email:
                ctrl.last_speech = (
                    EMAIL_REQUIRED_RETRY
                    if email_required_for_call(call_id)
                    else EMAIL_RETRY
                )
                return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)
            return _start_id_confirm(ctrl, field_id, email)

    # Sex — map spoken answers clearly (female / male / other).
    elif field_id == "sex":
        spec = get_field(field_id)
        matched = match_catalog_option(text, spec.catalog if spec else ())
        if matched:
            value = matched
        else:
            ctrl.last_speech = SEX_RETRY
            return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)

    # DOB — reject leftover MRN/phone digit tips so they aren't "unrecognized dates".
    elif field_id == "dob":
        if _looks_like_id_digits_not_date(text):
            ctrl.last_speech = DOB_RETRY
            return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)
        value = text

    # First / last name → confirm with spelling before fill.
    elif field_id in ("first_name", "last_name"):
        name = extract_spoken_person_name(text)
        if not name:
            ctrl.last_speech = (
                FIRST_NAME_RETRY if field_id == "first_name" else LAST_NAME_RETRY
            )
            return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)
        return _start_name_confirm(ctrl, field_id, name)

    # Middle name: yes/no gate → only then name → spelling confirm → fill.
    elif field_id == "middle_name":
        if not ctrl.middle_awaiting_name:
            if is_middle_yes(text):
                ctrl.middle_awaiting_name = True
                set_middle_awaiting_name(call_id, True)
                ctrl.last_field_id = field_id
                ctrl.last_speech = MIDDLE_NAME_VALUE_QUESTION
                return TurnResult(
                    speech=ctrl.last_speech, field_id=field_id, ok=True
                )
            if is_middle_skip(text):
                value = "skip"
            else:
                # Do NOT capture a blurted name on the yes/no gate.
                ctrl.last_speech = MIDDLE_NAME_RETRY
                return TurnResult(
                    speech=ctrl.last_speech, field_id=field_id, ok=False
                )
        else:
            # After yes: capture name, then confirm with spelling before fill.
            if is_middle_yes(text):
                ctrl.last_speech = MIDDLE_NAME_VALUE_RETRY
                return TurnResult(
                    speech=ctrl.last_speech, field_id=field_id, ok=False
                )
            if is_middle_skip(text):
                # Changed mind after yes — skip middle and continue.
                value = "skip"
                ctrl.middle_awaiting_name = False
                set_middle_awaiting_name(call_id, False)
            else:
                name = extract_spoken_person_name(text)
                if not name:
                    ctrl.last_speech = MIDDLE_NAME_VALUE_RETRY
                    return TurnResult(
                        speech=ctrl.last_speech, field_id=field_id, ok=False
                    )
                return _start_name_confirm(ctrl, "middle_name", name)

    # Medicaid: yes/no gate → capture → read-back confirm → fill (never fill "yes").
    elif field_id == "medicaid_subscriber_id":
        # If the caller answers with a household role, never type it into Medicaid.
        # Route to Household Role when that field is still open or was skipped.
        role = match_household_role_utterance(text)
        if role:
            completed = get_completed_fields_for_call(call_id)
            skipped = get_skipped_fields_for_call(call_id)
            if "household_role" not in completed or "household_role" in skipped:
                if "household_role" in completed:
                    clear_field_completed("household_role", call_id=call_id)
                ctrl.medicaid_awaiting_id = False
                field_id = "household_role"
                value = role
            else:
                ctrl.last_speech = (
                    MEDICAID_SUBSCRIBER_VALUE_QUESTION
                    if ctrl.medicaid_awaiting_id
                    else MEDICAID_SUBSCRIBER_QUESTION
                )
                return TurnResult(
                    speech=ctrl.last_speech, field_id=field_id, ok=False
                )
        elif not ctrl.medicaid_awaiting_id:
            if is_medicaid_yes(text):
                ctrl.medicaid_awaiting_id = True
                ctrl.last_field_id = field_id
                ctrl.last_speech = MEDICAID_SUBSCRIBER_VALUE_QUESTION
                return TurnResult(
                    speech=ctrl.last_speech,
                    field_id=field_id,
                    ok=True,
                )
            if is_medicaid_subscriber_skip(text):
                value = "__SKIP__"
            elif looks_like_medicaid_id(text):
                cleaned = _normalize_value(field_id, text)
                if cleaned is None or cleaned == "__SKIP__":
                    ctrl.last_speech = MEDICAID_SUBSCRIBER_QUESTION
                    return TurnResult(
                        speech=ctrl.last_speech, field_id=field_id, ok=False
                    )
                return _start_id_confirm(ctrl, field_id, cleaned)
            else:
                ctrl.last_speech = MEDICAID_SUBSCRIBER_QUESTION
                return TurnResult(
                    speech=ctrl.last_speech, field_id=field_id, ok=False
                )
        else:
            if is_medicaid_yes(text):
                ctrl.last_speech = MEDICAID_SUBSCRIBER_CONFIRM_RETRY
                return TurnResult(
                    speech=ctrl.last_speech, field_id=field_id, ok=False
                )
            if is_medicaid_subscriber_skip(text):
                value = "__SKIP__"
            else:
                cleaned = _normalize_value(field_id, text)
                if cleaned is None or cleaned == "__SKIP__":
                    ctrl.last_speech = MEDICAID_SUBSCRIBER_CONFIRM_RETRY
                    return TurnResult(
                        speech=ctrl.last_speech, field_id=field_id, ok=False
                    )
                return _start_id_confirm(ctrl, field_id, cleaned)
    # MRN: yes/no gate → capture → read-back confirm → fill (never fill "yes").
    elif field_id == "mrn":
        if not ctrl.mrn_awaiting_value:
            if is_mrn_yes(text):
                ctrl.mrn_awaiting_value = True
                ctrl.last_field_id = field_id
                ctrl.last_speech = MRN_VALUE_QUESTION
                return TurnResult(
                    speech=ctrl.last_speech, field_id=field_id, ok=True
                )
            if is_mrn_skip(text):
                value = "__SKIP__"
            elif looks_like_mrn(text):
                cleaned = _normalize_value(field_id, text)
                if cleaned is None or cleaned == "__SKIP__":
                    ctrl.last_speech = MRN_QUESTION
                    return TurnResult(
                        speech=ctrl.last_speech, field_id=field_id, ok=False
                    )
                return _start_id_confirm(ctrl, field_id, cleaned)
            else:
                ctrl.last_speech = MRN_RETRY
                return TurnResult(
                    speech=ctrl.last_speech, field_id=field_id, ok=False
                )
        else:
            if is_mrn_yes(text):
                ctrl.last_speech = MRN_CONFIRM_RETRY
                return TurnResult(
                    speech=ctrl.last_speech, field_id=field_id, ok=False
                )
            if is_mrn_skip(text):
                value = "__SKIP__"
            else:
                cleaned = _normalize_value(field_id, text)
                if cleaned is None or cleaned == "__SKIP__":
                    ctrl.last_speech = MRN_CONFIRM_RETRY
                    return TurnResult(
                        speech=ctrl.last_speech, field_id=field_id, ok=False
                    )
                return _start_id_confirm(ctrl, field_id, cleaned)
    else:
        value = _normalize_value(field_id, text)

    if value is None:
        if field_id == "household_role":
            ctrl.last_speech = HOUSEHOLD_ROLE_QUESTION
        elif field_id == "preferred_contact_method":
            ctrl.last_speech = PREFERRED_CONTACT_QUESTION
        elif field_id == "home_phone":
            ctrl.last_speech = HOME_PHONE_QUESTION
        elif field_id == "cell_phone":
            ctrl.last_speech = CELL_PHONE_QUESTION
        elif field_id == "work_phone":
            ctrl.last_speech = WORK_PHONE_QUESTION
        elif field_id == "email":
            ctrl.last_speech = (
                EMAIL_REQUIRED_QUESTION
                if email_required_for_call(call_id)
                else EMAIL_QUESTION
            )
        elif field_id == "sex":
            ctrl.last_speech = SEX_QUESTION
        elif field_id == "mrn":
            ctrl.last_speech = (
                MRN_VALUE_QUESTION if ctrl.mrn_awaiting_value else MRN_QUESTION
            )
        elif field_id == "medicaid_subscriber_id":
            ctrl.last_speech = (
                MEDICAID_SUBSCRIBER_VALUE_QUESTION
                if ctrl.medicaid_awaiting_id
                else MEDICAID_SUBSCRIBER_QUESTION
            )
        elif field_id == "middle_name":
            ctrl.last_speech = (
                MIDDLE_NAME_VALUE_QUESTION
                if ctrl.middle_awaiting_name
                else MIDDLE_NAME_QUESTION
            )
        else:
            label = field_id.replace("_", " ")
            ctrl.last_speech = f"Sorry, could you say the {label} again?"
        return TurnResult(speech=ctrl.last_speech, field_id=field_id, ok=False)

    result = await run_submit_field(field_id, value, call_id=call_id)
    speech = str(result.get("spoken") or "").strip()
    ok = bool(result.get("ok"))
    ctrl.last_field_id = field_id

    if ok:
        if field_id == "middle_name":
            if result.get("awaiting_value"):
                ctrl.middle_awaiting_name = True
                ctrl.next_field_id = "middle_name"
            else:
                ctrl.middle_awaiting_name = False
        if field_id == "medicaid_subscriber_id":
            if result.get("awaiting_value"):
                ctrl.medicaid_awaiting_id = True
                ctrl.next_field_id = "medicaid_subscriber_id"
            else:
                ctrl.medicaid_awaiting_id = False
        if field_id == "mrn":
            if result.get("awaiting_value"):
                ctrl.mrn_awaiting_value = True
                ctrl.next_field_id = "mrn"
            else:
                ctrl.mrn_awaiting_value = False
        nxt = str(result.get("next_field_id") or "").strip()
        if field_id == "email" or nxt == "save":
            ctrl.phase = "save_offer"
            ctrl.next_field_id = "save"
            if "save" not in speech.lower() and "wrap" not in speech.lower():
                speech = ((speech + " ") if speech else "") + (
                    "Want me to save the member now, or wrap up?"
                )
        elif nxt:
            ctrl.next_field_id = nxt
        elif field_id in _PERSONAL_ORDER:
            idx = _PERSONAL_ORDER.index(field_id)
            if idx + 1 < len(_PERSONAL_ORDER):
                ctrl.next_field_id = _PERSONAL_ORDER[idx + 1]

    if not speech:
        speech = "Sorry, one more time?"
    ctrl.last_speech = speech
    logger.info(
        "custom_llm turn call_id=%s field=%s ok=%s next=%s response_id=%s",
        call_id[:12],
        field_id,
        ok,
        ctrl.next_field_id,
        response_id,
    )
    return TurnResult(
        speech=speech,
        end_call=False,
        field_id=field_id,
        ok=ok,
    )
