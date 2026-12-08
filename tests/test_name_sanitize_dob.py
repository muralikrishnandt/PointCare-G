"""Name sanitization + DOB confirm sequencing."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import get_settings
from app.date_normalizer import spoken_from_canonical
from app.field_sequence import DOB_RETRY, LAST_NAME_QUESTION, sequence_redirect
from app.fill import run_submit_field
from app.live_session import clear_completed_fields, get_live_session, mark_field_completed
from app.name_sanitize import sanitize_free_text, sanitize_mrn, sanitize_person_name
from app.prompt import ADD_MEMBER_PROMPT
from app.retell_agent import _submit_field_tool

CALL = "call_name_dob_1"


@pytest.fixture(autouse=True)
def _reset():
    clear_completed_fields()
    sess = get_live_session()
    sess.call_id = CALL
    sess.status = "ready"
    sess.pending_name_field = ""
    sess.pending_name_value = ""
    sess.pending_name_awaiting_spell = False
    sess.middle_awaiting_name = False
    yield
    clear_completed_fields()
    sess.call_id = ""
    sess.status = "idle"
    sess.pending_name_field = ""
    sess.pending_name_value = ""
    sess.pending_name_awaiting_spell = False
    sess.middle_awaiting_name = False


def test_sanitize_strips_tool_junk_keeps_jackson():
    cleaned, modified = sanitize_person_name(
        "Jackson'}}]】 【*】 [] [,] 【\"】 【system 申请 We need recover malforme"
    )
    assert cleaned == "Jackson"
    assert modified is True


def test_sanitize_leaves_clean_name():
    cleaned, modified = sanitize_person_name("O'Brien-Smith")
    assert cleaned == "O'Brien-Smith"
    assert modified is False


def test_sanitize_extracts_name_from_phrase():
    cleaned, modified = sanitize_person_name("my first name is murali")
    assert cleaned == "Murali"
    assert modified is True
    cleaned2, _ = sanitize_person_name("it's John")
    assert cleaned2 == "John"


def test_sanitize_collapses_letter_spelling():
    cleaned, _ = sanitize_person_name("murali - m u r a l i")
    assert cleaned == "Murali"
    cleaned2, _ = sanitize_person_name("Moralee. M u r e a l l")
    assert cleaned2 == "Mureall"
    cleaned3, _ = sanitize_person_name("m u r a l i")
    assert cleaned3 == "Murali"


def test_spelling_keeps_first_letter_with_asr_punctuation():
    """ASR often puts a period after the first letter: 'H. A R R Y' must stay Harry."""
    from app.name_sanitize import extract_spoken_person_name

    for spoken in (
        "H A R R Y",
        "H. A R R Y",
        "H. A. R. R. Y",
        "H, A, R, R, Y",
        "S. E A N",
    ):
        got = extract_spoken_person_name(spoken)
        assert got and got[0].upper() == spoken.strip()[0].upper(), spoken
    assert extract_spoken_person_name("H. A R R Y") == "Harry"
    assert extract_spoken_person_name("S. E A N") == "Sean"


def test_sanitize_rejects_pure_junk():
    cleaned, modified = sanitize_person_name("}}】system")
    assert cleaned is None
    assert modified is True


def test_sanitize_mrn_strips_tool_junk():
    cleaned, modified = sanitize_mrn(
        "84321']}]】 [⠂] [♀♀♀♀♀♀assistant to=functions.submit_field "
        "ചികിത്സ ചെയ്ത 期六合json 天天彩票app{"
    )
    assert cleaned == "84321"
    assert modified is True


def test_sanitize_mrn_leaves_clean_id():
    cleaned, modified = sanitize_mrn("MRN-998877")
    assert cleaned == "MRN-998877"
    assert modified is False


def test_sanitize_mrn_spoken_words_to_digits():
    cleaned, modified = sanitize_mrn("Five")
    assert cleaned == "5"
    assert modified is True
    cleaned2, _ = sanitize_mrn("eight four three two one")
    assert cleaned2 == "84321"


def test_normalize_spoken_email():
    from app.name_sanitize import normalize_spoken_email, sanitize_free_text

    assert normalize_spoken_email("pat@example.com") == "pat@example.com"
    assert normalize_spoken_email("Pat at gmail dot com") == "pat@gmail.com"
    assert normalize_spoken_email("john underscore d at yahoo.com") == "john_d@yahoo.com"
    assert normalize_spoken_email("not an email") is None
    cleaned, modified = sanitize_free_text("email", "murali at gmail.com")
    assert cleaned == "murali@gmail.com"
    assert modified is True


def test_spoken_digits_oh_double_triple():
    from app.spoken_digits import spoken_id_to_digits

    assert spoken_id_to_digits("oh five five") == "055"
    assert spoken_id_to_digits("o five five") == "055"
    assert spoken_id_to_digits("double four") == "44"
    assert spoken_id_to_digits("triple three") == "333"
    assert spoken_id_to_digits("double four triple three") == "44333"
    assert spoken_id_to_digits(
        "eight nine five six two three oh double four"
    ) == "895623044"
    assert spoken_id_to_digits("seven three five eight six one eight two three oh") == (
        "7358618230"
    )


def test_sanitize_email_strips_trailing_junk():
    cleaned, modified = sanitize_free_text(
        "email", "pat@example.com']}] assistant to=functions.submit_field"
    )
    assert cleaned == "pat@example.com"
    assert modified is True


def test_sanitize_email_leaves_clean():
    cleaned, modified = sanitize_free_text("email", "pat@example.com")
    assert cleaned == "pat@example.com"
    assert modified is False


def test_sanitize_zip_and_city_junk():
    zip_clean, zip_mod = sanitize_free_text("zip", "90210']}] json{")
    assert zip_clean == "90210"
    assert zip_mod is True
    city_clean, city_mod = sanitize_free_text("city", "O'Fallon']}] assistant")
    assert city_clean == "O'Fallon"
    assert city_mod is True


def test_sanitize_medicaid_keeps_letters_and_digits():
    from app.name_sanitize import sanitize_medicaid_subscriber_id

    cleaned, modified = sanitize_medicaid_subscriber_id("AB12-345")
    assert cleaned == "AB12-345"
    assert modified is False
    # Must NOT drop letters when digit words are spoken.
    mixed, _ = sanitize_medicaid_subscriber_id("A B C one two three")
    assert mixed == "ABC123"
    spaced, _ = sanitize_medicaid_subscriber_id("A B 1 2 3")
    assert spaced == "AB123"
    spoken, _ = sanitize_medicaid_subscriber_id("five four three")
    assert spoken == "543"
    junk, junk_mod = sanitize_medicaid_subscriber_id(
        "A1B2']}] assistant to=functions"
    )
    assert junk == "A1B2"
    assert junk_mod is True
    assert sanitize_medicaid_subscriber_id("yes")[0] is None
    bravo, _ = sanitize_medicaid_subscriber_id("B as in Bravo one two three")
    assert bravo == "B123"


def test_sanitize_medicaid_rejects_household_roles():
    from app.field_sequence import looks_like_medicaid_id, match_household_role_utterance
    from app.name_sanitize import sanitize_medicaid_subscriber_id

    for spoken in (
        "non dependent",
        "non-dependent",
        "nondependent",
        "Non-Dependent",
        "spouse",
        "child",
        "head of household",
        "other dependent",
        "domestic partner",
    ):
        assert match_household_role_utterance(spoken), spoken
        assert looks_like_medicaid_id(spoken) is False, spoken
        assert sanitize_medicaid_subscriber_id(spoken)[0] is None, spoken


def test_spoken_identifier_chars():
    from app.name_sanitize import spoken_identifier_chars

    assert spoken_identifier_chars("ABC123") == "A-B-C-1-2-3"
    assert spoken_identifier_chars("84321") == "8-4-3-2-1"


def test_label_pattern_allows_medicaid_info_icon():
    from app.ui import _label_pattern

    p = _label_pattern("Medicaid Subscriber ID")
    assert p.search("Medicaid Subscriber ID")
    assert p.search("Medicaid Subscriber ID i")
    assert p.search("Medicaid Subscriber ID ")
    assert not p.search("Medicaid Case Number")


def test_spoken_from_canonical_dob():
    assert spoken_from_canonical("07-05-2003") == "July 5, 2003"


def test_prompt_and_retry_are_one_shot_dob():
    assert "dob confirmed" not in ADD_MEMBER_PROMPT.lower()
    assert "confirmed=true call before Sex" not in ADD_MEMBER_PROMPT
    assert "confirmed true" not in DOB_RETRY.lower()
    assert "call submit_field" not in LAST_NAME_QUESTION.lower()
    assert "one-shot" in _submit_field_tool(
        "https://example.test/tool", get_settings()
    )["description"]


def test_sequence_blocks_sex_without_dob():
    completed = {"first_name", "last_name", "household_role", "medicaid_subscriber_id", "mrn"}
    blocked = sequence_redirect("sex", completed)
    assert blocked is not None
    assert blocked["next_field_id"] == "dob"
    assert blocked["error"] == "sequence_blocked_missing_dob"

def test_sequence_blocks_contact_without_sex():
    completed = {"first_name", "last_name", "household_role", "medicaid_subscriber_id", "mrn", "dob"}
    blocked = sequence_redirect("preferred_contact_method", completed)
    assert blocked is not None
    assert blocked["next_field_id"] == "sex"
    assert blocked["error"] == "sequence_blocked_missing_sex"


def test_submit_field_tool_fails_fast_for_safe_retry():
    tool = _submit_field_tool("https://example.test/tool", get_settings())
    assert tool["timeout_ms"] == 15000
    assert "retry the exact same field once" in tool["description"]


@pytest.mark.asyncio
async def test_last_name_sanitized_before_fill():
    page = MagicMock()
    page.url = "https://example.test/add"
    mark_field_completed("first_name", call_id=CALL)
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.fill_text", new=AsyncMock()) as fill,
    ):
        staged = await run_submit_field(
            "last_name",
            "Jackson'}}] system recover malforme",
            call_id=CALL,
        )
        assert staged["ok"] is True
        assert staged.get("needs_confirmation")
        assert "Jackson" in staged["spoken"]
        fill.assert_not_awaited()
        out = await run_submit_field("last_name", "yes", call_id=CALL)
    assert out["ok"] is True
    fill.assert_awaited()
    assert fill.await_args.args[1] == "Last Name"
    assert fill.await_args.args[2] == "Jackson"


@pytest.mark.asyncio
async def test_mrn_sanitized_before_fill():
    page = MagicMock()
    page.url = "https://example.test/add"
    for fid in ("first_name", "last_name", "household_role", "medicaid_subscriber_id"):
        mark_field_completed(fid, call_id=CALL)
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.fill_text", new=AsyncMock()) as fill,
    ):
        staged = await run_submit_field(
            "mrn",
            "84321']}]】 assistant to=functions.submit_field json{",
            call_id=CALL,
        )
        assert staged.get("needs_confirmation") is True
        fill.assert_not_awaited()
        out = await run_submit_field(
            "mrn",
            "84321",
            call_id=CALL,
            confirmed=True,
        )
    assert out["ok"] is True
    assert out["next_field_id"] == "dob"
    fill.assert_awaited()
    assert fill.await_args.args[1] == "MRN"
    assert fill.await_args.args[2] == "84321"


@pytest.mark.asyncio
async def test_dob_unambiguous_fills_in_one_call():
    page = MagicMock()
    page.url = "https://example.test/add"
    for fid in ("first_name", "last_name", "household_role", "medicaid_subscriber_id", "mrn"):
        mark_field_completed(fid, call_id=CALL)

    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock()) as ready_probe,
        patch("app.ui.fill_date", new=AsyncMock()) as fill_date,
    ):
        filled = await run_submit_field(
            "dob", "July fifth two thousand three", call_id=CALL, confirmed=False
        )
    assert filled["ok"] is True
    assert filled.get("needs_confirmation") is not True
    assert filled.get("next_field_id") == "sex"
    assert "July 5, 2003" in filled["spoken"]
    assert "sex" in filled["spoken"].lower()
    fill_date.assert_awaited_once_with(page, "DOB", "07-05-2003")
    ready_probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_confirmed_canonical_dob_still_fills_when_pending():
    page = MagicMock()
    page.url = "https://example.test/add"
    for fid in ("first_name", "last_name", "household_role", "medicaid_subscriber_id", "mrn"):
        mark_field_completed(fid, call_id=CALL)
    from app.live_session import set_pending_dob

    set_pending_dob(CALL, "07-05-2003", "July 5, 2003")
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.fill_date", new=AsyncMock()) as fill_date,
    ):
        confirmed = await run_submit_field(
            "dob", "07-05-2003", call_id=CALL, confirmed=True
        )
    assert confirmed["ok"] is True
    assert confirmed["next_field_id"] == "sex"
    fill_date.assert_awaited_once_with(page, "DOB", "07-05-2003")


@pytest.mark.asyncio
async def test_sex_blocked_until_dob_confirmed():
    for fid in ("first_name", "last_name", "household_role", "medicaid_subscriber_id", "mrn"):
        mark_field_completed(fid, call_id=CALL)
    with patch("app.ui.select_option", new=AsyncMock()) as select:
        blocked = await run_submit_field("sex", "Male", call_id=CALL)
    assert blocked["ok"] is False
    assert blocked["error"] == "sequence_blocked_missing_dob"
    select.assert_not_awaited()


@pytest.mark.asyncio
async def test_sex_fills_then_allows_contact():
    page = MagicMock()
    page.url = "https://example.test/add"
    for fid in ("first_name", "last_name", "household_role", "medicaid_subscriber_id", "mrn", "dob"):
        mark_field_completed(fid, call_id=CALL)
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.select_option", new=AsyncMock()) as select,
    ):
        result = await run_submit_field("sex", "Male", call_id=CALL)
    assert result["ok"] is True
    assert result["next_field_id"] == "preferred_contact_method"
    select.assert_awaited()
    assert sequence_redirect(
        "preferred_contact_method",
        {"first_name", "last_name", "household_role", "medicaid_subscriber_id", "mrn", "dob", "sex"},
    ) is None
