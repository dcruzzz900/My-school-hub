"""V152 contract: no plain-text password in browser storage, no password dialog in the normal flow, same sign-in page online and offline."""
import re
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
UI = (ROOT / "static/js/offline/offline-ui.js").read_text(encoding="utf-8")
LOGIN = (ROOT / "static/js/offline/unified-login.js").read_text(encoding="utf-8")
CORE = (ROOT / "static/js/offline/offline-core.js").read_text(encoding="utf-8")
SW = (ROOT / "static/service-worker.js").read_text(encoding="utf-8")


def test_the_password_is_never_put_in_browser_storage():
    assert not re.search(r"setItem\(\s*[\"']sh-login[\"'][^;]*password", UI)           # the old {u, s, p: password} hand-off is gone
    assert "handoff.p" not in UI and "loginForm.elements.password.value" not in UI
    assert not re.search(r"(localStorage|sessionStorage)\.setItem\([^)]*pass", UI + LOGIN + CORE, re.I)


def test_the_normal_flow_has_no_password_dialog():
    start = UI[UI.index("core.setUser(fingerprint).then"):]
    assert "promptUnlock(info)" in start and start.count("promptUnlock(") == 1           # only the rare locked-key-with-waiting-changes recovery
    assert "locked-pending" in start
    body = UI[UI.index("function promptServerLogin"):UI.index("function gate()")]
    assert "type='password'" not in body and 'type="password"' not in body and "serverLogin" not in body
    assert "ensureDeviceAccess" in start and "adoptEnrollment" in start


def test_the_sign_in_page_reads_the_same_online_and_offline():
    m = re.search(r"offline_ok: \"\", offline_new: \"\", offline_https: \"\"", LOGIN)
    assert m, "offline banner texts must be empty"
    assert "Offline —" not in LOGIN.split("var FIRST_TIME")[0]


def test_offline_access_is_bounded_and_revocable():
    assert "verifiedAt:" in SW and "accessOk" in SW and "accessKey" in SW
    assert "Response.redirect" in SW and "/dashboard" in SW
    assert "forgetAccess" in CORE and "flushSignout" in CORE


def test_the_device_key_is_not_extractable():
    assert re.search(r"generateKey\(\{ name: \"AES-GCM\", length: 256 \}, false", CORE)


def test_the_connection_header_and_automatic_sync_wiring_is_intact():
    # these lines drive the Online/Offline chip and every automatic sync trigger; losing them is silent (no error, the header just stops updating)
    for needle in ('core.on("status", render)', "function connectionTick", "function tickLoop", 'window.addEventListener("online", connectionTick)',
                   'window.addEventListener("offline"', 'document.addEventListener("visibilitychange"', 'core.on("queued"', 'core.on("duplicate"'):
        assert needle in UI, needle
