"""DOB parser + confirmation staging tests (no live PointCare / PHI)."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.date_normalizer import is_canonical_mm_dd_yyyy, normalize_dob
from app.fill import run_submit_field
from app.live_session import (
    clear_pending_dob,
    get_live_session,
    get_pending_dob,
    set_pending_dob,
)


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("August 22nd 2005", "08-22-2005"),
        ("Aug 22 2005", "08-22-2005"),
        ("22 August 2005", "08-22-2005"),
        ("22nd of August 2005", "08-22-2005"),
        ("August twenty-second two thousand five", "08-22-2005"),
        ("May fifth twenty twenty five", "05-05-2025"),
        ("May 5 twenty twenty five", "05-05-2025"),
        ("October 22 twenty oh five", "10-22-2005"),
        ("October 22 twenty nineteen", "10-22-2019"),
        ("July July fifth two thousand three", "07-05-2003"),
        ("08/22/2005", "08-22-2005"),
        ("22-08-2005", "08-22-2005"),
        ("22-10-2003", "10-22-2003"),
        ("22.10.2003", "10-22-2003"),
        ("22 10 2003", "10-22-2003"),
        ("08-22-2005", "08-22-2005"),
        ("2005-08-22", "08-22-2005"),
        ("February 29, 2004", "02-29-2004"),
    ],
)
def test_normalize_dob_valid_corpus(raw, expected):
    result = normalize_dob(raw)
    assert result.status == "valid"
    assert result.normalized == expected
    assert is_canonical_mm_dd_yyyy(result.normalized)


def test_normalize_dob_ambiguous_numeric():
    result = normalize_dob("03-04-2005")
    assert result.status == "ambiguous"
    assert "03-04-2005" in result.alternatives
    assert "04-03-2005" in result.alternatives


def test_normalize_dob_invalid_cases():
    assert normalize_dob("February 30, 2005").status == "invalid"
    assert normalize_dob("August 22").reason == "missing_year"
    assert normalize_dob("08/22/05").reason == "require_four_digit_year"
    future = (date.today() + timedelta(days=40)).strftime("%m-%d-%Y")
    assert normalize_dob(future).reason == "future_date"


@pytest.mark.asyncio
async def test_dob_fills_unambiguous_date_in_one_call():
    sess = get_live_session()
    sess.call_id = "call_dob_1"
    sess.status = "ready"
    page = MagicMock()
    page.is_closed = MagicMock(return_value=False)
    page.url = "https://example.test/form"
    sess.page = page

    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)) as begin,
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.fill_date", new=AsyncMock()) as fill_date,
    ):
        out = await run_submit_field(
            "dob", "August 22, 2005", call_id="call_dob_1", confirmed=False
        )
    begin.assert_awaited()
    fill_date.assert_awaited_once_with(page, "DOB", "08-22-2005")
    assert out["ok"] is True
    assert out.get("needs_confirmation") is not True
    assert out.get("next_field_id") == "sex"
    pending, _ = get_pending_dob("call_dob_1")
    assert pending == ""


@pytest.mark.asyncio
async def test_dob_confirm_fills_staged_date():
    sess = get_live_session()
    sess.call_id = "call_dob_2"
    sess.status = "ready"
    page = MagicMock()
    page.is_closed = MagicMock(return_value=False)
    page.url = "https://example.test/form"
    sess.page = page
    set_pending_dob("call_dob_2", "08-22-2005", "August 22, 2005")

    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.ui.first_name_input_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.personal_ready", new=AsyncMock(return_value=True)),
        patch("app.ui.fill_date", new=AsyncMock()) as fill_date,
    ):
        out = await run_submit_field(
            "dob",
            "08-22-2005",
            call_id="call_dob_2",
            confirmed=True,
        )
    fill_date.assert_awaited()
    assert fill_date.await_args.args[1] == "DOB"
    assert fill_date.await_args.args[2] == "08-22-2005"
    assert out["ok"] is True
    assert out.get("needs_confirmation") is not True
    pending, _ = get_pending_dob("call_dob_2")
    assert pending == ""


@pytest.mark.asyncio
async def test_dob_rejection_clears_pending():
    sess = get_live_session()
    sess.call_id = "call_dob_3"
    set_pending_dob("call_dob_3", "08-22-2005", "August 22, 2005")
    out = await run_submit_field("dob", "no", call_id="call_dob_3", confirmed=False)
    assert out["ok"] is False
    assert get_pending_dob("call_dob_3")[0] == ""


@pytest.mark.asyncio
async def test_dob_correction_fills_new_unambiguous_date():
    sess = get_live_session()
    sess.call_id = "call_dob_4"
    sess.status = "ready"
    page = MagicMock()
    page.is_closed = MagicMock(return_value=False)
    page.url = "https://example.test/form"
    sess.page = page
    set_pending_dob("call_dob_4", "08-22-2005", "August 22, 2005")
    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=page)),
        patch("app.fill.end_fill", new=AsyncMock()),
        patch("app.fill.form_session_ready", return_value=True),
        patch("app.ui.fill_date", new=AsyncMock()) as fill_date,
    ):
        out = await run_submit_field(
            "dob", "August 23, 2005", call_id="call_dob_4", confirmed=False
        )
    assert out["ok"] is True
    assert out.get("next_field_id") == "sex"
    fill_date.assert_awaited_once_with(page, "DOB", "08-23-2005")
    assert get_pending_dob("call_dob_4")[0] == ""


@pytest.mark.asyncio
async def test_dob_confirm_without_pending_rejected():
    sess = get_live_session()
    sess.call_id = "call_dob_5"
    clear_pending_dob("call_dob_5")
    out = await run_submit_field(
        "dob", "08-22-2005", call_id="call_dob_5", confirmed=True
    )
    assert out["ok"] is False
    assert out.get("error") == "no_pending_dob"


@pytest.mark.asyncio
async def test_dob_pending_is_call_scoped():
    sess = get_live_session()
    sess.call_id = "call_a"
    set_pending_dob("call_a", "08-22-2005", "August 22, 2005")
    assert get_pending_dob("call_b") == ("", "")
    out = await run_submit_field(
        "dob", "08-22-2005", call_id="call_b", confirmed=True
    )
    assert out["ok"] is False


@pytest.mark.asyncio
async def test_fill_date_rejects_noncanonical():
    from app import ui

    with pytest.raises(RuntimeError, match="canonical"):
        await ui.fill_date(MagicMock(), "DOB", "August 22, 2005")
