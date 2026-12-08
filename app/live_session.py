"""Live call browser session — single Chrome, strict single-call ownership.

In-memory global state: run as ONE FastAPI process (not multi-worker) unless
distributed session management is added later.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from datetime import datetime

from playwright.async_api import Page

from app import ui
from app.browser import open_page, open_pointcare
from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

# Lifecycle lock (prepare / cleanup / reservation) before fill lock.
_lifecycle_lock = asyncio.Lock()
_fill_lock = asyncio.Lock()

# Browser may be prepared before Retell returns a call_id.
PENDING_CALL_ID = "__pending__"


@dataclass
class LiveSession:
    call_id: str = ""
    page: Page | None = None
    url: str = ""
    opened_at: str = ""
    status: str = "idle"  # idle | preparing | ready | error
    error: str = ""
    history: list[str] = field(default_factory=list)
    fill_in_progress: bool = False
    # Validated after prepare: URL + form + Personal + First Name.
    form_ready: bool = False
    form_ready_url: str = ""
    # Staged DOB awaiting caller confirmation (canonical MM-DD-YYYY).
    pending_dob: str = ""
    pending_dob_spoken: str = ""
    # Staged person name awaiting spelling confirmation before Playwright fill.
    pending_name_field: str = ""
    pending_name_value: str = ""
    pending_name_awaiting_spell: bool = False
    # Staged MRN / Medicaid ID awaiting read-back confirmation before fill.
    pending_id_field: str = ""
    pending_id_value: str = ""
    # Middle-name yes/no gate for HTTP submit_field path.
    middle_awaiting_name: bool = False
    # Authoritative per-call field completion (ids only — no PHI values).
    completed_fields: set[str] = field(default_factory=set)
    skipped_fields: set[str] = field(default_factory=set)
    completed_fields_call_id: str = ""
    # In-call phone digits for "same as home/cell" reuse (cleared on call end).
    phone_values: dict[str, str] = field(default_factory=dict)
    last_phone_field: str = ""
    # Exact Preferred Contact Method catalog value (e.g. "Email") for this call.
    preferred_contact_method: str = ""


_session = LiveSession()


def clear_completed_fields() -> None:
    _session.completed_fields.clear()
    _session.skipped_fields.clear()
    _session.completed_fields_call_id = ""
    _session.phone_values.clear()
    _session.last_phone_field = ""
    _session.preferred_contact_method = ""


def set_preferred_contact_method(call_id: str, value: str) -> None:
    cid = _normalize_call_id(call_id) or _normalize_call_id(_session.call_id)
    if not cid:
        return
    if _session.call_id and _session.call_id != cid:
        return
    _session.preferred_contact_method = (value or "").strip()


def get_preferred_contact_method(call_id: str) -> str:
    cid = _normalize_call_id(call_id)
    if not cid or (_session.call_id and _session.call_id != cid):
        return ""
    return (_session.preferred_contact_method or "").strip()


def email_required_for_call(call_id: str) -> bool:
    """PointCare requires Email when preferred contact method is Email."""
    return get_preferred_contact_method(call_id).lower() == "email"


def set_phone_value(call_id: str, field_id: str, digits: str) -> None:
    """Remember a filled phone number for later \"same as …\" reuse."""
    fid = (field_id or "").strip().lower()
    cleaned = "".join(ch for ch in (digits or "") if ch.isdigit())
    if fid not in {"home_phone", "cell_phone", "work_phone"} or not cleaned:
        return
    cid = _normalize_call_id(call_id) or _normalize_call_id(_session.call_id)
    if not cid:
        return
    if _session.call_id and _session.call_id != cid:
        return
    if _session.completed_fields_call_id and _session.completed_fields_call_id != cid:
        # Align with completion scope when a call is already tracking fields.
        pass
    _session.phone_values[fid] = cleaned
    _session.last_phone_field = fid


def get_phone_value(call_id: str, field_id: str) -> str:
    cid = _normalize_call_id(call_id)
    if not cid or (_session.call_id and _session.call_id != cid):
        return ""
    fid = (field_id or "").strip().lower()
    return (_session.phone_values.get(fid) or "").strip()


