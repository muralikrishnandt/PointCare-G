"""Create once / reuse forever Retell agent for PointCare Add Member."""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from app.config import ROOT_DIR, Settings, get_settings, retell_llm_websocket_url
from app.perf import timed
from app.prompt import (
    ADD_MEMBER_AGENT_NAME,
    ADD_MEMBER_CUSTOM_LLM_AGENT_NAME,
    ADD_MEMBER_GREETING,
    ADD_MEMBER_LLM_NAME,
    ADD_MEMBER_PROMPT,
)

logger = logging.getLogger(__name__)

_RETELL_BASE = "https://api.retellai.com"

# Process-level readiness: established only by explicit ensure / successful verify.
_agent_ready: dict[str, Any] | None = None
_cached_from_number: str = ""
_countries_patched_for: set[str] = set()


def get_agent_readiness() -> dict[str, Any] | None:
    """Return cached verified agent config, or None if not established this process."""
    return dict(_agent_ready) if _agent_ready else None


def invalidate_agent_readiness(reason: str = "") -> None:
    global _agent_ready
    _agent_ready = None
    logger.info("Agent readiness invalidated reason=%s", (reason or "manual")[:80])


def _mark_agent_ready(
    *,
    agent_id: str,
    llm_id: str,
    version: int | None,
    tool_url: str,
    tools_updated: bool = False,
) -> dict[str, Any]:
    global _agent_ready
    payload = {
        "ok": True,
        "verified": True,
        "agent_id": agent_id,
        "llm_id": llm_id,
        "version": version,
        "tool_url": tool_url,
        "tool_auth_header_configured": True,
        "tools_updated": tools_updated,
        "ready_at": time.time(),
    }
    _agent_ready = payload
    return dict(payload)


def _headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def _request(
    api_key: str,
    method: str,
    path: str,
    json_body: dict | None = None,
    params: dict | None = None,
) -> tuple[int, Any, str]:
    start = time.perf_counter()
    try:
        resp = httpx.request(
            method,
            f"{_RETELL_BASE}{path}",
            headers=_headers(api_key),
            json=json_body,
            params=params,
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001
        logger.info(
            "perf stage=retell_http ms=%.1f method=%s path=%s error=1",
            (time.perf_counter() - start) * 1000.0,
            method,
            path.split("?")[0][:80],
        )
        return 502, None, str(exc)
    parsed: Any = None
    try:
        parsed = resp.json()
    except Exception:
        parsed = {"raw": (resp.text or "")[:800]}
    err = ""
    if resp.status_code >= 400:
        if isinstance(parsed, dict):
            err = str(parsed.get("message") or parsed.get("error") or parsed)[:800]
        else:
            err = str(parsed)[:800]
    logger.info(
        "perf stage=retell_http ms=%.1f method=%s path=%s status=%s",
        (time.perf_counter() - start) * 1000.0,
        method,
        path.split("?")[0][:80],
        resp.status_code,
    )
    return resp.status_code, parsed, err


def _as_list(parsed: Any) -> list[dict[str, Any]]:
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict):
        for key in ("items", "data", "agents", "llms"):
            inner = parsed.get(key)
            if isinstance(inner, list):
                return [item for item in inner if isinstance(item, dict)]
    return []


def _agent_id_of(item: dict[str, Any]) -> str:
    return str(item.get("agent_id") or item.get("id") or "").strip()


def _llm_id_of(item: dict[str, Any]) -> str:
    engine = item.get("response_engine")
    if isinstance(engine, dict):
        return str(engine.get("llm_id") or "").strip()
    return str(item.get("llm_id") or "").strip()


def _engine_type_of(item: dict[str, Any]) -> str:
    engine = item.get("response_engine")
    if isinstance(engine, dict):
        return str(engine.get("type") or "").strip()
    return ""


def _custom_llm_websocket_of(item: dict[str, Any]) -> str:
    engine = item.get("response_engine")
    if isinstance(engine, dict):
        return str(engine.get("llm_websocket_url") or "").strip()
    return ""


def _custom_llm_response_engine(settings: Settings) -> dict[str, Any] | None:
    if not settings.use_custom_llm:
        return None
    ws_url = retell_llm_websocket_url(settings)
    if not ws_url:
        logger.warning(
            "USE_CUSTOM_LLM is on but no WebSocket URL; set RETELL_WEBHOOK_URL "
            "or RETELL_LLM_WEBSOCKET_URL"
        )
        return None
    return {"type": "custom-llm", "llm_websocket_url": ws_url}


def _version_of(item: dict[str, Any]) -> int | None:
    version = item.get("version")
    if isinstance(version, int):
        return version
    if isinstance(version, str) and version.isdigit():
        return int(version)
    return None


def _tool_url(settings: Settings) -> str:
    raw = (settings.retell_webhook_url or "").strip().rstrip("/")
    if not raw:
        return ""
    if raw.endswith("/tool"):
        return raw
    if "/webhooks/retell" in raw:
        return f"{raw}/tool" if not raw.endswith("/tool") else raw
    return f"{raw}/webhooks/retell/tool"


def _end_call_tool() -> dict[str, Any]:
    return {
        "type": "end_call",
        "name": "end_call",
        "description": "End the call after goodbye or when the caller declines.",
    }


def _tool_request_headers(settings: Settings) -> dict[str, str]:
    """Headers Retell will attach to custom-function HTTP callbacks."""
    token = settings.tool_auth_token
    if not token:
        return {}
    return {"X-Pointcare-Tool-Token": token}


