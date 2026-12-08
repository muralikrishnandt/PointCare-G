"""Retell Custom LLM WebSocket — in-process Add Member conversation.

Protocol: https://docs.retellai.com/api-references/llm-websocket
Retell connects to: {llm_websocket_url}/{call_id}
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import WebSocket, WebSocketDisconnect

from app.call_turn import (
    begin_speech,
    classify_dedupe,
    get_controller,
    mark_turn_handled,
    process_user_turn,
)
from app.perf import elapsed_ms, now

logger = logging.getLogger(__name__)

_active_ws: dict[str, WebSocket] = {}


def _send(ws: WebSocket, payload: dict[str, Any]) -> Any:
    return ws.send_text(json.dumps(payload))


async def handle_retell_llm_websocket(websocket: WebSocket, call_id: str) -> None:
    cid = (call_id or "").strip()
    if not cid:
        await websocket.close(code=1008)
        return

    await websocket.accept()
    _active_ws[cid] = websocket
    logger.info("custom_llm socket_connected call_id=%s", cid[:12])
    latest_response_id = 0

    try:
        await _send(
            websocket,
            {
                "response_type": "config",
                "config": {
                    "auto_reconnect": True,
                    "call_details": True,
                    "transcript_with_tool_calls": True,
                },
            },
        )
        greeting = begin_speech(cid)
        await _send(
            websocket,
            {
                "response_type": "response",
                "response_id": 0,
                "content": greeting,
                "content_complete": True,
                "no_interruption_allowed": False,
            },
        )

        while True:
            raw = await websocket.receive_text()
            try:
                request = json.loads(raw)
            except Exception:
                logger.warning("custom_llm non-JSON call_id=%s", cid[:12])
                continue
            if not isinstance(request, dict):
                continue

            interaction = str(request.get("interaction_type") or "").strip()

            if interaction == "ping_pong":
                await _send(
                    websocket,
                    {
                        "response_type": "ping_pong",
                        "timestamp": request.get("timestamp"),
                    },
                )
                continue

            if interaction in ("call_details", "update_only"):
                continue

            if interaction not in ("response_required", "reminder_required"):
                continue

            response_id = int(request.get("response_id") or 0)
            latest_response_id = response_id
            ctrl = get_controller(cid)
            transcript = request.get("transcript") or request.get("transcript_object")
            if not isinstance(transcript, list):
                transcript = request.get("transcript_with_tool_calls")
            if not isinstance(transcript, list):
                transcript = []

            dedupe, utterance, user_index = classify_dedupe(
                ctrl, transcript, response_id=response_id
            )
            if dedupe in ("duplicate_response_id", "stale_tip"):
                mark_turn_handled(
                    ctrl,
                    response_id=response_id,
                    utterance=utterance,
                    user_index=user_index,
                )
                speech = ctrl.last_speech or "Still there?"
                await _send(
                    websocket,
                    {
                        "response_type": "response",
                        "response_id": response_id,
                        "content": speech,
                        "content_complete": True,
                        "no_interruption_allowed": False,
                    },
                )
                continue

            if interaction == "reminder_required" and not utterance:
                mark_turn_handled(
                    ctrl,
                    response_id=response_id,
                    utterance="",
                    user_index=user_index,
                )
                speech = ctrl.last_speech or "Still there?"
                await _send(
                    websocket,
                    {
                        "response_type": "response",
                        "response_id": response_id,
                        "content": speech,
                        "content_complete": True,
                        "no_interruption_allowed": False,
                    },
                )
                continue

            mark_turn_handled(
                ctrl,
                response_id=response_id,
                utterance=utterance,
                user_index=user_index,
            )
            t0 = now()
            my_id = response_id
            result = await process_user_turn(
                cid,
                utterance,
                response_id=response_id,
                dedupe=dedupe,
            )
            if my_id != latest_response_id:
                logger.info(
                    "custom_llm discard_stale call_id=%s response_id=%s latest=%s",
                    cid[:12],
                    my_id,
                    latest_response_id,
                )
                continue

            payload: dict[str, Any] = {
                "response_type": "response",
                "response_id": response_id,
                "content": result.speech,
                "content_complete": True,
                "no_interruption_allowed": False,
            }
            if result.end_call:
                payload["end_call"] = True
            await _send(websocket, payload)
            logger.info(
                "custom_llm replied call_id=%s response_id=%s field=%s ok=%s "
                "end=%s turn_ms=%.1f speech=%r",
                cid[:12],
                response_id,
                result.field_id or "-",
                result.ok,
                result.end_call,
                elapsed_ms(t0),
                (result.speech or "")[:80],
            )
    except WebSocketDisconnect:
        logger.info("custom_llm socket_disconnected call_id=%s", cid[:12])
    except Exception:
        logger.exception("custom_llm socket_error call_id=%s", cid[:12])
    finally:
        if _active_ws.get(cid) is websocket:
            _active_ws.pop(cid, None)
