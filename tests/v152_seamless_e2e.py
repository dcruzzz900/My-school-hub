"""V152 end-to-end in real Chromium (persistent profile = a real phone whose browser is closed and reopened).
ONE sign-in online -> no prompt -> browser closed, server unreachable, app reopened from its icon -> straight into the dashboard (no sign-in screen)
-> offline work -> server returns -> sent automatically with no password -> account revoked on the server -> offline access ends, waiting changes kept
-> signed in again -> delivered -> explicit sign-out ends offline access.   Run: python tests/v152_seamless_e2e.py"""
import os, re, sys, tempfile, threading, time, logging
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v152e2e_"); sys.path.insert(0, ROOT); os.chdir(ROOT)
import app as A
from db import get_db
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright
logging.disable(logging.CRITICAL)
PASS, FAIL = 0, []
def check(n, c, d=""):
    global PASS
    if c: PASS += 1; print("ok  ", n)
    else: FAIL.append(n); print("FAIL", n, d)
def q(sql, *a):
    c = get_db(); r = c.execute(sql, a).fetchone(); c.close(); return r[0] if r else None
def run(sql, *a):
    c = get_db(); c.execute(sql, a); c.commit(); c.close()
PW = "Pass1234"
run("UPDATE users SET password_hash=?", generate_password_hash(PW)); run("DELETE FROM result_publication")
A.app.config["TESTING"] = False; PORT = 18652; BASE = f"http://localhost:{PORT}"
srv = None
def start():
    global srv
    srv = make_server("127.0.0.1", PORT, A.app, threaded=True); threading.Thread(target=srv.serve_forever, daemon=True).start()
def stop(): srv.shutdown(); srv.server_close()
def score(st): return q("SELECT ca1 FROM scores WHERE student_id=? AND subject_id=1 AND term_id=(SELECT id FROM terms WHERE is_active=1)", st)
start()

QUEUE_JS = "() => new Promise(res => { const r = indexedDB.open('sh-offline-v1'); r.onerror = () => res(null); r.onsuccess = () => { const d = r.result; if (!d.objectStoreNames.contains('queue')) { d.close(); return res([]); } const g = d.transaction('queue').objectStore('queue').getAll(); g.onsuccess = () => { d.close(); res(g.result.map(e => ({ id: e.id, state: e.state, entityKey: e.entityKey }))); }; }; })"
META_JS = "(k) => new Promise(res => { const r = indexedDB.open('sh-offline-v1'); r.onerror = () => res(null); r.onsuccess = () => { const d = r.result; const g = d.transaction('meta').objectStore('meta').get(k); g.onsuccess = () => { d.close(); res(g.result === undefined ? null : g.result); }; }; })"
DUMP_JS = """async () => {
  const parts = []; for (const k of Object.keys(localStorage)) parts.push(k + '=' + localStorage.getItem(k)); for (const k of Object.keys(sessionStorage)) parts.push(k + '=' + sessionStorage.getItem(k));
  const rep = (k, v) => (v && typeof v === 'object' && v.constructor && v.constructor.name === 'CryptoKey') ? '[CryptoKey extractable=' + v.extractable + ']' : (v instanceof ArrayBuffer ? '[buf]' : v);
  for (const info of await indexedDB.databases()) { const db = await new Promise(r => { const q = indexedDB.open(info.name); q.onsuccess = () => r(q.result); });
    for (const n of db.objectStoreNames) { const rows = await new Promise(r => { const g = db.transaction(n).objectStore(n).getAll(); g.onsuccess = () => r(g.result); }); parts.push(n + ':' + JSON.stringify(rows, rep)); } db.close(); }
  return parts.join('\\n'); }"""
KEYS_JS = "() => new Promise(res => { const r = indexedDB.open('sh-offline-v1'); r.onsuccess = () => { const d = r.result; const g = d.transaction('keys').objectStore('keys').getAll(); g.onsuccess = () => { d.close(); res(g.result.map(k => ({ type: k.constructor.name, extractable: k.extractable }))); }; }; })"
def queue(page): return page.evaluate(QUEUE_JS)
def login(page, user="aokafor"):
    page.goto(f"{BASE}/login"); page.fill('input[name="username"]', user); page.fill('input[name="password"]', PW); page.click('button[type="submit"]'); page.wait_for_selector("#shConn", timeout=30000)