def _submit_field_tool(tool_url: str, settings: Settings) -> dict[str, Any]:
    from app.fields import FIELD_IDS

    tool: dict[str, Any] = {
        "type": "custom",
        "name": "submit_field",
        "url": tool_url,
        "description": (
            "LIVE fill: after EACH caller answer, submit exactly one field so it "
            "types into the open Add Member form immediately. "
            "Required tool sequence: first_name, middle_name fill/skip, last_name, "
            "household_role fill/skip, medicaid_subscriber_id yes-then-ID or __SKIP__, "
            "mrn fill/__SKIP__ (digits not words), dob one-shot fill, sex. "
            "Never advance to the next field until this tool returns success. "
            "For dob: send the caller's raw date once. Clear dates are filled in that "
            "same call — do not make a second confirmed=true round-trip for clear dates. "
            "Only re-call dob when the tool asks for clarification. For name, mrn, and "
            "other free-text fields, value must be the answer only (no brackets, "
            "function names, or extra text). If a tool request times out or fails "
            "without a result, retry the exact same field once; backend submissions "
            "are idempotent. Stay silent while it runs, then speak only the returned "
            "spoken text."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "field_id": {
                    "type": "string",
                    "enum": FIELD_IDS,
                    "description": "Which Add Member field to fill right now.",
                },
                "value": {
                    "type": "string",
                    "description": (
                        "Caller value only. Names/MRN/email/address: answer text only. "
                        "For dob: raw spoken/typed date (filled in one call when clear). "
                        "Digits for phones, exact catalog strings for dropdowns, "
                        "true/false for deceased, true for save."
                    ),
                },
                "confirmed": {
                    "type": "boolean",
                    "description": (
                        "Legacy dob parameter. Omit for normal one-shot DOB fills. "
                        "Only send true if recovering an older pending confirmation path."
                    ),
                },
            },
            "required": ["field_id", "value"],
        },
        "speak_during_execution": False,
        "speak_after_execution": True,
        "execution_message_description": "ok",
        # Successful calls are normally ~1–2s, but the public dev tunnel showed
        # occasional >5s delivery stalls. Allow one bounded stall before Retell
        # retries; 5s caused false failures and duplicate DOB conversations.
        "timeout_ms": 15000,
    }
    headers = _tool_request_headers(settings)
    if headers:
        tool["headers"] = headers
    return tool


def _fill_member_tool(tool_url: str, settings: Settings) -> dict[str, Any]:
    tool: dict[str, Any] = {
        "type": "custom",
        "name": "fill_member",
        "url": tool_url,
        "description": (
            "Optional batch fill of many fields at once. Prefer submit_field for "
            "live per-answer filling. Use fill_member only if recovering a full payload."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "first_name": {"type": "string"},
                "last_name": {"type": "string"},
                "dob": {"type": "string", "description": "mm-dd-yyyy"},
                "middle_name": {"type": "string"},
                "household_role": {"type": "string"},
                "mrn": {"type": "string"},
                "sex": {"type": "string"},
                "deceased": {"type": "boolean"},
                "deceased_date": {"type": "string"},
                "preferred_contact_method": {"type": "string"},
                "home_phone": {"type": "string"},
                "cell_phone": {"type": "string"},
                "work_phone": {"type": "string"},
                "email": {"type": "string"},
                "is_address_available": {"type": "string"},
                "street_address": {"type": "string"},
                "apt_suite": {"type": "string"},
                "city": {"type": "string"},
                "state": {"type": "string"},
                "zip": {"type": "string"},
                "preferred_language": {"type": "string"},
                "ethnicity": {
                    "type": "array",
                    "items": {"type": "string"},
                },
                "medicaid_case_number": {"type": "string"},
                "pcp": {"type": "string"},
                "patient_primary_facility": {"type": "string"},
                "patient_type": {"type": "string"},
                "referred_by": {"type": "string"},
                "save": {
                    "type": "boolean",
                    "description": "true only if caller asked to save",
                },
            },
            "required": ["first_name", "last_name", "dob"],
        },
        "speak_during_execution": False,
        "speak_after_execution": True,
        "execution_message_description": "ok",
        "timeout_ms": 180000,
    }
    headers = _tool_request_headers(settings)
    if headers:
        tool["headers"] = headers
    return tool


def _llm_tools(settings: Settings) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [_end_call_tool()]
    tool_url = _tool_url(settings)
    if tool_url:
        if not settings.tool_auth_token:
            logger.warning(
                "POINTCARE_TOOL_TOKEN is unset; custom tools will be rejected by /webhooks/retell/tool"
            )
        tools.append(_submit_field_tool(tool_url, settings))
        tools.append(_fill_member_tool(tool_url, settings))
    return tools


def _llm_payload(settings: Settings) -> dict[str, Any]:
    return {
        "general_prompt": ADD_MEMBER_PROMPT,
        "begin_message": ADD_MEMBER_GREETING,
        "start_speaker": "agent",
        "general_tools": _llm_tools(settings),
    }


def _agent_settings(settings: Settings) -> dict[str, Any]:
    storage = (settings.retell_data_storage_setting or "basic_attributes_only").strip()
    allowed_storage = {
        "everything",
        "everything_except_pii",
        "basic_attributes_only",
    }
    if storage not in allowed_storage:
        storage = "basic_attributes_only"
        logger.warning("Invalid retell_data_storage_setting; using basic_attributes_only")

    body: dict[str, Any] = {
        "language": "en-US",
        "begin_message_delay_ms": 800,
        "voice_id": "retell-Cimo",
        "data_storage_setting": storage,
        "boosted_keywords": [
            "PointCare",
            "Add Member",
            "MRN",
            "DOB",
            "PCP",
            "BACH",
            "Medicaid",
        ],
    }
    retention = settings.retell_data_storage_retention_days
    if retention is not None:
        # Retell documents a bounded retention range; reject out-of-range values.
        if isinstance(retention, int) and 1 <= retention <= 3650:
            body["data_storage_retention_days"] = retention
        else:
            logger.warning(
                "retell_data_storage_retention_days out of supported range; omitting"
            )
    else:
        logger.warning(
            "retell_data_storage_retention_days not set; automatic deletion may be unset"
        )

    webhook = (settings.retell_webhook_url or "").strip()
    if webhook:
        body["webhook_url"] = webhook.rstrip("/")
        body["webhook_events"] = [
            "call_started",
            "transcript_updated",
            "call_ended",
            "call_analyzed",
        ]
    return body