def resolve_prior_phone(
    call_id: str,
    current_field: str,
    *,
    preferred_source: str = "",
) -> tuple[str, str] | None:
    """Return (source_field_id, digits) for a same-phone request, if available."""
    current = (current_field or "").strip().lower()
    preferred = (preferred_source or "").strip().lower()
    order: list[str]
    if preferred in {"home_phone", "cell_phone", "work_phone"}:
        order = [preferred]
    elif current == "cell_phone":
        order = ["home_phone"]
    elif current == "work_phone":
        order = ["cell_phone", "home_phone"]
    elif current == "home_phone":
        # Only if caller named another phone after go-back / reorder.
        order = ["cell_phone", "work_phone"]
    else:
        order = ["home_phone", "cell_phone", "work_phone"]
    # Prefer the most recently filled phone when still ambiguous.
    last = (_session.last_phone_field or "").strip().lower()
    if last and last != current and last in order:
        order = [last] + [f for f in order if f != last]
    for fid in order:
        if fid == current:
            continue
        digits = get_phone_value(call_id, fid)
        if digits:
            return fid, digits
    return None


def get_completed_fields() -> set[str]:
    return set(_session.completed_fields)


def get_skipped_fields_for_call(call_id: str) -> set[str]:
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        return set()
    if _session.completed_fields_call_id != cid:
        return set()
    return set(_session.skipped_fields)


def get_completed_fields_for_call(call_id: str) -> set[str]:
    """Sequence state applies only to the active live call_id."""
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        return set()
    if _session.completed_fields_call_id != cid:
        return set()
    return set(_session.completed_fields)


def mark_field_completed(
    field_id: str,
    call_id: str = "",
    *,
    skipped: bool = False,
) -> None:
    fid = (field_id or "").strip().lower()
    if not fid:
        return
    cid = _normalize_call_id(call_id) or _normalize_call_id(_session.call_id)
    if not cid:
        return
    if _session.call_id and _session.call_id != cid:
        return
    if _session.completed_fields_call_id != cid:
        _session.completed_fields.clear()
        _session.skipped_fields.clear()
        _session.completed_fields_call_id = cid
    _session.completed_fields.add(fid)
    if skipped:
        _session.skipped_fields.add(fid)
        _session.history.append(f"field_skipped:{fid}")
    else:
        _session.skipped_fields.discard(fid)
        _session.history.append(f"field_done:{fid}")


def field_completed(field_id: str) -> bool:
    return (field_id or "").strip().lower() in _session.completed_fields


def clear_field_completed(field_id: str, call_id: str = "") -> None:
    """Allow re-fill when ASR extends the same answer (e.g. more MRN digits)."""
    fid = (field_id or "").strip().lower()
    if not fid:
        return
    cid = _normalize_call_id(call_id) or _normalize_call_id(_session.call_id)
    if cid and _session.completed_fields_call_id and _session.completed_fields_call_id != cid:
        return
    _session.completed_fields.discard(fid)
    _session.skipped_fields.discard(fid)
    _session.history.append(f"field_cleared:{fid}")


class SessionConflictError(RuntimeError):
    """Another call owns the live browser session."""


class SessionOwnershipError(RuntimeError):
    """Request call_id does not match the active session."""


class SessionNotReadyError(SessionOwnershipError):
    """Live session exists but First Name / form is not ready for fill."""


def get_live_session() -> LiveSession:
    return _session


def _normalize_call_id(call_id: str | None) -> str:
    return (call_id or "").strip()


def _is_pending(call_id: str | None) -> bool:
    return _normalize_call_id(call_id) in ("", PENDING_CALL_ID)


async def _page_first_name_ready(page: Page | None) -> bool:
    if page is None:
        return False
    try:
        if page.is_closed():
            return False
    except Exception:
        return False
    return await ui.first_name_input_ready(page)


