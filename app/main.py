import asyncio
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.openapi.docs import get_redoc_html, get_swagger_ui_html
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# Auth dependency used as a plain Depends(...) default so JSON bodies stay flat
# (not nested under a parameter name like {"payload": {...}}).

from app import __version__
from app.browser import browser_status
from app.call_turn import clear_controller
from app.config import FORM_SPEC_PDF, Settings, get_settings, retell_llm_websocket_url
from app.fill import reject_prohibited_payload, run_fill_member, run_submit_field
from app.form_options import catalogs
from app.live_session import (
    bind_session_call_id,
    end_call_session,
    get_live_session,
    prepare_call_browser,
    session_status,
)
from app.llm_ws import handle_retell_llm_websocket
from app.models import FillMemberIn, FillMemberOut, HealthOut
from app.perf import elapsed_ms, now, timed
from app.retell_agent import (
    agent_status,
    ensure_add_member_agent,
    get_agent_readiness,
    invalidate_agent_readiness,
    place_outbound_call,
    verify_submit_field_tool_config,
)
from app.security import (
    extract_call_id,
    read_raw_and_verify_retell,
    read_tool_request,
    require_api_token,
)

logger = logging.getLogger(__name__)

settings = get_settings()
_FRONTEND_DIR = Path(__file__).resolve().parent / "frontend"


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    # Uvicorn --reload child processes do not run run.py __main__; configure here.
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s:     %(name)s: %(message)s",
        force=True,
    )
    yield


# Disable default open docs; expose behind token when configured.
app = FastAPI(
    title=settings.app_name,
    version=__version__,
    description=(
        "PointCare New Health System Member (Add Member) fill service. "
        "Retell agent + Playwright automation. "
        "In-memory live session requires a single process (not multi-worker)."
    ),
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
    lifespan=_lifespan,
)

if _FRONTEND_DIR.is_dir():
    app.mount(
        "/static",
        StaticFiles(directory=str(_FRONTEND_DIR)),
        name="frontend_static",
    )

# GET routes (no body): use Auth dependency.
# POST routes with a JSON body: put the Pydantic model first, then
# `_auth: None = Depends(require_api_token)` so the body stays flat
# ({"phone_number":...} not {"payload":{"phone_number":...}}).
Auth = Annotated[None, Depends(require_api_token)]


class EnsureAgentIn(BaseModel):
    create_if_missing: bool = True
    persist: bool = True


class EnsureAgentOut(BaseModel):
    ok: bool
    created: bool = False
    agent_id: str | None = None
    agent_name: str | None = None
    llm_id: str | None = None
    message: str | None = None
    error: str | None = None
    reused_from: str | None = None
    pointcare_url: str | None = None
    tool_url: str | None = None
    version: int | None = None
    is_published: bool | None = None
    tools_updated: bool | None = None
    draft_created: bool | None = None
    tools_error: str | None = None


class OutboundCallIn(BaseModel):
    phone_number: str
    name: str = ""
    agent_id: str = ""


class OutboundCallOut(BaseModel):
    ok: bool
    call_id: str | None = None
    status: str | None = None
    from_number: str | None = None
    to_number: str | None = None
    agent_id: str | None = None
    agent_name: str | None = None
    pointcare_url: str | None = None
    webhook_url: str | None = None
    tool_url: str | None = None
    message: str | None = None
    error: str | None = None
    browser: dict | None = None


@app.get("/health", response_model=HealthOut)
async def health() -> HealthOut:
    return HealthOut(
        status="ok",
        app=settings.app_name,
        version=__version__,
        form_spec_pdf=FORM_SPEC_PDF.exists(),
    )


@app.websocket("/llm-websocket/{call_id}")
async def retell_llm_websocket(websocket: WebSocket, call_id: str) -> None:
    """Retell Custom LLM — transcript in, local submit_field, speech out."""
    await handle_retell_llm_websocket(websocket, call_id)


@app.get("/docs", include_in_schema=False)
async def docs(_: Auth) -> HTMLResponse:
    return get_swagger_ui_html(openapi_url="/openapi.json", title=f"{settings.app_name} docs")