def persist_env_values(updates: dict[str, str], env_path: Path | None = None) -> None:
    """Upsert keys in .env without wiping unrelated values."""
    path = env_path or (ROOT_DIR / ".env")
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    lines = text.splitlines()
    keys_done: set[str] = set()
    out: list[str] = []
    for line in lines:
        matched = False
        for key, value in updates.items():
            if re.match(rf"^\s*{re.escape(key)}\s*=", line):
                out.append(f"{key}={value}")
                keys_done.add(key)
                matched = True
                break
        if not matched:
            out.append(line)
    for key, value in updates.items():
        if key not in keys_done:
            out.append(f"{key}={value}")
    path.write_text("\n".join(out).rstrip() + "\n", encoding="utf-8")


def _list_voice_agents(api_key: str, *, query: str = "") -> list[dict[str, Any]]:
    body: dict[str, Any] = {
        "filter_criteria": {"channel": {"type": "string", "op": "eq", "value": "voice"}},
    }
    if query:
        body["filter_criteria"]["query"] = query
    status_code, parsed, _err = _request(
        api_key, "POST", "/v2/list-agents", json_body=body, params={"limit": 100}
    )
    if status_code < 400 and isinstance(parsed, dict):
        return _as_list(parsed)
    status_code, parsed, _err = _request(api_key, "GET", "/list-agents", params={"limit": 100})
    return _as_list(parsed)


def _find_agent_by_name(
    api_key: str,
    name: str,
    *,
    require_custom_llm: bool = False,
    desired_ws_url: str = "",
) -> tuple[str, dict[str, Any]]:
    matches = [
        item
        for item in _list_voice_agents(api_key, query=name)
        if str(item.get("agent_name") or item.get("name") or "").strip() == name
    ]
    if not matches:
        matches = [
            item
            for item in _list_voice_agents(api_key)
            if str(item.get("agent_name") or item.get("name") or "").strip() == name
        ]
    best_id = ""
    best_agent: dict[str, Any] = {}
    best_score = -1
    for item in matches[:8]:
        agent_id = _agent_id_of(item)
        if not agent_id:
            continue
        status_code, full, _err = _request(api_key, "GET", f"/get-agent/{agent_id}")
        agent = full if status_code < 400 and isinstance(full, dict) else item
        engine_type = _engine_type_of(agent)
        if require_custom_llm and engine_type and engine_type != "custom-llm":
            continue
        if require_custom_llm and not engine_type:
            continue
        score = 0
        if agent.get("is_published"):
            score += 2
        if engine_type == "custom-llm":
            score += 2
        if desired_ws_url and _custom_llm_websocket_of(agent) == desired_ws_url:
            score += 3
        if score > best_score:
            best_score = score
            best_id = agent_id
            best_agent = agent
            if score >= 7:
                break
    if best_id:
        return best_id, best_agent
    # Fallback: first match when not requiring custom-llm.
    if not require_custom_llm:
        for item in matches:
            agent_id = _agent_id_of(item)
            if not agent_id:
                continue
            status_code, full, _err = _request(api_key, "GET", f"/get-agent/{agent_id}")
            agent = full if status_code < 400 and isinstance(full, dict) else item
            return agent_id, agent
    return "", {}


def _create_custom_llm_agent(
    api_key: str, settings: Settings
) -> tuple[str, int | None, str]:
    engine = _custom_llm_response_engine(settings)
    if not engine:
        return "", None, "Custom LLM WebSocket URL is not configured."
    payload = {
        "agent_name": ADD_MEMBER_CUSTOM_LLM_AGENT_NAME,
        "response_engine": engine,
        **_agent_settings(settings),
    }
    # Custom LLM agents do not use Retell begin_message — we speak over the WS.
    payload.pop("begin_message", None)
    status_code, parsed, err = _request(api_key, "POST", "/create-agent", json_body=payload)
    if status_code >= 400 or not isinstance(parsed, dict):
        return "", None, err or "Failed to create Retell Custom LLM agent."
    agent_id = _agent_id_of(parsed)
    if not agent_id:
        return "", None, "Retell agent create response missing agent_id."
    version = _version_of(parsed)
    publish_err = _publish_agent(api_key, agent_id, version)
    if publish_err:
        return "", None, publish_err
    logger.info(
        "Created Custom LLM agent id=%s version=%s url=%s",
        agent_id,
        version,
        engine.get("llm_websocket_url"),
    )
    return agent_id, version, ""


def _sync_custom_llm_websocket(
    api_key: str,
    agent_id: str,
    agent: dict[str, Any],
    settings: Settings,
) -> tuple[dict[str, Any], int | None, str]:
    """Ensure the published custom-llm agent points at the current tunnel URL."""
    engine = _custom_llm_response_engine(settings)
    if not engine:
        return agent, _version_of(agent), "Custom LLM WebSocket URL missing"
    desired = str(engine.get("llm_websocket_url") or "")
    current = _custom_llm_websocket_of(agent)
    version = _version_of(agent)
    if current == desired and _engine_type_of(agent) == "custom-llm":
        return agent, version, ""
    # Published versions are immutable — open a draft, patch engine, publish.
    if agent.get("is_published") and version is not None:
        draft_version, draft_err = _create_agent_draft(api_key, agent_id, version)
        if draft_err or draft_version is None:
            return agent, version, draft_err or "Failed to draft agent for websocket update"
        version = draft_version
    status_code, parsed, err = _request(
        api_key,
        "PATCH",
        f"/update-agent/{agent_id}",
        json_body={"response_engine": engine},
        params={"version": version} if version is not None else None,
    )
    if status_code >= 400:
        return agent, version, err or "Failed to update Custom LLM websocket URL"
    publish_err = _publish_agent(api_key, agent_id, version)
    if publish_err:
        return agent, version, publish_err
    status_code, refreshed, _e = _request(api_key, "GET", f"/get-agent/{agent_id}")
    if status_code < 400 and isinstance(refreshed, dict):
        return refreshed, _version_of(refreshed) or version, ""
    return agent, version, ""


