"""CDP Chrome launcher — same pattern as pc_liveagent / Retell form-filler.

Launches a dedicated agent Chrome folder (seeded from CHROME_PROFILE_PATH),
attaches Playwright over CDP, and reuses the signed-in session.

Does not touch your everyday Chrome User Data folder for debugging
(Chrome 136+ blocks that). Default debug port is 9223 so it does not fight
the Retell agent on 9222.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator

from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright

from app.config import (
    CHROME_AGENT_DATA,
    CHROME_PROFILE_DIR,
    CHROME_PROFILE_DIRECTORY,
    CHROME_SOURCE_PROFILE_DIR,
    Settings,
    chrome_profile_label,
    get_settings,
)

logger = logging.getLogger(__name__)

_playwright: Playwright | None = None
_browser: Browser | None = None
_lock = asyncio.Lock()


def _settings() -> Settings:
    return get_settings()


def _cdp_port() -> int:
    return int(_settings().chrome_debug_port or 9223)


def _cdp_url() -> str:
    return f"http://127.0.0.1:{_cdp_port()}"


def _is_executable_file(path: Path) -> bool:
    try:
        if not path.is_file():
            return False
        if sys.platform == "win32":
            return path.suffix.lower() in {".exe", ".bat", ".cmd"} or os.access(path, os.X_OK)
        return os.access(path, os.X_OK)
    except OSError:
        return False


def _chrome_executable(settings: Settings) -> str:
    explicit = (settings.chrome_executable or "").strip().strip('"').strip("'")
    if explicit:
        path = Path(explicit).expanduser()
        if _is_executable_file(path):
            return str(path)
        raise RuntimeError(f"CHROME_EXECUTABLE is not an executable: {explicit}")

    roots = [
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files")),
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)")),
        Path(os.environ.get("LOCALAPPDATA", "")),
    ]
    candidates = [r / "Google" / "Chrome" / "Application" / "chrome.exe" for r in roots if r]
    if sys.platform != "win32":
        for name in ("google-chrome", "google-chrome-stable", "chromium"):
            found = shutil.which(name)
            if found:
                candidates.insert(0, Path(found))
    for candidate in candidates:
        if _is_executable_file(candidate):
            return str(candidate)
    raise RuntimeError("Google Chrome not found. Install Chrome or set CHROME_EXECUTABLE.")


def _cdp_up(url: str | None = None) -> bool:
    target = url or _cdp_url()
    try:
        with urllib.request.urlopen(f"{target}/json/version", timeout=1) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _devtools_port(user_data_dir: Path) -> int | None:
    path = user_data_dir / "DevToolsActivePort"
    if not path.exists():
        return None
    try:
        return int(path.read_text(encoding="utf-8").splitlines()[0].strip())
    except Exception:
        return None


def _runtime_user_data_dir() -> Path:
    """Always use this project's agent folder (never Retell's PointcareAgentChrome)."""
    return CHROME_AGENT_DATA


def _uses_agent_clone(user_data_dir: Path) -> bool:
    try:
        return user_data_dir.resolve() == CHROME_AGENT_DATA.resolve()
    except Exception:
        return False


def _runtime_profile_directory() -> str:
    return (CHROME_PROFILE_DIRECTORY or "").strip() or "Default"


def _seed_marker(user_data_dir: Path) -> Path:
    return user_data_dir / ".seeded_from"


def _seed_token() -> str:
    return f"{CHROME_SOURCE_PROFILE_DIR}|{CHROME_PROFILE_DIRECTORY}"


def _read_os_crypt(local_state: Path) -> dict | None:
    try:
        data = json.loads(local_state.read_text(encoding="utf-8"))
    except Exception:
        return None
    crypt = data.get("os_crypt") if isinstance(data, dict) else None
    if isinstance(crypt, dict) and crypt.get("encrypted_key"):
        return crypt
    return None


def _cookie_bytes(profile: Path) -> int:
    for rel in ("Network/Cookies", "Cookies"):
        path = profile / rel
        if path.is_file():
            try:
                return path.stat().st_size
            except OSError:
                return 0
    return 0


def _sync_os_crypt(user_data_dir: Path) -> None:
    crypt = _read_os_crypt(CHROME_PROFILE_DIR / "Local State")
    if not crypt:
        return
    dest_state = user_data_dir / "Local State"
    try:
        data = json.loads(dest_state.read_text(encoding="utf-8")) if dest_state.exists() else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if data.get("os_crypt") == crypt:
        return
    data["os_crypt"] = crypt
    user_data_dir.mkdir(parents=True, exist_ok=True)
    dest_state.write_text(json.dumps(data), encoding="utf-8")


def _seed_agent_profile(user_data_dir: Path) -> None:
    if not _uses_agent_clone(user_data_dir):
        return
    source = CHROME_SOURCE_PROFILE_DIR
    if not source.is_dir():
        raise RuntimeError(
            f"Chrome profile folder not found: {source}. "
            "Set CHROME_PROFILE_PATH in .env (same as Retell form-filler)."
        )
    dest = user_data_dir / _runtime_profile_directory()
    marker = _seed_marker(user_data_dir)
    token = _seed_token()
    if dest.is_dir():
        logger.info("Reusing agent Chrome profile at %s", dest)
        try:
            if not marker.exists() or marker.read_text(encoding="utf-8").strip() != token:
                marker.write_text(token, encoding="utf-8")
        except OSError:
            pass
        return

    user_data_dir.mkdir(parents=True, exist_ok=True)
    logger.info("Seeding Add Member Chrome from %s → %s", source, dest)
    if sys.platform == "win32":
        cmd = [
            "robocopy",
            str(source),
            str(dest),
            "/E",
            "/NFL",
            "/NDL",
            "/NJH",
            "/NJS",
            "/NC",
            "/NS",
            "/R:0",
            "/W:0",
            "/XD",
            "Cache",
            "Code Cache",
            "GPUCache",
            "GrShaderCache",
            "ShaderCache",
            "Service Worker",
            "Storage",
            "/XF",
            "LOCK",
            "lockfile",
            "*.tmp",
        ]
        completed = subprocess.run(cmd, check=False)
        if completed.returncode >= 16:
            raise RuntimeError(
                f"Failed to seed Chrome profile from {source} "
                f"(robocopy exit {completed.returncode})"
            )
    else:
        shutil.copytree(
            source,
            dest,
            ignore=shutil.ignore_patterns(
                "Cache", "Code Cache", "GPUCache", "GrShaderCache", "ShaderCache", "Service Worker"
            ),
        )
    if _cookie_bytes(dest) >= 50_000:
        _sync_os_crypt(user_data_dir)
    marker.write_text(token, encoding="utf-8")


def _kill_debug_chrome() -> None:
    port = _cdp_port()
    if sys.platform != "win32":
        subprocess.run(["pkill", "-9", "-f", f"remote-debugging-port={port}"], check=False)
        return
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*remote-debugging-port={port}*' "
        "-or $_.CommandLine -like '*PointcareAddMemberChrome*' }} | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        logger.warning("Timed out stopping Add Member debug Chrome")


def _kill_chrome_using(user_data_dir: Path) -> None:
    if sys.platform != "win32":
        subprocess.run(["pkill", "-9", "-f", str(user_data_dir)], check=False)
        return
    needle = str(user_data_dir).replace("'", "''")
    script = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*{needle}*' }} | "
        "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-Command", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired:
        pass


def _chrome_using(user_data_dir: Path) -> bool:
    needle = str(user_data_dir)
    if sys.platform != "win32":
        try:
            out = subprocess.check_output(["ps", "-eo", "args="], stderr=subprocess.DEVNULL, text=True)
            return any("chrome" in line.lower() and needle in line for line in out.splitlines())
        except Exception:
            return False
    needle_ps = needle.replace("'", "''")
    script = (
        "@(Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
        f"Where-Object {{ $_.CommandLine -like '*{needle_ps}*' }}).Count"
    )
    try:
        out = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", script],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return int((out or "0").strip() or 0) > 0
    except Exception:
        return False


def _launch_chrome(settings: Settings, user_data_dir: Path, profile_directory: str, start_url: str = "") -> None:
    user_data_dir.mkdir(parents=True, exist_ok=True)
    for name in ("SingletonLock", "SingletonSocket", "SingletonCookie", "lockfile"):
        path = user_data_dir / name
        try:
            if path.exists() or path.is_symlink():
                path.unlink(missing_ok=True)
        except Exception:
            pass

    port = _cdp_port()
    args = [
        _chrome_executable(settings),
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        f"--user-data-dir={str(user_data_dir)}",
        f"--profile-directory={profile_directory}",
        "--no-first-run",
        "--no-default-browser-check",
        "--start-maximized",
        "--disable-session-crashed-bubble",
        "--hide-crash-restore-bubble",
        "--disable-features=FedCm,AutofillServerCommunication",
    ]
    if settings.chrome_no_sandbox:
        args.append("--no-sandbox")
    if settings.headless:
        args.append("--headless=new")
    args.append(start_url or "about:blank")

    kwargs: dict = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if sys.platform == "win32":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
        kwargs["close_fds"] = True
    logger.info(
        "Launching Add Member Chrome folder=%s profile=%s port=%s url=%s",
        user_data_dir,
        profile_directory,
        port,
        start_url or "about:blank",
    )
    subprocess.Popen(args, **kwargs)


async def _wait_for_cdp(user_data_dir: Path, timeout_s: float = 40) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    cdp = _cdp_url()
    while loop.time() < deadline:
        if await asyncio.to_thread(_cdp_up, cdp):
            return cdp
        port = await asyncio.to_thread(_devtools_port, user_data_dir)
        if port:
            candidate = f"http://127.0.0.1:{port}"
            if await asyncio.to_thread(_cdp_up, candidate):
                return candidate
        await asyncio.sleep(0.25)
    raise RuntimeError(
        f"Chrome did not open remote debugging on port {_cdp_port()}. "
        f"Agent folder: {user_data_dir}"
    )


def _cdp_belongs_to(user_data_dir: Path) -> bool:
    port = _devtools_port(user_data_dir)
    if not port:
        return False
    return _cdp_up(f"http://127.0.0.1:{port}")


def _cdp_has_page_targets(cdp: str) -> bool:
    try:
        with urllib.request.urlopen(f"{cdp}/json/list", timeout=1.5) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
        return any(isinstance(t, dict) and t.get("type") == "page" for t in (data or []))
    except Exception:
        return False


def _browser_looks_alive(browser: Browser) -> bool:
    try:
        if hasattr(browser, "is_connected") and not browser.is_connected():
            return False
        _ = browser.contexts
        return True
    except Exception:
        return False


async def _disconnect_playwright() -> None:
    global _playwright, _browser
    _browser = None
    if _playwright is not None:
        try:
            await _playwright.stop()
        except Exception:
            logger.exception("Playwright stop failed")
        _playwright = None


async def _ensure_chrome_process(settings: Settings, start_url: str = "") -> str:
    user_data_dir = _runtime_user_data_dir()
    profile_directory = _runtime_profile_directory()
    cdp = _cdp_url()

    logger.info(
        "Chrome source=%s agent_folder=%s profile=%s",
        CHROME_SOURCE_PROFILE_DIR,
        user_data_dir,
        chrome_profile_label(),
    )

    if await asyncio.to_thread(_cdp_up, cdp):
        if await asyncio.to_thread(_cdp_belongs_to, user_data_dir):
            if not await asyncio.to_thread(_cdp_has_page_targets, cdp):
                await _restart_agent_chrome(settings, user_data_dir, profile_directory, start_url)
                return await _wait_for_cdp(user_data_dir)
            port = await asyncio.to_thread(_devtools_port, user_data_dir)
            return f"http://127.0.0.1:{port}" if port else cdp
        logger.warning("Debug Chrome is for another profile; restarting")
        await _restart_agent_chrome(settings, user_data_dir, profile_directory, start_url)
        return await _wait_for_cdp(user_data_dir)

    await asyncio.to_thread(_seed_agent_profile, user_data_dir)

    port = await asyncio.to_thread(_devtools_port, user_data_dir)
    if port:
        candidate = f"http://127.0.0.1:{port}"
        if await asyncio.to_thread(_cdp_up, candidate):
            return candidate

    if await asyncio.to_thread(_chrome_using, user_data_dir):
        if not settings.chrome_restart:
            raise RuntimeError(
                "Add Member Chrome is open without remote debugging. "
                "Close it or set CHROME_RESTART=true."
            )
        await asyncio.to_thread(_kill_chrome_using, user_data_dir)
        await asyncio.sleep(1.5)

    _launch_chrome(settings, user_data_dir, profile_directory, start_url)
    return await _wait_for_cdp(user_data_dir)


async def _restart_agent_chrome(
    settings: Settings,
    user_data_dir: Path,
    profile_directory: str,
    start_url: str,
) -> None:
    await asyncio.to_thread(_kill_debug_chrome)
    await asyncio.to_thread(_kill_chrome_using, user_data_dir)
    await _disconnect_playwright()
    await asyncio.sleep(1.0)
    await asyncio.to_thread(_seed_agent_profile, user_data_dir)
    _launch_chrome(settings, user_data_dir, profile_directory, start_url)


async def _connect(cdp: str) -> Browser:
    global _playwright, _browser
    if _browser is not None and _browser_looks_alive(_browser):
        return _browser
    await _disconnect_playwright()
    if not await asyncio.to_thread(_cdp_up, cdp):
        raise RuntimeError(f"Chrome CDP is not reachable at {cdp}")
    try:
        _playwright = await async_playwright().start()
    except NotImplementedError as exc:
        await _disconnect_playwright()
        raise RuntimeError(
            "Playwright cannot start on this Windows event loop "
            "(uvicorn reload used SelectorEventLoop). "
            "Restart with: .\\.venv\\Scripts\\python.exe run.py "
            "(run.py forces ProactorEventLoop). "
            "Chrome may already be open on the login page — close it and retry."
        ) from exc
    try:
        _browser = await _playwright.chromium.connect_over_cdp(cdp)
    except Exception:
        await _disconnect_playwright()
        raise
    return _browser


async def _page_from_browser(browser: Browser) -> Page:
    contexts = list(browser.contexts or [])
    if not contexts:
        raise RuntimeError("CDP browser has no contexts (Chrome window closed).")
    context = contexts[0]
    live = [p for p in context.pages if not p.is_closed()]
    if live:
        return live[0]
    return await context.new_page()


def is_playwright_closed_error(exc: BaseException) -> bool:
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "handler is closed",
            "target closed",
            "target page, context or browser has been closed",
            "browser has been closed",
            "connection closed",
            "protocol error",
        )
    )


async def _maximize(page: Page) -> None:
    try:
        session = await page.context.new_cdp_session(page)
        info = await session.send("Browser.getWindowForTarget")
        await session.send(
            "Browser.setWindowBounds",
            {"windowId": info["windowId"], "bounds": {"windowState": "maximized"}},
        )
    except Exception:
        pass


def _already_on(page_url: str, target: str) -> bool:
    have = (page_url or "").split("#")[0].rstrip("/")
    want = (target or "").split("#")[0].rstrip("/")
    if not want:
        return True
    return have == want or have.startswith(want) or want in have


async def open_page(url: str | None = None, settings: Settings | None = None) -> Page:
    """Attach to Add Member agent Chrome and navigate to url when provided."""
    settings = settings or get_settings()
    async with _lock:
        cdp = await _ensure_chrome_process(settings, url or "")
        browser = await _connect(cdp)
        page = await _page_from_browser(browser)
        await page.bring_to_front()
        if not settings.headless:
            await _maximize(page)
        if url and not _already_on(page.url, url):
            await page.goto(url, wait_until="domcontentloaded", timeout=60_000)
        return page


async def open_pointcare(page: Page, settings: Settings) -> None:
    url = settings.target_url
    if not url:
        raise RuntimeError(
            "Staff Add Member URL is not set. "
            "Put the New Health System Member URL in POINTCARE_URL. "
            "Do not use https://my.pointcare.com/onboarding — that is patient onboarding."
        )
    if not _already_on(page.url, url):
        await page.goto(url, wait_until="domcontentloaded", timeout=60_000)


async def close_browser() -> None:
    """Detach Playwright only; leave the Chrome window running."""
    await _disconnect_playwright()


def browser_status() -> dict:
    user_data_dir = _runtime_user_data_dir()
    cdp = _cdp_url()
    return {
        "cdp_url": cdp,
        "cdp_up": _cdp_up(cdp),
        "chrome_source_profile": str(CHROME_SOURCE_PROFILE_DIR),
        "chrome_agent_folder": str(user_data_dir),
        "chrome_profile_label": chrome_profile_label(),
        "retell_note": (
            "Retell form-filler uses PointcareAgentChrome + port 9222. "
            "This Add Member service uses PointcareAddMemberChrome + port 9223 "
            "with the same CHROME_PROFILE_PATH seed when configured."
        ),
    }


@asynccontextmanager
async def launch_browser(
    settings: Settings,
) -> AsyncIterator[tuple[Playwright | None, Browser | None, BrowserContext | None, Page]]:
    """Compatibility wrapper: open CDP page and keep Chrome alive after exit."""
    page = await open_page(settings.target_url or None, settings)
    browser = _browser
    context = page.context if page else None
    try:
        yield _playwright, browser, context, page
    finally:
        # Keep Chrome + session; only drop Playwright client if caller wants.
        pass