@app.get("/redoc", include_in_schema=False)
async def redoc(_: Auth) -> HTMLResponse:
    return get_redoc_html(openapi_url="/openapi.json", title=f"{settings.app_name} redoc")


@app.get("/openapi.json", include_in_schema=False)
async def openapi(_: Auth) -> dict:
    return app.openapi()


@app.get("/form/options")
async def form_options(_: Auth) -> dict:
    return catalogs()


@app.get("/browser/status")
async def get_browser_status(_: Auth) -> dict:
    status = browser_status()
    status["target_url"] = settings.target_url or None
    status["configured"] = bool(settings.target_url)
    return status


@app.get("/retell/agent")
async def get_retell_agent(_: Auth) -> dict:
    s = get_settings()
    status = agent_status(s)
    status["use_custom_llm"] = bool(s.use_custom_llm)
    status["llm_websocket_url"] = retell_llm_websocket_url(s) or None
    return status


@app.post(
    "/retell/agent/ensure",
    response_model=EnsureAgentOut,
    dependencies=[Depends(require_api_token)],
)
async def ensure_retell_agent(payload: EnsureAgentIn = EnsureAgentIn()) -> EnsureAgentOut:
    # Explicit config path: invalidate then ensure/publish (off event loop).
    invalidate_agent_readiness("ensure_endpoint")
    result = await asyncio.to_thread(
        ensure_add_member_agent,
        get_settings(),
        create_if_missing=payload.create_if_missing,
        persist=payload.persist,
    )
    if not result.get("ok"):
        raise HTTPException(status_code=502, detail={"error": "ensure_failed"})
    return EnsureAgentOut(**{k: result.get(k) for k in EnsureAgentOut.model_fields})


async def _prepare_browser_after_dial(call_id: str, settings: Settings) -> None:
    """Open/prime Add Member in the background after the phone call is placed."""
    cid = (call_id or "").strip()
    if not cid:
        return
    try:
        with timed("outbound_chrome_prepare_bg", call=cid[:8]):
            browser = await prepare_call_browser(
                call_id=cid,
                settings=settings,
                allow_pending=False,
            )
        if browser.get("ok") and browser.get("first_name_ready"):
            logger.info(
                "Outbound background browser ready call_id=%s first_name_ready=1",
                cid[:12],
            )
        else:
            logger.warning(
                "Outbound background browser not ready call_id=%s status=%s error=%s",
                cid[:12],
                browser.get("status") or "-",
                str(browser.get("error") or "")[:160],
            )
    except Exception:  # noqa: BLE001
        logger.exception(
            "Outbound background browser prepare failed call_id=%s",
            cid[:12],
        )