def _ensure_custom_llm_agent(
    api_key: str,
    settings: Settings,
    *,
    create_if_missing: bool,
    persist: bool,
) -> dict[str, Any]:
    """Ensure a custom-llm agent exists (separate from retell-llm agents)."""
    engine = _custom_llm_response_engine(settings)
    if not engine:
        return {
            "ok": False,
            "created": False,
            "error": (
                "USE_CUSTOM_LLM requires RETELL_WEBHOOK_URL or RETELL_LLM_WEBSOCKET_URL "
                "so Retell can open wss://…/llm-websocket/{call_id}"
            ),
        }
    desired_url = str(engine.get("llm_websocket_url") or "")
    configured = (settings.retell_agent_id or "").strip()
    agent_id = ""
    agent: dict[str, Any] = {}
    reused_from = ""

    if configured:
        status_code, parsed, err = _request(api_key, "GET", f"/get-agent/{configured}")
        if status_code < 400 and isinstance(parsed, dict) and _agent_id_of(parsed):
            if _engine_type_of(parsed) == "custom-llm":
                agent_id = _agent_id_of(parsed)
                agent = parsed
                reused_from = "env"
            else:
                logger.warning(
                    "RETELL_AGENT_ID %s is %s — looking up Custom LLM agent by name",
                    configured,
                    _engine_type_of(parsed) or "unknown",
                )

    if not agent_id:
        found_id, found = _find_agent_by_name(
            api_key,
            ADD_MEMBER_CUSTOM_LLM_AGENT_NAME,
            require_custom_llm=True,
            desired_ws_url=desired_url,
        )
        if found_id:
            agent_id, agent = found_id, found
            reused_from = "name"

    if agent_id:
        agent, version, sync_err = _sync_custom_llm_websocket(
            api_key, agent_id, agent, settings
        )
        if persist:
            persist_env_values(
                {
                    "RETELL_AGENT_ID": agent_id,
                    "POINTCARE_URL": settings.target_url,
                    "USE_CUSTOM_LLM": "true",
                }
            )
            get_settings.cache_clear()
        _mark_agent_ready(
            agent_id=agent_id,
            llm_id="",
            version=version if isinstance(version, int) else None,
            tool_url=_tool_url(settings),
            tools_updated=False,
        )
        return {
            "ok": True,
            "created": False,
            "reused_from": reused_from,
            "agent_id": agent_id,
            "agent_name": ADD_MEMBER_CUSTOM_LLM_AGENT_NAME,
            "llm_id": "",
            "version": version,
            "is_published": bool(agent.get("is_published", True)),
            "pointcare_url": settings.target_url,
            "tool_url": _tool_url(settings) or None,
            "llm_websocket_url": desired_url,
            "response_engine": "custom-llm",
            "tool_auth_header_configured": bool(settings.tool_auth_token),
            "tools_updated": False,
            "tools_error": sync_err or None,
            "agent_ready": True,
            "message": (
                f"Reusing Custom LLM agent {agent_id}"
                + (f" (ws sync: {sync_err})" if sync_err else " (websocket ready)")
            ),
        }

    if not create_if_missing:
        return {
            "ok": False,
            "created": False,
            "error": (
                f"No Custom LLM agent named '{ADD_MEMBER_CUSTOM_LLM_AGENT_NAME}'. "
                "Call POST /retell/agent/ensure with create_if_missing=true once."
            ),
        }

    agent_id, version, agent_err = _create_custom_llm_agent(api_key, settings)
    if not agent_id:
        return {"ok": False, "created": False, "error": agent_err}

    if persist:
        persist_env_values(
            {
                "RETELL_AGENT_ID": agent_id,
                "POINTCARE_URL": settings.target_url,
                "USE_CUSTOM_LLM": "true",
            }
        )
        get_settings.cache_clear()

    _mark_agent_ready(
        agent_id=agent_id,
        llm_id="",
        version=version if isinstance(version, int) else None,
        tool_url=_tool_url(settings),
        tools_updated=False,
    )
    return {
        "ok": True,
        "created": True,
        "reused_from": "",
        "agent_id": agent_id,
        "agent_name": ADD_MEMBER_CUSTOM_LLM_AGENT_NAME,
        "llm_id": "",
        "version": version,
        "is_published": True,
        "pointcare_url": settings.target_url,
        "tool_url": _tool_url(settings) or None,
        "llm_websocket_url": desired_url,
        "response_engine": "custom-llm",
        "tool_auth_header_configured": bool(settings.tool_auth_token),
        "tools_updated": False,
        "agent_ready": True,
        "message": f"Created Custom LLM agent {agent_id}; saved to .env for reuse",
    }


def _publish_agent(api_key: str, agent_id: str, version: int | None) -> str:
    if version is None:
        return ""
    status_code, _parsed, err = _request(
        api_key,
        "POST",
        f"/publish-agent-version/{agent_id}",
        json_body={
            "version": version,
            "version_title": "live submit_field",
            "version_description": "PointCare Add Member live fill tools",
        },
    )
    if status_code >= 400:
        status_code, _parsed, fallback = _request(
            api_key,
            "POST",
            "/publish-agent",
            json_body={"agent_id": agent_id, "version": version},
        )
        if status_code >= 400:
            return fallback or err or "Failed to publish Retell agent version."
    return ""


def _create_agent_draft(
    api_key: str, agent_id: str, base_version: int | None
) -> tuple[int | None, str]:
    """Create a draft agent version so the linked LLM can be updated."""
    if base_version is None:
        return None, "Missing agent base_version for draft."
    status_code, parsed, err = _request(
        api_key,
        "POST",
        f"/create-agent-version/{agent_id}",
        json_body={"base_version": base_version},
    )
    if status_code >= 400 or not isinstance(parsed, dict):
        return None, err or "Failed to create Retell agent draft version."
    version = _version_of(parsed)
    if version is None:
        return None, "Draft agent response missing version."
    return version, ""