async def _open_clean_add_member_page(settings: Settings, target: str) -> Page:
    """Attach CDP and open a fresh Add Member create-record page (no prior values)."""
    page = await open_page(target, settings)
    # Prefer a new tab so a previous form cannot leak values into the next call.
    try:
        context = page.context
        fresh = await context.new_page()
        await fresh.bring_to_front()
        await fresh.goto(target, wait_until="domcontentloaded", timeout=60_000)
        if page is not fresh and not page.is_closed():
            try:
                await page.close()
            except Exception:
                pass
        page = fresh
    except Exception:
        await open_pointcare(page, settings)

    await ui.wait_brief(page, 300)

    if await ui.on_login_page(page):
        logger.info("Login page detected — completing Log In clicks")
        ok = await ui.complete_login(page, timeout_ms=60000)
        _session.history.append("login_ok" if ok else "login_failed")
        if not ok and await ui.on_login_page(page):
            raise RuntimeError(
                "Stuck on Sign in to PointCare. Could not click Log In automatically. "
                "Click Log In once manually in this Chrome window, then retry."
            )

    await ui.ensure_add_member_form(page, target_url=target)
    _session.history.append(f"add_member:{page.url}")

    personal_ok = await ui.ensure_personal_open(page)
    _session.history.append("personal_open" if personal_ok else "personal_closed")
    await ui.require_add_member_first_name_ready(page, timeout_ms=20000)
    _session.history.append("first_name_ready")
    # Resolve form root once so later fills reuse the scoped context.
    await ui._form_root(page)  # noqa: SLF001 — intentional warm cache
    ui.clear_field_locator_cache(page)
    return page


def _ready_payload(
    *,
    cid: str,
    idempotent: bool = False,
    on_add_member: bool = True,
) -> dict:
    return {
        "ok": True,
        "opened": True,
        "call_id": None if cid == PENDING_CALL_ID else cid,
        "pending": cid == PENDING_CALL_ID,
        "url": _session.url or (_session.page.url if _session.page else None),
        "status": _session.status,
        "sections_open": ["Personal"],
        "first_name_ready": True,
        "on_add_member": on_add_member,
        "idempotent": idempotent,
    }


async def prepare_call_browser(
    call_id: str = "",
    settings: Settings | None = None,
    *,
    allow_pending: bool = False,
) -> dict:
    """Open Chrome → login if needed → Personal + First Name ready.

    When allow_pending=True and call_id is empty, prepares under PENDING_CALL_ID
    (legacy preflight). Outbound dial-first uses the real call_id in a background
    prepare after create-phone-call instead.
    """
    settings = settings or get_settings()
    target = settings.target_url
    raw_cid = _normalize_call_id(call_id)
    if not raw_cid:
        if not allow_pending:
            return {
                "ok": False,
                "opened": False,
                "call_id": "",
                "error": "call_id is required to open the live Add Member session.",
                "status": "error",
                "url": None,
                "first_name_ready": False,
            }
        cid = PENDING_CALL_ID
    else:
        cid = raw_cid

    async with _lifecycle_lock:
        # Idempotent: same call, pending bind, or warm page with First Name → reuse.
        if (
            _session.status in ("ready", "warm")
            and _session.page is not None
            and not _session.page.is_closed()
            and await _page_first_name_ready(_session.page)
        ):
            can_reuse = (
                _session.call_id == cid
                or not _session.call_id
                or _session.status == "warm"
                or (
                    _is_pending(_session.call_id)
                    and (cid == PENDING_CALL_ID or not _is_pending(cid))
                )
            )
            if can_reuse:
                if (_is_pending(_session.call_id) or _session.status == "warm" or not _session.call_id) and not _is_pending(cid):
                    _session.call_id = cid
                    _session.history.append(f"bound_from_warm:{cid[:12]}")
                _session.status = "ready"
                _session.history.append("prepare_idempotent")
                _session.form_ready = True
                _session.form_ready_url = _session.page.url if _session.page else ""
                # Re-prime caches cheaply for the next member.
                try:
                    await ui.prime_personal_field_cache(_session.page)
                except Exception:
                    pass
                return _ready_payload(
                    cid=_session.call_id,
                    idempotent=True,
                    on_add_member=True,
                )

        # Another real call owns the session.
        if (
            _session.call_id
            and not _is_pending(_session.call_id)
            and _session.call_id != cid
            and _session.status in ("ready", "preparing")
        ):
            if _session.page is not None and not _session.page.is_closed():
                return {
                    "ok": False,
                    "opened": False,
                    "call_id": None if cid == PENDING_CALL_ID else cid,
                    "error": (
                        f"Another call is active ({_session.call_id[:8]}…). "
                        "Rejecting second live session."
                    ),
                    "status": "busy",
                    "active_call_id": _session.call_id,
                    "url": _session.url or None,
                    "first_name_ready": False,
                }

        _session.status = "preparing"
        _session.call_id = cid
        _session.error = ""
        try:
            # Reuse current page only when First Name is already ready.
            page = _session.page
            if page is not None and not page.is_closed() and await _page_first_name_ready(page):
                _session.history.append("reuse_ready_page")
            else:
                clear_completed_fields()
                page = await _open_clean_add_member_page(settings, target)
                _session.page = page

            if not await _page_first_name_ready(page):
                raise RuntimeError(
                    "First Name input is not visible/enabled; refusing ready status. "
                    f"url={page.url}"
                )

            # Move exact-control discovery out of the live answer path. This
            # keeps each later submit_field call focused on fill + verification.
            await ui.prime_personal_field_cache(page)

            _session.url = page.url
            _session.opened_at = datetime.now().isoformat(timespec="seconds")
            _session.status = "ready"
            _session.form_ready = True
            _session.form_ready_url = page.url
            logger.info(
                "Live Add Member Chrome ready call_id=%s first_name_ready=1 url=%s",
                "pending" if cid == PENDING_CALL_ID else cid[:12],
                _session.url,
            )
            return _ready_payload(
                cid=cid,
                on_add_member=True,
            )
        except Exception as exc:  # noqa: BLE001
            _session.status = "error"
            _session.form_ready = False
            _session.form_ready_url = ""
            _session.error = str(exc)
            logger.exception("Failed to open live Add Member Chrome")
            return {
                "ok": False,
                "opened": False,
                "call_id": None if cid == PENDING_CALL_ID else cid,
                "error": str(exc),
                "status": "error",
                "url": (_session.page.url if _session.page else None),
                "first_name_ready": False,
            }