@app.post(
    "/calls/outbound",
    response_model=OutboundCallOut,
    dependencies=[Depends(require_api_token)],
)
async def calls_outbound(
    payload: OutboundCallIn,
    background_tasks: BackgroundTasks,
) -> OutboundCallOut:
    """Place the Retell call immediately, then prepare Chrome in the background.

    Matches the fast liveformfiller pattern: dial first — do not wait for
    First Name readiness before create-phone-call. Agent ensure/publish is
    NOT repeated when process readiness is cached.
    """
    t0 = time.perf_counter()
    settings = get_settings()
    live = get_live_session()
    if (
        live.call_id
        and live.call_id != "__pending__"
        and live.status in ("ready", "preparing")
        and live.page is not None
    ):
        try:
            if not live.page.is_closed():
                raise HTTPException(
                    status_code=409,
                    detail="Another live call session is active. End it before placing a new call.",
                )
        except HTTPException:
            raise
        except Exception:
            pass

    with timed("outbound_agent_ready_check"):
        tools = get_agent_readiness()
        if not (tools and tools.get("ok")):
            # First dial after restart: establish readiness once, then cache.
            # Later dials skip ensure/publish and reuse the process cache.
            logger.info("Outbound: agent readiness missing — ensuring once")
            ensured = await asyncio.to_thread(
                ensure_add_member_agent,
                settings,
                create_if_missing=True,
                persist=True,
            )
            if ensured.get("ok"):
                tools = get_agent_readiness() or {
                    "ok": True,
                    "agent_id": ensured.get("agent_id"),
                    "version": ensured.get("version"),
                    "llm_id": ensured.get("llm_id"),
                    "tool_url": ensured.get("tool_url"),
                    "verified": True,
                }
            else:
                tools = {
                    "ok": False,
                    "error": ensured.get("error") or "Failed to ensure Retell agent",
                    "status_code": 502,
                }
    if not tools.get("ok"):
        logger.warning(
            "Outbound blocked: submit_field tool unverified error=%s",
            str(tools.get("error") or "")[:160],
        )
        raise HTTPException(
            status_code=int(tools.get("status_code") or 503),
            detail={
                "error": "retell_tools_unverified",
                "message": tools.get("error") or "submit_field tool not verified",
            },
        )

    # Dial immediately — do not block on Chrome / First Name readiness.
    with timed("outbound_place_call"):
        result = await asyncio.to_thread(
            place_outbound_call,
            phone_number=payload.phone_number,
            name=payload.name,
            agent_id=str(payload.agent_id or tools.get("agent_id") or ""),
            settings=settings,
            skip_tool_verify=True,
            agent_version=tools.get("version")
            if isinstance(tools.get("version"), int)
            else None,
        )
    if not result.get("ok"):
        raise HTTPException(
            status_code=int(result.get("status_code") or 502),
            detail=result.get("error") or "Failed to place call.",
        )

    call_id = str(result.get("call_id") or "")
    background_tasks.add_task(_prepare_browser_after_dial, call_id, settings)
    result["browser"] = {
        "ok": True,
        "deferred": True,
        "status": "preparing",
        "call_id": call_id,
        "first_name_ready": False,
        "note": (
            "Call placed immediately. Add Member Chrome prepares in the background "
            "and is usually ready before the first answer."
        ),
    }
    result["message"] = (
        "Call placed immediately. Form prepares in the background for live submit_field."
    )
    logger.info(
        "Outbound dial-first call_id=%s tools_verified=1 browser=deferred total_ms=%.1f",
        call_id[:12],
        (time.perf_counter() - t0) * 1000.0,
    )
    return OutboundCallOut(**{k: result.get(k) for k in OutboundCallOut.model_fields})


@app.get("/calls/live")
async def calls_live(_: Auth) -> dict:
    return session_status()


@app.get("/form/spec.pdf")
async def form_spec_pdf(_: Auth) -> FileResponse:
    if not FORM_SPEC_PDF.exists():
        raise HTTPException(status_code=404, detail="Form spec PDF not found")
    return FileResponse(
        path=FORM_SPEC_PDF,
        media_type="application/pdf",
        filename=FORM_SPEC_PDF.name,
    )


def validate_payload(payload: FillMemberIn) -> list[str]:
    cats = catalogs()
    errors: list[str] = []
    errors.extend(reject_prohibited_payload(payload))

    def _check(value: str | None, allowed: list[str], label: str) -> None:
        if value is None or value == "":
            return
        if value not in allowed:
            errors.append(f"{label} not in catalog")

    _check(payload.household_role, cats["household_roles"], "household_role")
    _check(payload.sex, cats["sex"], "sex")
    _check(payload.preferred_contact_method, cats["contact_methods"], "preferred_contact_method")
    _check(payload.is_address_available, cats["address_available"], "is_address_available")
    _check(payload.state, cats["states"], "state")
    _check(payload.preferred_language, cats["languages"], "preferred_language")
    _check(payload.patient_primary_facility, cats["facilities"], "patient_primary_facility")
    _check(payload.patient_type, cats["patient_types"], "patient_type")
    _check(payload.referred_by, cats["referred_by"], "referred_by")
    for eth in payload.ethnicity:
        if eth not in cats["ethnicities"]:
            errors.append("ethnicity not in catalog")

    if payload.deceased and not payload.deceased_date:
        errors.append("deceased_date required when deceased=true")

    return errors


class SubmitFieldIn(BaseModel):
    field_id: str
    value: str = ""
    call_id: str


@app.post("/fill/field", dependencies=[Depends(require_api_token)])
async def fill_field(payload: SubmitFieldIn) -> dict:
    return await run_submit_field(
        payload.field_id,
        payload.value,
        get_settings(),
        call_id=payload.call_id,
    )


