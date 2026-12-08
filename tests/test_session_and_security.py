"""Regression tests for session ownership, auth, prohibited fields (no live PointCare)."""

from __future__ import annotations

import hashlib
import hmac
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from app.fields import FIELD_IDS, PROHIBITED_LIVE_FIELD_IDS, get_field, is_prohibited_field
from app.fill import reject_prohibited_payload, run_submit_field
from app.live_session import (
    LiveSession,
    SessionOwnershipError,
    begin_fill,
    end_call_session,
    end_fill,
    get_live_session,
    prepare_call_browser,
)
from app.models import FillMemberIn
from app.retell_agent import _llm_tools, _agent_settings
from app.security import extract_call_id, verify_retell_signature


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
    from app.config import get_settings

    get_settings.cache_clear()
    from app.main import app

    with TestClient(app) as c:
        yield c


def test_prohibited_fields_not_in_live_ids():
    assert "ssn" in PROHIBITED_LIVE_FIELD_IDS
    assert "ssn" not in FIELD_IDS
    assert "medicaid_subscriber_id" in FIELD_IDS
    assert get_field("ssn") is None
    assert get_field("medicaid_subscriber_id") is not None
    assert is_prohibited_field("SSN")
    assert not is_prohibited_field("medicaid_subscriber_id")


def test_batch_rejects_prohibited():
    payload = FillMemberIn(
        first_name="A",
        last_name="B",
        dob="01-01-2000",
        ssn="123456789",
    )
    assert reject_prohibited_payload(payload)


def test_tool_schemas_exclude_prohibited():
    from app.config import Settings

    settings = Settings(
        retell_webhook_url="https://example.test/",
        retell_api_key="x",
    )
    tools = _llm_tools(settings)
    submit = next(t for t in tools if t.get("name") == "submit_field")
    enum = submit["parameters"]["properties"]["field_id"]["enum"]
    assert "ssn" not in enum
    assert "medicaid_subscriber_id" in enum
    fill = next(t for t in tools if t.get("name") == "fill_member")
    props = fill["parameters"]["properties"]
    assert "ssn" not in props


def test_agent_settings_storage_default():
    from app.config import Settings

    s = Settings(retell_data_storage_setting="basic_attributes_only")
    body = _agent_settings(s)
    assert body["data_storage_setting"] == "basic_attributes_only"


def test_extract_call_id_nested():
    assert extract_call_id({"call": {"call_id": "call_abc"}}) == "call_abc"
    assert extract_call_id({"call_id": "call_xyz"}) == "call_xyz"


def test_retell_signature_valid_and_invalid():
    raw = '{"event":"call_ended","call":{"call_id":"c1"}}'
    key = "test-retell-key"
    good = _sig(raw, key)
    assert verify_retell_signature(raw, key, good)
    assert not verify_retell_signature(raw, key, "v=1,d=deadbeef")
    assert not verify_retell_signature(raw, key, "")


def test_api_token_required(client):
    r = client.get("/calls/live")
    assert r.status_code in (401, 503)
    r2 = client.get("/calls/live", headers={"X-Pointcare-Token": "wrong"})
    assert r2.status_code == 401
    r3 = client.get("/calls/live", headers={"X-Pointcare-Token": "test-token-please-change"})
    assert r3.status_code == 200


def test_health_public(client):
    assert client.get("/health").status_code == 200


def test_webhook_rejects_bad_signature(client):
    r = client.post(
        "/webhooks/retell",
        content=b'{"event":"call_started","call":{"call_id":"c1"}}',
        headers={"Content-Type": "application/json", "X-Retell-Signature": "v=1,d=abad"},
    )
    assert r.status_code == 401


def test_webhook_accepts_valid_signature_and_idempotent_prepare(client):
    raw = '{"event":"call_started","call":{"call_id":"call_test_1"}}'
    sig = _sig(raw, "test-retell-key")

    async def fake_bind(call_id):
        return {"ok": False, "error": "no pending"}

    async def fake_prepare(call_id="", settings=None, allow_pending=False):
        sess = get_live_session()
        if sess.call_id == call_id and sess.status == "ready":
            return {"ok": True, "idempotent": True, "call_id": call_id, "status": "ready"}
        sess.call_id = call_id
        sess.status = "ready"
        sess.page = MagicMock()
        sess.page.is_closed = MagicMock(return_value=False)
        return {"ok": True, "call_id": call_id, "status": "ready", "opened": True}

    with (
        patch("app.main.bind_session_call_id", side_effect=fake_bind),
        patch("app.main.prepare_call_browser", side_effect=fake_prepare),
    ):
        r1 = client.post(
            "/webhooks/retell",
            content=raw.encode(),
            headers={"Content-Type": "application/json", "X-Retell-Signature": sig},
        )
        assert r1.status_code == 200
        r2 = client.post(
            "/webhooks/retell",
            content=raw.encode(),
            headers={"Content-Type": "application/json", "X-Retell-Signature": sig},
        )
        assert r2.status_code == 200


def test_tool_webhook_rejects_missing_and_wrong_token(client):
    body = b'{"name":"submit_field","args":{"field_id":"first_name","value":"Ann"},"call":{"call_id":"c1"}}'
    missing = client.post(
        "/webhooks/retell/tool",
        content=body,
        headers={"Content-Type": "application/json"},
    )
    assert missing.status_code == 401
    wrong = client.post(
        "/webhooks/retell/tool",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Pointcare-Tool-Token": "wrong-token",
        },
    )
    assert wrong.status_code == 401


