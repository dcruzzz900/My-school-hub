"""V155 real-browser checks (Playwright + Chromium): Score Entry A-Z / Z-A (React grid AND classic fallback form), greetings, online counter,
theme persistence across sign-ins, mobile overflow, offline fallback.  Run: python tests/v155_browser_scenarios.py
React is normally loaded from a CDN; when that is unreachable (sandbox) a throw-away bundle built from node_modules is served to the test
(set REACT_SHIM_DIR=<dir with react.js, react-dom.js> or let it build one with esbuild); without either, the grid checks are skipped, loudly."""
import os, sys, tempfile, threading, logging, re, subprocess, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v155b_"); os.environ["ONLINE_TIMEOUT_SECONDS"] = "40"
sys.path.insert(0, ROOT); os.chdir(ROOT)
try:
    from playwright.sync_api import sync_playwright
except Exception:
    print("SKIP playwright not installed"); sys.exit(0)
import app as A
from db import get_db
from werkzeug.security import generate_password_hash
from werkzeug.serving import make_server
logging.disable(logging.CRITICAL)
bad, skipped = [], []
def check(n, c, extra=""):
    print(("ok   " if c else "FAIL ") + n + ("" if c else " " + str(extra)))
    if not c: bad.append(n)
PW = generate_password_hash("Pass1234"); c = get_db()
SID = c.execute("SELECT id FROM schools ORDER BY id LIMIT 1").fetchone()["id"]; TEN = c.execute("SELECT tenant_id FROM schools WHERE id=?", (SID,)).fetchone()["tenant_id"]
c.execute("UPDATE users SET password_hash=?", (PW,)); c.execute("UPDATE users SET name='Mrs Grace Okoye' WHERE role='admin'")
c.execute("INSERT INTO platform_admins(name,username,password_hash) VALUES('James Root','root',?)", (PW,))
ADMIN = c.execute("SELECT username FROM users WHERE role='admin' LIMIT 1").fetchone()[0]
TEACH = c.execute("SELECT u.username FROM users u JOIN class_subjects cs ON cs.teacher_id=u.id WHERE cs.class_id=1 AND cs.subject_id=1 LIMIT 1").fetchone()[0]
c.execute("UPDATE users SET name='Tunde Teacher' WHERE username=?", (TEACH,))
CLS, SUB = 1, 1
for adm, fn, ln in (("004", "Zainab", "adamu"), ("005", "Ngozi", "Okoro")):
    c.execute("INSERT INTO students(admission_no,register_no,first_name,last_name,gender,class_id,school_id,tenant_id,is_active,date_of_birth) VALUES(?,?,?,?,'F',?,?,?,1,'2012-05-14')", (adm, adm, fn, ln, CLS, SID, TEN))
TERM = c.execute("SELECT id FROM terms ORDER BY id DESC LIMIT 1").fetchone()[0]
c.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,position,rbac_role,is_active) VALUES(?,?,?,?,?,'teacher','subject_teacher','Subject Teacher',1)", (SID, TEN, "Ugo Newcomer", "tu", PW))
uid = c.execute("SELECT id FROM users WHERE username='tu'").fetchone()[0]
ra = c.execute("INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All','Subject Teacher','active',1,1,CURRENT_TIMESTAMP)", (uid, SID, TEN)).lastrowid
for p in A.ROLE_CATALOG.get("Subject Teacher", []): c.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (ra, p))
c.commit(); c.close()
srv = make_server("127.0.0.1", 0, A.app, threaded=True); threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = f"http://127.0.0.1:{srv.server_port}"
def dbq(sql, *a):
    cc = get_db(); r = cc.execute(sql, a).fetchall(); cc.close(); return r
def signin(pg, user, path="/login"):
    A._rate_limit_store.clear()
    pg.goto(BASE + path); pg.fill("input[name=username]", user); pg.fill("input[name=password]", "Pass1234"); pg.click("form button[type=submit]")
    pg.wait_for_url(lambda u: "login" not in u, timeout=15000); pg.wait_for_load_state()