@app.post(
    "/fill/member",
    response_model=FillMemberOut,
    dependencies=[Depends(require_api_token)],
)
async def fill_member(payload: FillMemberIn) -> FillMemberOut:
    errors = validate_payload(payload)
    if errors:
        raise HTTPException(status_code=422, detail={"validation_errors": errors})

    if payload.dry_run:
        return FillMemberOut(
            status="validated",
            dry_run=True,
            message="Payload matches catalogs. Playwright fill not run (dry_run=true).",
            member=None,
        )

    result = await run_fill_member(
        payload,
        get_settings(),
        use_live_session=True,
        call_id=(payload.call_id or ""),
    )
    if result.status == "error":
        raise HTTPException(
            status_code=502,
            detail={
                "message": result.message,
                "steps": [s.model_dump() for s in result.steps],
                "url": result.url,
            },
        )
    return result


def _tool_name(body: dict[str, Any]) -> str:
    for key in ("name", "tool_name", "function_name"):
        raw = body.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    tool = body.get("tool")
    if isinstance(tool, dict):
        nested = tool.get("name") or tool.get("tool_name")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return ""


def _tool_args(body: dict[str, Any]) -> dict[str, Any]:
    for key in ("args", "arguments", "parameters", "tool_call_arguments"):
        inner = body.get(key)
        if isinstance(inner, dict):
            return inner
    skip = {
        "name",
        "tool_name",
        "function_name",
        "tool",
        "call",
        "event",
        "agent_id",
        "chat_id",
    }
    return {k: v for k, v in body.items() if k not in skip and not str(k).startswith("_")}


@app.post("/webhooks/retell")
async def retell_events_webhook(request: Request) -> dict[str, Any]:
    """Retell lifecycle events — signature required; call_ended cleans matching session."""
    body = await read_raw_and_verify_retell(request, get_settings())
    event = str(body.get("event") or body.get("name") or "").strip().lower()
    call_id = extract_call_id(body)

    if event in ("call_started", "call.started"):
        if not call_id:
            return {"ok": False, "event": event, "error": "missing_call_id"}
        # Dial-first outbound may already be preparing/ready for this call_id.
        bind = await bind_session_call_id(call_id)
        if bind.get("ok"):
            logger.info("call_started bound existing ready session call_id=%s", call_id[:12])
            return {
                "ok": True,
                "event": event,
                "call_id": call_id,
                "browser": bind,
                "bound_existing": True,
            }
        # Safety net if background prepare has not finished (or failed).
        browser = await prepare_call_browser(call_id=call_id, settings=get_settings())
        return {"ok": bool(browser.get("ok")), "event": event, "call_id": call_id, "browser": browser}

    if event in ("call_ended", "call.ended"):
        if call_id:
            clear_controller(call_id)
        cleanup = await end_call_session(call_id)
        return {"ok": True, "event": event, "call_id": call_id or None, "cleanup": cleanup}

    return {"ok": True, "event": event or "ignored", "call_id": call_id or None}


