import os

import pytest

# Fail-closed auth tests need a token configured.
os.environ.setdefault("POINTCARE_API_TOKEN", "test-token-please-change")
os.environ.setdefault("POINTCARE_TOOL_TOKEN", "test-tool-token-please-change")
os.environ.setdefault("RETELL_API_KEY", "test-retell-key")
os.environ.setdefault("CAPTURE_ERROR_SCREENSHOTS", "false")
os.environ.setdefault("RETELL_DATA_STORAGE_SETTING", "basic_attributes_only")
# Unit tests exercise the HTTP submit_field path unless a test opts into Custom LLM.
os.environ.setdefault("USE_CUSTOM_LLM", "false")


@pytest.fixture(autouse=True)
def _clear_settings_cache():
    from app.config import get_settings
    from app.live_session import get_live_session

    get_settings.cache_clear()
    sess = get_live_session()
    sess.call_id = ""
    sess.page = None
    sess.url = ""
    sess.opened_at = ""
    sess.status = "idle"
    sess.error = ""
    sess.fill_in_progress = False
    sess.form_ready = False
    sess.form_ready_url = ""
    sess.pending_dob = ""
    sess.pending_dob_spoken = ""
    sess.history.clear()
    yield
    get_settings.cache_clear()