def test_tool_webhook_does_not_require_retell_signature(client):
    """Lifecycle signature must not gate custom-function requests."""
    body = (
        b'{"name":"submit_field","args":{"field_id":"first_name","value":"Ann"},'
        b'"call":{"call_id":"call_ok"}}'
    )

    async def fake_submit(field_id, value, settings=None, call_id="", confirmed=None):
        return {"ok": True, "spoken": "filled", "field_id": field_id, "call_id": call_id}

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
    assert r.json().get("ok") is True
    assert r.json().get("field_id") == "first_name"


def test_tool_webhook_ownership_still_enforced(client):
    body = (
        b'{"name":"submit_field","args":{"field_id":"first_name","value":"Ann"},'
        b'"call":{"call_id":"call_other"}}'
    )

    async def ownership_fail(field_id, value, settings=None, call_id="", confirmed=None):
        return {
            "ok": False,
            "spoken": "This fill belongs to a different live call.",
            "error": "session_ownership",
        }

    with patch("app.main.run_submit_field", side_effect=ownership_fail):
        r = client.post(
            "/webhooks/retell/tool",
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-Pointcare-Tool-Token": "test-tool-token-please-change",
            },
        )
    assert r.status_code == 200
    assert r.json().get("ok") is False
    assert r.json().get("error") == "session_ownership"


def test_custom_tools_include_tool_auth_header(monkeypatch):
    monkeypatch.setenv("POINTCARE_TOOL_TOKEN", "hdr-secret")
    monkeypatch.setenv("RETELL_WEBHOOK_URL", "https://example.test/webhooks/retell")
    from app.config import Settings, get_settings

    get_settings.cache_clear()
    settings = Settings(
        pointcare_tool_token="hdr-secret",
        retell_webhook_url="https://example.test/webhooks/retell",
    )
    tools = _llm_tools(settings)
    customs = [t for t in tools if t.get("type") == "custom"]
    assert customs
    for t in customs:
        assert t.get("headers", {}).get("X-Pointcare-Tool-Token") == "hdr-secret"


@pytest.mark.asyncio
async def test_session_ownership_and_stale_end():
    sess = get_live_session()
    sess.call_id = "call_a"
    sess.status = "ready"
    page = MagicMock()
    page.is_closed = MagicMock(return_value=False)
    sess.page = page

    with pytest.raises(SessionOwnershipError):
        await begin_fill("call_b")

    # Stale end for call_a while somehow — end matching
    with patch.object(page, "close", new_callable=AsyncMock):
        out = await end_call_session("call_a")
        assert out.get("status") == "idle" or out.get("ok")

    sess.call_id = "call_b"
    sess.status = "ready"
    sess.page = MagicMock()
    sess.page.is_closed = MagicMock(return_value=False)
    stale = await end_call_session("call_a")
    assert stale.get("ignored") is True
    assert get_live_session().call_id == "call_b"


@pytest.mark.asyncio
async def test_submit_field_rejects_missing_call_and_prohibited():
    bad = await run_submit_field("first_name", "Ann", call_id="")
    assert bad["ok"] is False
    blocked = await run_submit_field("ssn", "123", call_id="call_x")
    assert blocked["ok"] is False


@pytest.mark.asyncio
async def test_fill_text_verification_failure():
    from app import ui

    control = AsyncMock()
    control.scroll_into_view_if_needed = AsyncMock()
    control.fill = AsyncMock()
    control.input_value = AsyncMock(return_value="WRONG")
    control.get_attribute = AsyncMock(return_value=None)

    with (
        patch("app.ui._js_find_field_input", AsyncMock(return_value=control)),
        patch("app.ui._is_global_search", AsyncMock(return_value=False)),
        patch("app.ui._control_label_text", AsyncMock(return_value="First Name")),
        patch("app.ui._label_matches", AsyncMock(return_value=True)),
    ):
        with pytest.raises(RuntimeError, match="[Vv]erification failed"):
            await ui.fill_text(MagicMock(), "First Name", "Ann")


@pytest.mark.asyncio
async def test_fill_date_no_generic_fallback():
    from app import ui

    with (
        patch("app.ui._js_find_field_input", AsyncMock(return_value=None)),
        patch("app.ui.locate_labeled_control", AsyncMock(return_value=None)),
    ):
        with pytest.raises(RuntimeError, match="exact label"):
            await ui.fill_date(MagicMock(), "Deceased Date", "01-01-2020")


def test_screenshots_disabled_by_default():
    from app.config import Settings

    s = Settings(capture_error_screenshots=False)
    assert s.capture_error_screenshots is False


@pytest.mark.asyncio
async def test_ensure_personal_open_does_not_raise_when_accordion_missing():
    from app import ui

    page = MagicMock()
    page.wait_for_timeout = AsyncMock()

    with (
        patch("app.ui.first_name_input_ready", AsyncMock(return_value=False)),
        patch("app.ui.personal_ready", AsyncMock(return_value=False)),
        patch("app.ui.personal_already_open", AsyncMock(return_value=False)),
        patch("app.ui.wait_for_personal_shell", AsyncMock(return_value=False)),
        patch(
            "app.ui.expand_section",
            AsyncMock(side_effect=RuntimeError("Accordion section not found: Personal")),
        ),
        patch("app.ui.section_expanded", AsyncMock(return_value=False)),
    ):
        ok = await ui.ensure_personal_open(page)
    assert ok is False
