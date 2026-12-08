"""Save then Send Digital Application (no live PointCare)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app import ui
from app.fill import run_submit_field
from app.live_session import clear_completed_fields, get_live_session, mark_field_completed

CALL = "call_save_digital_1"


@pytest.fixture(autouse=True)
def _reset():
    clear_completed_fields()
    sess = get_live_session()
    sess.call_id = CALL
    sess.status = "ready"
    sess.page = MagicMock()
    yield
    clear_completed_fields()
    sess.call_id = ""
    sess.status = "idle"
    sess.page = None


@pytest.mark.asyncio
async def test_save_clicks_send_digital_application_after_confirm():
    for fid in (
        "first_name",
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
    ):
        mark_field_completed(fid, call_id=CALL)

    with (
        patch("app.fill.begin_fill", new=AsyncMock(return_value=MagicMock())),
        patch("app.fill.end_fill"),
        patch(
            "app.ui.click_save",
            new=AsyncMock(
                return_value={
                    "clicked": True,
                    "confirmed": True,
                    "status": "member_page_ready",
                }
            ),
        ) as save,
        patch(
            "app.ui.click_send_digital_application",
            new=AsyncMock(return_value={"clicked": True, "status": "clicked"}),
        ) as digital,
    ):
        out = await run_submit_field("save", "true", call_id=CALL)

    assert out["ok"] is True
    save.assert_awaited_once()
    digital.assert_awaited_once()
    spoken = out["spoken"].lower()
    assert "digital application link" in spoken
    assert "phone number" in spoken
    assert "thank you" in spoken
    assert "goodbye" in spoken
    assert out.get("digital_application_status") == "clicked"
    assert out.get("end_call") is True


@pytest.mark.asyncio
async def test_wait_for_send_digital_survives_navigation_then_clicks():
    """Post-save SPA navigation destroys context; waiter must keep polling."""
    page = MagicMock()
    page.wait_for_load_state = AsyncMock(side_effect=Exception("navigating"))
    page.wait_for_timeout = AsyncMock()

    btn = MagicMock()
    btn.is_enabled = AsyncMock(return_value=True)
    btn.scroll_into_view_if_needed = AsyncMock()
    btn.click = AsyncMock()

    finds = [None, None, btn, btn, btn]

    async def _find(_page, timeout_ms=250):
        return finds.pop(0) if finds else btn

    with patch(
        "app.ui._find_send_digital_application",
        new=AsyncMock(side_effect=_find),
    ):
        out = await ui.click_send_digital_application(page)

    assert out["clicked"] is True
    assert out["status"] == "clicked"
    btn.click.assert_awaited()


@pytest.mark.asyncio
async def test_click_save_waits_for_member_page_after_toast():
    """Success toast alone must not skip waiting for Send Digital Application."""
    page = MagicMock()
    page.url = "https://platform.pointcare.com/Hsc/s/createrecord/NewHealthSystemMember"
    page.wait_for_load_state = AsyncMock()
    page.wait_for_timeout = AsyncMock()

    dig_btn = MagicMock()
    dig_btn.is_enabled = AsyncMock(return_value=True)

    # Phase 1 loop: error=None, dig=None, toast present → break into phase 2 wait.
    async def first_visible(candidates, timeout_ms=500):
        # Error probe first in each loop; toast is the second _first_visible call.
        # We only need one loop iteration: error None, then toast MagicMock.
        # Track via call count on the mock below.
        return None

    calls = {"n": 0}

    async def first_visible_counted(candidates, timeout_ms=500):
        calls["n"] += 1
        # 1st: validation/error → None
        # 2nd: success toast → present (dig is handled by _find, not here)
        if calls["n"] == 2:
            return MagicMock(name="toast")
        return None

    with (
        patch("app.ui.click_button", new=AsyncMock()),
        patch(
            "app.ui._first_visible",
            new=AsyncMock(side_effect=first_visible_counted),
        ),
        patch(
            "app.ui._find_send_digital_application",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "app.ui._wait_for_send_digital_application",
            new=AsyncMock(return_value=dig_btn),
        ) as wait_member,
    ):
        out = await ui.click_save(page)

    assert out["clicked"] is True
    assert out["confirmed"] is True
    assert out["status"] == "member_page_ready"
    wait_member.assert_awaited()