def _patch_llm(
    api_key: str,
    llm_id: str,
    settings: Settings,
    *,
    version: int | None = None,
) -> tuple[bool, str]:
    params = {"version": version} if version is not None else None
    status_code, _parsed, err = _request(
        api_key,
        "PATCH",
        f"/update-retell-llm/{llm_id}",
        json_body=_llm_payload(settings),
        params=params,
    )
    if status_code < 400:
        return True, ""
    return False, err or f"Failed to update Retell LLM ({status_code})"


def _refresh_llm_tools(
    api_key: str,
    settings: Settings,
    *,
    agent_id: str,
    llm_id: str,
    agent_version: int | None,
    is_published: bool,
) -> dict[str, Any]:
    """Push submit_field tools + prompt. Drafts a new agent version when published."""
    tool_url = _tool_url(settings)
    if not llm_id or not tool_url:
        return {
            "tools_updated": False,
            "version": agent_version,
            "error": "Missing llm_id or RETELL_WEBHOOK_URL",
        }

    ok, err = _patch_llm(api_key, llm_id, settings)
    if ok:
        return {"tools_updated": True, "version": agent_version, "draft_created": False}

    published_block = "published" in (err or "").lower()
    if not published_block and not is_published:
        logger.warning("Could not refresh pointcare member LLM tools: %s", err)
        return {
            "tools_updated": False,
            "version": agent_version,
            "error": err,
            "draft_created": False,
        }

    draft_version, draft_err = _create_agent_draft(api_key, agent_id, agent_version)
    if draft_version is None:
        logger.warning(
            "Could not create draft for published LLM update: %s (prior: %s)",
            draft_err,
            err,
        )
        return {
            "tools_updated": False,
            "version": agent_version,
            "error": draft_err or err,
            "draft_created": False,
        }

    ok2, err2 = _patch_llm(api_key, llm_id, settings)
    if not ok2:
        ok2, err2 = _patch_llm(api_key, llm_id, settings, version=draft_version)
    if not ok2:
        logger.warning(
            "Draft %s created but LLM tools still not updated: %s",
            draft_version,
            err2,
        )
        return {
            "tools_updated": False,
            "version": draft_version,
            "error": err2,
            "draft_created": True,
        }

    publish_err = _publish_agent(api_key, agent_id, draft_version)
    if publish_err:
        logger.warning(
            "LLM tools updated on draft %s but publish failed: %s",
            draft_version,
            publish_err,
        )
        return {
            "tools_updated": True,
            "version": draft_version,
            "error": publish_err,
            "draft_created": True,
            "published": False,
        }

    logger.info(
        "Refreshed pointcare member LLM tools on agent %s version %s",
        agent_id,
        draft_version,
    )
    return {
        "tools_updated": True,
        "version": draft_version,
        "draft_created": True,
        "published": True,
    }


def _create_llm(api_key: str, settings: Settings) -> tuple[str, str]:
    payload = {"llm_name": ADD_MEMBER_LLM_NAME, **_llm_payload(settings)}
    status_code, parsed, err = _request(api_key, "POST", "/create-retell-llm", json_body=payload)
    if status_code >= 400 or not isinstance(parsed, dict):
        status_code, parsed, err = _request(
            api_key, "POST", "/create-retell-llm", json_body=_llm_payload(settings)
        )
    if status_code >= 400 or not isinstance(parsed, dict):
        return "", err or "Failed to create Retell LLM."
    llm_id = str(parsed.get("llm_id") or parsed.get("id") or "").strip()
    if not llm_id:
        return "", "Retell LLM create response missing llm_id."
    return llm_id, ""


def _create_agent(api_key: str, settings: Settings, llm_id: str) -> tuple[str, int | None, str]:
    payload = {
        "agent_name": ADD_MEMBER_AGENT_NAME,
        "response_engine": {"type": "retell-llm", "llm_id": llm_id},
        **_agent_settings(settings),
    }
    status_code, parsed, err = _request(api_key, "POST", "/create-agent", json_body=payload)
    if status_code >= 400 or not isinstance(parsed, dict):
        return "", None, err or "Failed to create Retell agent."
    agent_id = _agent_id_of(parsed)
    if not agent_id:
        return "", None, "Retell agent create response missing agent_id."
    version = _version_of(parsed)
    publish_err = _publish_agent(api_key, agent_id, version)
    if publish_err:
        return "", None, publish_err
    return agent_id, version, ""


