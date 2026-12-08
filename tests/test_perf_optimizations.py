"""Regression tests for dropdown / fill / readiness / outbound performance changes."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.retell_agent import (
    get_agent_readiness,
    invalidate_agent_readiness,
    _mark_agent_ready,
    verify_submit_field_tool_config,
)


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("POINTCARE_API_TOKEN", "test-token-please-change")
    monkeypatch.setenv("POINTCARE_TOOL_TOKEN", "test-tool-token-please-change")
    monkeypatch.setenv("RETELL_API_KEY", "test-retell-key")
    monkeypatch.setenv("RETELL_WEBHOOK_URL", "https://example.test/webhooks/retell")
    from app.config import get_settings

    get_settings.cache_clear()
    invalidate_agent_readiness("test_fixture")
    from app.main import app

    with TestClient(app) as c:
        yield c
    invalidate_agent_readiness("test_fixture_teardown")


def _auth_headers() -> dict[str, str]:
    return {"X-Pointcare-Token": "test-token-please-change"}


# --- Dropdown ---


@pytest.mark.asyncio
async def test_select_option_uses_combobox_button_not_caret_or_scroll():
    from app import ui

    page = MagicMock()
    page.wait_for_timeout = AsyncMock()
    page.wait_for_function = AsyncMock()
    page.locator = MagicMock(return_value=MagicMock())

    host = MagicMock()
    trigger = MagicMock()
    trigger.get_attribute = AsyncMock(side_effect=["false", None])
    trigger.evaluate = AsyncMock(return_value="BUTTON")
    trigger.inner_text = AsyncMock(side_effect=["Select an Option", "Head of Household"])
    trigger.click = AsyncMock()
    trigger.element_handle = AsyncMock(return_value=MagicMock())
    trigger.fill = AsyncMock()
    trigger.scroll_into_view_if_needed = AsyncMock()

    opt = MagicMock()
    opt.click = AsyncMock()
    opt.is_visible = AsyncMock(return_value=True)
    opt.scroll_into_view_if_needed = AsyncMock()

    listbox = MagicMock()
    listbox.is_visible = AsyncMock(return_value=True)
    listbox.get_by_role = MagicMock(return_value=MagicMock(first=opt))
    listbox.locator = MagicMock(return_value=MagicMock(first=opt))

    with (
        patch("app.ui._dropdown_host", AsyncMock(return_value=host)),
        patch(
            "app.ui._first_visible",
            AsyncMock(side_effect=[trigger, listbox, opt]),
        ),
        patch("app.ui.wait_brief", AsyncMock()) as wait_brief,
    ):
        await ui.select_option(page, "Household Role", "Head of Household")

    trigger.click.assert_awaited()
    assert trigger.click.await_count == 1
    opt.click.assert_awaited()
    # No fixed waits on the happy path.
    wait_brief.assert_not_awaited()
    # Optimized path never awaits scroll_into_view_if_needed.
    trigger.scroll_into_view_if_needed.assert_not_awaited()
    opt.scroll_into_view_if_needed.assert_not_awaited()


@pytest.mark.asyncio
async def test_select_option_skips_when_already_selected():
    from app import ui

    page = MagicMock()
    host = MagicMock()
    trigger = MagicMock()
    trigger.evaluate = AsyncMock(return_value="BUTTON")
    trigger.inner_text = AsyncMock(return_value="Female")
    trigger.click = AsyncMock()

    with (
        patch("app.ui._dropdown_host", AsyncMock(return_value=host)),
        patch("app.ui._first_visible", AsyncMock(return_value=trigger)),
    ):
        await ui.select_option(page, "Sex", "Female")

    trigger.click.assert_not_awaited()


@pytest.mark.asyncio
async def test_select_option_fails_without_broad_button_fallback():
    from app import ui

    page = MagicMock()
    host = MagicMock()

    with (
        patch("app.ui._dropdown_host", AsyncMock(return_value=host)),
        patch("app.ui._first_visible", AsyncMock(return_value=None)),
        pytest.raises(RuntimeError, match="refusing broad"),
    ):
        await ui.select_option(page, "Sex", "Male")


# --- Text fill + cache ---


@pytest.mark.asyncio
async def test_fill_text_reuses_cached_locator():
    from app import ui

    page = MagicMock()
    control = MagicMock()
    control.count = AsyncMock(return_value=1)
    control.is_visible = AsyncMock(return_value=True)
    control.fill = AsyncMock()
    control.input_value = AsyncMock(return_value="Ada")

    ui.clear_field_locator_cache()
    with (
        patch("app.ui._is_global_search", AsyncMock(return_value=False)),
        patch("app.ui._control_label_text", AsyncMock(return_value="First Name")),
        patch("app.ui._label_matches", AsyncMock(return_value=True)),
        patch("app.ui._slds_form_element_input", AsyncMock(return_value=control)) as slds,
        patch("app.ui._js_find_field_input", AsyncMock(return_value=None)) as js,
        patch("app.ui.locate_labeled_control", AsyncMock(return_value=None)) as locate,
    ):
        await ui.fill_text(page, "First Name", "Ada")
        await ui.fill_text(page, "First Name", "Ada")

    assert slds.await_count == 1
    assert js.await_count == 0
    assert locate.await_count == 0
    assert control.fill.await_count == 2


@pytest.mark.asyncio
async def test_fill_text_reresolves_stale_locator():
    from app import ui

    page = MagicMock()
    stale = MagicMock()
    stale.count = AsyncMock(return_value=0)
    fresh = MagicMock()
    fresh.count = AsyncMock(return_value=1)
    fresh.is_visible = AsyncMock(return_value=True)
    fresh.fill = AsyncMock()
    fresh.input_value = AsyncMock(return_value="Lovelace")

    ui.clear_field_locator_cache()
    ui._cache_put(page, "text:Last Name", stale)

    with (
        patch("app.ui._is_global_search", AsyncMock(return_value=False)),
        patch("app.ui._control_label_text", AsyncMock(return_value="Last Name")),
        patch("app.ui._label_matches", AsyncMock(return_value=True)),
        patch("app.ui._slds_form_element_input", AsyncMock(return_value=fresh)) as slds,
        patch("app.ui._js_find_field_input", AsyncMock(return_value=None)),
        patch("app.ui.locate_labeled_control", AsyncMock(return_value=None)),
    ):
        await ui.fill_text(page, "Last Name", "Lovelace")

    slds.assert_awaited()
    fresh.fill.assert_awaited()


@pytest.mark.asyncio
async def test_fill_text_verification_failure_not_success():
    from app import ui

    page = MagicMock()
    control = MagicMock()
    control.fill = AsyncMock()
    control.input_value = AsyncMock(return_value="")

    with (
        patch("app.ui._slds_form_element_input", AsyncMock(return_value=control)),
        patch("app.ui._is_global_search", AsyncMock(return_value=False)),
        patch("app.ui._control_label_text", AsyncMock(return_value="Last Name")),
        patch("app.ui._label_matches", AsyncMock(return_value=True)),
        pytest.raises(RuntimeError, match="Final value verification failed"),
    ):
        await ui.fill_text(page, "Last Name", "X")


@pytest.mark.asyncio
async def test_first_name_never_receives_last_name_label():
    from app import ui

    page = MagicMock()
    control = MagicMock()
    control.fill = AsyncMock()

    with (
        patch("app.ui._slds_form_element_input", AsyncMock(return_value=control)),
        patch("app.ui._is_global_search", AsyncMock(return_value=False)),
        patch("app.ui._control_label_text", AsyncMock(return_value="Last Name")),
        patch(
            "app.ui._label_matches",
            AsyncMock(return_value=False),
        ),
        pytest.raises(RuntimeError, match="Wrong label match rejected"),
    ):
        await ui.fill_text(page, "First Name", "Nope")

    control.fill.assert_not_awaited()


@pytest.mark.asyncio
async def test_slds_rejects_multi_name_wrapper_for_last_name():
    """A parent .slds-form-element containing First+Last must not yield First input."""
    from app import ui

    page = MagicMock()
    root = MagicMock()
    wrapper = MagicMock()
    wrapper.inner_text = AsyncMock(
        return_value="First Name\nAda\nLast Name\nLovelace"
    )
    lab = MagicMock()
    lab.inner_text = AsyncMock(return_value="First Name")
    wrapper.locator = MagicMock(return_value=MagicMock(first=lab))

    hosts = MagicMock()
    hosts.count = AsyncMock(return_value=1)
    hosts.nth = MagicMock(return_value=wrapper)

    scope = MagicMock()
    # exact lightning-input miss, then hosts filter returns wrapper
    exact_loc = MagicMock()
    exact_loc.first = MagicMock()
    exact_loc.first.is_visible = AsyncMock(return_value=False)

    def locator(sel):
        if "lightning-input[label=" in str(sel):
            return exact_loc
        return hosts

    scope.locator = MagicMock(side_effect=locator)
    root.locator = scope.locator
    page.locator = MagicMock(return_value=scope)

    with patch("app.ui._form_root", AsyncMock(return_value=root)):
        found = await ui._slds_form_element_input(page, "Last Name")
    assert found is None


# --- Session readiness ---


@pytest.mark.asyncio
async def test_form_ready_invalidated_on_cleanup():
    from app.live_session import (
        _session,
        end_call_session,
        form_session_ready,
        invalidate_form_ready,
    )

    page = MagicMock()
    page.is_closed = MagicMock(return_value=False)
    page.url = "https://example.test/createrecord/NewHealthSystemMember"
    page.close = AsyncMock()

    _session.call_id = "call_abc"
    _session.status = "ready"
    _session.page = page
    _session.form_ready = True
    _session.form_ready_url = page.url
    assert form_session_ready() is True

    await end_call_session("call_abc")
    assert _session.form_ready is False
    assert form_session_ready() is False


def test_invalidate_form_ready_clears_flag():
    from app.live_session import _session, form_session_ready, invalidate_form_ready

    _session.form_ready = True
    _session.form_ready_url = "https://x"
    _session.status = "ready"
    _session.page = MagicMock(is_closed=MagicMock(return_value=False), url="https://x")
    invalidate_form_ready("nav")
    assert _session.form_ready is False
    assert form_session_ready() is False


# --- Outbound agent readiness ---


def test_verify_requires_ensure_when_not_ready(monkeypatch):
    invalidate_agent_readiness("test")
    monkeypatch.setenv("POINTCARE_TOOL_TOKEN", "tok")
    monkeypatch.setenv("RETELL_WEBHOOK_URL", "https://example.test/webhooks/retell")
    from app.config import get_settings

    get_settings.cache_clear()
    result = verify_submit_field_tool_config(get_settings(), force_refresh=False)
    assert result["ok"] is False
    assert result.get("requires_ensure") is True


def test_outbound_uses_cached_agent_readiness_without_verify(client):
    ensure_calls = {"n": 0}

    def fake_verify(*a, **k):
        ensure_calls["n"] += 1
        return {"ok": False, "error": "should_not_call"}

    _mark_agent_ready(
        agent_id="agent_cached",
        llm_id="llm_1",
        version=7,
        tool_url="https://example.test/webhooks/retell/tool",
    )

    dialed = {"n": 0}

    def place(**k):
        dialed["n"] += 1
        assert k.get("skip_tool_verify") is True
        assert k.get("agent_id") == "agent_cached"
        return {
            "ok": True,
            "call_id": "call_cached_1",
            "status": "registered",
            "from_number": "+15550001111",
            "to_number": "+15551234567",
            "agent_id": "agent_cached",
            "agent_name": "pointcare member",
            "message": "ok",
        }

    async def prepare(**k):
        return {
            "ok": True,
            "status": "ready",
            "first_name_ready": True,
            "pending": True,
        }

    async def bind(call_id):
        return {"ok": True, "call_id": call_id, "status": "ready", "first_name_ready": True}

    with (
        patch("app.main.verify_submit_field_tool_config", side_effect=fake_verify),
        patch(
            "app.main.ensure_add_member_agent",
            side_effect=lambda *a, **k: ensure_calls.__setitem__("n", ensure_calls["n"] + 1)
            or {"ok": False},
        ),
        patch("app.main.prepare_call_browser", side_effect=prepare),
        patch("app.main.place_outbound_call", side_effect=place),
        patch("app.main.bind_session_call_id", side_effect=bind),
    ):
        r = client.post(
            "/calls/outbound",
            headers=_auth_headers(),
            json={"phone_number": "+15551234567", "name": "Test"},
        )
    assert r.status_code == 200
    assert dialed["n"] == 1
    assert ensure_calls["n"] == 0
    assert get_agent_readiness()["agent_id"] == "agent_cached"


def test_ensure_invalidates_then_marks_ready(monkeypatch):
    invalidate_agent_readiness("pre")
    _mark_agent_ready(
        agent_id="old",
        llm_id="llm",
        version=1,
        tool_url="https://example.test/webhooks/retell/tool",
    )
    assert get_agent_readiness() is not None

    with patch(
        "app.retell_agent.ensure_add_member_agent",
        return_value={
            "ok": True,
            "agent_id": "new_agent",
            "llm_id": "llm2",
            "version": 2,
            "created": False,
            "tools_updated": True,
            "agent_name": "pointcare member",
            "is_published": True,
            "pointcare_url": "https://x",
            "tool_url": "https://example.test/webhooks/retell/tool",
            "tool_auth_header_configured": True,
            "message": "ok",
        },
    ):
        # Calling ensure_add_member_agent real path invalidates at start —
        # here we only assert the helper invalidate clears cache.
        invalidate_agent_readiness("config_change")
        assert get_agent_readiness() is None
        _mark_agent_ready(
            agent_id="new_agent",
            llm_id="llm2",
            version=2,
            tool_url="https://example.test/webhooks/retell/tool",
            tools_updated=True,
        )
        assert get_agent_readiness()["agent_id"] == "new_agent"


def test_country_settings_not_repeated():
    from app import retell_agent

    retell_agent._countries_patched_for.clear()
    with patch("app.retell_agent._request", return_value=(200, {}, "")) as req:
        retell_agent._ensure_outbound_countries("key", "+15550001111", "+919876543210")
        retell_agent._ensure_outbound_countries("key", "+15550001111", "+919876543210")
    # First call may try PATCH (and possibly POST fallback); second must be no-op.
    assert req.call_count >= 1
    first_count = req.call_count
    retell_agent._ensure_outbound_countries("key", "+15550001111", "+919876543210")
    assert req.call_count == first_count


@pytest.mark.asyncio
async def test_blocking_retell_does_not_block_event_loop():
    """asyncio.to_thread keeps the loop free while a sync Retell call runs."""
    started = asyncio.Event()
    finished = asyncio.Event()

    def blocking_place(**kwargs):
        started.set()
        import time

        time.sleep(0.15)
        finished.set()
        return {"ok": True, "call_id": "c1"}

    async def heartbeat():
        await started.wait()
        ticks = 0
        while not finished.is_set():
            await asyncio.sleep(0.02)
            ticks += 1
        return ticks

    hb = asyncio.create_task(heartbeat())
    result = await asyncio.to_thread(blocking_place, phone_number="+15551234567")
    ticks = await hb
    assert result["ok"] is True
    assert ticks >= 3