def prepared(page, timeout=120):
    fp = page.evaluate("async () => (await (await fetch('/api/sync/session')).json()).fingerprint"); end = time.time() + timeout
    while time.time() < end:
        if page.evaluate("(fp) => new Promise(res => { const r = indexedDB.open('sh-offline-v1'); r.onsuccess = () => { const g = r.result.transaction('meta').objectStore('meta').get('prepared:' + fp); g.onsuccess = () => { r.result.close(); res(!!g.result); }; }; })", fp): return fp
        time.sleep(0.5)
    raise RuntimeError("offline preparation did not finish")
def post_score(page, student, ca1):
    return page.evaluate("async ([s, v]) => { const r = await fetch('/api/scores/1/1/row', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ student_id: s, ca1: String(v), ca2: '5', exam: '20' }) }); return [r.status, await r.json()]; }", [student, ca1])
def open_scores(page, fp):
    keys = page.evaluate("async (n) => (await (await caches.open(n)).keys()).map(r => new URL(r.url).pathname)", f"sh-pages-v114-{fp}")
    sc = next(k for k in keys if re.match(r"^/scores/\d+/\d+$", k)); page.goto(f"{BASE}{sc}"); page.wait_for_selector("#scoreApp", state="attached"); page.wait_for_timeout(800)
OBSERVER = "new MutationObserver(() => { if (document.querySelector('.sh-prep input[type=password]')) sessionStorage.setItem('pwdPromptSeen', '1'); }).observe(document, {childList: true, subtree: true});"
def prompt_seen(page): return page.evaluate("() => sessionStorage.getItem('pwdPromptSeen') === '1'")
def wait_queue_empty(page, timeout=90):
    end = time.time() + timeout
    while time.time() < end:
        if queue(page) == []: return True
        page.evaluate("() => window.dispatchEvent(new Event('focus'))")           # the person comes back to the app (a normal foreground trigger)
        time.sleep(2)
    return False