async def bind_session_call_id(call_id: str) -> dict:
    """Attach Retell call_id to an already-prepared pending session."""
    cid = _normalize_call_id(call_id)
    if not cid:
        return {"ok": False, "error": "call_id required for bind"}

    async with _lifecycle_lock:
        if _session.status != "ready" or not await _page_first_name_ready(_session.page):
            return {
                "ok": False,
                "error": "Cannot bind call_id: browser session is not ready.",
                "status": _session.status,
                "first_name_ready": False,
            }
        if _session.call_id == cid:
            _session.history.append("bind_idempotent")
            return {
                "ok": True,
                "call_id": cid,
                "status": "ready",
                "idempotent": True,
                "first_name_ready": True,
            }
        if not _is_pending(_session.call_id) and _session.call_id != cid:
            return {
                "ok": False,
                "error": "Session owned by a different call_id.",
                "status": "busy",
                "active_call_id": _session.call_id,
            }
        _session.call_id = cid
        _session.history.append(f"bound:{cid[:12]}")
        logger.info("Bound pending live session to call_id=%s", cid[:12])
        return {
            "ok": True,
            "call_id": cid,
            "status": "ready",
            "first_name_ready": True,
        }


async def release_pending_session(*, keep_page: bool = True) -> dict:
    """Clear pending ownership after a failed dial; keep Chrome/profile alive."""
    async with _lifecycle_lock:
        if not _is_pending(_session.call_id) and _session.status == "ready":
            return {"ok": True, "ignored": True, "reason": "not_pending"}
        page = _session.page
        if not keep_page and page is not None and not page.is_closed():
            try:
                await page.close()
            except Exception:
                logger.exception("Failed closing page during pending release")
            _session.page = None
            _session.url = ""
            _session.opened_at = ""
        _session.call_id = ""
        _session.status = "idle" if _session.page is None else "idle"
        _session.error = ""
        _session.fill_in_progress = False
        _session.history.append("pending_released")
        logger.info("Released pending live session keep_page=%s", keep_page)
        return {"ok": True, "status": "idle", "page_kept": bool(_session.page)}


async def get_live_page(
    call_id: str | None = None,
    settings: Settings | None = None,
) -> Page:
    """Return the live page only when call_id matches a ready First Name session.

    Does not open Chrome or navigate after a failed preflight.
    """
    cid = _normalize_call_id(call_id)
    if not cid:
        raise SessionOwnershipError("call_id is required for live page access.")

    async with _lifecycle_lock:
        if _is_pending(_session.call_id):
            raise SessionNotReadyError(
                "Live session is still pending call-id bind; not ready for fill."
            )
        if _session.call_id != cid:
            raise SessionOwnershipError(
                "Live page request does not match the active call session."
            )
        if _session.status != "ready":
            raise SessionNotReadyError(
                f"Live session status is {_session.status!r}; not ready for fill."
            )
        page = _session.page
        if page is None or page.is_closed():
            raise SessionNotReadyError("No live Add Member page for this call.")
        if not await _page_first_name_ready(page):
            raise SessionNotReadyError(
                "First Name input is not ready; refusing fill after failed preflight."
            )
        return page


