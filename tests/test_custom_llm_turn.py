"""Custom LLM in-process turn + websocket URL helpers."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from app.call_turn import (
    begin_speech,
    clear_controller,
    get_controller,
    process_user_turn,
)
from app.config import Settings, retell_llm_websocket_url
from app.live_session import (
    clear_completed_fields,
    get_live_session,
    mark_field_completed,
    set_phone_value,
    set_preferred_contact_method,
)


CALL = "call_custom_llm_1"


@pytest.fixture(autouse=True)
def _reset():
    clear_controller(CALL)
    clear_completed_fields()
    sess = get_live_session()
    sess.call_id = CALL
    sess.status = "ready"
    yield
    clear_controller(CALL)
    clear_completed_fields()
    sess.call_id = ""
    sess.status = "idle"


def test_websocket_url_from_webhook():
    s = Settings(
        retell_webhook_url="https://tunnel.example/webhooks/retell",
        retell_llm_websocket_url="",
    )
    assert retell_llm_websocket_url(s) == "wss://tunnel.example/llm-websocket"


def test_begin_speech_asks_first_name():
    speech = begin_speech(CALL)
    assert "first name" in speech.lower()
    assert get_controller(CALL).next_field_id == "first_name"


@pytest.mark.asyncio
async def test_process_turn_confirms_name_before_fill():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        out = await process_user_turn(CALL, "Ann")
        assert out.ok is True
        spoken = out.speech.lower()
        assert "i heard" in spoken and ("is that" in spoken or "a-n-n" in spoken)
        submit.assert_not_awaited()
        ctrl = get_controller(CALL)
        assert ctrl.name_confirm_field == "first_name"
        assert ctrl.name_pending == "Ann"

        submit.return_value = {
            "ok": True,
            "spoken": "Do they have a middle name? Optional — say skip if none.",
            "next_field_id": "middle_name",
            "next_required": False,
        }
        yes = await process_user_turn(CALL, "yes")
    assert yes.ok is True
    assert "middle name" in yes.speech.lower()
    submit.assert_awaited_once()
    assert submit.await_args.args[0] == "first_name"
    assert submit.await_args.args[1] == "Ann"
    assert get_controller(CALL).next_field_id == "middle_name"
    assert get_controller(CALL).name_confirm_field == ""


@pytest.mark.asyncio
async def test_name_confirm_wrong_asks_for_spelling():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        await process_user_turn(CALL, "Ann")
        wrong = await process_user_turn(CALL, "no")
        assert wrong.ok is False
        assert "spell" in wrong.speech.lower()
        submit.assert_not_awaited()

        reconfirm = await process_user_turn(CALL, "a n n")
        assert reconfirm.ok is True
        spoken = reconfirm.speech.lower()
        assert "i have" in spoken or "a-n-n" in spoken
        assert get_controller(CALL).name_pending == "Ann"
        submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_household_skip_and_sex_match():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "household_role"
        submit.return_value = {
            "ok": True,
            "spoken": "Do they have a Medicaid Subscriber ID?",
            "next_field_id": "medicaid_subscriber_id",
        }
        out = await process_user_turn(CALL, "skip")
        assert out.ok is True
        assert submit.await_args.args[1] == "skip"
        assert get_controller(CALL).next_field_id == "medicaid_subscriber_id"

        out2 = await process_user_turn(CALL, "I want to skip")
        # Already advanced; reset for phrase check
        ctrl.next_field_id = "household_role"
        submit.reset_mock()
        submit.return_value = {
            "ok": True,
            "spoken": "Do they have a Medicaid Subscriber ID?",
            "next_field_id": "medicaid_subscriber_id",
        }
        out2 = await process_user_turn(CALL, "I want to skip")
        assert out2.ok is True
        assert submit.await_args.args[1] == "skip"

        ctrl.next_field_id = "sex"
        ctrl.phase = "personal"
        for fid in ("first_name", "last_name", "household_role", "medicaid_subscriber_id", "mrn", "dob"):
            mark_field_completed(fid, call_id=CALL)
        submit.return_value = {
            "ok": True,
            "spoken": "What's their preferred contact method?",
            "next_field_id": "preferred_contact_method",
        }
        out3 = await process_user_turn(CALL, "male")
        assert out3.ok is True
        assert submit.await_args.args[1] == "Male"
        assert get_controller(CALL).phase == "personal"
        assert get_controller(CALL).next_field_id == "preferred_contact_method"


@pytest.mark.asyncio
async def test_asr_extension_does_not_reopen_completed_dob():
    from app.live_session import get_completed_fields

    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "sex"
        ctrl.last_field_id = "dob"
        for fid in (
            "first_name",
            "last_name",
            "household_role",
            "medicaid_subscriber_id",
            "mrn",
            "dob",
        ):
            mark_field_completed(fid, call_id=CALL)
        # Tip growth after advancing past DOB must stay on sex — not reopen DOB.
        out = await process_user_turn(
            CALL,
            "October 22 2003.",
            response_id=9,
            dedupe="asr_extension",
        )
        submit.assert_not_awaited()
        assert ctrl.next_field_id == "sex"
        assert "dob" in get_completed_fields()
        assert "date of birth" not in out.speech.lower()
        assert "sex" in out.speech.lower() or "female" in out.speech.lower()


@pytest.mark.asyncio
async def test_home_phone_requires_confirm_before_fill():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "home_phone"
        partial = await process_user_turn(CALL, "eight nine five six two three")
        assert partial.ok is False
        assert "digits" in partial.speech.lower()
        submit.assert_not_awaited()
        assert ctrl.next_field_id == "home_phone"
        assert ctrl.id_confirm_field == ""

        # Fewer than 10 digits must re-ask; oh/double still parse but need full length.
        nine = await process_user_turn(
            CALL, "eight nine five six two three oh double four"
        )
        assert nine.ok is False
        assert "10-digit" in nine.speech.lower() or "10 digit" in nine.speech.lower()
        submit.assert_not_awaited()
        assert ctrl.id_confirm_field == ""

        staged = await process_user_turn(CALL, "8956230123")
        assert staged.ok is True
        assert "i heard" in staged.speech.lower()
        assert ctrl.id_pending == "8956230123"
        assert ctrl.id_confirm_field == "home_phone"
        submit.assert_not_awaited()

        submit.return_value = {
            "ok": True,
            "spoken": "What's their cell phone number?",
            "next_field_id": "cell_phone",
        }
        filled = await process_user_turn(CALL, "yes")
        assert filled.ok is True
        submit.assert_awaited_once()
        assert submit.await_args.args[0] == "home_phone"
        assert submit.await_args.args[1] == "8956230123"
        assert submit.await_args.kwargs.get("confirmed") is True
        assert ctrl.next_field_id == "cell_phone"


@pytest.mark.asyncio
async def test_asr_extension_after_mrn_does_not_hit_dob():
    """Leftover MRN tip growth must not be parsed as an unrecognized DOB."""
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "dob"
        ctrl.last_field_id = "mrn"
        ctrl.last_speech = (
            "What's the member's date of birth? Please include the month, day and "
            "full year."
        )
        for fid in (
            "first_name",
            "last_name",
            "household_role",
            "medicaid_subscriber_id",
            "mrn",
        ):
            mark_field_completed(fid, call_id=CALL)

        out = await process_user_turn(
            CALL,
            "8 6 3 4 1 2 9",
            response_id=20,
            dedupe="asr_extension",
        )
        submit.assert_not_awaited()
        assert ctrl.next_field_id == "dob"
        assert "date of birth" in out.speech.lower()
        assert "could not understand" not in out.speech.lower()


@pytest.mark.asyncio
async def test_email_confirms_before_fill_like_first_name():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "email"

        staged = await process_user_turn(CALL, "murali at gmail dot com")
        assert staged.ok is True
        assert "i heard" in staged.speech.lower()
        assert "murali@gmail.com" in staged.speech.lower()
        assert ctrl.id_pending == "murali@gmail.com"
        assert ctrl.id_confirm_field == "email"
        submit.assert_not_awaited()

        submit.return_value = {
            "ok": True,
            "spoken": "Want me to save the member now, or wrap up?",
            "next_field_id": "save",
        }
        filled = await process_user_turn(CALL, "yes")
        assert filled.ok is True
        submit.assert_awaited_once()
        assert submit.await_args.args[0] == "email"
        assert submit.await_args.args[1] == "murali@gmail.com"
        assert submit.await_args.kwargs.get("confirmed") is True


@pytest.mark.asyncio
async def test_cell_phone_cannot_be_skipped():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "cell_phone"
        out = await process_user_turn(CALL, "skip")
        assert out.ok is False
        assert "required" in out.speech.lower() or "can't be skipped" in out.speech.lower()
        assert "cell" in out.speech.lower()
        submit.assert_not_awaited()
        assert ctrl.next_field_id == "cell_phone"
        assert ctrl.id_confirm_field == ""


@pytest.mark.asyncio
async def test_email_required_when_preferred_contact_is_email():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        set_preferred_contact_method(CALL, "Email")
        ctrl.next_field_id = "email"

        skipped = await process_user_turn(CALL, "skip")
        assert skipped.ok is False
        assert "can't be skipped" in skipped.speech.lower() or "required" in skipped.speech.lower()
        assert "email" in skipped.speech.lower()
        submit.assert_not_awaited()
        assert ctrl.next_field_id == "email"
        assert ctrl.id_confirm_field == ""


@pytest.mark.asyncio
async def test_same_as_home_phone_for_cell():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        set_phone_value(CALL, "home_phone", "8956230123")
        ctrl.next_field_id = "cell_phone"

        staged = await process_user_turn(CALL, "same as home")
        assert staged.ok is True
        assert "same as the home phone" in staged.speech.lower()
        assert "8-9-5-6-2-3-0-1-2-3" in staged.speech
        assert ctrl.id_pending == "8956230123"
        assert ctrl.id_confirm_field == "cell_phone"
        submit.assert_not_awaited()

        submit.return_value = {
            "ok": True,
            "spoken": "What's their work phone number?",
            "next_field_id": "work_phone",
        }
        filled = await process_user_turn(CALL, "yes")
        assert filled.ok is True
        submit.assert_awaited_once()
        assert submit.await_args.args[0] == "cell_phone"
        assert submit.await_args.args[1] == "8956230123"
        assert submit.await_args.kwargs.get("confirmed") is True
        assert ctrl.next_field_id == "work_phone"

        # Bare "same" on work reuses the most recent prior phone.
        ctrl.next_field_id = "work_phone"
        ctrl.id_confirm_field = ""
        ctrl.id_pending = ""
        set_phone_value(CALL, "cell_phone", "8956230123")
        again = await process_user_turn(CALL, "same number")
        assert again.ok is True
        assert ctrl.id_pending == "8956230123"
        assert ctrl.id_confirm_field == "work_phone"


@pytest.mark.asyncio
async def test_sex_female_maps_cleanly():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "sex"
        submit.return_value = {
            "ok": True,
            "spoken": "What's their preferred contact method?",
            "next_field_id": "preferred_contact_method",
        }
        for spoken in ("female", "Female", "woman", "femail"):
            submit.reset_mock()
            ctrl.next_field_id = "sex"
            out = await process_user_turn(CALL, spoken)
            assert out.ok is True, spoken
            assert submit.await_args.args[0] == "sex"
            assert submit.await_args.args[1] == "Female", spoken


@pytest.mark.asyncio
async def test_preferred_contact_method_match_and_skip():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "preferred_contact_method"
        ctrl.phase = "personal"
        submit.return_value = {
            "ok": True,
            "spoken": "What's their home phone number?",
            "next_field_id": "home_phone",
        }
        out = await process_user_turn(CALL, "cell phone")
        assert out.ok is True
        assert submit.await_args.args[0] == "preferred_contact_method"
        assert submit.await_args.args[1] == "Cell Phone"
        assert ctrl.next_field_id == "home_phone"

        # Common ASR miss for "cell phone"
        ctrl.next_field_id = "preferred_contact_method"
        submit.reset_mock()
        submit.return_value = {
            "ok": True,
            "spoken": "What's their home phone number?",
            "next_field_id": "home_phone",
        }
        asr = await process_user_turn(CALL, "sell phone")
        assert asr.ok is True
        assert submit.await_args.args[1] == "Cell Phone"

        ctrl.next_field_id = "preferred_contact_method"
        submit.reset_mock()
        submit.return_value = {
            "ok": True,
            "spoken": "What's their home phone number?",
            "next_field_id": "home_phone",
            "skipped": True,
        }
        skipped = await process_user_turn(CALL, "skip")
        assert skipped.ok is True
        assert submit.await_args.args[1] == "skip"

        ctrl.next_field_id = "preferred_contact_method"
        submit.reset_mock()
        bad = await process_user_turn(CALL, "carrier pigeon")
        assert bad.ok is False
        assert "email" in bad.speech.lower() or "sms" in bad.speech.lower()
        submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_medicaid_yes_then_id_two_step():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "medicaid_subscriber_id"

        gate = await process_user_turn(CALL, "yes")
        assert gate.ok is True
        spoken = gate.speech.lower()
        assert "comfortable pace" in spoken or "repeat it back" in spoken
        assert ctrl.medicaid_awaiting_id is True
        submit.assert_not_awaited()

        # Capture → read-back confirm (no fill yet).
        staged = await process_user_turn(CALL, "AB12-345")
        assert staged.ok is True
        assert "i heard" in staged.speech.lower()
        assert ctrl.id_pending == "AB12-345"
        submit.assert_not_awaited()

        submit.return_value = {
            "ok": True,
            "spoken": "Do you have the member's medical record number, or MRN?",
            "next_field_id": "mrn",
        }
        filled = await process_user_turn(CALL, "yes")
        assert filled.ok is True
        submit.assert_awaited_once()
        assert submit.await_args.args[0] == "medicaid_subscriber_id"
        assert submit.await_args.args[1] == "AB12-345"
        assert submit.await_args.kwargs.get("confirmed") is True
        assert ctrl.medicaid_awaiting_id is False
        assert ctrl.next_field_id == "mrn"


@pytest.mark.asyncio
async def test_first_name_phrase_and_spelling_redirect():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "first_name"
        out = await process_user_turn(CALL, "my first name is murali")
        assert out.ok is True
        assert ctrl.name_pending == "Murali"
        submit.assert_not_awaited()

        # Confirm fills first name.
        submit.return_value = {
            "ok": True,
            "spoken": "Any middle name?",
            "next_field_id": "middle_name",
        }
        await process_user_turn(CALL, "yes")
        assert submit.await_args.args[1] == "Murali"

        ctrl.next_field_id = "middle_name"
        ctrl.middle_awaiting_name = False
        submit.reset_mock()
        # Spelling on middle gate should re-confirm first_name, not fill middle.
        spelled = await process_user_turn(CALL, "m u r a l i")
        assert spelled.ok is True
        submit.assert_not_awaited()
        assert ctrl.name_confirm_field == "first_name"
        assert ctrl.name_pending == "Murali"


@pytest.mark.asyncio
async def test_middle_name_dont_have_any_skips():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "middle_name"
        submit.return_value = {
            "ok": True,
            "spoken": "And the last name?",
            "next_field_id": "last_name",
            "skipped": True,
        }
        out = await process_user_turn(CALL, "i dont have any")
        assert out.ok is True
        assert submit.await_args.args[0] == "middle_name"
        assert submit.await_args.args[1] == "skip"


@pytest.mark.asyncio
async def test_middle_name_blurted_name_does_not_fill():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "middle_name"
        ctrl.middle_awaiting_name = False
        out = await process_user_turn(CALL, "Marie")
        assert out.ok is False
        assert "yes" in out.speech.lower() or "middle" in out.speech.lower()
        submit.assert_not_awaited()
        assert ctrl.middle_awaiting_name is False


@pytest.mark.asyncio
async def test_middle_name_yes_then_confirm_then_fill():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "middle_name"

        # Gate requires yes/no — a blurted name must not fill.
        blurt = await process_user_turn(CALL, "Marie")
        assert blurt.ok is False
        assert "yes or no" in blurt.speech.lower()
        submit.assert_not_awaited()
        assert ctrl.middle_awaiting_name is False

        gate = await process_user_turn(CALL, "yes")
        assert gate.ok is True
        assert "middle name" in gate.speech.lower()
        assert ctrl.middle_awaiting_name is True
        submit.assert_not_awaited()

        staged = await process_user_turn(CALL, "Marie")
        assert staged.ok is True
        spoken = staged.speech.lower()
        assert "i heard" in spoken and "marie" in spoken
        assert "m-a-r-i-e" in spoken
        assert ctrl.name_pending == "Marie"
        submit.assert_not_awaited()

        submit.return_value = {
            "ok": True,
            "spoken": "And the last name?",
            "next_field_id": "last_name",
        }
        filled = await process_user_turn(CALL, "yes")
        assert filled.ok is True
        submit.assert_awaited_once()
        assert submit.await_args.args[0] == "middle_name"
        assert submit.await_args.args[1] == "Marie"
        assert ctrl.middle_awaiting_name is False
        assert ctrl.next_field_id == "last_name"


@pytest.mark.asyncio
async def test_middle_name_no_moves_on():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "middle_name"
        submit.return_value = {
            "ok": True,
            "spoken": "And the last name?",
            "next_field_id": "last_name",
            "skipped": True,
        }
        out = await process_user_turn(CALL, "no")
        assert out.ok is True
        assert submit.await_args.args[1] == "skip"
        assert ctrl.next_field_id == "last_name"


@pytest.mark.asyncio
async def test_go_back_to_first_name():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "last_name"
        mark_field_completed("first_name", call_id=CALL)
        mark_field_completed("middle_name", call_id=CALL)
        out = await process_user_turn(CALL, "go back to first name")
        assert out.ok is True
        assert "first name" in out.speech.lower()
        assert ctrl.next_field_id == "first_name"
        submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_go_back_previous_question():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "household_role"
        mark_field_completed("first_name", call_id=CALL)
        mark_field_completed("middle_name", call_id=CALL)
        mark_field_completed("last_name", call_id=CALL)
        out = await process_user_turn(CALL, "go back to the previous question")
        assert out.ok is True
        assert ctrl.next_field_id == "last_name"
        assert "last name" in out.speech.lower()
        submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_medicaid_no_skips_without_asking_id():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "medicaid_subscriber_id"
        submit.return_value = {
            "ok": True,
            "spoken": "Do you have an MRN?",
            "next_field_id": "mrn",
            "skipped": True,
        }
        out = await process_user_turn(CALL, "no")
        assert out.ok is True
        submit.assert_awaited_once()
        assert submit.await_args.args[1] == "__SKIP__"
        assert ctrl.medicaid_awaiting_id is False
        assert ctrl.next_field_id == "mrn"


@pytest.mark.asyncio
async def test_medicaid_rejects_household_role_answer():
    """Saying 'non dependent' on Medicaid must not stage/fill that text as an ID."""
    from app.live_session import mark_field_completed

    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "medicaid_subscriber_id"
        # Household already filled — role answer must not become a Medicaid ID.
        for fid in ("first_name", "last_name", "household_role"):
            mark_field_completed(fid, call_id=CALL)

        out = await process_user_turn(CALL, "non dependent")
        assert out.ok is False
        assert ctrl.id_pending == ""
        submit.assert_not_awaited()
        assert "medicaid" in out.speech.lower()


@pytest.mark.asyncio
async def test_clarification_repeats_middle_name_question():
    """Confused phrases must re-ask — never become a middle name."""
    from app.name_sanitize import extract_spoken_person_name

    assert extract_spoken_person_name("which one") is None
    assert extract_spoken_person_name("what are you asking") is None
    assert extract_spoken_person_name("come again") is None

    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "middle_name"
        ctrl.middle_awaiting_name = False
        ctrl.phase = "personal"

        out = await process_user_turn(CALL, "what are you asking?")
        assert out.ok is True
        assert "middle name" in out.speech.lower()
        assert "yes or no" in out.speech.lower()
        submit.assert_not_awaited()
        assert ctrl.name_pending == ""
        assert ctrl.next_field_id == "middle_name"

        ctrl.middle_awaiting_name = True
        out2 = await process_user_turn(CALL, "which one?")
        assert out2.ok is True
        assert "middle name" in out2.speech.lower()
        submit.assert_not_awaited()
        assert ctrl.name_pending == ""

        out3 = await process_user_turn(CALL, "can you repeat that")
        assert out3.ok is True
        assert out3.speech.lower().startswith("sure")
        submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_medicaid_routes_role_when_household_skipped():
    """If household was skipped, a role answer on Medicaid fills Household Role."""
    from app.live_session import mark_field_completed

    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "medicaid_subscriber_id"
        mark_field_completed("first_name", call_id=CALL)
        mark_field_completed("last_name", call_id=CALL)
        mark_field_completed("household_role", call_id=CALL, skipped=True)

        submit.return_value = {
            "ok": True,
            "spoken": "Do you have the member's Medicaid Subscriber ID?",
            "next_field_id": "medicaid_subscriber_id",
        }
        out = await process_user_turn(CALL, "non dependent")
        assert out.ok is True
        submit.assert_awaited_once()
        assert submit.await_args.args[0] == "household_role"
        assert submit.await_args.args[1] == "Non-Dependent"
        assert ctrl.medicaid_awaiting_id is False


@pytest.mark.asyncio
async def test_mrn_yes_then_digits_two_step():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "mrn"

        gate = await process_user_turn(CALL, "yes")
        assert gate.ok is True
        assert "comfortable pace" in gate.speech.lower() or "mrn" in gate.speech.lower()
        assert ctrl.mrn_awaiting_value is True
        submit.assert_not_awaited()

        staged = await process_user_turn(CALL, "84321")
        assert staged.ok is True
        assert "i heard" in staged.speech.lower()
        assert ctrl.id_pending == "84321"
        submit.assert_not_awaited()

        submit.return_value = {
            "ok": True,
            "spoken": "What's the member's date of birth?",
            "next_field_id": "dob",
        }
        filled = await process_user_turn(CALL, "yes")
        assert filled.ok is True
        submit.assert_awaited_once()
        assert submit.await_args.args[0] == "mrn"
        assert submit.await_args.args[1] == "84321"
        assert submit.await_args.kwargs.get("confirmed") is True
        assert ctrl.mrn_awaiting_value is False
        assert ctrl.next_field_id == "dob"


@pytest.mark.asyncio
async def test_mrn_no_skips():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "mrn"
        submit.return_value = {
            "ok": True,
            "spoken": "What's their date of birth?",
            "next_field_id": "dob",
            "skipped": True,
        }
        out = await process_user_turn(CALL, "no")
        assert out.ok is True
        assert submit.await_args.args[1] == "__SKIP__"
        assert ctrl.next_field_id == "dob"


@pytest.mark.asyncio
async def test_medicaid_readback_then_correct_then_confirm():
    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.next_field_id = "medicaid_subscriber_id"
        ctrl.medicaid_awaiting_id = True

        # Short capture still gets a read-back (no completion phrase).
        short = await process_user_turn(CALL, "1")
        assert short.ok is True
        assert "i heard" in short.speech.lower()
        assert ctrl.id_pending == "1"
        submit.assert_not_awaited()

        # Caller says the read-back is wrong → ask to re-read.
        again = await process_user_turn(CALL, "no")
        assert again.ok is False
        assert "read the id again" in again.speech.lower()
        assert ctrl.id_pending == ""
        submit.assert_not_awaited()

        # Corrected ID → new read-back.
        staged = await process_user_turn(CALL, "AB12999")
        assert staged.ok is True
        assert ctrl.id_pending == "AB12999"
        submit.assert_not_awaited()

        submit.return_value = {
            "ok": True,
            "spoken": "Do you have the member's medical record number, or MRN?",
            "next_field_id": "mrn",
        }
        full = await process_user_turn(CALL, "yes")
        assert full.ok is True
        submit.assert_awaited_once()
        assert submit.await_args.args[1] == "AB12999"
        assert submit.await_args.kwargs.get("confirmed") is True


@pytest.mark.asyncio
async def test_save_acknowledges_digital_link_and_ends_call():
    from app.live_session import set_phone_value

    with patch("app.call_turn.run_submit_field", new=AsyncMock()) as submit:
        ctrl = get_controller(CALL)
        ctrl.phase = "save_offer"
        set_phone_value(CALL, "cell_phone", "4083416306")
        submit.return_value = {
            "ok": True,
            "spoken": "ignored — closing speech is rebuilt after click",
            "digital_application_status": "clicked",
            "end_call": True,
        }
        out = await process_user_turn(CALL, "yes, save")
        assert out.ok is True
        assert out.end_call is True
        spoken = out.speech.lower()
        assert "digital application link" in spoken
        assert "phone number" in spoken
        assert "408-341-6306" in out.speech
        assert "thank you" in spoken
        assert "goodbye" in spoken
        assert ctrl.phase == "done"
        submit.assert_awaited_once_with("save", "true", call_id=CALL)