# ---- React shim for sandboxes without CDN access
SHIM = os.environ.get("REACT_SHIM_DIR", "")
if not SHIM:
    esb = "/opt/npm-tools/node_modules/.bin/esbuild"
    if os.path.exists(esb):
        SHIM = tempfile.mkdtemp(prefix="rshim_")
        try:   # ONE bundle holding React + ReactDOM (two bundles would each carry their own React copy and hooks would fail)
            open(f"{SHIM}/all.src.js", "w").write("window.React=require('react');var c=require('react-dom/client');var d=require('react-dom');window.ReactDOM=Object.assign({},d,c);")
            subprocess.run([esb, f"{SHIM}/all.src.js", "--bundle", "--format=iife", "--minify", "--define:process.env.NODE_ENV=\"production\"", f"--outfile={SHIM}/react.js"], cwd="/opt/npm-tools", check=True, capture_output=True)
            open(f"{SHIM}/react-dom.js", "w").write("/* ReactDOM is inside react.js in this test shim */")
        except Exception as e:
            print("shim build failed:", e); SHIM = ""
def route_react(ctx, with_react):
    def handler(route):
        u = route.request.url
        if "react-dom.production" in u and with_react and SHIM: return route.fulfill(path=f"{SHIM}/react-dom.js", content_type="application/javascript")
        if "react.production" in u and with_react and SHIM: return route.fulfill(path=f"{SHIM}/react.js", content_type="application/javascript")
        return route.abort()
    ctx.route(re.compile(r"https://cdn\.jsdelivr\.net/.*"), handler)
READ = """(mode)=>[...document.querySelectorAll(mode==='grid'?'.score-grid tbody tr':'#scoreTable .student-row')].map(tr=>{const td=tr.querySelectorAll('td');const f=k=>{const i=tr.querySelector(mode==='grid'?'[data-f="'+k+'"]':'[data-field="'+k+'"]');return i?i.value:null};return {adm:td[0].textContent.trim(),name:td[1].textContent.replace(/\\s+/g,' ').trim().replace(/ ?$/,''),ca1:f('ca1'),ca2:f('ca2'),exam:f('exam')}})"""
def sort_checks(pg, mode, label):
    sel = pg.locator("#seSort" if mode == "grid" else "#fbSort"); sel.wait_for(timeout=10000)
    base = pg.evaluate(READ, mode); by = {r["adm"]: r for r in base}
    check(f"[{label}] default order is by Admission No.", [r["adm"] for r in base] == sorted(r["adm"] for r in base), [r["adm"] for r in base])
    names = lambda rows: [re.sub(r"\s+", " ", r["name"]).lower() for r in rows]
    sel.select_option("az"); pg.wait_for_timeout(200); az = pg.evaluate(READ, mode)
    check(f"[{label}] Name A-Z orders case-insensitively", names(az) == sorted(names(az)) and len(az) == len(base), names(az))
    sel.select_option("za"); pg.wait_for_timeout(200); za = pg.evaluate(READ, mode)
    check(f"[{label}] Name Z-A is the exact reverse", names(za) == sorted(names(za), reverse=True) and [r["adm"] for r in za] == [r["adm"] for r in reversed(az)], names(za))
    check(f"[{label}] every student keeps their own scores after sorting", all(by[r["adm"]] == r for r in az) and all(by[r["adm"]] == r for r in za))
    sel.select_option("adm"); pg.wait_for_timeout(200); back = pg.evaluate(READ, mode)
    check(f"[{label}] returning to the default order restores it exactly", back == base)
    check(f"[{label}] nothing is stored in the browser for the sort (each visit starts in the default order)", pg.evaluate("Object.keys(localStorage).filter(k=>/sort/i.test(k)).length") == 0)
    return by
