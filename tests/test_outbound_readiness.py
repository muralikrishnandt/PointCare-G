"""Outbound dial order, First Name readiness, and tool-delivery diagnostics."""

from __future__ import annotations

import hashlib
import hmac
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.live_session import (
    PENDING_CALL_ID,
    bind_session_call_id,
    get_live_page,
    get_live_session,
    prepare_call_browser,
)
from app.retell_agent import _submit_field_config_ok


def _sig(raw: str, key: str, ts_ms: int | None = None) -> str:
    ts = ts_ms if ts_ms is not None else int(time.time() * 1000)
    digest = hmac.new(
        key.encode("utf-8"),
        f"{raw}{ts}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"v={ts},d={digest}"


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("POINTCARE_API_TOKEN", "test-token-please-change")
    monkeypatch.setenv("POINTCARE_TOOL_TOKEN", "test-tool-token-please-change")
    monkeypatch.setenv("RETELL_API_KEY", "test-retell-key")
    monkeypatch.setenv("RETELL_WEBHOOK_URL", "https://example.test/webhooks/retell")
    from app.config import get_settings

    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as c:
        yield c


def _auth_headers() -> dict[str, str]:
    return {"X-Pointcare-Token": "test-token-please-change"}


def test_outbound_dials_even_if_browser_prepare_would_fail(client):
    """Dial-first: browser failure must not block create-phone-call."""
    dialed = {"called": False}
    prepared = {"called": False}

    def fake_place(**kwargs):
        dialed["called"] = True
        return {
            "ok": True,
            "call_id": "call_dial_first",
            "status": "registered",
            "from_number": "+15550001111",
            "to_number": "+15551234567",
            "agent_id": "agent_1",
            "agent_name": "pointcare member",
            "message": "ok",
        }

    async def prepare(**k):
        prepared["called"] = True
        return {
            "ok": False,
            "status": "error",
            "error": "Accordion section not found: Personal",
            "first_name_ready": False,
        }

    with (
        patch(
            "app.main.get_agent_readiness",
            return_value={"ok": True, "agent_id": "agent_1", "version": 3},
        ),
        patch("app.main.prepare_call_browser", side_effect=prepare),
        patch("app.main.place_outbound_call", side_effect=fake_place),
    ):
        r = client.post(
            "/calls/outbound",
            headers=_auth_headers(),
            json={"phone_number": "+15551234567", "name": "Test"},
        )
    assert r.status_code == 200
    assert dialed["called"] is True
    assert prepared["called"] is True  # BackgroundTasks run after response in TestClient
    body = r.json()
    assert body["ok"] is True
    assert body["call_id"] == "call_dial_first"
    assert body["browser"]["deferred"] is True


def test_outbound_dials_before_browser_prepare(client):
    order: list[str] = []

    def ensure(*a, **k):
        order.append("ensure")
        return {
            "ok": True,
            "agent_id": "agent_1",
            "version": 2,
            "llm_id": "llm_1",
            "tool_url": "https://example.test/webhooks/retell/tool",
        }

    ready_hits = {"n": 0}

    def readiness():
        ready_hits["n"] += 1
        # First check empty → ensure; after ensure, return ready.
        if ready_hits["n"] == 1:
            return None
        return {"ok": True, "agent_id": "agent_1", "version": 2, "verified": True}

    async def prepare(**k):
        order.append("prepare")
        assert k.get("call_id") == "call_new_1"
        return {
            "ok": True,
            "status": "ready",
            "first_name_ready": True,
            "call_id": "call_new_1",
        }

    def place(**k):
        order.append("dial")
        assert k.get("skip_tool_verify") is True
        return {
            "ok": True,
            "call_id": "call_new_1",
            "status": "registered",
            "from_number": "+15550001111",
            "to_number": "+15551234567",
            "agent_id": "agent_1",
            "agent_name": "pointcare member",
            "pointcare_url": "https://example.test",
            "webhook_url": "https://example.test/webhooks/retell",
            "tool_url": "https://example.test/webhooks/retell/tool",
            "message": "ok",
        }

    with (
        patch("app.main.get_agent_readiness", side_effect=readiness),
        patch("app.main.ensure_add_member_agent", side_effect=ensure),
        patch("app.main.prepare_call_browser", side_effect=prepare),
        patch("app.main.place_outbound_call", side_effect=place),
    ):
        r = client.post(
            "/calls/outbound",
            headers=_auth_headers(),
            json={"phone_number": "+15551234567", "name": "Test"},
        )
    assert r.status_code == 200
    # Dial happens before browser prepare (prepare runs as BackgroundTask).
    assert order == ["ensure", "dial", "prepare"]
    assert r.json()["ok"] is True
    assert r.json()["call_id"] == "call_new_1"
    assert r.json()["browser"]["deferred"] is True


def test_outbound_blocked_when_tools_unverified(client):
    dialed = {"called": False}

    with (
        patch("app.main.get_agent_readiness", return_value=None),
        patch(
            "app.main.ensure_add_member_agent",
            return_value={"ok": False, "error": "submit_field missing"},
        ),
        patch(
            "app.main.place_outbound_call",
            side_effect=lambda **k: dialed.__setitem__("called", True),
        ),
    ):
        r = client.post(
            "/calls/outbound",
            headers=_auth_headers(),
            json={"phone_number": "+15551234567"},
        )
    assert r.status_code == 502
    assert dialed["called"] is False
    assert r.json()["detail"]["error"] == "retell_tools_unverified"


@pytest.mark.asyncio
async def test_heading_visible_but_input_not_ready_fails_require():
    from app import ui

    page = MagicMock()
    page.url = "https://platform.pointcare.com/Hsc/s/createrecord/NewHealthSystemMember"
    page.wait_for_timeout = AsyncMock()

    with (
        patch("app.ui.on_add_member_form", AsyncMock(return_value=True)),
        patch("app.ui.first_name_input_ready", AsyncMock(return_value=False)),
        patch("app.ui.personal_already_open", AsyncMock(return_value=False)),
        patch("app.ui.personal_header_present", AsyncMock(return_value=False)),
        patch("app.ui.wait_for_personal_shell", AsyncMock(return_value=False)),
        patch("app.ui.expand_section", AsyncMock()),
    ):
        with pytest.raises(RuntimeError, match="First Name input not ready"):
            await ui.require_add_member_first_name_ready(page, timeout_ms=800)


@pytest.mark.asyncio
async def test_personal_ready_after_short_delay():
    from app import ui

    page = MagicMock()
    page.wait_for_timeout = AsyncMock()
    calls = {"n": 0}

    async def ready_after_delay(*_a, **_k):
        calls["n"] += 1
        return calls["n"] >= 3

    with (
        patch("app.ui.on_add_member_form", AsyncMock(return_value=True)),
        patch("app.ui.first_name_input_ready", side_effect=ready_after_delay),
        patch("app.ui.personal_already_open", AsyncMock(return_value=True)),
        patch("app.ui.personal_header_present", AsyncMock(return_value=True)),
        patch("app.ui.expand_section", AsyncMock()),
    ):
        ok = await ui.await_add_member_first_name_ready(page, timeout_ms=5000)
    assert ok is True


@pytest.mark.asyncio
async def test_expand_personal_skips_click_when_input_already_ready():
    from app import ui

    page = MagicMock()
    with (
        patch("app.ui.personal_already_open", AsyncMock(return_value=True)),
        patch("app.ui.first_name_input_ready", AsyncMock(return_value=True)),
        patch("app.ui._section_header", AsyncMock()) as header,
    ):
        await ui.expand_section(page, "Personal")
    header.assert_not_called()


@pytest.mark.asyncio
async def test_await_ready_clicks_personal_at_most_once():
    from app import ui

    page = MagicMock()
    page.wait_for_timeout = AsyncMock()
    clicks = {"n": 0}

    async def expand(*_a, **_k):
        clicks["n"] += 1

    ready_n = {"n": 0}

    async def ready(*_a, **_k):
        ready_n["n"] += 1
        return ready_n["n"] > 6

    with (
        patch("app.ui.first_name_input_ready", side_effect=ready),
        patch("app.ui.on_add_member_form", AsyncMock(return_value=True)),
        patch("app.ui.personal_already_open", AsyncMock(return_value=False)),
        patch("app.ui.personal_header_present", AsyncMock(return_value=True)),
        patch("app.ui.expand_section", side_effect=expand),
    ):
        ok = await ui.await_add_member_first_name_ready(page, timeout_ms=4000)
    assert ok is True
    assert clicks["n"] == 1


@pytest.mark.asyncio
async def test_first_name_hidden_or_disabled_not_ready():
    from app import ui

    page = MagicMock()
    control = AsyncMock()
    control.is_visible = AsyncMock(return_value=True)
    control.is_enabled = AsyncMock(return_value=False)

    with (
        patch("app.ui.first_name_input_locator", AsyncMock(return_value=control)),
        patch("app.ui._is_global_search", AsyncMock(return_value=False)),
    ):
        assert await ui.first_name_input_ready(page) is False

    control.is_enabled = AsyncMock(return_value=True)
    control.is_visible = AsyncMock(return_value=False)
    with (
        patch("app.ui.first_name_input_locator", AsyncMock(return_value=control)),
        patch("app.ui._is_global_search", AsyncMock(return_value=False)),
    ):
        assert await ui.first_name_input_ready(page) is False


@pytest.mark.asyncio
async def test_prepare_requires_first_name_ready():
    with patch(
        "app.live_session._open_clean_add_member_page",
        new=AsyncMock(side_effect=RuntimeError("First Name input not ready after wait")),
    ):
        out = await prepare_call_browser(call_id="", allow_pending=True)
    assert out["ok"] is False
    assert out["first_name_ready"] is False


@pytest.mark.asyncio
async def test_call_started_binds_pending_session():
    sess = get_live_session()
    sess.call_id = PENDING_CALL_ID
    sess.status = "ready"
    page = MagicMock()
    page.is_closed = MagicMock(return_value=False)
    sess.page = page

    with patch("app.live_session._page_first_name_ready", AsyncMock(return_value=True)):
        bind = await bind_session_call_id("call_from_webhook")
    assert bind["ok"] is True
    assert get_live_session().call_id == "call_from_webhook"

    # Idempotent second bind
    with patch("app.live_session._page_first_name_ready", AsyncMock(return_value=True)):
        again = await bind_session_call_id("call_from_webhook")
    assert again.get("idempotent") is True


@pytest.mark.asyncio
async def test_get_live_page_does_not_open_chrome_when_not_ready():
    sess = get_live_session()
    sess.call_id = "call_x"
    sess.status = "error"
    sess.page = MagicMock()
    sess.page.is_closed = MagicMock(return_value=False)

    with pytest.raises(Exception, match="not ready"):
        await get_live_page("call_x")


def test_submit_field_config_requires_header_and_url():
    from app.config import Settings

    settings = Settings(
        pointcare_tool_token="tok",
        retell_webhook_url="https://example.test/webhooks/retell",
    )
    ok, _ = _submit_field_config_ok(
        {
            "name": "submit_field",
            "url": "https://example.test/webhooks/retell/tool",
            "headers": {"X-Pointcare-Tool-Token": "tok"},
        },
        settings,
    )
    assert ok is True
    bad, why = _submit_field_config_ok(
        {
            "name": "submit_field",
            "url": "https://example.test/webhooks/retell/tool",
            "headers": {},
        },
        settings,
    )
    assert bad is False
    assert "Token" in why


def test_tool_callback_reaches_fastapi_and_runs_submit(client):
    body = (
        b'{"name":"submit_field","args":{"field_id":"first_name","value":"Ann"},'
        b'"call":{"call_id":"call_ok"}}'
    )
    started = {"n": 0}

    async def fake_submit(field_id, value, settings=None, call_id="", confirmed=None):
        started["n"] += 1
        return {"ok": True, "spoken": "filled", "field_id": field_id}

    with patch("app.main.run_submit_field", side_effect=fake_submit):
        r = client.post(
            "/webhooks/retell/tool",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Pointcare-Tool-Token": "test-tool-token-please-change",
            },
        )
    assert r.status_code == 200
    assert started["n"] == 1
    assert r.json()["ok"] is True


