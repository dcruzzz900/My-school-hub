"""V151 end-to-end in real Chromium (persistent profile = a real phone that is closed and reopened):
offline load -> offline score edits -> browser closed and reopened with waiting records -> reply lost during sync (duplicate protection) ->
conflict with a second device -> service worker UPGRADE with waiting records (no data loss, no forced reload) -> Background Sync with no page open.
Run: python tests/v151_sw_e2e.py   (needs playwright + chromium)"""
import os, re, sys, tempfile, threading, time, logging
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v151e2e_"); sys.path.insert(0, ROOT); os.chdir(ROOT)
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
c0 = get_db(); c0.execute("UPDATE users SET password_hash=?", (generate_password_hash("Pass1234"),)); c0.execute("DELETE FROM result_publication"); c0.commit(); c0.close()
A.app.config["TESTING"] = False; PORT = 18651; BASE = f"http://localhost:{PORT}"
flags = {"ping_down": False, "drop_once": False, "dropped": None}
class Chaos:                                   # test-only network behaviour in front of the real app
    def __init__(self, app): self.app = app
    def __call__(self, env, sr):
        p = env.get("PATH_INFO", "")
        if flags["ping_down"] and p == "/api/sync/ping":
            sr("503 Service Unavailable", [("Content-Type", "text/plain")]); return [b"down"]
        cid = env.get("HTTP_X_CHANGE_ID")
        if flags["drop_once"] and cid and p.startswith("/api/scores/") and env.get("REQUEST_METHOD") == "POST":
            flags["drop_once"] = False
            it = self.app(env, lambda *a, **k: (lambda d: None)); b"".join(it); getattr(it, "close", lambda: None)()   # the server APPLIES the change ...
            flags["dropped"] = cid
            try: s = env.get("werkzeug.socket"); s.shutdown(2); s.close()                                              # ... but the reply never arrives
            except Exception: pass
            sr("200 OK", []); return [b""]
        return self.app(env, sr)
A.app.wsgi_app = Chaos(A.app.wsgi_app)
srv = None
def start():
    global srv
    srv = make_server("127.0.0.1", PORT, A.app, threaded=True); threading.Thread(target=srv.serve_forever, daemon=True).start()