def invalidate_form_ready(reason: str = "") -> None:
    """Drop validated form readiness (navigation / DOM change / cleanup)."""
    _session.form_ready = False
    _session.form_ready_url = ""
    if reason:
        _session.history.append(f"form_ready_invalid:{reason[:40]}")
    ui.clear_field_locator_cache(_session.page)


def form_session_ready() -> bool:
    """True when prepare marked the active page ready and URL has not drifted."""
    if not _session.form_ready or _session.status != "ready":
        return False
    page = _session.page
    if page is None:
        return False
    try:
        if page.is_closed():
            return False
        if _session.form_ready_url and page.url != _session.form_ready_url:
            # Soft check: still on Add Member create path is OK.
            if "Health_System_Member" not in (page.url or "") and "new" not in (
                page.url or ""
            ).lower():
                invalidate_form_ready("url_changed")
                return False
        return True
    except Exception:
        invalidate_form_ready("page_error")
        return False


async def begin_fill(call_id: str) -> Page:
    """Acquire fill lock after verifying ownership. Caller must end_fill()."""
    cid = _normalize_call_id(call_id)
    if not cid:
        raise SessionOwnershipError("call_id is required for fill.")
    await _fill_lock.acquire()
    try:
        async with _lifecycle_lock:
            if _is_pending(_session.call_id) or _session.call_id != cid:
                raise SessionOwnershipError(
                    "Fill rejected: call is not the active ready session."
                )
            if _session.status != "ready":
                raise SessionNotReadyError(
                    "Fill rejected: live session is not ready."
                )
            if _session.page is None or _session.page.is_closed():
                raise SessionNotReadyError("Fill rejected: no live page.")
            # Reuse validated readiness; do not rediscover form on every field.
            if not form_session_ready():
                if not await _page_first_name_ready(_session.page):
                    raise SessionNotReadyError(
                        "Form not ready: First Name input missing after invalidate."
                    )
                _session.form_ready = True
                _session.form_ready_url = _session.page.url
            _session.fill_in_progress = True
            return _session.page
    except Exception:
        _fill_lock.release()
        raise


async def end_fill() -> None:
    _session.fill_in_progress = False
    if _fill_lock.locked():
        _fill_lock.release()


async def end_call_session(call_id: str) -> dict:
    """Release call ownership; keep Chrome warm when Add Member is still ready.

    Warm reuse avoids a full Chrome reopen on the next outbound dial.
    """
    cid = _normalize_call_id(call_id)
    if not cid:
        return {"ok": True, "ignored": True, "reason": "empty_call_id"}

    await asyncio.wait_for(_fill_lock.acquire(), timeout=60)
    try:
        async with _lifecycle_lock:
            if not _session.call_id:
                return {"ok": True, "ignored": True, "reason": "idle"}
            if _session.call_id != cid:
                logger.info(
                    "Ignoring call_ended for non-active call (stale or unknown)"
                )
                return {
                    "ok": True,
                    "ignored": True,
                    "reason": "not_active_call",
                }

            page = _session.page
            keep_warm = False
            if page is not None and not page.is_closed():
                try:
                    keep_warm = await _page_first_name_ready(page)
                except Exception:
                    keep_warm = False

            _session.call_id = ""
            _session.error = ""
            _session.fill_in_progress = False
            _session.pending_dob = ""
            _session.pending_dob_spoken = ""
            _session.pending_name_field = ""
            _session.pending_name_value = ""
            _session.pending_name_awaiting_spell = False
            _session.pending_id_field = ""
            _session.pending_id_value = ""
            _session.middle_awaiting_name = False
            _session.phone_values.clear()
            _session.last_phone_field = ""
            _session.preferred_contact_method = ""
            clear_completed_fields()

            if keep_warm and page is not None:
                _session.status = "warm"
                _session.form_ready = True
                _session.form_ready_url = page.url
                _session.history.append("call_ended_warm")
                logger.info("Live session kept warm after call_ended")
                return {"ok": True, "status": "warm", "first_name_ready": True}

            if page is not None and not page.is_closed():
                try:
                    await page.close()
                except Exception:
                    logger.exception("Failed closing managed Add Member page")
            ui.clear_field_locator_cache(page)
            _session.page = None
            _session.url = ""
            _session.opened_at = ""
            _session.status = "idle"
            _session.form_ready = False
            _session.form_ready_url = ""
            _session.history.append("call_ended_cleanup")
            logger.info("Live session returned to idle after call_ended")
            return {"ok": True, "status": "idle"}
    finally:
        if _fill_lock.locked():
            _fill_lock.release()


