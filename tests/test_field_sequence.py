"""Personal field sequencing: FastAPI is authoritative for last_name."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.field_sequence import (
    MRN_SKIP_MARKER,
    is_middle_skip,
    is_mrn_skip,
    next_after_first_name,
    next_after_household_role,
    next_after_last_name,
    next_after_middle_or_skip,
    next_after_mrn,
    sequence_redirect,
)
from app.fill import run_submit_field
from app.live_session import (
    clear_completed_fields,
    clear_field_completed,
    get_completed_fields,
    get_live_session,
    get_skipped_fields_for_call,
    mark_field_completed,
)

CALL = "call_seq_1"


async def _confirm_and_fill(field_id: str, name: str):
    """Stage name → confirm yes → Playwright fill."""
    staged = await run_submit_field(field_id, name, call_id=CALL)
    assert staged["ok"] is True
    assert staged.get("needs_confirmation") or staged.get("awaiting_confirm")
    assert staged["next_field_id"] == field_id
    return await run_submit_field(field_id, "yes", call_id=CALL)


@pytest.fixture(autouse=True)
def _reset_completed():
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


def test_middle_skip_tokens():
    assert is_middle_skip("skip")
    assert is_middle_skip("none")
    assert is_middle_skip("no")
    assert is_middle_skip("No")
    assert is_middle_skip("no.")
    assert is_middle_skip("No!")
    assert is_middle_skip("No Middle Name")
    assert is_middle_skip("I don't have one")
    assert is_middle_skip("i dont have any")
    assert is_middle_skip("I don't have any")
    assert is_middle_skip("don't have any")
    assert not is_middle_skip("Ann")
    assert not is_middle_skip("Marie")


def test_household_skip_phrases():
    from app.field_sequence import is_household_skip

    assert is_household_skip("skip")
    assert is_household_skip("I want to skip")
    assert is_household_skip("just skip")
    assert is_household_skip("can we skip")
    assert is_household_skip("skipped")
    assert is_household_skip("let's skip")
    assert is_household_skip("not sure")
    assert is_household_skip("don't know")
    assert is_household_skip("none of those")
    assert not is_household_skip("Spouse")
    assert not is_household_skip("Child")


def test_sequence_blocks_household_without_last_name():
    completed = {"first_name", "middle_name"}
    blocked = sequence_redirect("household_role", completed)
    assert blocked is not None
    assert blocked["ok"] is False
    assert blocked["next_field_id"] == "last_name"
    assert blocked["error"] == "sequence_blocked_missing_last_name"


def test_sequence_allows_household_after_last_name():
    completed = {"first_name", "middle_name", "last_name"}
    assert sequence_redirect("household_role", completed) is None


def test_sequence_soft_when_first_name_never_completed():
    # Isolated DOB/unit tests must not be blocked.
    assert sequence_redirect("dob", set()) is None
    assert sequence_redirect("household_role", set()) is None


@pytest.mark.asyncio
async def test_first_middle_last_happy_path():
    page = MagicMock()
    page.url = "https://example.test/add"

    async def fake_begin(call_id):
        return page

    with (
        patch("app.fill.begin_fill", side_effect=fake_begin),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.fill_text", new=AsyncMock()),
        patch("app.ui.select_option", new=AsyncMock()),
    ):
        r1 = await _confirm_and_fill("first_name", "Ann")
        assert r1["ok"] is True
        assert r1["next_field_id"] == "middle_name"
        assert "middle name" in r1["spoken"].lower()
        assert "first_name" in get_completed_fields()

        gate = await run_submit_field("middle_name", "yes", call_id=CALL)
        assert gate.get("awaiting_value") is True
        r2 = await _confirm_and_fill("middle_name", "Marie")
        assert r2["ok"] is True
        assert r2["next_field_id"] == "last_name"
        assert r2["next_required"] is True
        assert "last name" in r2["spoken"].lower()
        assert "call submit_field" not in r2["spoken"].lower()

        r3 = await _confirm_and_fill("last_name", "Lee")
        assert r3["ok"] is True
        assert r3["next_field_id"] == "household_role"
        assert "last_name" in get_completed_fields()

        r4 = await run_submit_field("household_role", "Spouse", call_id=CALL)
        assert r4["ok"] is True
        assert r4.get("next_field_id") == "medicaid_subscriber_id"


@pytest.mark.asyncio
async def test_first_skip_middle_then_last_name():
    page = MagicMock()
    page.url = "https://example.test/add"

    with (
        patch("app.fill.begin_fill", side_effect=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.fill_text", new=AsyncMock()) as fill,
    ):
        await _confirm_and_fill("first_name", "Ann")
        skipped = await run_submit_field("middle_name", "skip", call_id=CALL)
        assert skipped["ok"] is True
        assert skipped.get("skipped") is True
        assert skipped["next_field_id"] == "last_name"
        assert fill.await_count == 1  # only first_name filled

        last = await _confirm_and_fill("last_name", "Lee")
        assert last["ok"] is True
        assert last["next_field_id"] == "household_role"
        assert fill.await_count == 2


@pytest.mark.asyncio
async def test_missing_last_name_blocks_household_role():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("middle_name", call_id=CALL)

    with patch("app.ui.fill_text", new=AsyncMock()) as fill:
        blocked = await run_submit_field(
            "household_role", "Spouse", call_id=CALL
        )
    assert blocked["ok"] is False
    assert blocked["next_field_id"] == "last_name"
    assert blocked["error"] == "sequence_blocked_missing_last_name"
    fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_last_name_stays_on_last_name():
    mark_field_completed("first_name", call_id=CALL)
    page = MagicMock()
    page.url = "https://example.test/add"

    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch(
            "app.ui.fill_text",
            new=AsyncMock(side_effect=RuntimeError("Field locator not found: Last Name")),
        ),
        patch("app.fill.invalidate_form_ready"),
    ):
        staged = await run_submit_field("last_name", "Lee", call_id=CALL)
        assert staged.get("needs_confirmation")
        failed = await run_submit_field("last_name", "yes", call_id=CALL)

    assert failed["ok"] is False
    assert failed["next_field_id"] == "last_name"
    assert failed["next_required"] is True
    assert "last_name" not in get_completed_fields()


@pytest.mark.asyncio
async def test_already_completed_not_resubmitted():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("middle_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)

    with patch("app.ui.fill_text", new=AsyncMock()) as fill:
        again = await run_submit_field("last_name", "Lee", call_id=CALL)
    assert again["ok"] is True
    assert again.get("already_completed") is True
    assert again["next_field_id"] == "household_role"
    fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_tool_sequence_contract_middle_to_last():
    """Controlled tool-call sequence: middle_name response must demand last_name."""
    page = MagicMock()
    page.url = "https://example.test/add"
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.fill_text", new=AsyncMock()),
    ):
        await _confirm_and_fill("first_name", "A")
        # Blurted middle name before yes must not fill.
        blocked_mid = await run_submit_field("middle_name", "B", call_id=CALL)
        assert blocked_mid["ok"] is False
        assert blocked_mid.get("error") == "middle_name_requires_yes"

        await run_submit_field("middle_name", "yes", call_id=CALL)
        mid = await _confirm_and_fill("middle_name", "B")

    assert mid["next_field_id"] == "last_name"
    assert mid["next_required"] is True
    # Simulate Retell wrongly jumping ahead — FastAPI must refuse.
    bad = await run_submit_field("household_role", "Spouse", call_id=CALL)
    assert bad["ok"] is False
    assert bad["next_field_id"] == "last_name"


def test_next_helpers():
    assert next_after_first_name()["next_field_id"] == "middle_name"
    assert next_after_middle_or_skip()["next_field_id"] == "last_name"
    assert next_after_last_name()["next_field_id"] == "household_role"
    assert next_after_household_role()["next_field_id"] == "medicaid_subscriber_id"
    assert next_after_mrn()["next_field_id"] == "dob"


def test_mrn_skip_tokens():
    assert is_mrn_skip(MRN_SKIP_MARKER)
    assert is_mrn_skip("skip")
    assert is_mrn_skip("none")
    assert not is_mrn_skip("12345")


def test_sequence_blocks_mrn_without_household_ack():
    completed = {"first_name", "last_name"}
    blocked = sequence_redirect("mrn", completed)
    assert blocked is not None
    assert blocked["next_field_id"] == "household_role"
    assert blocked["error"] == "sequence_blocked_missing_household_role"


def test_sequence_blocks_dob_without_mrn_ack():
    completed = {"first_name", "last_name", "household_role"}
    blocked = sequence_redirect("dob", completed)
    assert blocked is not None
    assert blocked["next_field_id"] == "medicaid_subscriber_id"
    assert blocked["error"] == "sequence_blocked_missing_medicaid_subscriber_id"

    completed2 = {
        "first_name",
        "last_name",
        "household_role",
        "medicaid_subscriber_id",
    }
    blocked2 = sequence_redirect("dob", completed2)
    assert blocked2 is not None
    assert blocked2["next_field_id"] == "mrn"
    assert blocked2["error"] == "sequence_blocked_missing_mrn"


def test_sequence_allows_dob_after_mrn():
    completed = {"first_name", "last_name", "household_role", "medicaid_subscriber_id", "mrn"}
    assert sequence_redirect("dob", completed) is None


@pytest.mark.asyncio
async def test_household_role_points_to_mrn():
    page = MagicMock()
    page.url = "https://example.test/add"
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.select_option", new=AsyncMock()) as select,
    ):
        out = await run_submit_field("household_role", "Spouse", call_id=CALL)
    assert out["ok"] is True
    assert out["next_field_id"] == "medicaid_subscriber_id"
    assert "medicaid" in out["spoken"].lower()
    assert "subscriber id" in out["spoken"].lower()
    assert "submit_field" not in out["spoken"].lower()
    select.assert_awaited()
    assert select.await_args.args[1] == "Household Role"
    assert select.await_args.args[2] == "Spouse"


@pytest.mark.asyncio
async def test_medicaid_yes_asks_for_id_without_typing():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    mark_field_completed("household_role", call_id=CALL)
    with patch("app.ui.fill_text", new=AsyncMock()) as fill:
        out = await run_submit_field("medicaid_subscriber_id", "yes", call_id=CALL)
    assert out["ok"] is True
    assert out.get("awaiting_value") is True
    assert out["next_field_id"] == "medicaid_subscriber_id"
    spoken = out["spoken"].lower()
    assert "comfortable pace" in spoken or "repeat it back" in spoken
    assert "medicaid_subscriber_id" not in get_completed_fields()
    fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_middle_name_yes_asks_for_name_without_typing():
    mark_field_completed("first_name", call_id=CALL)
    with patch("app.ui.fill_text", new=AsyncMock()) as fill:
        out = await run_submit_field("middle_name", "yes", call_id=CALL)
    assert out["ok"] is True
    assert out.get("awaiting_value") is True
    assert out["next_field_id"] == "middle_name"
    assert "middle name" in out["spoken"].lower()
    assert "middle_name" not in get_completed_fields()
    fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_mrn_yes_asks_for_value_without_typing():
    for fid in ("first_name", "last_name", "household_role", "medicaid_subscriber_id"):
        mark_field_completed(fid, call_id=CALL)
    with patch("app.ui.fill_text", new=AsyncMock()) as fill:
        out = await run_submit_field("mrn", "yes", call_id=CALL)
    assert out["ok"] is True
    assert out.get("awaiting_value") is True
    assert out["next_field_id"] == "mrn"
    spoken = out["spoken"].lower()
    assert "comfortable pace" in spoken or "digits" in spoken
    assert "mrn" not in get_completed_fields()
    fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_preferred_contact_method_fills_and_expands_contact():
    page = MagicMock()
    page.url = "https://example.test/add"
    for fid in (
        "first_name",
        "last_name",
        "household_role",
        "medicaid_subscriber_id",
        "mrn",
        "dob",
        "sex",
    ):
        mark_field_completed(fid, call_id=CALL)
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch(
            "app.ui.section_expanded",
            new=AsyncMock(side_effect=[False, True]),
        ),
        patch("app.ui.expand_section", new=AsyncMock()) as expand,
        patch("app.ui.select_option", new=AsyncMock()) as select,
    ):
        out = await run_submit_field(
            "preferred_contact_method", "sms", call_id=CALL
        )
    assert out["ok"] is True
    assert out["next_field_id"] == "home_phone"
    expand.assert_awaited()
    assert expand.await_args.args[1] == "Contact"
    select.assert_awaited()
    assert select.await_args.args[1] == "Preferred Contact Method"
    assert select.await_args.args[2] == "SMS"


@pytest.mark.asyncio
async def test_preferred_contact_method_skip_no_playwright():
    for fid in (
        "first_name",
        "last_name",
        "household_role",
        "medicaid_subscriber_id",
        "mrn",
        "dob",
        "sex",
    ):
        mark_field_completed(fid, call_id=CALL)
    with patch("app.ui.select_option", new=AsyncMock()) as select:
        out = await run_submit_field(
            "preferred_contact_method", "skip", call_id=CALL
        )
    assert out["ok"] is True
    assert out.get("skipped") is True
    assert out["next_field_id"] == "home_phone"
    select.assert_not_awaited()
    assert "preferred_contact_method" in get_completed_fields()


@pytest.mark.asyncio
async def test_household_role_skip_no_playwright_then_mrn():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    with patch("app.ui.select_option", new=AsyncMock()) as select:
        out = await run_submit_field("household_role", "skip", call_id=CALL)
    assert out["ok"] is True
    assert out.get("skipped") is True
    assert out["next_field_id"] == "medicaid_subscriber_id"
    select.assert_not_awaited()
    assert "household_role" in get_completed_fields()
    assert "household_role" in get_skipped_fields_for_call(CALL)


@pytest.mark.asyncio
async def test_medicaid_does_not_type_household_role():
    """Household role speech must never be typed into Medicaid Subscriber ID."""
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    mark_field_completed("household_role", call_id=CALL)

    with patch("app.ui.fill_text", new=AsyncMock()) as fill:
        with patch("app.ui.select_option", new=AsyncMock()) as select:
            out = await run_submit_field(
                "medicaid_subscriber_id", "non dependent", call_id=CALL
            )
    assert out["ok"] is False
    assert out.get("error") == "household_role_not_medicaid_id"
    assert out["next_field_id"] == "medicaid_subscriber_id"
    fill.assert_not_awaited()
    select.assert_not_awaited()


@pytest.mark.asyncio
async def test_medicaid_redirects_role_to_household_when_skipped():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    mark_field_completed("household_role", call_id=CALL, skipped=True)
    page = MagicMock()
    page.url = "https://example.test/add"

    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.select_option", new=AsyncMock()) as select,
        patch("app.ui.fill_text", new=AsyncMock()) as fill,
    ):
        out = await run_submit_field(
            "medicaid_subscriber_id", "non dependent", call_id=CALL
        )
    assert out["ok"] is True
    assert out["field_id"] == "household_role"
    assert out["next_field_id"] == "medicaid_subscriber_id"
    select.assert_awaited()
    assert select.await_args.args[1] == "Household Role"
    assert select.await_args.args[2] == "Non-Dependent"
    fill.assert_not_awaited()
    assert "household_role" in get_completed_fields()
    assert "household_role" not in get_skipped_fields_for_call(CALL)


@pytest.mark.asyncio
async def test_mrn_blocked_until_household_role():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    with patch("app.ui.fill_text", new=AsyncMock()) as fill:
        blocked = await run_submit_field("mrn", "998877", call_id=CALL)
    assert blocked["ok"] is False
    assert blocked["next_field_id"] == "household_role"
    assert blocked["error"] == "sequence_blocked_missing_household_role"
    fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_mrn_provided_fills_then_dob():
    page = MagicMock()
    page.url = "https://example.test/add"
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    mark_field_completed("household_role", call_id=CALL)
    mark_field_completed("medicaid_subscriber_id", call_id=CALL, skipped=True)
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.fill_text", new=AsyncMock()) as fill,
    ):
        staged = await run_submit_field("mrn", "998877", call_id=CALL)
        assert staged["ok"] is True
        assert staged.get("needs_confirmation") is True
        assert "i heard" in staged["spoken"].lower()
        fill.assert_not_awaited()

        out = await run_submit_field(
            "mrn", "998877", call_id=CALL, confirmed=True
        )
    assert out["ok"] is True
    assert out["next_field_id"] == "dob"
    assert out.get("skipped") is not True
    fill.assert_awaited()
    assert fill.await_args.args[1] == "MRN"
    assert "mrn" in get_completed_fields()
    assert "mrn" not in get_skipped_fields_for_call(CALL)


@pytest.mark.asyncio
async def test_mrn_skip_no_playwright_then_dob():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    mark_field_completed("household_role", call_id=CALL)
    mark_field_completed("medicaid_subscriber_id", call_id=CALL, skipped=True)
    with patch("app.ui.fill_text", new=AsyncMock()) as fill:
        out = await run_submit_field("mrn", MRN_SKIP_MARKER, call_id=CALL)
    assert out["ok"] is True
    assert out.get("skipped") is True
    assert out["next_field_id"] == "dob"
    fill.assert_not_awaited()
    assert "mrn" in get_completed_fields()
    assert "mrn" in get_skipped_fields_for_call(CALL)


@pytest.mark.asyncio
async def test_mrn_pending_blocks_dob():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    mark_field_completed("household_role", call_id=CALL)
    mark_field_completed("medicaid_subscriber_id", call_id=CALL, skipped=True)
    with patch("app.ui.fill_date", new=AsyncMock()) as fill_date:
        blocked = await run_submit_field(
            "dob", "August 22, 2005", call_id=CALL, confirmed=False
        )
    assert blocked["ok"] is False
    assert blocked["next_field_id"] == "mrn"
    assert blocked["error"] == "sequence_blocked_missing_mrn"
    fill_date.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_mrn_stays_pending():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    mark_field_completed("household_role", call_id=CALL)
    mark_field_completed("medicaid_subscriber_id", call_id=CALL, skipped=True)
    page = MagicMock()
    page.url = "https://example.test/add"
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch(
            "app.ui.fill_text",
            new=AsyncMock(side_effect=RuntimeError("Field locator not found: MRN")),
        ),
        patch("app.fill.invalidate_form_ready"),
    ):
        failed = await run_submit_field(
            "mrn", "112233", call_id=CALL, confirmed=True
        )
    assert failed["ok"] is False
    assert failed["next_field_id"] == "mrn"
    assert "mrn" not in get_completed_fields()


@pytest.mark.asyncio
async def test_duplicate_mrn_not_resubmitted():
    mark_field_completed("first_name", call_id=CALL)
    mark_field_completed("last_name", call_id=CALL)
    mark_field_completed("household_role", call_id=CALL)
    mark_field_completed("medicaid_subscriber_id", call_id=CALL, skipped=True)
    mark_field_completed("mrn", call_id=CALL)
    with patch("app.ui.fill_text", new=AsyncMock()) as fill:
        again = await run_submit_field("mrn", "112233", call_id=CALL)
    assert again["ok"] is True
    assert again.get("already_completed") is True
    assert again["next_field_id"] == "dob"
    fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_middle_name_skip_still_works():
    page = MagicMock()
    page.url = "https://example.test/add"
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.fill_text", new=AsyncMock()) as fill,
    ):
        await _confirm_and_fill("first_name", "Ann")
        skipped = await run_submit_field("middle_name", "skip", call_id=CALL)
    assert skipped["ok"] is True
    assert skipped.get("skipped") is True
    assert skipped["next_field_id"] == "last_name"
    assert fill.await_count == 1
    assert "got it" not in str(skipped.get("spoken") or "").lower()


@pytest.mark.asyncio
async def test_middle_name_no_never_fills_textbox():
    """Spoken 'no' / 'No.' must skip — never type into Middle Name."""
    page = MagicMock()
    page.url = "https://example.test/add"
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.fill_text", new=AsyncMock()) as fill,
    ):
        await _confirm_and_fill("first_name", "Bodily")
        for spoken in ("no", "No", "no.", "None"):
            clear_field_completed("middle_name", call_id=CALL)
            out = await run_submit_field("middle_name", spoken, call_id=CALL)
            assert out.get("skipped") is True, spoken
            assert out["next_field_id"] == "last_name"
    # Only first_name should have been typed.
    assert fill.await_count == 1