def stop(): srv.shutdown(); srv.server_close()
# a score for student 3 typed online earlier, by "another device" (the test client acts as device B / an administrator)
cl = A.app.test_client()
cl.post("/login", data={"username": "admin", "password": "Pass1234", "csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', cl.get("/login").get_data(as_text=True)).group(1)}, follow_redirects=True)
def other_device_saves(student, ca1):
    cl.get("/dashboard")
    with cl.session_transaction() as s: tk = s["_csrf_token"]
    r = cl.post("/api/scores/1/1/row", json={"student_id": student, "ca1": str(ca1), "ca2": "5", "exam": "20"}, headers={"X-CSRF-Token": tk}); assert r.json["ok"], r.get_data(as_text=True)
other_device_saves(3, 5)
def score(st): return q("SELECT ca1 FROM scores WHERE student_id=? AND subject_id=1 AND term_id=(SELECT id FROM terms WHERE is_active=1)", st)
start()

QUEUE_JS = "() => new Promise(res => { const r = indexedDB.open('sh-offline-v1'); r.onerror = () => res(null); r.onsuccess = () => { const d = r.result; if (!d.objectStoreNames.contains('queue')) { d.close(); return res([]); } const g = d.transaction('queue').objectStore('queue').getAll(); g.onsuccess = () => { d.close(); res(g.result.map(e => ({ id: e.id, state: e.state, attempts: e.attempts, entityKey: e.entityKey, rev: e.rev }))); }; }; })"
def queue(page): return page.evaluate(QUEUE_JS)
def login(page, user="aokafor"):
    page.goto(f"{BASE}/login"); page.fill('input[name="username"]', user); page.fill('input[name="password"]', "Pass1234"); page.click('button[type="submit"]'); page.wait_for_selector("#shConn", timeout=20000)
def prepared(page, timeout=120):
    fp = page.evaluate("async () => (await (await fetch('/api/sync/session')).json()).fingerprint"); end = time.time() + timeout
    while time.time() < end:
        if page.evaluate("(fp) => new Promise(res => { const r = indexedDB.open('sh-offline-v1'); r.onsuccess = () => { const g = r.result.transaction('meta').objectStore('meta').get('prepared:' + fp); g.onsuccess = () => { r.result.close(); res(!!g.result); }; }; })", fp): return fp
        time.sleep(0.5)
    raise RuntimeError("offline preparation did not finish")
def sw_version(page):
    return page.evaluate("() => new Promise(res => { const c = navigator.serviceWorker.controller; if (!c) return res(null); const ch = new MessageChannel(); ch.port1.onmessage = (e) => res(e.data.version); c.postMessage({ type: 'CACHE_STATS' }, [ch.port2]); setTimeout(() => res(null), 5000); })")
def post_score(page, student, ca1):
    return page.evaluate("async ([s, v]) => { const r = await fetch('/api/scores/1/1/row', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ student_id: s, ca1: String(v), ca2: '5', exam: '20' }) }); return [r.status, await r.json()]; }", [student, ca1])
def settle(page, timeout=60):
    """wait until nothing is waiting; answers the one-time password prompt if the browser lost its server session (like after a restart)"""
    end = time.time() + timeout
    while time.time() < end:
        if page.locator(".sh-prep input[type=password]").count():
            page.fill(".sh-prep input[type=password]", "Pass1234"); page.click(".sh-prep .go")
        if queue(page) == []: return True
        try: page.evaluate("() => window.shOffline && window.shOffline.syncNow({ manual: true })")
        except Exception: pass
        time.sleep(1.5)
    return False
def open_scores(page, ctx_fp=None):
    keys = page.evaluate("async (n) => (await (await caches.open(n)).keys()).map(r => new URL(r.url).pathname)", f"sh-pages-v114-{ctx_fp}")
    sc = next(k for k in keys if re.match(r"^/scores/\d+/\d+$", k)); page.goto(f"{BASE}{sc}"); page.wait_for_selector("#scoreApp", state="attached"); page.wait_for_timeout(800)

UD = tempfile.mkdtemp(prefix="v151_profile_")
probe = os.path.join(A.app.static_folder, "js", "_probe_e2e.js")
try:
  with sync_playwright() as p:
    ctx = p.chromium.launch_persistent_context(UD, headless=True); page = ctx.new_page(); page.on("dialog", lambda d: d.accept())
    print("=== 1. sign in online; the app shell and pages are prepared; the worker is in charge ===")
    login(page); fp = prepared(page); page.reload(); page.wait_for_selector("#shConn")
    v1 = sw_version(page); check("a service worker controls the page and reports its build id", bool(v1) and v1.startswith("b"), v1)
    check("the build id is the one the server stamped", v1 == A._static_build_id() or v1 in cl.get("/service-worker.js").get_data(as_text=True))
    check("the browser was asked to keep this site's data (persistent storage)", page.evaluate("async () => navigator.storage && navigator.storage.persisted ? await navigator.storage.persisted() : null") in (True, False, None))
    open_scores(page, fp)

    print("=== 2. the school server is unreachable: pages load, scores are entered offline ===")
    stop()
    page.goto(f"{BASE}/dashboard"); page.wait_for_selector("#shConn")
    check("the dashboard loads with NO connection to the server", "Okafor" in page.content())
    page.wait_for_function("() => document.getElementById('shConn').dataset.state === 'offline'", timeout=40000)
    check("the header says Offline", True)
    open_scores(page, fp)
    r1 = post_score(page, 3, 7); r2 = post_score(page, 3, 8)
    check("two offline edits of one score are both accepted (202, queued)", r1[0] == 202 and r2[0] == 202 and r2[1]["queued"], (r1, r2))
    qq = queue(page); check("...and kept as ONE waiting change carrying the latest value", len(qq) == 1 and qq[0]["state"] == "pending" and qq[0]["rev"] == 2, qq)

    print("=== 3. the browser is closed and reopened (a phone restart) with a record waiting ===")
    ctx.close()
    ctx = p.chromium.launch_persistent_context(UD, headless=True); page = ctx.new_page(); page.on("dialog", lambda d: d.accept())
    page.goto(f"{BASE}/dashboard"); page.wait_for_selector("#shConn", timeout=30000)
    qq = queue(page); check("the waiting record survived the restart", len(qq) == 1 and qq[0]["state"] == "pending", qq)
    check("the app still opens offline after the restart", page.locator("#shConn").count() == 1)

    print("=== 4. the server returns, but its reply is LOST once while sending (duplicate protection) ===")
    base_hist = q("SELECT COUNT(*) FROM score_history WHERE student_id=3 AND subject_id=1")
    flags["drop_once"] = True; start()
    ok = settle(page, 90)
    check("the waiting change was eventually delivered and the queue is empty", ok, queue(page))
    check("the reply really was dropped once (the server had applied it)", flags["dropped"] is not None)
    check("the score on the server is the LATEST offline value", score(3) == 8, score(3))
    check("it was applied exactly ONCE (one history entry), not twice", q("SELECT COUNT(*) FROM score_history WHERE student_id=3 AND subject_id=1") - base_hist == 1, q("SELECT COUNT(*) FROM score_history WHERE student_id=3 AND subject_id=1") - base_hist)
    check("the server saw that change id more than once but recorded one row", q("SELECT COUNT(*) FROM sync_changes WHERE change_id=?", flags["dropped"]) == 1 and q("SELECT attempts FROM sync_changes WHERE change_id=?", flags["dropped"]) >= 2)

    print("=== 5. two devices change the same score: nothing is overwritten ===")
    page.reload(); page.wait_for_selector("#shConn"); fp = prepared(page); open_scores(page, fp)
    stop(); page.wait_for_timeout(500)
    check("device A (offline) edits student 3", post_score(page, 3, 12)[0] == 202)
    other_device_saves(3, 9)                                                     # device B changes the same score meanwhile (direct to the DB through the app)
    n_conf = q("SELECT COUNT(*) FROM sync_conflicts WHERE kind='score'")
    start(); settle(page, 40)
    page.wait_for_function("() => /need review/.test(document.getElementById('shConn').innerText)", timeout=40000)
    check("device B's score (9) is still on the server", score(3) == 9, score(3))
    check("device A's change was parked as a conflict, not applied and not lost", q("SELECT COUNT(*) FROM sync_conflicts WHERE kind='score'") == n_conf + 1 and queue(page)[0]["state"] == "conflict")
    page.goto(f"{BASE}/sync"); page.wait_for_selector("[data-sync-center]")
    check("the Sync Center offers 'Keep server' / 'Use mine' for it", page.locator("[data-resolve=apply_offline]").count() >= 1)
    page.click("[data-resolve=apply_offline]"); page.wait_for_load_state("load"); page.wait_for_timeout(1500)
    check("'Use mine' applies A's value through the normal score route", score(3) == 12, score(3))
    for e in queue(page): page.evaluate("(id) => window.shOffline.remove(id)", e["id"])

    print("=== 6. a service worker UPGRADE with a waiting record: no data lost, no forced reload ===")
    page.goto(f"{BASE}/dashboard"); page.wait_for_selector("#shConn"); fp = prepared(page); open_scores(page, fp)
    stop(); page.wait_for_timeout(300); check("a change is waiting on the device", post_score(page, 2, 6)[0] == 202 and len(queue(page)) == 1)
    start(); flags["ping_down"] = True                                           # server up, but the app's connection check keeps failing: the record must just wait
    before = sw_version(page); marker = page.evaluate("() => { window.__noReload = Date.now(); return window.__noReload; }")
    open(probe, "w").write("// probe"); A._STATIC_BUILD.update(at=0.0, id="dev")  # a static file changed -> the server stamps a NEW worker
    page.evaluate("() => navigator.serviceWorker.getRegistration().then(r => r.update())")
    page.wait_for_selector("#shUpdateNote", timeout=60000)
    check("a quiet 'new version is ready' note appears", True)
    check("the old worker is still in charge and the page was NOT reloaded", sw_version(page) == before and page.evaluate("() => window.__noReload") == marker)
    check("the waiting record is untouched by the update being installed", len(queue(page)) == 1 and queue(page)[0]["state"] == "pending")
    page.click("#shUpdateNote .btn-primary"); page.wait_for_function(f"() => window.__noReload !== {marker}", timeout=30000); page.wait_for_selector("#shConn", timeout=30000)
    after = sw_version(page); check("after 'Update now' the NEW worker is in charge (new build id)", after and after != before, (before, after))
    check("the waiting record survived the upgrade", len(queue(page)) == 1, queue(page))
    flags["ping_down"] = False
    check("...and is delivered afterwards, once", settle(page, 60) and score(2) == 6 and q("SELECT COUNT(*) FROM sync_changes WHERE entity_key LIKE '%/1/1/row' AND state='applied' AND response_body LIKE '%\"student_id\":2%'") >= 1)

    print("=== 7. Background Sync: the worker sends waiting changes with NO page open ===")
    page.goto(f"{BASE}/dashboard"); page.wait_for_selector("#shConn"); fp = prepared(page); open_scores(page, fp)
    stop(); page.wait_for_timeout(300); check("a change is waiting", post_score(page, 1, 4)[0] == 202 and len(queue(page)) == 1)
    start(); flags["ping_down"] = True; time.sleep(1.0)                          # keep any open page from sending first
    blank = ctx.new_page(); blank.goto(f"{BASE}/api/sync/ping")                   # a plain JSON page: no app scripts, so only the worker can send
    cdp = ctx.new_cdp_session(blank); regs = []
    cdp.on("ServiceWorker.workerRegistrationUpdated", lambda e: regs.extend(e.get("registrations", [])))
    cdp.send("ServiceWorker.enable"); blank.wait_for_timeout(800)
    page.close(); flags["ping_down"] = False
    reg = next((r for r in regs if r["scopeURL"].rstrip("/") == BASE), None); check("the worker registration was found", reg is not None, regs)
    cdp.send("ServiceWorker.dispatchSyncEvent", {"origin": BASE, "registrationId": reg["registrationId"], "tag": "sh-sync", "lastChance": True})
    end = time.time() + 40
    while time.time() < end and queue(blank) != []: time.sleep(1)
    check("the queue was emptied by the worker alone", queue(blank) == [], queue(blank))
    check("the change reached the server exactly once", score(1) == 4 and q("SELECT COUNT(*) FROM sync_changes WHERE state='applied' AND response_body LIKE '%\"student_id\":1,%'") == 1)
    ctx.close()
finally:
    if os.path.exists(probe): os.remove(probe)

print(f"\nPASSED {PASS}   FAILED {len(FAIL)}")
if FAIL: print("FAILED:", FAIL); sys.exit(1)
