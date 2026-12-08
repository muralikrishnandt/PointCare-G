import asyncio
import logging
import sys

# Windows + uvicorn --reload defaults to SelectorEventLoop, which cannot spawn
# subprocesses. Playwright needs ProactorEventLoop or connect_over_cdp never runs
# and Chrome sits on "Sign in to PointCare" without clicking Log In.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

import uvicorn

from app.config import get_settings


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(levelname)s:     %(name)s: %(message)s",
        force=True,
    )
    settings = get_settings()
    # Uvicorn's Windows reload parent passes a listening socket to a new
    # Proactor child. On this machine that socket repeatedly fails IOCP
    # registration with WinError 87, leaving Retell requests hanging for
    # 5+ seconds. Keep one stable process; code changes require a restart.
    use_reload = bool(settings.debug and sys.platform != "win32")
    if settings.debug and sys.platform == "win32":
        logging.getLogger(__name__).warning(
            "Windows auto-reload disabled for stable Playwright/Retell socket handling."
        )
    uvicorn.run(
        "app.main:app",
        host="0.0.0.0",
        port=settings.port,
        reload=use_reload,
        # Prevent uvicorn from resetting Windows to SelectorEventLoop (breaks Playwright).
        loop="none" if sys.platform == "win32" else "auto",
    )