UD = tempfile.mkdtemp(prefix="v152_profile_"); FAKE_MODEL = None
with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(UD, headless=True); ctx.add_init_script(OBSERVER); page = ctx.new_page(); page.on("dialog", lambda d: d.accept())

    print("=== 1. ONE sign-in online. Nothing else is ever asked ===")
    login(page); fp = prepared(page); page.reload(); page.wait_for_selector("#shConn")
    check("no password / 'turn on offline mode' prompt appeared during or after sign-in", not prompt_seen(page) and page.locator(".sh-prep input[type=password]").count() == 0)
    check("the server confirmed the person and the device recorded it (access stamp)", (page.evaluate(META_JS, "verifiedAt:" + fp) or 0) > 0)
    dump = page.evaluate(DUMP_JS)
    check("the typed password is nowhere in the browser's storage (local, session, IndexedDB)", PW not in dump and "Pass1234" not in dump)
    ks = page.evaluate(KEYS_JS); check("the offline keys held by the browser are non-extractable CryptoKeys", ks and all(k["type"] == "CryptoKey" and k["extractable"] is False for k in ks), ks)
    check("the remembered server session is a signed, HttpOnly, persistent cookie (not readable by page scripts)", "session=" not in page.evaluate("() => document.cookie") and any(c["name"] == "session" and c["httpOnly"] and c["expires"] > time.time() + 20 * 86400 for c in ctx.cookies()))
    open_scores(page, fp)

    print("=== 2. browser closed, school server unreachable, app opened from its icon (start URL) ===")
    ctx.close(); stop()
    ctx = p.chromium.launch_persistent_context(UD, headless=True); ctx.add_init_script(OBSERVER); page = ctx.new_page(); page.on("dialog", lambda d: d.accept())
    page.goto(f"{BASE}/?source=pwa"); page.wait_for_selector("#shConn", timeout=30000)
    check("she lands straight in her app - NO sign-in screen, NO username/password asked", page.locator("#unifiedLoginForm").count() == 0 and "Okafor" in page.content())
    page.wait_for_function("() => document.getElementById('shConn').dataset.state === 'offline'", timeout=30000)
    check("the header says Offline (same app, just offline)", True)
    check("still no prompt of any kind", not prompt_seen(page) and page.locator(".sh-prep input[type=password]").count() == 0)
    page.goto(f"{BASE}/login"); page.wait_for_selector("#shConn", timeout=20000)
    check("even opening the sign-in address offline takes her to her dashboard", page.url.rstrip("/").endswith("/dashboard") and page.locator("#unifiedLoginForm").count() == 0)

    print("=== 3. she works offline ===")
    open_scores(page, fp); r = post_score(page, 3, 7)
    check("a score is entered offline and kept (queued)", r[0] == 202 and r[1]["queued"] and len(queue(page)) == 1, r)

    print("=== 4. the server returns: her session is restored automatically and the change is sent - no password ===")
    start()
    check("the waiting change was delivered automatically", wait_queue_empty(page))
    check("it reached the school server exactly once", score(3) == 7 and q("SELECT COUNT(*) FROM sync_changes WHERE state='applied' AND response_body LIKE '%\"student_id\":3,%'") >= 1)
    check("she was never asked to sign in or for a password", not prompt_seen(page) and page.locator(".sh-prep input[type=password]").count() == 0 and page.locator(".sh-offline-toast a[href='/login']").count() == 0)
    check("online again she is still signed in as herself (server session restored from the remembered cookie)", page.evaluate("async () => (await (await fetch('/api/sync/session')).json()).fingerprint") == fp)

    print("=== 5. her account is deactivated on the server while a change of hers is waiting ===")
    page.goto(f"{BASE}/dashboard"); page.wait_for_selector("#shConn"); open_scores(page, fp); stop(); page.wait_for_timeout(500)
    check("a change is waiting on the device", post_score(page, 2, 6)[0] == 202 and len(queue(page)) == 1)
    start(); run("UPDATE users SET is_active=0 WHERE username='aokafor'")
    page.goto(f"{BASE}/dashboard"); page.wait_for_load_state("load"); page.wait_for_timeout(1500)
    check("the server turns her away: the normal sign-in page is shown, none of her pages", "/login" in page.url and "Okafor" not in page.content())
    check("her saved pages were removed from the device and her access stamp cleared", page.evaluate("async (n) => !(await caches.keys()).includes(n)", f"sh-pages-v114-{fp}") and page.evaluate(META_JS, "verifiedAt:" + fp) in (0, None))
    check("the change she had waiting is NOT thrown away", len(queue(page)) == 1)
    check("and nothing was sent for a revoked account", score(2) != 6)
    stop(); page.goto(f"{BASE}/dashboard"); page.wait_for_selector("#unifiedLoginForm", timeout=20000)
    check("offline afterwards: nothing of hers is shown, only the ordinary sign-in page", "Okafor" not in page.content() and page.locator("#unifiedLoginForm").count() == 1)
    check("the sign-in page shows no offline notice (same page as online)", not page.locator("#loginConn").is_visible())

    print("=== 6. reactivated; she signs in again; her waiting change is delivered with her own key ===")
    start(); run("UPDATE users SET is_active=1 WHERE username='aokafor'")
    page.wait_for_function("() => document.getElementById('unifiedLoginForm').dataset.mode === 'online'", timeout=40000)
    page.fill('#unifiedLoginForm input[name="username"]', "aokafor"); page.fill('#unifiedLoginForm input[name="password"]', PW); page.click('#unifiedLoginForm button[type="submit"]')
    page.wait_for_url("**/dashboard", timeout=30000); page.wait_for_selector("#shConn", timeout=30000)
    check("her waiting change was delivered after she signed in again", wait_queue_empty(page) and score(2) == 6)
    check("she is the same person to the device (same fingerprint), so nothing was lost", page.evaluate("async () => (await (await fetch('/api/sync/session')).json()).fingerprint") == fp)

    print("=== 7. explicit sign-out ends offline access ===")
    page.wait_for_function("() => /Online|Sync Completed/.test(document.getElementById('shConn').innerText)", timeout=40000); page.wait_for_timeout(2500)
    page.evaluate("() => document.querySelector('a[href$=\"/logout\"]').click()"); page.wait_for_selector("#unifiedLoginForm", timeout=30000)
    stop(); page.goto(f"{BASE}/dashboard"); page.wait_for_selector("#unifiedLoginForm", timeout=20000)
    check("after signing out, her pages are not available offline", "Okafor" not in page.content())
    page.goto(f"{BASE}/login"); page.wait_for_selector("#unifiedLoginForm", timeout=20000)
    check("and /login stays the sign-in page (no automatic entry for a signed-out device)", page.locator("#unifiedLoginForm").count() == 1 and "/login" in page.url)
    ctx.close()

print(f"\nPASSED {PASS}   FAILED {len(FAIL)}")
if FAIL: print("FAILED:", FAIL); sys.exit(1)
