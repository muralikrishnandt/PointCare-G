"""Orchestrate Playwright fill for New Health System Member."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime

from playwright.async_api import Page

from app import ui
from app.browser import open_page, open_pointcare
from app.config import ROOT_DIR, Settings, get_settings
from app.fields import get_field, is_prohibited_field
from app.field_sequence import (
    CELL_PHONE_REQUIRED_RETRY,
    CELL_PHONE_RETRY,
    EMAIL_REQUIRED_QUESTION,
    EMAIL_REQUIRED_RETRY,
    EMAIL_RETRY,
    FIRST_NAME_RETRY,
    HOME_PHONE_RETRY,
    HOUSEHOLD_ROLE_RETRY,
    LAST_NAME_RETRY,
    MEDICAID_SUBSCRIBER_CONFIRM_RETRY,
    MEDICAID_SUBSCRIBER_VALUE_QUESTION,
    MEDICAID_SUBSCRIBER_VALUE_RETRY,
    MIDDLE_NAME_RETRY,
    MIDDLE_NAME_VALUE_QUESTION,
    MIDDLE_NAME_VALUE_RETRY,
    MRN_CONFIRM_RETRY,
    MRN_VALUE_QUESTION,
    MRN_VALUE_RETRY,
    DIGITAL_APPLICATION_SEND_FAILED,
    digital_application_sent_spoken,
    PREFERRED_CONTACT_RETRY,
    SAVE_CLICK_FAILED,
    SAVE_NOT_CONFIRMED,
    WORK_PHONE_RETRY,
    already_completed_response,
    is_clarification_request,
    is_contact_detail_skip,
    is_household_skip,
    is_medicaid_subscriber_skip,
    is_medicaid_yes,
    is_middle_skip,
    is_middle_yes,
    is_mrn_skip,
    is_mrn_yes,
    is_preferred_contact_skip,
    is_same_phone_request,
    is_yes_answer,
    match_household_role_utterance,
    parse_same_phone_source,
    question_for_field,
    next_after_cell_phone,
    next_after_dob,
    next_after_email,
    next_after_first_name,
    next_after_home_phone,
    next_after_household_role,
    next_after_last_name,
    next_after_medicaid_subscriber,
    next_after_middle_or_skip,
    next_after_mrn,
    next_after_preferred_contact,
    next_after_sex,
    next_after_work_phone,
    sequence_redirect,
)
from app.live_session import (
    SessionOwnershipError,
    begin_fill,
    clear_field_completed,
    clear_pending_id,
    clear_pending_name,
    end_fill,
    form_session_ready,
    get_completed_fields_for_call,
    get_middle_awaiting_name,
    get_pending_id,
    get_pending_name,
    get_skipped_fields_for_call,
    invalidate_form_ready,
    mark_field_completed,
    mark_pending_name_awaiting_spell,
    email_required_for_call,
    resolve_prior_phone,
    set_middle_awaiting_name,
    set_pending_id,
    set_pending_name,
    set_phone_value,
    set_preferred_contact_method,
)
from app.models import FillMemberIn, FillMemberOut, FillStep
from app.catalog_match import match_catalog_option
from app.name_sanitize import (
    extract_spoken_person_name,
    is_free_text_field,
    is_person_name_field,
    looks_like_letter_spelling,
    normalize_spoken_email,
    sanitize_free_text,
    sanitize_medicaid_subscriber_id,
    sanitize_mrn,
    sanitize_person_name,
    spoken_identifier_chars,
    spoken_spelling,
)
from app.perf import elapsed_ms, now, timed

logger = logging.getLogger(__name__)

SCREENSHOT_DIR = ROOT_DIR / "screenshots"

# Soft "Okay." only on the first few successful fills per call — never spam "Got it."
_ACK_COUNTS: dict[str, int] = {}
_ACK_LIMIT = 2

_NAME_CONFIRM_FIELDS = frozenset({"first_name", "middle_name", "last_name"})
_ID_CONFIRM_FIELDS = frozenset(
    {
        "medicaid_subscriber_id",
        "mrn",
        "home_phone",
        "cell_phone",
        "work_phone",
        "email",
    }
)
_PHONE_CONFIRM_FIELDS = frozenset({"home_phone", "cell_phone", "work_phone"})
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


def _name_spell_prompt(field_id: str) -> str:
    return "No problem. How should I spell it?"


def _name_confirm_spoken(field_id: str, name: str, *, from_spell: bool = False) -> str:
    spelled = spoken_spelling(name)
    if from_spell and spelled:
        return f"Thanks. I have {spelled}. Is that right?"
    if spelled:
        return f"I heard {name}. Is that {spelled}?"
    return f"I heard {name}. Did I get that right?"


def _id_confirm_spoken(
    field_id: str,
    value: str,
    *,
    same_as_field: str = "",
) -> str:
    fid = (field_id or "").strip().lower()
    chars = spoken_identifier_chars(value)
    heard = chars or value
    if fid in _PHONE_CONFIRM_FIELDS:
        src = (same_as_field or "").strip().lower()
        if src in _PHONE_CONFIRM_FIELDS:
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


def _stage_name_confirm(
    call_id: str,
    field_id: str,
    name: str,
    *,
    from_spell: bool = False,
) -> dict:
    set_pending_name(call_id, field_id, name)
    logger.info(
        "submit_field name staged for confirm field_id=%s call_id=%s",
        field_id,
        (call_id or "")[:8],
    )
    return {
        "ok": True,
        "spoken": _name_confirm_spoken(field_id, name, from_spell=from_spell),
        "field_id": field_id,
        "needs_confirmation": True,
        "awaiting_confirm": True,
        "next_field_id": field_id,
        "next_required": True,
    }


def _stage_id_confirm(
    call_id: str,
    field_id: str,
    value: str,
    *,
    same_as_field: str = "",
) -> dict:
    set_pending_id(call_id, field_id, value)
    logger.info(
        "submit_field id staged for confirm field_id=%s call_id=%s",
        field_id,
        (call_id or "")[:8],
    )
    return {
        "ok": True,
        "spoken": _id_confirm_spoken(
            field_id, value, same_as_field=same_as_field
        ),
        "field_id": field_id,
        "needs_confirmation": True,
        "awaiting_confirm": True,
        "awaiting_value": True,
        "next_field_id": field_id,
        "next_required": True,
    }


def _spoken_after_fill(call_id: str | None, spoken_next: str) -> str:
    """Advance speech: next question only (no stacked acknowledgements)."""
    return (spoken_next or "").strip()


def reset_spoken_acks(call_id: str | None = None) -> None:
    """Clear ack counters (tests / call end)."""
    if call_id is None:
        _ACK_COUNTS.clear()
        return
    _ACK_COUNTS.pop((call_id or "").strip() or "_", None)


async def _prefetch_next_field(page: Page, next_field_id: str) -> None:
    """Warm the next Personal locator while Kyle speaks (best-effort)."""
    nxt = (next_field_id or "").strip().lower()
    if not nxt or page is None:
        return
    spec = get_field(nxt)
    if spec is None or spec.section != "Personal":
        return
    try:
        if spec.kind in ("text", "date"):
            key = f"text:{spec.label}"
            # Reuse prime helper which skips already-cached controls.
            await ui.prime_personal_field_cache(page)
        elif spec.kind == "dropdown":
            host = await ui._dropdown_host(page, spec.label)  # noqa: SLF001
            if host is not None:
                ui._cache_put(page, f"dropdown_host:{spec.label}", host)  # noqa: SLF001
    except Exception:
        logger.debug("prefetch next field failed field_id=%s", nxt)


async def _step(steps: list[FillStep], name: str, coro) -> None:
    try:
        await coro
        steps.append(FillStep(step=name, ok=True))
    except Exception as exc:  # noqa: BLE001 — collect per-field failures
        steps.append(FillStep(step=name, ok=False, detail="field_error"))
        raise


async def _fill_personal(page: Page, payload: FillMemberIn, steps: list[FillStep]) -> None:
    await _step(steps, "expand:Personal", ui.expand_section(page, "Personal"))
    await _step(steps, "First Name", ui.fill_text(page, "First Name", payload.first_name))
    if payload.middle_name:
        await _step(steps, "Middle Name", ui.fill_text(page, "Middle Name", payload.middle_name))
    await _step(steps, "Last Name", ui.fill_text(page, "Last Name", payload.last_name))
    if payload.household_role:
        await _step(
            steps,
            "Household Role",
            ui.select_option(page, "Household Role", payload.household_role),
        )
    # ssn intentionally not filled (prohibited)
    if payload.medicaid_subscriber_id:
        await _step(
            steps,
            "Medicaid Subscriber ID",
            ui.fill_text(page, "Medicaid Subscriber ID", payload.medicaid_subscriber_id),
        )
    if payload.mrn:
        await _step(steps, "MRN", ui.fill_text(page, "MRN", payload.mrn))
    await _step(steps, "DOB", ui.fill_date(page, "DOB", payload.dob))
    if payload.sex:
        await _step(steps, "Sex", ui.select_option(page, "Sex", payload.sex))
    if payload.deceased:
        await _step(steps, "Deceased", ui.set_checkbox(page, "Deceased", True))
        if payload.deceased_date:
            await _step(
                steps,
                "Deceased Date",
                ui.fill_date(page, "Deceased Date", payload.deceased_date),
            )


async def _fill_contact(page: Page, payload: FillMemberIn, steps: list[FillStep]) -> None:
    await _step(steps, "expand:Contact", ui.expand_section(page, "Contact"))
    if payload.preferred_contact_method:
        await _step(
            steps,
            "Preferred Contact Method",
            ui.select_option(page, "Preferred Contact Method", payload.preferred_contact_method),
        )
    if payload.home_phone:
        await _step(steps, "Home Phone", ui.fill_masked_digits(page, "Home Phone", payload.home_phone))
    if payload.cell_phone:
        await _step(steps, "Cell Phone", ui.fill_masked_digits(page, "Cell Phone", payload.cell_phone))
    if payload.work_phone:
        await _step(steps, "Work Phone", ui.fill_masked_digits(page, "Work Phone", payload.work_phone))
    if payload.email:
        await _step(steps, "Email", ui.fill_text(page, "Email", payload.email))


async def _fill_address(page: Page, payload: FillMemberIn, steps: list[FillStep]) -> None:
    await _step(steps, "expand:Home Address", ui.expand_section(page, "Home Address"))
    if payload.is_address_available:
        await _step(
            steps,
            "Is Address Available",
            ui.select_option(page, "Is Address Available", payload.is_address_available),
        )
    if payload.street_address:
        await _step(steps, "Street Address", ui.fill_text(page, "Street Address", payload.street_address))
    if payload.apt_suite:
        await _step(steps, "Apt / Suite", ui.fill_text(page, "Apt / Suite", payload.apt_suite))
    if payload.city:
        await _step(steps, "City", ui.fill_text(page, "City", payload.city))
    if payload.state:
        await _step(steps, "State", ui.select_option(page, "State", payload.state))
    if payload.zip:
        await _step(steps, "Zip", ui.fill_text(page, "Zip", payload.zip))


async def _fill_additional(page: Page, payload: FillMemberIn, steps: list[FillStep]) -> None:
    await _step(steps, "expand:Additional", ui.expand_section(page, "Additional"))
    if payload.preferred_language:
        await _step(
            steps,
            "Preferred Language",
            ui.select_option(page, "Preferred Language", payload.preferred_language),
        )
    if payload.ethnicity:
        await _step(steps, "Ethnicity", ui.select_ethnicity(page, payload.ethnicity))
    if payload.medicaid_case_number:
        await _step(
            steps,
            "Medicaid Case Number",
            ui.fill_text(page, "Medicaid Case Number", payload.medicaid_case_number),
        )
    if payload.pcp:
        await _step(steps, "PCP", ui.fill_text(page, "PCP", payload.pcp))
    if payload.patient_primary_facility:
        await _step(
            steps,
            "Patient Primary Facility",
            ui.select_option(page, "Patient Primary Facility", payload.patient_primary_facility),
        )
    if payload.patient_type:
        await _step(
            steps,
            "Patient Type",
            ui.select_option(page, "Patient Type", payload.patient_type),
        )
    if payload.referred_by:
        await _step(
            steps,
            "Referred by",
            ui.select_option(page, "Referred by", payload.referred_by, searchable=True),
        )


def reject_prohibited_payload(payload: FillMemberIn) -> list[str]:
    errors: list[str] = []
    if (payload.ssn or "").strip():
        errors.append("ssn is prohibited")
    return errors


async def fill_on_page(page: Page, payload: FillMemberIn, settings: Settings) -> FillMemberOut:
    steps: list[FillStep] = []
    prohibited = reject_prohibited_payload(payload)
    if prohibited:
        return FillMemberOut(
            status="error",
            dry_run=False,
            message="Prohibited fields were supplied and cannot be filled.",
            steps=[],
        )

    try:
        if not payload.skip_navigation:
            await _step(
                steps,
                "open_form",
                ui.ensure_add_member_form(page, target_url=settings.target_url),
            )

        await _fill_personal(page, payload, steps)
        await _fill_contact(page, payload, steps)
        await _fill_address(page, payload, steps)
        await _fill_additional(page, payload, steps)

        if payload.save:
            result = await ui.click_save(page)
            steps.append(
                FillStep(
                    step="Save",
                    ok=bool(result.get("clicked")),
                    detail=result.get("status") or "",
                )
            )
            if result.get("confirmed"):
                dig = await ui.click_send_digital_application(page)
                steps.append(
                    FillStep(
                        step="Send Digital Application",
                        ok=bool(dig.get("clicked")),
                        detail=dig.get("status") or "",
                    )
                )
                if dig.get("clicked"):
                    message = digital_application_sent_spoken()
                else:
                    message = DIGITAL_APPLICATION_SEND_FAILED
            elif result.get("clicked"):
                message = (
                    "Member form filled and Save was clicked, "
                    "but PointCare did not confirm the save."
                )
            else:
                message = "Member form filled but Save could not be clicked."
        else:
            message = "Member form filled (Save skipped)."

        return FillMemberOut(
            status="filled",
            dry_run=False,
            message=message,
            steps=steps,
            member=None,
            url=page.url,
        )
    except Exception as exc:  # noqa: BLE001
        screenshot_path = None
        if settings.capture_error_screenshots:
            SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = SCREENSHOT_DIR / f"fill_error_{stamp}.png"
            try:
                await page.screenshot(path=str(path), full_page=True)
                screenshot_path = str(path)
            except Exception:
                screenshot_path = None
        logger.exception("fill_on_page failed")
        return FillMemberOut(
            status="error",
            dry_run=False,
            message="Fill failed (details omitted).",
            steps=steps,
            member=None,
            screenshot=screenshot_path if settings.capture_error_screenshots else None,
            url=page.url if page else None,
        )


def _truthy(value: str) -> bool:
    return (value or "").strip().lower() in ("1", "true", "yes", "y", "checked", "on")


def _truthy_confirm(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in ("1", "true", "yes", "y", "confirmed")


async def run_submit_field(
    field_id: str,
    value: str = "",
    settings: Settings | None = None,
    *,
    call_id: str = "",
    confirmed: bool | str | None = None,
) -> dict:
    """Fill a single Add Member field on the live Chrome tab (per-answer)."""
    settings = settings or get_settings()
    fid = (field_id or "").strip().lower()

    if is_prohibited_field(fid):
        logger.warning("Rejected prohibited field_id=%s call_id=%s", fid, (call_id or "")[:8])
        return {
            "ok": False,
            "spoken": "That field cannot be entered through this assistant.",
            "field_id": fid,
        }

    if not (call_id or "").strip():
        return {
            "ok": False,
            "spoken": "I could not verify which call this belongs to. Please try again.",
            "field_id": fid,
        }

    spec = get_field(fid)
    if spec is None:
        return {
            "ok": False,
            "spoken": f"I do not recognize the field {fid}. Please repeat that answer.",
            "field_id": fid,
        }

    raw = (value or "").strip()
    if spec.kind == "save":
        raw = "true"
    # True when caller already affirmed (Custom LLM confirmed=True, or staged yes).
    name_confirmed = _truthy_confirm(confirmed) and bool(raw) and not is_yes_answer(raw)
    id_confirmed = name_confirmed  # same confirmed flag for ID read-back

    completed = get_completed_fields_for_call(call_id)
    skipped = get_skipped_fields_for_call(call_id)

    # "can you repeat?" / "which one?" are not field values — re-ask, never type.
    if spec.kind != "save" and is_clarification_request(raw):
        spoken = question_for_field(fid, call_id=call_id)
        logger.info(
            "submit_field clarification rejected field_id=%s",
            fid,
        )
        return {
            "ok": False,
            "spoken": f"Sure — {spoken}",
            "field_id": fid,
            "next_field_id": fid,
            "error": "clarification_request",
        }

    # Never type a Household Role answer into Medicaid Subscriber ID.
    # If household is still open (or was skipped), re-route before sequence gates.
    if fid == "medicaid_subscriber_id":
        role = match_household_role_utterance(raw)
        if role:
            if "household_role" not in completed or "household_role" in skipped:
                logger.info(
                    "submit_field medicaid got household role → redirect household_role=%s",
                    role,
                )
                if "household_role" in completed:
                    clear_field_completed("household_role", call_id=call_id)
                return await run_submit_field(
                    "household_role", role, call_id=call_id, confirmed=confirmed
                )
            logger.info(
                "submit_field rejected household role as medicaid_subscriber_id"
            )
            return {
                "ok": False,
                "spoken": MEDICAID_SUBSCRIBER_VALUE_RETRY,
                "field_id": fid,
                "next_field_id": "medicaid_subscriber_id",
                "error": "household_role_not_medicaid_id",
            }

    # Idempotent: do not re-submit already completed fields.
    prior = already_completed_response(fid, completed, skipped=skipped)
    if prior is not None:
        logger.info(
            "submit_field already_completed field_id=%s next=%s",
            fid,
            prior.get("next_field_id") or "-",
        )
        return prior

    # Soft sequence gates: last_name → household → MRN → DOB.
    blocked = sequence_redirect(fid, completed)
    if blocked is not None:
        logger.warning(
            "submit_field sequence blocked field_id=%s error=%s",
            fid,
            blocked.get("error") or "-",
        )
        return blocked

    # ---- Pending name confirmation (yes → fill; no → respell) ----
    pending_fid, pending_val, awaiting_spell = get_pending_name(call_id)
    if pending_fid and fid in _NAME_CONFIRM_FIELDS:
        # Keep confirm on the staged field even if the LLM mistargets.
        if fid != pending_fid:
            fid = pending_fid
            spec = get_field(fid)
            if spec is None:
                clear_pending_name(call_id)
                return {
                    "ok": False,
                    "spoken": "Please say the name again.",
                    "field_id": pending_fid,
                }

        lowered = re.sub(r"[^\w\s']+", " ", raw.lower())
        lowered = re.sub(r"\s+", " ", lowered).strip()
        wants_confirm = _truthy_confirm(confirmed) or (
            is_yes_answer(raw) and bool(pending_val) and not awaiting_spell
        )

        if awaiting_spell or looks_like_letter_spelling(raw):
            spelled = extract_spoken_person_name(raw) or sanitize_person_name(raw)[0]
            if not spelled:
                return {
                    "ok": False,
                    "spoken": "I didn't catch the spelling. How should I spell it?",
                    "field_id": fid,
                    "needs_confirmation": True,
                    "next_field_id": fid,
                }
            return _stage_name_confirm(call_id, fid, spelled, from_spell=True)

        if wants_confirm and pending_val:
            raw = pending_val
            clear_pending_name(call_id)
            name_confirmed = True
            # Keep middle_awaiting_name until Playwright succeeds so the
            # hard gate below does not reject this confirmed fill.
            # Fall through to Playwright fill with confirmed name.
        elif lowered in _NAME_WRONG or is_middle_skip(raw) or lowered.startswith("no"):
            mark_pending_name_awaiting_spell(call_id)
            return {
                "ok": False,
                "spoken": _name_spell_prompt(fid),
                "field_id": fid,
                "needs_confirmation": True,
                "next_field_id": fid,
            }
        else:
            new_name = extract_spoken_person_name(raw) or sanitize_person_name(raw)[0]
            if new_name:
                return _stage_name_confirm(call_id, fid, new_name)
            return {
                "ok": False,
                "spoken": (
                    _name_confirm_spoken(fid, pending_val)
                    if pending_val
                    else _name_spell_prompt(fid)
                ),
                "field_id": fid,
                "needs_confirmation": True,
                "next_field_id": fid,
            }

    # ---- Pending ID confirmation (Medicaid / MRN) before Playwright ----
    pending_id_fid, pending_id_val = get_pending_id(call_id)
    if pending_id_fid and (
        fid in _ID_CONFIRM_FIELDS or fid == pending_id_fid or is_yes_answer(raw)
    ):
        if fid != pending_id_fid and fid in _ID_CONFIRM_FIELDS:
            # Keep confirm on the staged ID field.
            pass
        fid = pending_id_fid
        spec = get_field(fid)
        if spec is None:
            clear_pending_id(call_id)
            return {
                "ok": False,
                "spoken": "Please say the ID again.",
                "field_id": pending_id_fid,
            }

        lowered = re.sub(r"[^\w\s']+", " ", raw.lower())
        lowered = re.sub(r"\s+", " ", lowered).strip()
        wants_confirm = _truthy_confirm(confirmed) or (
            is_yes_answer(raw) and bool(pending_id_val)
        )

        if wants_confirm and pending_id_val:
            raw = pending_id_val
            clear_pending_id(call_id)
            id_confirmed = True
            name_confirmed = True  # reuse confirmed fill path below
        elif (
            lowered in _NAME_WRONG
            or lowered.startswith("no")
            or (
                fid == "medicaid_subscriber_id" and is_medicaid_subscriber_skip(raw)
            )
            or (fid == "mrn" and is_mrn_skip(raw))
            or (fid in _PHONE_CONFIRM_FIELDS and is_contact_detail_skip(raw))
            or (fid == "email" and is_contact_detail_skip(raw))
        ):
            if fid == "cell_phone" and is_contact_detail_skip(raw):
                return {
                    "ok": False,
                    "spoken": CELL_PHONE_REQUIRED_RETRY,
                    "field_id": fid,
                    "needs_confirmation": True,
                    "next_field_id": fid,
                    "error": "cell_phone_required",
                }
            clear_pending_id(call_id)
            if fid == "medicaid_subscriber_id":
                spoken_retry = MEDICAID_SUBSCRIBER_VALUE_RETRY
            elif fid == "home_phone":
                spoken_retry = HOME_PHONE_RETRY
            elif fid == "cell_phone":
                spoken_retry = CELL_PHONE_RETRY
            elif fid == "work_phone":
                spoken_retry = WORK_PHONE_RETRY
            elif fid == "email":
                spoken_retry = EMAIL_RETRY
            else:
                spoken_retry = MRN_VALUE_RETRY
            return {
                "ok": False,
                "spoken": spoken_retry,
                "field_id": fid,
                "awaiting_value": True,
                "next_field_id": fid,
            }
        else:
            if fid == "medicaid_subscriber_id":
                cleaned, _ = sanitize_medicaid_subscriber_id(raw)
                retry = MEDICAID_SUBSCRIBER_CONFIRM_RETRY
            elif fid in _PHONE_CONFIRM_FIELDS:
                from app.spoken_digits import spoken_id_to_digits

                cleaned = re.sub(r"\D", "", spoken_id_to_digits(raw) or raw or "")
                if len(cleaned) == 11 and cleaned.startswith("1"):
                    cleaned = cleaned[1:]
                if len(cleaned) > 10:
                    cleaned = cleaned[:10]
                if len(cleaned) < 10:
                    cleaned = None
                retry = (
                    HOME_PHONE_RETRY
                    if fid == "home_phone"
                    else CELL_PHONE_RETRY
                    if fid == "cell_phone"
                    else WORK_PHONE_RETRY
                )
            elif fid == "email":
                from app.name_sanitize import normalize_spoken_email

                cleaned = normalize_spoken_email(raw)
                retry = EMAIL_RETRY
            else:
                cleaned, _ = sanitize_mrn(raw)
                retry = MRN_CONFIRM_RETRY
            if cleaned:
                return _stage_id_confirm(call_id, fid, cleaned)
            return {
                "ok": False,
                "spoken": (
                    _id_confirm_spoken(fid, pending_id_val)
                    if pending_id_val
                    else retry
                ),
                "field_id": fid,
                "needs_confirmation": True,
                "awaiting_value": True,
                "next_field_id": fid,
            }

    # Letter spelling on middle gate → correct first name (never type into middle).
    if (
        fid == "middle_name"
        and not get_middle_awaiting_name(call_id)
        and looks_like_letter_spelling(raw)
        and not is_middle_skip(raw)
        and not is_middle_yes(raw)
    ):
        spelled = extract_spoken_person_name(raw) or sanitize_person_name(raw)[0]
        logger.info(
            "submit_field spelling on middle_name → redirect first_name call_id=%s",
            (call_id or "")[:8],
        )
        clear_field_completed("first_name", call_id=call_id)
        clear_field_completed("middle_name", call_id=call_id)
        set_middle_awaiting_name(call_id, False)
        if spelled:
            return _stage_name_confirm(call_id, "first_name", spelled)
        return {
            "ok": False,
            "spoken": FIRST_NAME_RETRY,
            "field_id": "first_name",
            "next_field_id": "first_name",
        }

    # Middle name two-step: "yes" → ask for the name (do not type "yes").
    if fid == "middle_name" and is_middle_yes(raw):
        set_middle_awaiting_name(call_id, True)
        clear_pending_name(call_id)
        logger.info("submit_field middle_name yes → ask for name")
        return {
            "ok": True,
            "spoken": MIDDLE_NAME_VALUE_QUESTION,
            "field_id": fid,
            "awaiting_value": True,
            "next_field_id": "middle_name",
            "next_required": False,
        }

    # Optional middle name skip — no Playwright; advance to required last_name.
    if fid == "middle_name" and is_middle_skip(raw):
        set_middle_awaiting_name(call_id, False)
        clear_pending_name(call_id)
        mark_field_completed("middle_name", call_id=call_id, skipped=True)
        nxt = next_after_middle_or_skip()
        logger.info("submit_field middle_name skipped → next=last_name")
        return {
            "ok": True,
            "spoken": _spoken_after_fill(call_id, nxt["spoken_next"]),
            "field_id": fid,
            "skipped": True,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }

    # Hard gate: never type a middle name until the caller said yes
    # (or Custom LLM already confirmed the staged middle name).
    if (
        fid == "middle_name"
        and not get_middle_awaiting_name(call_id)
        and not name_confirmed
    ):
        logger.info(
            "submit_field middle_name blocked until yes call_id=%s",
            (call_id or "")[:8],
        )
        return {
            "ok": False,
            "spoken": MIDDLE_NAME_RETRY,
            "field_id": fid,
            "awaiting_value": False,
            "next_field_id": "middle_name",
            "error": "middle_name_requires_yes",
        }

    # Household: role match first; skip only when no role was heard.
    if fid == "household_role":
        matched = match_catalog_option(raw, spec.catalog if spec else ())
        if matched:
            raw = matched
        elif is_household_skip(raw):
            mark_field_completed("household_role", call_id=call_id, skipped=True)
            nxt = next_after_household_role()
            logger.info(
                "submit_field household_role skipped → next=medicaid_subscriber_id"
            )
            return {
                "ok": True,
                "spoken": _spoken_after_fill(call_id, nxt["spoken_next"]),
                "field_id": fid,
                "skipped": True,
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        else:
            return {
                "ok": False,
                "spoken": HOUSEHOLD_ROLE_RETRY,
                "field_id": fid,
                "next_field_id": "household_role",
                "error": "household_role_unmatched",
            }

    # Preferred Contact Method — same match-then-skip pattern as household.
    if fid == "preferred_contact_method":
        matched = match_catalog_option(raw, spec.catalog if spec else ())
        if matched:
            raw = matched
            set_preferred_contact_method(call_id, matched)
        elif is_preferred_contact_skip(raw):
            set_preferred_contact_method(call_id, "")
            mark_field_completed(
                "preferred_contact_method", call_id=call_id, skipped=True
            )
            nxt = next_after_preferred_contact()
            logger.info(
                "submit_field preferred_contact_method skipped → next=home_phone"
            )
            return {
                "ok": True,
                "spoken": _spoken_after_fill(call_id, nxt["spoken_next"]),
                "field_id": fid,
                "skipped": True,
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        else:
            return {
                "ok": False,
                "spoken": PREFERRED_CONTACT_RETRY,
                "field_id": fid,
                "next_field_id": "preferred_contact_method",
                "error": "preferred_contact_method_unmatched",
            }

    # Optional Contact phones / email skip — never write skip tokens.
    # Cell Phone is always required. Email required when preferred is Email.
    if fid in {"home_phone", "cell_phone", "work_phone", "email"} and is_contact_detail_skip(
        raw
    ):
        if fid == "cell_phone":
            return {
                "ok": False,
                "spoken": CELL_PHONE_REQUIRED_RETRY,
                "field_id": fid,
                "next_field_id": "cell_phone",
                "next_required": True,
                "error": "cell_phone_required",
            }
        if fid == "email" and email_required_for_call(call_id):
            return {
                "ok": False,
                "spoken": EMAIL_REQUIRED_RETRY,
                "field_id": fid,
                "next_field_id": "email",
                "next_required": True,
                "error": "email_required_for_preferred_contact",
            }
        mark_field_completed(fid, call_id=call_id, skipped=True)
        if fid == "home_phone":
            nxt = next_after_home_phone()
        elif fid == "cell_phone":
            nxt = next_after_cell_phone()
        elif fid == "work_phone":
            nxt = next_after_work_phone()
        else:
            nxt = next_after_email()
        spoken_next = nxt["spoken_next"]
        if nxt["next_field_id"] == "email" and email_required_for_call(call_id):
            spoken_next = EMAIL_REQUIRED_QUESTION
        logger.info("submit_field %s skipped → next=%s", fid, nxt["next_field_id"])
        return {
            "ok": True,
            "spoken": _spoken_after_fill(call_id, spoken_next),
            "field_id": fid,
            "skipped": True,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }

    # Email: normalize spoken address, then read-back confirm before fill (like first_name).
    if fid == "email" and not id_confirmed:
        cleaned = normalize_spoken_email(raw)
        if not cleaned:
            return {
                "ok": False,
                "spoken": (
                    EMAIL_REQUIRED_RETRY
                    if email_required_for_call(call_id)
                    else EMAIL_RETRY
                ),
                "field_id": fid,
                "next_field_id": fid,
                "error": "malformed_email",
            }
        return _stage_id_confirm(call_id, fid, cleaned)

    # Phones: require full 10 digits, then read-back confirm before fill (like MRN).
    if fid in _PHONE_CONFIRM_FIELDS and not id_confirmed:
        from app.spoken_digits import spoken_id_to_digits

        if is_same_phone_request(raw) or parse_same_phone_source(raw):
            preferred = parse_same_phone_source(raw) or ""
            prior = resolve_prior_phone(
                call_id, fid, preferred_source=preferred
            )
            if not prior:
                return {
                    "ok": False,
                    "spoken": (
                        "I don't have another phone number saved yet. "
                        "Please say the 10-digit number, or say skip."
                    ),
                    "field_id": fid,
                    "next_field_id": fid,
                    "error": "no_prior_phone",
                }
            source_fid, digits = prior
            return _stage_id_confirm(
                call_id, fid, digits, same_as_field=source_fid
            )

        digits = re.sub(r"\D", "", spoken_id_to_digits(raw) or raw or "")
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        if len(digits) > 10:
            digits = digits[:10]
        if len(digits) < 10:
            retry = (
                HOME_PHONE_RETRY
                if fid == "home_phone"
                else CELL_PHONE_RETRY
                if fid == "cell_phone"
                else WORK_PHONE_RETRY
            )
            return {
                "ok": False,
                "spoken": (
                    f"I only caught {len(digits)} digits. "
                    "Please say the full 10-digit phone number."
                    if digits
                    else retry
                ),
                "field_id": fid,
                "next_field_id": fid,
                "error": "incomplete_phone",
            }
        return _stage_id_confirm(call_id, fid, digits)

    # Medicaid two-step: "yes" → ask for the ID (do not complete / do not type "yes").
    if fid == "medicaid_subscriber_id" and is_medicaid_yes(raw):
        logger.info("submit_field medicaid_subscriber_id yes → ask for id")
        return {
            "ok": True,
            "spoken": MEDICAID_SUBSCRIBER_VALUE_QUESTION,
            "field_id": fid,
            "awaiting_value": True,
            "next_field_id": "medicaid_subscriber_id",
            "next_required": True,
        }

    # Optional Medicaid Subscriber ID skip — never write skip tokens to the form.
    if fid == "medicaid_subscriber_id" and is_medicaid_subscriber_skip(raw):
        mark_field_completed("medicaid_subscriber_id", call_id=call_id, skipped=True)
        nxt = next_after_medicaid_subscriber()
        logger.info("submit_field medicaid_subscriber_id skipped → next=mrn")
        return {
            "ok": True,
            "spoken": _spoken_after_fill(call_id, nxt["spoken_next"]),
            "field_id": fid,
            "skipped": True,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }

    # MRN two-step: "yes" → ask for digits (do not type "yes").
    if fid == "mrn" and is_mrn_yes(raw):
        logger.info("submit_field mrn yes → ask for value")
        return {
            "ok": True,
            "spoken": MRN_VALUE_QUESTION,
            "field_id": fid,
            "awaiting_value": True,
            "next_field_id": "mrn",
            "next_required": True,
        }

    # Optional MRN skip — never write __SKIP__ / skip tokens to the form.
    if fid == "mrn" and is_mrn_skip(raw):
        mark_field_completed("mrn", call_id=call_id, skipped=True)
        nxt = next_after_mrn()
        logger.info("submit_field mrn skipped → next=dob")
        return {
            "ok": True,
            "spoken": _spoken_after_fill(call_id, nxt["spoken_next"]),
            "field_id": fid,
            "skipped": True,
            "next_field_id": nxt["next_field_id"],
            "next_required": nxt["next_required"],
        }

    # Person names: strip Retell/tool junk; confirm spelling before Playwright.
    if is_person_name_field(fid):
        cleaned, modified = sanitize_person_name(raw)
        # Defense: never type skip speech ("No", "None") into Middle Name.
        if fid == "middle_name" and cleaned and is_middle_skip(cleaned):
            set_middle_awaiting_name(call_id, False)
            clear_pending_name(call_id)
            mark_field_completed("middle_name", call_id=call_id, skipped=True)
            nxt = next_after_middle_or_skip()
            logger.info(
                "submit_field middle_name skipped after sanitize → next=last_name"
            )
            return {
                "ok": True,
                "spoken": _spoken_after_fill(call_id, nxt["spoken_next"]),
                "field_id": fid,
                "skipped": True,
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        if not cleaned:
            retry = (
                FIRST_NAME_RETRY
                if fid == "first_name"
                else LAST_NAME_RETRY
                if fid == "last_name"
                else MIDDLE_NAME_VALUE_RETRY
            )
            return {
                "ok": False,
                "spoken": retry,
                "field_id": fid,
                "error": "malformed_name",
            }
        if modified:
            logger.warning(
                "submit_field sanitized malformed name field_id=%s",
                fid,
            )
        raw = cleaned
        # Stage for spelling confirmation unless the caller already said yes.
        if not name_confirmed:
            return _stage_name_confirm(call_id, fid, raw)

    # MRN: digits / alnum token (digit-focused) — confirm before fill.
    if fid == "mrn":
        cleaned, modified = sanitize_mrn(raw)
        if not cleaned:
            return {
                "ok": False,
                "spoken": MRN_CONFIRM_RETRY,
                "field_id": fid,
                "error": "malformed_mrn",
            }
        if modified:
            logger.warning("submit_field sanitized malformed mrn field_id=mrn")
        raw = cleaned
        if not id_confirmed:
            return _stage_id_confirm(call_id, fid, raw)

    # Medicaid Subscriber ID: keep letters AND digits — confirm before fill.
    elif fid == "medicaid_subscriber_id":
        cleaned, modified = sanitize_medicaid_subscriber_id(raw)
        if not cleaned:
            return {
                "ok": False,
                "spoken": MEDICAID_SUBSCRIBER_CONFIRM_RETRY,
                "field_id": fid,
                "error": "malformed_text",
            }
        if modified:
            logger.warning(
                "submit_field sanitized malformed medicaid_subscriber_id"
            )
        raw = cleaned
        if not id_confirmed:
            return _stage_id_confirm(call_id, fid, raw)

    # Other free-text: strip tool junk; reject unusable shapes (never log raw).
    elif is_free_text_field(fid):
        cleaned, modified = sanitize_free_text(fid, raw)
        if not cleaned:
            return {
                "ok": False,
                "spoken": (
                    f"I did not catch a clear {spec.label}. "
                    "Please say only that value again."
                ),
                "field_id": fid,
                "error": "malformed_text",
            }
        if modified:
            logger.warning(
                "submit_field sanitized malformed free text field_id=%s",
                fid,
            )
            raw = cleaned

    if spec.kind != "save" and raw == "" and spec.kind != "checkbox":
        return {
            "ok": False,
            "spoken": f"I did not catch a value for {spec.label}. Please say it again.",
            "field_id": fid,
        }

    # --- DOB: normalize → one-shot fill for clear dates (confirm path is legacy) ---
    if fid == "dob":
        from app.date_normalizer import (
            clarification_spoken,
            is_canonical_mm_dd_yyyy,
            normalize_dob,
        )
        from app.live_session import (
            clear_pending_dob,
            get_pending_dob,
            set_pending_dob,
        )

        wants_confirm = _truthy_confirm(confirmed)
        # Explicit rejection tokens (caller said no)
        if raw.lower() in ("no", "n", "wrong", "incorrect", "reject", "false"):
            clear_pending_dob(call_id)
            return {
                "ok": False,
                "spoken": (
                    "Okay, let's try the date of birth again. "
                    "Please say the month, day, and full year."
                ),
                "field_id": fid,
                "needs_confirmation": False,
            }

        if wants_confirm:
            pending, pending_spoken = get_pending_dob(call_id)
            if not pending:
                return {
                    "ok": False,
                    "spoken": (
                        "I do not have a date of birth waiting for confirmation. "
                        "Please say the date of birth again."
                    ),
                    "field_id": fid,
                    "error": "no_pending_dob",
                }
            candidate = raw if is_canonical_mm_dd_yyyy(raw) else pending
            if candidate != pending:
                return {
                    "ok": False,
                    "spoken": (
                        "That confirmation does not match the date I read back. "
                        "Please say the date of birth again."
                    ),
                    "field_id": fid,
                    "error": "dob_confirm_mismatch",
                }
            # ``pending`` was produced and calendar-validated by normalize_dob
            # during staging. Do not parse canonical MM-DD-YYYY again here:
            # numeric dates such as 07-05-2003 are intentionally ambiguous to
            # the raw-input parser, but are no longer ambiguous after the caller
            # confirms the staged month-name interpretation.
            if not is_canonical_mm_dd_yyyy(pending):
                clear_pending_dob(call_id)
                return {
                    "ok": False,
                    "spoken": "Please say the date of birth again.",
                    "field_id": fid,
                    "error": "invalid_pending_dob",
                }
            raw = pending
            # Fall through to Playwright fill with canonical DOB.
        else:
            parsed = normalize_dob(raw)
            if parsed.status == "ambiguous":
                return {
                    "ok": False,
                    "spoken": clarification_spoken(parsed),
                    "field_id": fid,
                    "needs_confirmation": False,
                    "status": "ambiguous",
                    "alternatives": parsed.alternatives,
                }
            if parsed.status != "valid" or not parsed.normalized:
                return {
                    "ok": False,
                    "spoken": clarification_spoken(parsed),
                    "field_id": fid,
                    "needs_confirmation": False,
                    "status": "invalid",
                    "reason": parsed.reason,
                }
            # Unambiguous dates fill in this same tool call. A second
            # confirmed=true round-trip was timing out on the public tunnel and
            # leaving DOB blank after the caller already said yes.
            raw = parsed.normalized
            clear_pending_dob(call_id)
            # Fall through to Playwright fill with canonical DOB.

    if spec.catalog and spec.kind in ("dropdown", "searchable", "ethnicity"):
        if raw not in spec.catalog:
            matched = next((c for c in spec.catalog if c.lower() == raw.lower()), None)
            if matched:
                raw = matched
            else:
                return {
                    "ok": False,
                    "spoken": (
                        f"That is not a valid {spec.label} option in PointCare. "
                        "Please choose an exact option from the list."
                    ),
                    "field_id": fid,
                    "allowed": list(spec.catalog)[:12],
                }

    page = None
    t_submit = now()
    t_playwright = t_submit
    try:
        with timed("submit_begin_fill", field=fid):
            page = await begin_fill(call_id)
        t_playwright = now()
        logger.info(
            "submit_field playwright_started field_id=%s call_id=%s prep_ms=%.1f",
            fid,
            (call_id or "")[:8],
            elapsed_ms(t_submit),
        )
        with timed("submit_section_ready", field=fid):
            if spec.section == "Personal":
                # Preparation already validates the Personal section and primes
                # its controls. Avoid a ~200ms First Name DOM probe before every
                # Personal field; fall back to reopening only after readiness was
                # explicitly invalidated by navigation/fill failure.
                if not form_session_ready():
                    if not await ui.first_name_input_ready(page):
                        ok = await ui.ensure_personal_open(page)
                        if not ok or not await ui.first_name_input_ready(page):
                            raise RuntimeError(
                                "Form not ready: Personal First Name input is not ready."
                            )
            elif spec.section in ("Contact", "Home Address", "Additional"):
                if not await ui.section_expanded(page, spec.section):
                    await ui.expand_section(page, spec.section)
                    if not await ui.section_expanded(page, spec.section):
                        raise RuntimeError(f"{spec.section} section is not open.")

        if spec.kind == "text":
            try:
                with timed("submit_fill_text", field=fid):
                    await ui.fill_text(page, spec.label, raw)
            except RuntimeError as text_exc:
                # Distinguish Last Name / text failure modes without logging values.
                msg = str(text_exc)
                if "locator not found" in msg.lower() or "Field locator not found" in msg:
                    stage = "field_locator_not_found"
                elif "Wrong label match" in msg or "wrong box" in msg.lower():
                    stage = "wrong_label_match_rejected"
                elif "Fill command failed" in msg:
                    stage = "fill_command_failed"
                elif "Final value verification failed" in msg or "Verification failed" in msg:
                    stage = "final_value_verification_failed"
                elif "Form not ready" in msg:
                    stage = "form_not_ready"
                else:
                    stage = "fill_failed"
                logger.warning(
                    "submit_field text error field_id=%s stage=%s",
                    fid,
                    stage,
                )
                invalidate_form_ready(stage)
                raise RuntimeError(f"{stage}: {msg}") from text_exc
        elif spec.kind == "masked":
            await ui.fill_masked_digits(page, spec.label, raw)
        elif spec.kind == "date":
            if fid == "deceased_date":
                from app.date_normalizer import (
                    clarification_spoken,
                    is_canonical_mm_dd_yyyy,
                    normalize_dob,
                )

                if not is_canonical_mm_dd_yyyy(raw):
                    parsed = normalize_dob(raw)
                    if parsed.status != "valid" or not parsed.normalized:
                        return {
                            "ok": False,
                            "spoken": clarification_spoken(parsed),
                            "field_id": fid,
                        }
                    raw = parsed.normalized
            await ui.fill_date(page, spec.label, raw)
            if fid == "dob":
                from app.live_session import clear_pending_dob

                clear_pending_dob(call_id)
        elif spec.kind == "dropdown":
            if spec.catalog:
                matched = match_catalog_option(raw, spec.catalog)
                if matched:
                    raw = matched
                elif fid == "sex":
                    return {
                        "ok": False,
                        "spoken": (
                            "I still need sex — Female, Male, or Other. "
                            "Please say one of those."
                        ),
                        "field_id": fid,
                        "error": "unrecognized_sex",
                        "next_field_id": "sex",
                        "next_required": True,
                    }
                elif fid == "preferred_contact_method":
                    return {
                        "ok": False,
                        "spoken": PREFERRED_CONTACT_RETRY,
                        "field_id": fid,
                        "error": "unrecognized_preferred_contact_method",
                        "next_field_id": "preferred_contact_method",
                        "next_required": True,
                    }
            await ui.select_option(page, spec.label, raw)
        elif spec.kind == "searchable":
            if spec.catalog:
                matched = match_catalog_option(raw, spec.catalog)
                if matched:
                    raw = matched
            await ui.select_option(page, spec.label, raw, searchable=True)
        elif spec.kind == "checkbox":
            await ui.set_checkbox(page, spec.label, _truthy(raw))
        elif spec.kind == "ethnicity":
            await ui.select_ethnicity(page, [raw])
        elif spec.kind == "save":
            save_result = await ui.click_save(page)
            digital_result: dict = {"clicked": False, "status": "skipped"}
            if save_result.get("confirmed"):
                # Wait for PointCare member page, then Send Digital Application.
                digital_result = await ui.click_send_digital_application(page)
                if digital_result.get("clicked"):
                    spoken = digital_application_sent_spoken(call_id)
                else:
                    spoken = DIGITAL_APPLICATION_SEND_FAILED
            elif save_result.get("clicked"):
                spoken = SAVE_NOT_CONFIRMED
            else:
                spoken = SAVE_CLICK_FAILED
            return {
                "ok": bool(save_result.get("clicked")),
                "spoken": spoken,
                "field_id": fid,
                "save_status": save_result.get("status"),
                "digital_application_status": digital_result.get("status"),
                "end_call": bool(digital_result.get("clicked")),
                "url": page.url,
            }
        else:
            return {
                "ok": False,
                "spoken": f"I could not fill {spec.label}.",
                "field_id": fid,
            }

        mark_field_completed(fid, call_id=call_id)
        if fid == "middle_name":
            set_middle_awaiting_name(call_id, False)
            clear_pending_name(call_id)
        elif fid in _NAME_CONFIRM_FIELDS:
            clear_pending_name(call_id)
        elif fid in _ID_CONFIRM_FIELDS:
            clear_pending_id(call_id)
        t_verified = now()
        logger.info(
            "submit_field field_verified field_id=%s call_id=%s fill_ms=%.1f",
            fid,
            (call_id or "")[:8],
            elapsed_ms(t_playwright),
        )

        spoken = f"{spec.label} is entered."
        next_meta: dict = {}
        if fid == "first_name":
            nxt = next_after_first_name()
            spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "middle_name":
            nxt = next_after_middle_or_skip()
            spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "last_name":
            nxt = next_after_last_name()
            spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "household_role":
            nxt = next_after_household_role()
            spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "medicaid_subscriber_id":
            nxt = next_after_medicaid_subscriber()
            spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "mrn":
            nxt = next_after_mrn()
            spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "dob":
            from app.date_normalizer import spoken_from_canonical

            nxt = next_after_dob()
            readback = spoken_from_canonical(raw)
            if readback:
                spoken = _spoken_after_fill(
                    call_id, f"{readback}. {nxt['spoken_next']}"
                )
            else:
                spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "sex":
            nxt = next_after_sex()
            spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "preferred_contact_method":
            set_preferred_contact_method(call_id, raw)
            nxt = next_after_preferred_contact()
            spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "home_phone":
            set_phone_value(call_id, fid, raw)
            nxt = next_after_home_phone()
            spoken_next = nxt["spoken_next"]
            if nxt["next_field_id"] == "email" and email_required_for_call(call_id):
                spoken_next = EMAIL_REQUIRED_QUESTION
            spoken = _spoken_after_fill(call_id, spoken_next)
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "cell_phone":
            set_phone_value(call_id, fid, raw)
            nxt = next_after_cell_phone()
            spoken_next = nxt["spoken_next"]
            if nxt["next_field_id"] == "email" and email_required_for_call(call_id):
                spoken_next = EMAIL_REQUIRED_QUESTION
            spoken = _spoken_after_fill(call_id, spoken_next)
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "work_phone":
            set_phone_value(call_id, fid, raw)
            nxt = next_after_work_phone()
            spoken_next = nxt["spoken_next"]
            if nxt["next_field_id"] == "email" and email_required_for_call(call_id):
                spoken_next = EMAIL_REQUIRED_QUESTION
            spoken = _spoken_after_fill(call_id, spoken_next)
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }
        elif fid == "email":
            nxt = next_after_email()
            spoken = _spoken_after_fill(call_id, nxt["spoken_next"])
            next_meta = {
                "next_field_id": nxt["next_field_id"],
                "next_required": nxt["next_required"],
            }

        logger.info(
            "submit_field field_verified ok field_id=%s call_id=%s "
            "next=%s total_ms=%.1f fill_ms=%.1f verified_at_ms=%.1f",
            fid,
            (call_id or "")[:8],
            next_meta.get("next_field_id") or "-",
            elapsed_ms(t_submit),
            elapsed_ms(t_playwright),
            elapsed_ms(t_verified) if t_verified else elapsed_ms(t_submit),
        )
        # Prefetch next Personal control while the agent speaks.
        nxt_id = str(next_meta.get("next_field_id") or "")
        if page is not None and nxt_id:
            try:
                asyncio.create_task(_prefetch_next_field(page, nxt_id))
            except Exception:
                pass
        result = {
            "ok": True,
            "spoken": spoken,
            "field_id": fid,
            "label": spec.label,
            "url": page.url,
        }
        result.update(next_meta)
        return result
    except SessionOwnershipError:
        logger.warning(
            "submit_field session rejected field_id=%s call_id=%s ms=%.1f",
            fid,
            (call_id or "")[:8],
            elapsed_ms(t_submit),
        )
        return {
            "ok": False,
            "spoken": "I could not update the form for this call right now.",
            "field_id": fid,
            "error": "session_not_ready",
        }
    except Exception as exc:  # noqa: BLE001
        err_stage = "fill_failed"
        exc_s = str(exc)
        for token in (
            "form_not_ready",
            "field_locator_not_found",
            "wrong_label_match_rejected",
            "fill_command_failed",
            "final_value_verification_failed",
        ):
            if token in exc_s:
                err_stage = token
                break
        logger.exception(
            "submit_field failed field_id=%s stage=%s ms=%.1f",
            fid,
            err_stage,
            elapsed_ms(t_submit),
        )
        # Screenshots off by default on live path (POINTCARE_CAPTURE_ERROR_SCREENSHOTS).
        screenshot = None
        if settings.capture_error_screenshots and page is not None:
            SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            path = SCREENSHOT_DIR / f"field_error_{stamp}.png"
            try:
                await page.screenshot(path=str(path), full_page=True)
                screenshot = str(path)
            except Exception:
                pass
        fail: dict = {
            "ok": False,
            "spoken": f"I could not enter {spec.label} on the form. Please repeat that value.",
            "field_id": fid,
            "error": err_stage,
            "screenshot": screenshot if settings.capture_error_screenshots else None,
        }
        # Keep the agent on the current sequenced field until it succeeds.
        if fid == "last_name":
            nxt = next_after_middle_or_skip()
            fail["spoken"] = (
                "I could not enter the last name on the form. "
                + nxt["spoken_next"]
            )
            fail["next_field_id"] = "last_name"
            fail["next_required"] = True
        elif fid == "household_role":
            nxt = next_after_last_name()
            fail["spoken"] = (
                "I couldn't get the household role on the form. "
                + nxt["spoken_next"]
            )
            fail["next_field_id"] = "household_role"
            fail["next_required"] = True
        elif fid == "medicaid_subscriber_id":
            nxt = next_after_household_role()
            fail["spoken"] = (
                "I couldn't get the Medicaid Subscriber ID. " + nxt["spoken_next"]
            )
            fail["next_field_id"] = "medicaid_subscriber_id"
            fail["next_required"] = True
        elif fid == "mrn":
            nxt = next_after_medicaid_subscriber()
            fail["spoken"] = (
                "I couldn't get the MRN on the form. " + nxt["spoken_next"]
            )
            fail["next_field_id"] = "mrn"
            fail["next_required"] = True
        elif fid == "dob":
            nxt = next_after_mrn()
            fail["spoken"] = (
                "I couldn't get the date of birth on the form. "
                + nxt["spoken_next"]
            )
            fail["next_field_id"] = "dob"
            fail["next_required"] = True
        elif fid == "sex":
            nxt = next_after_dob()
            fail["spoken"] = (
                "I could not select sex on the form. " + nxt["spoken_next"]
            )
            fail["next_field_id"] = "sex"
            fail["next_required"] = True
        return fail
    finally:
        await end_fill()


async def run_fill_member(
    payload: FillMemberIn,
    settings: Settings | None = None,
    *,
    use_live_session: bool = True,
    call_id: str = "",
) -> FillMemberOut:
    """Fill Add Member on the live call Chrome window when available."""
    settings = settings or get_settings()
    if reject_prohibited_payload(payload):
        return FillMemberOut(
            status="error",
            dry_run=False,
            message="Prohibited fields were supplied and cannot be filled.",
            steps=[],
        )

    if not payload.skip_navigation and not settings.target_url:
        return FillMemberOut(
            status="error",
            dry_run=False,
            message=(
                "Staff Add Member URL is missing. Set POINTCARE_URL "
                "to the New Health System Member page. "
                "Do not use my.pointcare.com/onboarding — that is patient onboarding."
            ),
            steps=[],
        )

    cid = (call_id or payload.call_id or "").strip()
    if use_live_session:
        if not cid:
            return FillMemberOut(
                status="error",
                dry_run=False,
                message="call_id is required for live session fill.",
                steps=[],
            )
        try:
            page = await begin_fill(cid)
            fill_payload = payload.model_copy(update={"skip_navigation": True})
            try:
                return await fill_on_page(page, fill_payload, settings)
            finally:
                await end_fill()
        except SessionOwnershipError:
            return FillMemberOut(
                status="error",
                dry_run=False,
                message="Live fill rejected: call does not own the active session.",
                steps=[],
            )

    start = None if payload.skip_navigation else settings.target_url
    page = await open_page(start, settings)
    if not payload.skip_navigation:
        await open_pointcare(page, settings)
        await ui.wait_brief(page, 300)
    return await fill_on_page(page, payload, settings)