def ensure_add_member_agent(
    settings: Settings | None = None,
    *,
    create_if_missing: bool = True,
    persist: bool = True,
) -> dict[str, Any]:
    """Return existing Add Member agent, or create one once and save the id.

    When USE_CUSTOM_LLM=true, ensures a separate custom-llm agent
    ('pointcare member live') — Retell cannot convert retell-llm → custom-llm.
    """
    settings = settings or get_settings()
    invalidate_agent_readiness("ensure_started")
    api_key = (settings.retell_api_key or "").strip()
    if not api_key:
        return {
            "ok": False,
            "error": "Set RETELL_API_KEY in .env",
            "created": False,
        }

    if settings.use_custom_llm and _custom_llm_response_engine(settings):
        return _ensure_custom_llm_agent(
            api_key,
            settings,
            create_if_missing=create_if_missing,
            persist=persist,
        )

    configured = (settings.retell_agent_id or "").strip()
    agent_id = ""
    agent: dict[str, Any] = {}
    reused_from = ""

    if configured:
        status_code, parsed, err = _request(api_key, "GET", f"/get-agent/{configured}")
        if status_code < 400 and isinstance(parsed, dict) and _agent_id_of(parsed):
            agent_id = _agent_id_of(parsed)
            agent = parsed
            reused_from = "env"
        else:
            logger.warning(
                "RETELL_AGENT_ID %s not found (%s); searching by name",
                configured,
                (err or status_code),
            )

    if not agent_id:
        found_id, found = _find_agent_by_name(api_key, ADD_MEMBER_AGENT_NAME)
        if found_id:
            agent_id, agent = found_id, found
            reused_from = "name"

    if agent_id:
        llm_id = _llm_id_of(agent) or (settings.retell_llm_id or "").strip()
        agent_version = _version_of(agent)
        refresh = _refresh_llm_tools(
            api_key,
            settings,
            agent_id=agent_id,
            llm_id=llm_id,
            agent_version=agent_version,
            is_published=bool(agent.get("is_published")),
        )
        version = refresh.get("version") if isinstance(refresh.get("version"), int) else agent_version
        if persist:
            persist_env_values(
                {
                    "RETELL_AGENT_ID": agent_id,
                    "RETELL_LLM_ID": llm_id,
                    "POINTCARE_URL": settings.target_url,
                }
            )
            get_settings.cache_clear()
        tools_err = refresh.get("error")
        _mark_agent_ready(
            agent_id=agent_id,
            llm_id=llm_id,
            version=version if isinstance(version, int) else None,
            tool_url=_tool_url(settings),
            tools_updated=bool(refresh.get("tools_updated")),
        )
        return {
            "ok": True,
            "created": False,
            "reused_from": reused_from,
            "agent_id": agent_id,
            "agent_name": ADD_MEMBER_AGENT_NAME,
            "llm_id": llm_id,
            "version": version,
            "is_published": bool(refresh.get("published", agent.get("is_published"))),
            "pointcare_url": settings.target_url,
            "tool_url": _tool_url(settings) or None,
            "tool_auth_header_configured": bool(settings.tool_auth_token),
            "tools_updated": bool(refresh.get("tools_updated")),
            "draft_created": bool(refresh.get("draft_created")),
            "tools_error": tools_err,
            "agent_ready": True,
            "message": (
                f"Reusing existing Retell agent {agent_id}"
                + (" (tools refreshed)" if refresh.get("tools_updated") else " (tools NOT refreshed)")
            ),
        }

    if not create_if_missing:
        return {
            "ok": False,
            "created": False,
            "error": (
                f"No Retell agent named '{ADD_MEMBER_AGENT_NAME}'. "
                "Call POST /retell/agent/ensure with create_if_missing=true once."
            ),
        }

    llm_id, llm_err = _create_llm(api_key, settings)
    if not llm_id:
        return {"ok": False, "created": False, "error": llm_err}

    agent_id, version, agent_err = _create_agent(api_key, settings, llm_id)
    if not agent_id:
        return {"ok": False, "created": False, "error": agent_err, "llm_id": llm_id}

    if persist:
        persist_env_values(
            {
                "RETELL_AGENT_ID": agent_id,
                "RETELL_LLM_ID": llm_id,
                "POINTCARE_URL": settings.target_url,
            }
        )
        get_settings.cache_clear()

    logger.info("Created pointcare member Retell agent id=%s llm_id=%s", agent_id, llm_id)
    _mark_agent_ready(
        agent_id=agent_id,
        llm_id=llm_id,
        version=version if isinstance(version, int) else None,
        tool_url=_tool_url(settings),
        tools_updated=True,
    )
    return {
        "ok": True,
        "created": True,
        "reused_from": "",
        "agent_id": agent_id,
        "agent_name": ADD_MEMBER_AGENT_NAME,
        "llm_id": llm_id,
        "version": version,
        "is_published": True,
        "pointcare_url": settings.target_url,
        "tool_url": _tool_url(settings) or None,
        "tool_auth_header_configured": bool(settings.tool_auth_token),
        "tools_updated": True,
        "agent_ready": True,
        "message": f"Created Retell agent {agent_id}; saved to .env for reuse",
    }


