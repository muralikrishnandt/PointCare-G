"""Settings for Add Member fill + Retell agent.

Chrome profile / CDP: seed agent Chrome from CHROME_PROFILE_PATH, attach over CDP.
Retell agent name: "pointcare member" — created once, reused via RETELL_AGENT_ID.
Uses RETELL_API_KEY only (not the pc_liveagent form-filler project key).
"""

from __future__ import annotations

import json
import os
import sys
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT_DIR = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT_DIR / "docs"
FORM_SPEC_PDF = DOCS_DIR / "PointCare_Add_Member_Form_Analysis.pdf"

load_dotenv(ROOT_DIR / ".env")

_DEFAULT_ADD_MEMBER_URL = (
    "https://platform.pointcare.com/Hsc/s/createrecord/NewHealthSystemMember"
)


def _default_system_chrome_user_data() -> Path:
    if os.environ.get("CHROME_USER_DATA"):
        return Path(os.environ["CHROME_USER_DATA"]).expanduser()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "User Data"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Google" / "Chrome"
    return Path.home() / ".config" / "google-chrome"


def _default_agent_data_root() -> Path:
    if os.environ.get("CHROME_AGENT_DATA"):
        return Path(os.environ["CHROME_AGENT_DATA"]).expanduser()
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA", str(ROOT_DIR))) / "PointcareAddMemberChrome"
    return Path.home() / ".cache" / "PointcareAddMemberChrome"


def _last_chrome_profile(user_data: Path) -> str:
    local_state = user_data / "Local State"
    try:
        data = json.loads(local_state.read_text(encoding="utf-8"))
        last = (data.get("profile") or {}).get("last_used") or ""
        if last:
            return str(last)
    except Exception:
        pass
    return "Default"


def _split_chrome_profile_path(raw: str) -> tuple[Path, str] | None:
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        return None
    path = Path(text).expanduser()
    if path.name.lower() == "user data":
        return path, (
            os.environ.get("CHROME_PROFILE_DIRECTORY", "").strip()
            or _last_chrome_profile(path)
        )
    if path.parent.name.lower() == "user data":
        return path.parent, path.name
    if (path / "Local State").exists():
        return path, (
            os.environ.get("CHROME_PROFILE_DIRECTORY", "").strip()
            or _last_chrome_profile(path)
            or "Default"
        )
    return path.parent, path.name


SYSTEM_CHROME_USER_DATA = _default_system_chrome_user_data()
_USE_SYSTEM = os.environ.get("USE_SYSTEM_CHROME_PROFILE", "true").lower() in (
    "true",
    "1",
    "yes",
)
_profile_from_path = _split_chrome_profile_path(os.environ.get("CHROME_PROFILE_PATH", ""))

if _profile_from_path:
    CHROME_PROFILE_DIR, CHROME_PROFILE_DIRECTORY = _profile_from_path
else:
    CHROME_PROFILE_DIR = Path(
        os.environ.get("CHROME_PROFILE_DIR")
        or (SYSTEM_CHROME_USER_DATA if _USE_SYSTEM else (ROOT_DIR / "chrome_profile"))
    )
    CHROME_PROFILE_DIRECTORY = (
        os.environ.get("CHROME_PROFILE_DIRECTORY", "").strip()
        or (_last_chrome_profile(CHROME_PROFILE_DIR) if _USE_SYSTEM else "Default")
    )

CHROME_AGENT_DATA_ROOT = _default_agent_data_root()
_agent_profile_key = "".join(
    ch if ch.isalnum() or ch in ("-", "_") else "_"
    for ch in (CHROME_PROFILE_DIRECTORY or "Default")
).strip("_") or "Default"
CHROME_AGENT_DATA = CHROME_AGENT_DATA_ROOT / _agent_profile_key
CHROME_SOURCE_PROFILE_DIR = CHROME_PROFILE_DIR / CHROME_PROFILE_DIRECTORY


def chrome_profile_label(profile_directory: str = "") -> str:
    name = (profile_directory or CHROME_PROFILE_DIRECTORY).strip() or "Default"
    local_state = CHROME_PROFILE_DIR / "Local State"
    try:
        data = json.loads(local_state.read_text(encoding="utf-8"))
        info = ((data.get("profile") or {}).get("info_cache") or {}).get(name) or {}
        display = str(
            info.get("gaia_name") or info.get("user_name") or info.get("name") or ""
        ).strip()
        if display:
            return f"{name} ({display})"
    except Exception:
        pass
    return name


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ROOT_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "pointcare-add-member"
    port: int = 8010
    debug: bool = True

    pointcare_url: str = _DEFAULT_ADD_MEMBER_URL

    headless: bool = False
    chrome_channel: str = "chrome"
    chrome_executable: str = ""
    chrome_no_sandbox: bool = False
    use_system_chrome_profile: bool = True
    chrome_profile_path: str = ""
    chrome_profile_directory: str = ""
    chrome_restart: bool = True
    chrome_debug_port: int = 9223
    max_steps: int = 50
    slow_mo_ms: int = 0

    anthropic_api_key: str = ""
    anthropic_model: str = "claude-sonnet-4-5"

    # Retell — this project only
    retell_api_key: str = ""
    retell_agent_id: str = ""
    retell_llm_id: str = ""
    retell_webhook_url: str = ""
    retell_from_number: str = ""
    # Custom LLM WebSocket (in-process fills — faster than HTTP tool-per-field).
    # Default on: matches the fast liveformfiller architecture.
    use_custom_llm: bool = True
    retell_llm_websocket_url: str = ""

    # Security (set in environment / .env — do not commit secrets)
    pointcare_api_token: str = ""
    # Shared secret Retell custom functions send as X-Pointcare-Tool-Token
    pointcare_tool_token: str = ""
    # Legacy alias (still read if POINTCARE_TOOL_TOKEN unset)
    retell_tool_callback_token: str = ""

    # Diagnostics — off by default (screenshots may contain PHI)
    capture_error_screenshots: bool = False

    # Retell agent data storage (see Retell docs)
    # everything | everything_except_pii | basic_attributes_only
    retell_data_storage_setting: str = "basic_attributes_only"
    # Optional retention days (Retell documented range); blank = unset
    retell_data_storage_retention_days: int | None = None

    @property
    def target_url(self) -> str:
        return (self.pointcare_url or "").strip() or _DEFAULT_ADD_MEMBER_URL

    @property
    def tool_auth_token(self) -> str:
        """Token Retell must send on /webhooks/retell/tool."""
        return (
            (self.pointcare_tool_token or "").strip()
            or (self.retell_tool_callback_token or "").strip()
        )


def retell_llm_websocket_url(settings: Settings | None = None) -> str:
    """wss URL Retell opens per call: {url}/{call_id}."""
    settings = settings or get_settings()
    explicit = (settings.retell_llm_websocket_url or "").strip().rstrip("/")
    if explicit:
        return explicit
    raw = (settings.retell_webhook_url or "").strip()
    if not raw:
        return ""
    from urllib.parse import urlparse

    parsed = urlparse(raw)
    if not parsed.netloc:
        return ""
    scheme = "wss" if parsed.scheme in ("https", "wss") else "ws"
    return f"{scheme}://{parsed.netloc}/llm-websocket"


@lru_cache
def get_settings() -> Settings:
    return Settings()
