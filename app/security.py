"""API token and Retell webhook signature verification."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import time
from typing import Any

from fastapi import Header, HTTPException, Request

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_SIG_RE = re.compile(r"v=(\d+),d=([0-9a-fA-F]+)")


def _const_eq(a: str, b: str) -> bool:
    try:
        return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
    except Exception:
        return False


def require_api_token(
    x_pointcare_token: str | None = Header(default=None, alias="X-Pointcare-Token"),
) -> None:
    """Fail closed when POINTCARE_API_TOKEN is unset or does not match."""
    # Do not put Settings in the signature — FastAPI would treat it as a JSON body field.
    settings = get_settings()
    expected = (settings.pointcare_api_token or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="POINTCARE_API_TOKEN is not configured.",
        )
    provided = (x_pointcare_token or "").strip()
    if not provided or not _const_eq(provided, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def verify_retell_signature(raw_body: bytes | str, api_key: str, signature: str) -> bool:
    """Verify X-Retell-Signature using Retell's documented HMAC-SHA256 scheme.

    Header format: v={unix_ms},d={hex_digest}
    Digest: HMAC-SHA256(raw_body + timestamp, api_key)
    Timestamp must be within 5 minutes.
    """
    key = (api_key or "").strip()
    sig = (signature or "").strip()
    if not key or not sig:
        return False
    match = _SIG_RE.fullmatch(sig.replace(" ", ""))
    if not match:
        # Some SDKs pass the raw digest; reject unknown formats rather than invent.
        return False
    ts_ms = int(match.group(1))
    digest = match.group(2).lower()
    now_ms = int(time.time() * 1000)
    if abs(now_ms - ts_ms) > 5 * 60 * 1000:
        return False
    body = raw_body if isinstance(raw_body, str) else raw_body.decode("utf-8")
    payload = f"{body}{ts_ms}"
    expected = hmac.new(
        key.encode("utf-8"),
        payload.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, digest)


def _parse_json_body(raw: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    import json

    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    if not isinstance(parsed, dict):
        return {}
    return parsed


async def read_raw_and_verify_retell(request: Request, settings: Settings | None = None) -> dict[str, Any]:
    """Lifecycle webhook only: verify X-Retell-Signature, return parsed JSON."""
    settings = settings or get_settings()
    raw = await request.body()
    signature = request.headers.get("x-retell-signature") or request.headers.get(
        "X-Retell-Signature"
    ) or ""
    api_key = (settings.retell_api_key or "").strip()
    if not api_key:
        raise HTTPException(status_code=503, detail="RETELL_API_KEY is not configured.")
    if not signature or not verify_retell_signature(raw, api_key, signature):
        logger.warning("Rejected Retell lifecycle webhook: missing/invalid signature")
        raise HTTPException(status_code=401, detail="Invalid Retell signature")
    return _parse_json_body(raw)


async def read_tool_request(request: Request, settings: Settings | None = None) -> dict[str, Any]:
    """Custom-function endpoint: verify X-Pointcare-Tool-Token (not Retell signature)."""
    settings = settings or get_settings()
    expected = settings.tool_auth_token
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="POINTCARE_TOOL_TOKEN is not configured.",
        )
    provided = (
        request.headers.get("x-pointcare-tool-token")
        or request.headers.get("X-Pointcare-Tool-Token")
        or ""
    ).strip()
    if not provided:
        logger.warning("Retell tool auth failed: missing X-Pointcare-Tool-Token")
        raise HTTPException(status_code=401, detail="Unauthorized")
    if not _const_eq(provided, expected):
        logger.warning("Retell tool auth failed: invalid tool token")
        raise HTTPException(status_code=401, detail="Unauthorized")
    raw = await request.body()
    return _parse_json_body(raw)


def extract_call_id(body: dict[str, Any]) -> str:
    """Extract Retell call_id from lifecycle or custom-tool payloads."""
    call = body.get("call") if isinstance(body.get("call"), dict) else None
    if call:
        cid = str(call.get("call_id") or call.get("id") or "").strip()
        if cid:
            return cid
    return str(body.get("call_id") or "").strip()