def test_missing_tool_callback_distinct_from_playwright(client):
    """No tool POST ⇒ FastAPI never runs submit_field (observable by absence)."""
    # Only auth check path — wrong token never reaches Playwright.
    r = client.post(
        "/webhooks/retell/tool",
        content=b'{"name":"submit_field","args":{"field_id":"first_name","value":"Ann"},'
        b'"call":{"call_id":"c1"}}',
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_select_option_opens_combobox_button_and_picks_value():
    from app import ui

    page = MagicMock()
    host = MagicMock()
    trigger = MagicMock()
    opt = MagicMock()

    # Already expanded — one option click, no caret / second open click.
    trigger.evaluate = AsyncMock(return_value="BUTTON")
    trigger.get_attribute = AsyncMock(return_value="true")
    trigger.click = AsyncMock()
    trigger.inner_text = AsyncMock(side_effect=["Select an Option", "Spouse"])
    trigger.element_handle = AsyncMock(return_value=None)
    opt.click = AsyncMock()
    host.inner_text = AsyncMock(return_value="Household Role\nSpouse")

    async def first_visible(cands, timeout_ms=500):
        calls = getattr(first_visible, "n", 0)
        first_visible.n = calls + 1
        if calls == 0:
            return trigger
        if calls == 1:
            return None  # listbox optional
        return opt

    with (
        patch("app.ui._form_root", AsyncMock(return_value=page)),
        patch("app.ui._dropdown_host", AsyncMock(return_value=host)),
        patch("app.ui._first_visible", side_effect=first_visible),
        patch("app.ui.wait_brief", AsyncMock()) as wait_brief,
    ):
        await ui.select_option(page, "Household Role", "Spouse")

    # Expanded already → no open click required; option must be clicked once.
    trigger.click.assert_not_awaited()
    opt.click.assert_awaited()
    wait_brief.assert_not_awaited()


def test_call_started_binds_before_prepare(client):
    raw = '{"event":"call_started","call":{"call_id":"call_race_1"}}'
    sig = _sig(raw, "test-retell-key")

    async def fake_bind(call_id):
        return {
            "ok": True,
            "call_id": call_id,
            "status": "ready",
            "first_name_ready": True,
            "idempotent": False,
        }

    with (
        patch("app.main.bind_session_call_id", side_effect=fake_bind),
        patch("app.main.prepare_call_browser", new=AsyncMock()) as prep,
    ):
        r = client.post(
            "/webhooks/retell",
            content=raw.encode(),
            headers={"Content-Type": "application/json", "X-Retell-Signature": sig},
        )
    assert r.status_code == 200
    assert r.json().get("bound_existing") is True
    prep.assert_not_called()