def agent_status(settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    return {
        "agent_name": ADD_MEMBER_AGENT_NAME,
        "tool_auth_header_configured": bool(settings.tool_auth_token),
        "retell_agent_id": settings.retell_agent_id or None,
        "retell_llm_id": settings.retell_llm_id or None,
        "pointcare_url": settings.target_url or None,
        "webhook_url": settings.retell_webhook_url or None,
        "tool_url": _tool_url(settings) or None,
        "from_number": settings.retell_from_number or None,
        "api_key_configured": bool((settings.retell_api_key or "").strip()),
    }


def _digits(value: str) -> str:
    return re.sub(r"\D", "", value or "")


def normalize_phone(raw: str) -> str:
    value = (raw or "").strip()
    digits = _digits(value)
    if not digits:
        return ""
    if value.startswith("+"):
        return f"+{digits}"
    if digits.startswith("91") and len(digits) >= 12:
        return f"+{digits}"
    if len(digits) == 10:
        return f"+1{digits}"
    if digits.startswith("1") and len(digits) == 11:
        return f"+{digits}"
    return f"+{digits}"


def _phone_of(item: dict[str, Any]) -> str:
    return str(
        item.get("phone_number") or item.get("number") or item.get("from_number") or ""
    ).strip()


def _resolve_from_number(api_key: str, settings: Settings) -> tuple[str, str]:
    global _cached_from_number
    if settings.retell_from_number.strip():
        _cached_from_number = settings.retell_from_number.strip()
        return _cached_from_number, ""
    if _cached_from_number:
        return _cached_from_number, ""
    with timed("resolve_from_number"):
        for path in ("/v2/list-phone-numbers", "/list-phone-numbers"):
            status_code, parsed, _err = _request(api_key, "GET", path, params={"limit": 50})
            if status_code < 400:
                owned = [_phone_of(item) for item in _as_list(parsed) if _phone_of(item)]
                if owned:
                    _cached_from_number = owned[0]
                    return _cached_from_number, ""
    return "", "No Retell from-number. Set RETELL_FROM_NUMBER in .env or buy a number in Retell."


def _ensure_outbound_countries(api_key: str, from_number: str, to_phone: str) -> None:
    """Patch allowed outbound countries once per from-number for +91 destinations."""
    if not _digits(to_phone).startswith("91"):
        return
    if from_number in _countries_patched_for:
        return
    with timed("update_phone_countries"):
        encoded = quote(from_number, safe="")
        payload = {"allowed_outbound_country_list": ["US", "CA", "IN"]}
        ok = False
        for path in (f"/update-phone-number/{from_number}", f"/update-phone-number/{encoded}"):
            status_code, _parsed, _err = _request(api_key, "PATCH", path, json_body=payload)
            if status_code < 400:
                ok = True
                break
            status_code2, _p2, _e2 = _request(api_key, "POST", path, json_body=payload)
            if status_code2 < 400:
                ok = True
                break
        if ok:
            _countries_patched_for.add(from_number)
        else:
            logger.warning("Outbound country list update failed for from-number")


def _tool_urls_equal(left: str, right: str) -> bool:
    return (left or "").strip().rstrip("/").lower() == (right or "").strip().rstrip("/").lower()


def _submit_field_config_ok(tool: dict[str, Any], settings: Settings) -> tuple[bool, str]:
    if not isinstance(tool, dict) or tool.get("name") != "submit_field":
        return False, "submit_field tool missing"
    expected_url = _tool_url(settings)
    if not expected_url:
        return False, "RETELL_WEBHOOK_URL is not configured"
    if not _tool_urls_equal(str(tool.get("url") or ""), expected_url):
        return False, "submit_field URL does not match RETELL_WEBHOOK_URL/tool"
    token = settings.tool_auth_token
    if token:
        headers = tool.get("headers") if isinstance(tool.get("headers"), dict) else {}
        got = str(headers.get("X-Pointcare-Tool-Token") or "").strip()
        if got != token:
            return False, "submit_field missing X-Pointcare-Tool-Token header"
    return True, ""


def _get_llm_tools(
    api_key: str,
    llm_id: str,
    *,
    version: int | None = None,
) -> tuple[list[dict[str, Any]], str]:
    params = {"version": version} if version is not None else None
    status_code, parsed, err = _request(
        api_key, "GET", f"/get-retell-llm/{llm_id}", params=params
    )
    if status_code >= 400 or not isinstance(parsed, dict):
        return [], err or f"Failed to fetch Retell LLM ({status_code})"
    tools = parsed.get("general_tools") or parsed.get("tools") or []
    if not isinstance(tools, list):
        return [], "Retell LLM response missing tools list"
    return [t for t in tools if isinstance(t, dict)], ""


def verify_submit_field_tool_config(
    settings: Settings | None = None,
    *,
    refresh_if_needed: bool = True,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Ensure active agent can live-fill.

    Custom LLM agents fill in-process over the WebSocket — no Retell HTTP tool
    verify is required. Retell-llm agents still require submit_field tool config.
    """
    settings = settings or get_settings()
    if settings.use_custom_llm and _custom_llm_response_engine(settings):
        cached = get_agent_readiness()
        if cached and cached.get("ok") and cached.get("agent_id"):
            return dict(cached)
        # Soft-ok for dial path: ensure will establish the custom agent.
        return {
            "ok": True,
            "verified": True,
            "custom_llm": True,
            "agent_id": (settings.retell_agent_id or "").strip() or None,
            "requires_ensure": not bool((settings.retell_agent_id or "").strip()),
            "llm_websocket_url": retell_llm_websocket_url(settings),
        }

    return _verify_retell_llm_submit_field_tool(
        settings,
        refresh_if_needed=refresh_if_needed,
        force_refresh=force_refresh,
    )


def _verify_retell_llm_submit_field_tool(
    settings: Settings,
    *,
    refresh_if_needed: bool = True,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Ensure active retell-llm agent version has submit_field with correct URL + auth.

    After a successful ensure/verify in this process, returns the cached readiness
    without repeating GET/PATCH/draft/publish — unless force_refresh=True.
    """
    settings = settings or get_settings()
    if not settings.tool_auth_token:
        return {
            "ok": False,
            "error": "POINTCARE_TOOL_TOKEN is not configured.",
            "status_code": 503,
        }
    expected_url = _tool_url(settings)
    if not expected_url:
        return {
            "ok": False,
            "error": "RETELL_WEBHOOK_URL is not configured.",
            "status_code": 503,
        }

    cached = get_agent_readiness()
    if (
        not force_refresh
        and cached
        and cached.get("ok")
        and cached.get("agent_id")
        and _tool_urls_equal(str(cached.get("tool_url") or ""), expected_url)
    ):
        logger.info(
            "perf stage=agent_verify_cache_hit agent_id=%s",
            str(cached.get("agent_id") or "")[:12],
        )
        return {
            **cached,
            "refreshed": False,
            "from_cache": True,
        }

    # No process readiness yet — require explicit ensure (or force refresh path).
    if not force_refresh and not cached:
        return {
            "ok": False,
            "error": (
                "Retell agent readiness not established. "
                "POST /retell/agent/ensure once after restart before placing calls."
            ),
            "status_code": 503,
            "requires_ensure": True,
        }

    ensured = ensure_add_member_agent(
        settings,
        create_if_missing=True,
        persist=True,
    )
    if not ensured.get("ok"):
        return {
            "ok": False,
            "error": ensured.get("error") or "Failed to resolve Retell agent.",
            "status_code": 502,
            "tools_updated": bool(ensured.get("tools_updated")),
            "tools_error": ensured.get("tools_error"),
        }

    api_key = (settings.retell_api_key or "").strip()
    llm_id = str(ensured.get("llm_id") or settings.retell_llm_id or "").strip()
    version = ensured.get("version") if isinstance(ensured.get("version"), int) else None
    agent_id = str(ensured.get("agent_id") or "").strip()

    tools, fetch_err = _get_llm_tools(api_key, llm_id, version=version)
    submit = next((t for t in tools if t.get("name") == "submit_field"), None)
    ok, why = _submit_field_config_ok(submit or {}, settings)
    if ok:
        return _mark_agent_ready(
            agent_id=agent_id,
            llm_id=llm_id,
            version=version if isinstance(version, int) else None,
            tool_url=expected_url,
            tools_updated=bool(ensured.get("tools_updated")),
        ) | {"refreshed": False, "from_cache": False}

    if not refresh_if_needed:
        invalidate_agent_readiness("verify_failed")
        return {
            "ok": False,
            "error": why or "submit_field configuration unverified",
            "status_code": 503,
            "agent_id": agent_id,
            "version": version,
            "tools_updated": bool(ensured.get("tools_updated")),
            "tools_error": ensured.get("tools_error"),
        }

    # Force another ensure/refresh cycle, then re-read tools.
    refresh = _refresh_llm_tools(
        api_key,
        settings,
        agent_id=agent_id,
        llm_id=llm_id,
        agent_version=version,
        is_published=bool(ensured.get("is_published", True)),
    )
    if not refresh.get("tools_updated"):
        invalidate_agent_readiness("refresh_failed")
        return {
            "ok": False,
            "error": refresh.get("error") or why or "Failed to update submit_field tools",
            "status_code": 503,
            "tools_updated": False,
            "tools_error": refresh.get("error"),
            "agent_id": agent_id,
            "version": refresh.get("version") or version,
        }

    version2 = refresh.get("version") if isinstance(refresh.get("version"), int) else version
    tools2, fetch_err2 = _get_llm_tools(api_key, llm_id, version=version2)
    submit2 = next((t for t in tools2 if t.get("name") == "submit_field"), None)
    ok2, why2 = _submit_field_config_ok(submit2 or {}, settings)
    if not ok2:
        invalidate_agent_readiness("post_refresh_unverified")
        return {
            "ok": False,
            "error": why2 or fetch_err2 or "submit_field still unverified after refresh",
            "status_code": 503,
            "tools_updated": True,
            "agent_id": agent_id,
            "version": version2,
        }

    return _mark_agent_ready(
        agent_id=agent_id,
        llm_id=llm_id,
        version=version2 if isinstance(version2, int) else None,
        tool_url=expected_url,
        tools_updated=True,
    ) | {"refreshed": True, "from_cache": False}


def place_outbound_call(
    *,
    phone_number: str,
    name: str = "",
    agent_id: str = "",
    settings: Settings | None = None,
    skip_tool_verify: bool = False,
    agent_version: int | None = None,
) -> dict[str, Any]:
    """Place an outbound Retell call using the pointcare member agent.

    Does not run ensure/publish when skip_tool_verify=True and readiness is
    already established (or agent_id/version provided by caller).
    """
    t0 = time.perf_counter()
    settings = settings or get_settings()
    api_key = (settings.retell_api_key or "").strip()
    if not api_key:
        return {"ok": False, "error": "RETELL_API_KEY is not set in .env", "status_code": 503}

    phone = normalize_phone(phone_number)
    if not phone or len(_digits(phone)) < 10:
        return {"ok": False, "error": "Invalid phone_number.", "status_code": 400}

    with timed("outbound_resolve_from_number"):
        from_number, from_err = _resolve_from_number(api_key, settings)
    if not from_number:
        return {"ok": False, "error": from_err, "status_code": 503}

    _ensure_outbound_countries(api_key, from_number, phone)

    verified: dict[str, Any]
    if skip_tool_verify and agent_id:
        verified = {
            "ok": True,
            "agent_id": agent_id,
            "version": agent_version,
        }
    else:
        cached = get_agent_readiness()
        if cached and cached.get("ok") and cached.get("agent_id"):
            verified = cached
        else:
            # Do not auto-ensure on every dial — require explicit ensure after restart.
            verified = verify_submit_field_tool_config(
                settings, refresh_if_needed=False, force_refresh=False
            )
            if not verified.get("ok"):
                return {
                    "ok": False,
                    "error": verified.get("error") or "Retell submit_field tool not verified.",
                    "status_code": int(verified.get("status_code") or 503),
                    "tools_error": verified.get("tools_error"),
                    "requires_ensure": bool(verified.get("requires_ensure")),
                }

    resolved_agent = (
        agent_id or verified.get("agent_id") or settings.retell_agent_id or ""
    ).strip()
    if not resolved_agent:
        return {"ok": False, "error": "No RETELL_AGENT_ID available.", "status_code": 502}

    who = (name or "").strip() or "there"
    webhook = (settings.retell_webhook_url or "").strip().rstrip("/")
    body: dict[str, Any] = {
        "from_number": from_number,
        "to_number": phone,
        "override_agent_id": resolved_agent,
        "retell_llm_dynamic_variables": {
            "name": who,
            "first_name": who,
            "phone": phone,
            "pointcare_url": settings.target_url,
            "form_name": "New Health System Member",
        },
        "metadata": {
            "source": "pointcare_add_member",
            "flow": "add_member",
            "pointcare_url": settings.target_url,
        },
    }
    ensured_version = (
        agent_version
        if isinstance(agent_version, int)
        else verified.get("version")
    )
    if isinstance(ensured_version, int):
        body["override_agent_version"] = ensured_version
    if webhook:
        body["webhook_url"] = webhook
        body["webhook_events"] = [
            "call_started",
            "transcript_updated",
            "call_ended",
            "call_analyzed",
        ]

    with timed("outbound_create_phone_call"):
        status_code, parsed, err = _request(
            api_key, "POST", "/v2/create-phone-call", json_body=body
        )
    if status_code >= 400 or not isinstance(parsed, dict):
        return {
            "ok": False,
            "error": err or "Failed to place Retell call.",
            "status_code": status_code or 502,
        }

    call_id = str(parsed.get("call_id") or parsed.get("id") or "").strip()
    if not call_id:
        return {"ok": False, "error": "Retell response missing call_id.", "status_code": 502}

    logger.info(
        "Outbound Add Member call placed call_id=%s to=%s total_ms=%.1f",
        call_id,
        phone[-4:],
        (time.perf_counter() - t0) * 1000.0,
    )
    return {
        "ok": True,
        "call_id": call_id,
        "status": parsed.get("call_status") or parsed.get("status") or "registered",
        "from_number": from_number,
        "to_number": phone,
        "agent_id": resolved_agent,
        "agent_name": ADD_MEMBER_AGENT_NAME,
        "pointcare_url": settings.target_url,
        "webhook_url": webhook or None,
        "tool_url": _tool_url(settings) or None,
        "agent_version": ensured_version if isinstance(ensured_version, int) else None,
        "message": (
            "Call placed with pointcare member agent. "
            "Answer the phone to collect Add Member fields."
        ),
    }