@app.post("/webhooks/retell/tool")
async def retell_tool_webhook(request: Request) -> dict[str, Any]:
    """Retell custom tools — X-Pointcare-Tool-Token auth; ownership via call.call_id."""
    t_webhook = now()
    logger.info(
        "webhook_received path=/webhooks/retell/tool t0=1"
    )
    body = await read_tool_request(request, get_settings())
    logger.info(
        "Retell tool auth succeeded auth_ms=%.1f",
        elapsed_ms(t_webhook),
    )
    name = _tool_name(body).lower()
    args = _tool_args(body)
    call_id = extract_call_id(body)
    logger.info(
        "Retell tool identified name=%s call_id=%s arg_keys=%s",
        name or "-",
        (call_id or "")[:8] or "-",
        list(args.keys())[:12],
    )

    if not call_id:
        logger.warning("Retell tool rejected: missing call_id")
        return {
            "ok": False,
            "spoken": "I could not verify which call this belongs to.",
        }

    if not name:
        if "field_id" in args:
            name = "submit_field"
        elif "first_name" in args and "last_name" in args:
            name = "fill_member"

    if name == "submit_field":
        field_id = str(args.get("field_id") or "").strip()
        value = args.get("value")
        if value is None:
            value = ""
        elif not isinstance(value, str):
            value = str(value)
        confirmed = args.get("confirmed")
        logger.info(
            "submit_field starting field_id=%s call_id=%s confirmed=%s "
            "since_webhook_ms=%.1f",
            field_id or "-",
            call_id[:8],
            confirmed if confirmed is not None else "-",
            elapsed_ms(t_webhook),
        )
        result = await run_submit_field(
            field_id,
            value,
            get_settings(),
            call_id=call_id,
            confirmed=confirmed,
        )
        logger.info(
            "tool_response_sent field_id=%s ok=%s error=%s total_ms=%.1f",
            field_id or "-",
            result.get("ok"),
            (result.get("error") or "-"),
            elapsed_ms(t_webhook),
        )
        # Surface Last Name / fill failures clearly in the process console.
        if not result.get("ok"):
            logger.warning(
                "submit_field FAILED field_id=%s stage=%s",
                field_id or "-",
                result.get("error") or "unknown",
            )
        return result

    if name and name != "fill_member":
        return {"ok": False, "spoken": f"Unsupported tool {name}."}

    if not args:
        return {
            "ok": False,
            "spoken": "I could not read the member details from the tool call.",
        }

    args.setdefault("dry_run", False)
    args.setdefault("save", bool(args.get("save", False)))
    args["call_id"] = call_id
    try:
        payload = FillMemberIn.model_validate(args)
    except Exception:
        return {
            "ok": False,
            "spoken": "Those member details look incomplete. Please confirm first name, last name, and date of birth.",
        }

    errors = validate_payload(payload)
    if errors:
        return {
            "ok": False,
            "spoken": "Some values are not valid PointCare options.",
        }

    result = await run_fill_member(
        payload, get_settings(), use_live_session=True, call_id=call_id
    )
    if result.status == "error":
        return {
            "ok": False,
            "spoken": "I could not finish filling the Add Member form.",
            "status": result.status,
        }
    return {
        "ok": True,
        "spoken": result.message or "I updated the Add Member form on screen.",
        "status": result.status,
        "url": result.url,
    }


def _load_frontend_html() -> str:
    index = _FRONTEND_DIR / "index.html"
    if not index.is_file():
        return (
            "<!DOCTYPE html><html><body>"
            "<h1>AI Medicaid Assist</h1>"
            "<p>Frontend index.html is missing.</p>"
            "</body></html>"
        )
    return index.read_text(encoding="utf-8")


def _is_loopback_request(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    if host in {"127.0.0.1", "::1", "localhost"}:
        return True
    fwd = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
    if fwd in {"127.0.0.1", "::1", "localhost"}:
        return True
    req_host = (request.headers.get("host") or "").split(":")[0].strip().lower()
    return req_host in {"127.0.0.1", "localhost"}


@app.get("/", response_class=HTMLResponse)
async def root_ui() -> HTMLResponse:
    """PointCare console — place Add Member calls without Postman."""
    return HTMLResponse(content=_load_frontend_html())


@app.get("/api")
async def api_root(_: Auth) -> dict:
    s = get_settings()
    return {
        "app": s.app_name,
        "version": __version__,
        "docs": "/docs",
        "health": "/health",
        "ui": "/",
        "note": "Protected routes require X-Pointcare-Token. Single-process live session.",
        "pointcare_url": s.target_url or None,
        "retell_agent_id": s.retell_agent_id or None,
    }


@app.get("/ui/local-token")
async def ui_local_token(request: Request) -> dict:
    """Expose POINTCARE_API_TOKEN only to loopback browsers (local console)."""
    if not _is_loopback_request(request):
        raise HTTPException(
            status_code=403,
            detail="Local token is only available when opening the UI on localhost.",
        )
    token = (get_settings().pointcare_api_token or "").strip()
    if not token:
        raise HTTPException(
            status_code=503,
            detail="POINTCARE_API_TOKEN is not configured.",
        )
    return {"token": token}