def set_pending_dob(call_id: str, normalized: str, spoken: str) -> None:
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        raise SessionOwnershipError("Cannot stage DOB for a non-active call.")
    _session.pending_dob = (normalized or "").strip()
    _session.pending_dob_spoken = (spoken or "").strip()
    _session.history.append("dob_staged")


def clear_pending_dob(call_id: str = "") -> None:
    cid = _normalize_call_id(call_id)
    if cid and _session.call_id and _session.call_id != cid:
        return
    _session.pending_dob = ""
    _session.pending_dob_spoken = ""
    _session.history.append("dob_cleared")


def get_pending_dob(call_id: str) -> tuple[str, str]:
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        return "", ""
    return _session.pending_dob, _session.pending_dob_spoken


def set_pending_name(call_id: str, field_id: str, name: str) -> None:
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        raise SessionOwnershipError("Cannot stage name for a non-active call.")
    _session.pending_name_field = (field_id or "").strip().lower()
    _session.pending_name_value = (name or "").strip()
    _session.pending_name_awaiting_spell = False
    _session.history.append(f"name_staged:{_session.pending_name_field}")


def clear_pending_name(call_id: str = "") -> None:
    cid = _normalize_call_id(call_id)
    if cid and _session.call_id and _session.call_id != cid:
        return
    _session.pending_name_field = ""
    _session.pending_name_value = ""
    _session.pending_name_awaiting_spell = False
    _session.history.append("name_cleared")


def get_pending_name(call_id: str) -> tuple[str, str, bool]:
    """Return (field_id, name, awaiting_spell)."""
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        return "", "", False
    return (
        _session.pending_name_field,
        _session.pending_name_value,
        bool(_session.pending_name_awaiting_spell),
    )


def mark_pending_name_awaiting_spell(call_id: str) -> None:
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        return
    _session.pending_name_value = ""
    _session.pending_name_awaiting_spell = True


def set_pending_id(call_id: str, field_id: str, value: str) -> None:
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        raise SessionOwnershipError("Cannot stage ID for a non-active call.")
    _session.pending_id_field = (field_id or "").strip().lower()
    _session.pending_id_value = (value or "").strip()
    _session.history.append(f"id_staged:{_session.pending_id_field}")


def clear_pending_id(call_id: str = "") -> None:
    cid = _normalize_call_id(call_id)
    if cid and _session.call_id and _session.call_id != cid:
        return
    _session.pending_id_field = ""
    _session.pending_id_value = ""
    _session.history.append("id_cleared")


def get_pending_id(call_id: str) -> tuple[str, str]:
    """Return (field_id, value) staged for identifier confirmation."""
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        return "", ""
    return _session.pending_id_field, _session.pending_id_value


def set_middle_awaiting_name(call_id: str, awaiting: bool) -> None:
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        return
    _session.middle_awaiting_name = bool(awaiting)


def get_middle_awaiting_name(call_id: str) -> bool:
    cid = _normalize_call_id(call_id)
    if not cid or _session.call_id != cid:
        return False
    return bool(_session.middle_awaiting_name)


def session_status() -> dict:
    page = _session.page
    alive = False
    try:
        alive = page is not None and not page.is_closed()
    except Exception:
        alive = False
    return {
        "call_id": None
        if not _session.call_id or _session.call_id == PENDING_CALL_ID
        else _session.call_id,
        "pending": _session.call_id == PENDING_CALL_ID,
        "status": _session.status,
        "url": _session.url or None,
        "opened_at": _session.opened_at or None,
        "page_alive": alive,
        "error": _session.error or None,
        "fill_in_progress": _session.fill_in_progress,
        "pending_dob": bool(_session.pending_dob),
        "pending_name": bool(_session.pending_name_field),
        "pending_id": bool(_session.pending_id_field),
        "middle_awaiting_name": bool(_session.middle_awaiting_name),
        "history": list(_session.history[-20:]),
        "note": (
            "In-memory single-call session. Run as a single process; "
            "not safe across multiple Uvicorn workers."
        ),
    }