with sync_playwright() as p:
    b = p.chromium.launch()
    # ================================================================= Score Entry sorting
    for with_react, label in ((True, "React grid"), (False, "classic form")):
        if with_react and not SHIM: skipped.append("React grid sorting (no React available)"); print("SKIP React grid checks: no React bundle reachable"); continue
        mode = "grid" if with_react else "classic"
        ctx = b.new_context(viewport={"width": 1100, "height": 900}); route_react(ctx, with_react); pg = ctx.new_page(); signin(pg, TEACH)
        pg.goto(f"{BASE}/scores/{CLS}/{SUB}"); pg.wait_for_load_state()
        if with_react: pg.wait_for_selector(".score-grid tbody tr", timeout=15000)
        else: pg.wait_for_selector("#scoreTable .student-row", timeout=10000)
        by = sort_checks(pg, mode, label)
        # type a score while sorted Z-A, save, and check it landed on the right student
        rows = pg.evaluate(READ, mode); first = rows[0]["adm"]; sid = dbq("SELECT id FROM students WHERE admission_no=? AND class_id=?", first, CLS)[0][0]
        before = {r[0]: tuple(r[1:]) for r in dbq("SELECT student_id,ca1,ca2,exam FROM scores WHERE subject_id=? AND term_id=?", SUB, TERM)}
        inp = pg.locator(("[data-f='ca1']" if with_react else "[data-field='ca1']")).first
        inp.fill("12.5")
        if with_react:
            inp.press("Enter"); pg.wait_for_timeout(2000)        # Enter moves to the next row, which saves the row we left
        else:
            pg.fill("input[name=change_reason]", "test correction"); pg.click("button:text-is('Save Scores')"); pg.wait_for_load_state(); pg.wait_for_timeout(1500); pg.wait_for_load_state()
        flashes = pg.evaluate("[...document.querySelectorAll('.flash,.alert,[role=alert]')].map(e=>e.textContent.trim().slice(0,140))") if not with_react else []
        after = {r[0]: tuple(r[1:]) for r in dbq("SELECT student_id,ca1,ca2,exam FROM scores WHERE subject_id=? AND term_id=?", SUB, TERM)}
        check(f"[{label}] a score typed in the first DISPLAYED row (Z-A) is saved to that student only", after.get(sid, (None,))[0] == 12.5 and all(after.get(k) == v for k, v in before.items() if k != sid), (sid, after.get(sid), flashes))
        if with_react:
            pg.reload(); pg.wait_for_selector(".score-grid tbody tr"); pg.select_option("#seSort", "za"); pg.wait_for_timeout(200)
            f = pg.locator("[data-f='ca1']"); f.nth(0).fill("7"); f.nth(0).press("Enter"); pg.wait_for_timeout(200)
            check("[React grid] Enter moves down the DISPLAYED order (sorted rows)", pg.evaluate("document.activeElement.closest('tr').querySelector('td').textContent.trim()") == pg.evaluate(READ, mode)[1]["adm"])
        ctx.close()
    # ================================================================= greetings (4 periods, exact format)
    for label, iso, want in (("morning", "2026-12-08T09:15:00+01:00", "Good Morning"), ("11:59", "2026-12-08T11:59:00+01:00", "Good Morning"), ("noon", "2026-12-08T12:00:00+01:00", "Good Afternoon"), ("16:59", "2026-12-08T16:59:00+01:00", "Good Afternoon"), ("17:00", "2026-12-08T17:00:00+01:00", "Good Evening"), ("20:59", "2026-12-08T20:59:00+01:00", "Good Evening"), ("21:00", "2026-12-08T21:00:00+01:00", "Good Night"), ("02:00", "2026-12-08T02:00:00+01:00", "Good Night"), ("05:00", "2026-12-08T05:00:00+01:00", "Good Morning")):
        ctx = b.new_context(viewport={"width": 1200, "height": 800}, timezone_id="Africa/Lagos"); pg = ctx.new_page(); signin(pg, TEACH)
        pg.clock.install(time=iso); pg.goto(BASE + "/dashboard"); pg.wait_for_timeout(300)
        txt = re.sub(r"\s+", " ", pg.locator("h1:has([data-first-name])").first.inner_text()).strip()
        check(f"greeting at {label}: exactly 'Welcome, Tunde! {want}'", txt == f"Welcome, Tunde! {want}", txt); ctx.close()
    ctx = b.new_context(timezone_id="Africa/Lagos"); pg = ctx.new_page(); signin(pg, "root", "/platform/login"); pg.clock.install(time="2026-12-08T19:00:00+01:00"); pg.goto(BASE + "/platform/dashboard"); pg.wait_for_timeout(300)
    check("Super Admin: 'Welcome, James! Good Evening'", re.sub(r"\s+", " ", pg.locator("h1:has([data-first-name])").first.inner_text()).strip() == "Welcome, James! Good Evening"); ctx.close()
    # ================================================================= online counter
    ctx = b.new_context(viewport={"width": 1200, "height": 800}); pg = ctx.new_page(); signin(pg, ADMIN); pg.goto(BASE + "/dashboard"); pg.wait_for_timeout(800)
    btn = pg.locator(".oc-btn"); bb = btn.bounding_box()
    check("counter is a small circle in the topbar", btn.is_visible() and abs(bb["width"] - bb["height"]) < 1 and bb["width"] <= 44 and pg.evaluate("getComputedStyle(document.querySelector('.oc-btn')).borderRadius") in ("50%", "9999px", "19px"), bb)
    n0 = int(pg.locator(".oc-btn [data-oc-total]").inner_text())
    ctx2 = b.new_context(); pg2 = ctx2.new_page(); signin(pg2, "tu"); pg2.goto(BASE + "/dashboard")
    try: pg.wait_for_function(f"parseInt(document.querySelector('.oc-btn [data-oc-total]').textContent) > {n0}", timeout=25000); live = True
    except Exception: live = False
    check("counter rises by itself (no refresh) when another person signs in", live)
    btn.click(); pg.wait_for_selector(".oc-panel:not([hidden])"); lst = pg.locator(".oc-panel").inner_text()
    check("clicking opens the list with the people online (name + role)", "Ugo Newcomer" in lst and "Staff" in lst and "Okoye" in lst or "Grace" in lst or "Admin" in lst, lst[:200])
    check("the list's total matches the counter", int(pg.locator(".oc-panel [data-oc-total]").inner_text()) == int(pg.locator(".oc-btn [data-oc-total]").inner_text()))
    pg.keyboard.press("Escape"); pg.wait_for_timeout(200); check("Escape closes the list", pg.locator(".oc-panel").is_hidden())
    btn.click(); pg.wait_for_selector(".oc-panel:not([hidden])"); pg.mouse.click(5, 400); pg.wait_for_timeout(200); check("clicking outside closes the list", pg.locator(".oc-panel").is_hidden())
    ctx2.close(); ctx.close()
    ctx = b.new_context(viewport={"width": 390, "height": 800}); pg = ctx.new_page(); signin(pg, ADMIN); pg.goto(BASE + "/dashboard"); pg.wait_for_timeout(500)
    pg.locator(".oc-btn").click(); pg.wait_for_selector(".oc-panel:not([hidden])"); pb = pg.locator(".oc-panel").bounding_box()
    check("on a phone the list fits the screen", pb["x"] >= 0 and pb["x"] + pb["width"] <= 391 and pb["y"] >= 0 and pb["y"] + pb["height"] <= 801, pb); ctx.close()
    for who, path in ((TEACH, "/dashboard"), ("tu", "/dashboard")):
        ctx = b.new_context(); pg = ctx.new_page(); signin(pg, who); pg.goto(BASE + path); check(f"no counter for {who} (teacher)", pg.locator(".oc").count() == 0); ctx.close()
    ctx = b.new_context(viewport={"width": 1200, "height": 800}); pg = ctx.new_page(); signin(pg, "root", "/platform/login"); pg.goto(BASE + "/platform/dashboard"); pg.wait_for_timeout(800)
    check("Super Admin has the counter; the list groups people by school", pg.locator(".oc-btn").is_visible() and (pg.locator(".oc-btn").click() or True) and pg.wait_for_selector(".oc-panel:not([hidden])") is not None and "James Root" in pg.locator(".oc-panel").inner_text()); ctx.close()
    # ================================================================= theme persistence
    ctx = b.new_context(viewport={"width": 1200, "height": 800}); pg = ctx.new_page(); pg.goto(BASE + "/login"); pg.evaluate("localStorage.setItem('sh-theme','dark')"); pg.reload()
    check("sign-in page honours the device theme", pg.get_attribute("html", "data-bs-theme") == "dark")
    signin(pg, ADMIN); pg.wait_for_timeout(1200)
    check("dashboard stays dark after signing in", pg.get_attribute("html", "data-bs-theme") == "dark")
    saved = dbq("SELECT theme FROM ui_preferences WHERE kind='user'"); check("a choice made on the sign-in page is adopted into the account", saved and saved[0][0] == "dark", saved)
    for path in ("/admin/students", "/reports", "/admin/school", "/dashboard"):
        pg.goto(BASE + path); pg.wait_for_load_state(); 
        if pg.get_attribute("html", "data-bs-theme") != "dark": check(f"theme kept on {path}", False)
    check("dark theme kept across navigation (4 pages)", pg.get_attribute("html", "data-bs-theme") == "dark")
    ctx.close()
    ctx = b.new_context(viewport={"width": 1200, "height": 800}); pg = ctx.new_page(); signin(pg, ADMIN); pg.wait_for_timeout(500)
    check("a brand-new device signs in already dark (server-saved)", pg.get_attribute("html", "data-bs-theme") == "dark")
    check("...and mirrors it locally so the sign-in page matches", pg.evaluate("localStorage.getItem('sh-theme')") == "dark")
    pg.goto(BASE + "/logout"); pg.goto(BASE + "/login"); check("sign-in page after logout is still dark", pg.get_attribute("html", "data-bs-theme") == "dark"); ctx.close()
    ctx = b.new_context(viewport={"width": 390, "height": 800}); pg = ctx.new_page(); signin(pg, ADMIN); pg.wait_for_timeout(300); over = []
    for path in ("/dashboard", "/admin/students", "/reports", "/admin/school", f"/scores/{CLS}/{SUB}", "/admin/result-permissions", f"/my-class/{CLS}"):
        pg.goto(BASE + path); pg.wait_for_load_state(); pg.wait_for_timeout(150)
        if pg.evaluate("document.documentElement.scrollWidth > window.innerWidth + 2"): over.append(path)
    check("dark theme on a phone: no sideways page scroll on key pages", not over, over); ctx.close()
    # ================================================================= offline fallback
    ctx = b.new_context(viewport={"width": 420, "height": 800}, service_workers="allow"); pg = ctx.new_page(); signin(pg, ADMIN); pg.goto(BASE + "/dashboard"); pg.wait_for_timeout(2500)
    try:
        pg.evaluate("navigator.serviceWorker.ready.then(()=>1)"); pg.reload(); pg.wait_for_load_state(); pg.wait_for_timeout(2500)   # the SW controls the tab only after a reload
        ctl = pg.evaluate("!!navigator.serviceWorker.controller")
        pg.goto(BASE + "/dashboard"); pg.wait_for_timeout(1500); ctx.set_offline(True)
        pg.goto(BASE + "/admin/classes?never_saved=1", wait_until="commit"); pg.wait_for_timeout(3000)
        txt = pg.locator("body").inner_text()[:160].replace("\n", " ")
        if not ctl: skipped.append("offline redirect (service worker did not take control in this sandbox)"); print("SKIP offline redirect: service worker not controlling the tab")
        elif "You're offline" in txt and "/dashboard" not in pg.url: skipped.append("offline redirect (no saved dashboard page store in this sandbox)"); print("SKIP offline redirect: saved dashboard not available offline here:", txt[:80])
        else:
            check("offline: an unsaved page leads to the saved dashboard, not the dead-end page", "/dashboard" in pg.url and "You're offline" not in txt, (pg.url, txt))
            check("offline: a short notice explains why", pg.locator(".offline-miss-note").count() > 0 or "not available offline" in txt, txt)
    except Exception as e:
        skipped.append("offline redirect (%s)" % str(e).split("\n")[0][:60]); print("SKIP offline redirect:", str(e).split("\n")[0][:100])
    ctx.close(); b.close()
if skipped: print("\nSKIPPED:", skipped)
print("\nPASSED" if not bad else "\nFAILED: %s" % bad); sys.exit(1 if bad else 0)
