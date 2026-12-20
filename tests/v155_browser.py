"""V155 real-browser checks (Playwright + Chromium): online bubble, greeting bands, Score Entry sorting in the React grid, dark theme on fixed pages.
Run: python tests/v155_browser.py   (skips with exit 0 if Playwright/Chromium is unavailable)"""
import os, sys, tempfile, threading, logging, re
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v155b_"); os.environ["ONLINE_TIMEOUT_SECONDS"] = "60"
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
bad = []
def check(n, c, extra=""):
    print(("ok   " if c else "FAIL ") + n + ("" if c else " " + str(extra)))
    if not c: bad.append(n)
PW = generate_password_hash("Pass1234"); c = get_db()
SID = c.execute("SELECT id FROM schools ORDER BY id LIMIT 1").fetchone()["id"]; TEN = c.execute("SELECT tenant_id FROM schools WHERE id=?", (SID,)).fetchone()["tenant_id"]
c.execute("INSERT INTO platform_admins(name,username,password_hash) VALUES('Augustine Root','root',?)", (PW,))
c.execute("UPDATE users SET password_hash=?, name='Mrs Grace Okoye' WHERE role='admin' AND school_id=?", (PW, SID))
ADMIN = c.execute("SELECT username FROM users WHERE role='admin' AND school_id=?", (SID,)).fetchone()["username"]
def tchr(name, uname):
    u = c.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,position,rbac_role,is_active) VALUES(?,?,?,?,?,'teacher','subject_teacher','Subject Teacher',1)", (SID, TEN, name, uname, PW)).lastrowid
    ra = c.execute("INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All','Subject Teacher','active',1,1,CURRENT_TIMESTAMP)", (u, SID, TEN)).lastrowid
    for p in A.ROLE_CATALOG.get("Subject Teacher", []): c.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (ra, p))
    return u
tt = tchr("James Teacher", "tj"); tchr("Kemi Newcomer", "tk"); tchr("Lara Newcomer", "tl")
cls = c.execute("INSERT INTO classes(school_id,tenant_id,name,level,arm,form_teacher_id) VALUES(?,?,?,?,?,?)", (SID, TEN, "SS1 Science 1", "SS1", "Science 1", tt)).lastrowid
for i, (f, l) in enumerate([("Mira", "Mmadu"), ("Zed", "Zubair"), ("Abe", "Adams"), ("Chi", "Chukwu")], 1):
    c.execute("INSERT INTO students(admission_no,first_name,last_name,gender,class_id,school_id,tenant_id,is_active,date_of_birth) VALUES(?,?,?,'F',?,?,?,1,'2010-05-05')", (f"0{i}", f, l, cls, SID, TEN))
sub = c.execute("INSERT INTO subjects(school_id,tenant_id,name) VALUES(?,?,?)", (SID, TEN, "Maths")).lastrowid
c.execute("INSERT INTO class_subjects(class_id,subject_id,teacher_id) VALUES(?,?,?)", (cls, sub, tt))
if not c.execute("SELECT 1 FROM terms t JOIN sessions s ON s.id=t.session_id WHERE t.is_active=1 AND s.school_id=?", (SID,)).fetchone():
    ses = c.execute("SELECT id FROM sessions WHERE school_id=? LIMIT 1", (SID,)).fetchone(); ses = ses["id"] if ses else c.execute("INSERT INTO sessions(name,school_id,is_active) VALUES('2026/2027',?,1)", (SID,)).lastrowid
    c.execute("INSERT INTO terms(name,session_id,is_active) VALUES('First Term',?,1)", (ses,))
c.commit(); c.close()
srv = make_server("127.0.0.1", 5068, A.app, threaded=True); threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = "http://127.0.0.1:5068"
def signin(pg, user):
    pg.goto(BASE + "/login"); pg.fill("input[name=username]", user); pg.fill("input[name=password]", "Pass1234"); pg.click("button[type=submit]"); pg.wait_for_url(lambda u: "/login" not in u, timeout=15000); pg.wait_for_load_state()

SHIM = os.environ.get("REACT_SHIM_DIR", "/home/claude/reactshim")
def offline_cdn(ctx):
    """No internet in CI/sandbox: serve React from a local bundle when one is available, and fail other CDN calls instantly (like a blocked host)."""
    def h(route):
        u = route.request.url
        if "react-dom" in u and os.path.exists(SHIM + "/empty.js"): return route.fulfill(path=SHIM + "/empty.js", content_type="application/javascript")
        if "/react@" in u and os.path.exists(SHIM + "/react-both.js"): return route.fulfill(path=SHIM + "/react-both.js", content_type="application/javascript")
        return route.abort()
    ctx.route(re.compile(r"https://(cdn\.jsdelivr\.net|fonts\.googleapis\.com|fonts\.gstatic\.com|cdnjs\.cloudflare\.com|unpkg\.com)/.*"), h)

def toggle_theme(pg):
    """The light/dark switch lives in the floating 'Display settings' panel: open it, press the switch."""
    pg.locator(".sh-fab-btn").click(); pg.wait_for_timeout(250); pg.locator("[data-theme-toggle]").first.click(); pg.wait_for_timeout(900)

with sync_playwright() as p:
    b = p.chromium.launch()
    _nc = b.new_context
    def _new_context(*a, **k):
        cx = _nc(*a, **k); offline_cdn(cx); return cx
    b.new_context = _new_context
    # ---------------- greeting bands in the person's own device time
    for label, iso, want in (("morning", "2026-12-08T09:15:00+01:00", "Welcome, James! Good Morning"), ("afternoon", "2026-12-08T14:30:00+01:00", "Welcome, James! Good Afternoon"),
                             ("evening", "2026-12-08T18:45:00+01:00", "Welcome, James! Good Evening"), ("night", "2026-12-08T22:10:00+01:00", "Welcome, James! Good Night"),
                             ("small hours", "2026-12-08T03:00:00+01:00", "Welcome, James! Good Night")):
        ctx = b.new_context(viewport={"width": 1200, "height": 800}, timezone_id="Africa/Lagos"); pg = ctx.new_page(); signin(pg, "tj")
        pg.clock.install(time=iso); pg.goto(BASE + "/dashboard"); pg.wait_for_timeout(500)
        txt = " ".join(pg.locator("h1:has([data-greeting])").first.inner_text().split())
        check(f"greeting {label}: '{want}'", txt == want, txt); ctx.close()
    # ---------------- online bubble: School Admin
    for name, (w, h) in {"desktop": (1366, 800), "phone": (390, 800)}.items():
        ctx = b.new_context(viewport={"width": w, "height": h}); pg = ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
        signin(pg, ADMIN); pg.goto(BASE + "/dashboard"); pg.wait_for_load_state(); pg.wait_for_timeout(400)
        bub = pg.locator("#onlineBubbleBtn"); panel = pg.locator("#onlinePanel")
        check(f"[{name}] bubble visible for School Admin", bub.is_visible())
        box = bub.bounding_box(); check(f"[{name}] bubble is a small circle", box and 28 <= box["width"] <= 40 and abs(box["width"] - box["height"]) < 1, box)
        check(f"[{name}] list starts closed", not panel.is_visible())
        bub.click(); pg.wait_for_timeout(400); check(f"[{name}] click opens the list", panel.is_visible() and bub.get_attribute("aria-expanded") == "true")
        pb = panel.bounding_box(); check(f"[{name}] list fits inside the screen", pb and pb["x"] >= 0 and pb["x"] + pb["width"] <= w + 1 and pb["y"] >= 0 and pb["y"] + pb["height"] <= h + 1, pb)
        check(f"[{name}] list shows the signed-in admin", "Grace" in panel.inner_text(), panel.inner_text()[:80])
        pg2 = b.new_context().new_page(); signin(pg2, "tk" if name == "desktop" else "tl")                    # a teacher signs in elsewhere
        pg.wait_for_timeout(16500); n_after = int(pg.locator("[data-ob-count]").inner_text()); n_list = pg.locator("[data-ob-list] li:not(.op-empty)").count()
        check(f"[{name}] counter matches the list and refreshed live (no reload)", n_after == n_list and n_after >= 2, (n_after, n_list))
        check(f"[{name}] new person appears in the open list", "Newcomer" in panel.inner_text())
        pg.keyboard.press("Escape"); pg.wait_for_timeout(200); check(f"[{name}] Escape closes the list", not panel.is_visible())
        bub.click(); pg.mouse.click(5, h - 5); pg.wait_for_timeout(200); check(f"[{name}] tap outside closes the list", not panel.is_visible())
        check(f"[{name}] no horizontal scroll", pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"))
        check(f"[{name}] no JavaScript errors", not errs, errs[:2]); ctx.close(); pg2.context.close()
    # ---------------- teacher never gets it; Super Admin does
    ctx = b.new_context(); pg = ctx.new_page(); signin(pg, "tj"); pg.goto(BASE + "/dashboard"); check("teacher has no bubble in the page", pg.locator(".online-bubble").count() == 0); ctx.close()
    ctx = b.new_context(viewport={"width": 1366, "height": 800}); pg = ctx.new_page(); signin(pg, "root"); pg.goto(BASE + "/platform/dashboard"); pg.wait_for_timeout(400)
    check("Super Admin sees the bubble", pg.locator("#onlineBubbleBtn").is_visible()); pg.locator("#onlineBubbleBtn").click(); pg.wait_for_timeout(300)
    check("Super Admin list opens and names schools", pg.locator("#onlinePanel").is_visible() and "School" in pg.locator("#onlinePanel").inner_text() or "Platform" in pg.locator("#onlinePanel").inner_text()); ctx.close()
    # ---------------- Score Entry sorting in the React grid
    ctx = b.new_context(viewport={"width": 1200, "height": 900}); pg = ctx.new_page(); errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
    signin(pg, "tj"); pg.goto(f"{BASE}/scores/{cls}/{sub}"); pg.wait_for_selector("#seSort", timeout=15000)
    def names(): return pg.eval_on_selector_all("#scoreEntryRoot tbody tr, .se-root tbody tr, table tbody tr", "rs=>rs.map(r=>r.innerText.replace(/\\s+/g,' ').trim()).filter(Boolean)")
    def first_names(): return [re.sub(r"^\d+\s*", "", n).split(" ")[0] for n in names()][:4]
    d0 = first_names(); pg.select_option("#seSort", "az"); pg.wait_for_timeout(200); az = first_names(); pg.select_option("#seSort", "za"); pg.wait_for_timeout(200); za = first_names()
    check("grid default = register order", d0 == ["Mmadu", "Zubair", "Adams", "Chukwu"], d0)
    check("grid A-Z", az == ["Adams", "Chukwu", "Mmadu", "Zubair"], az); check("grid Z-A", za == ["Zubair", "Mmadu", "Chukwu", "Adams"], za)
    pg.select_option("#seSort", "default"); pg.wait_for_timeout(200)
    inp = pg.locator("input[inputmode], input[type=number]").first; inp.fill("12"); pg.select_option("#seSort", "za"); pg.wait_for_timeout(200)
    check("sorting keeps unsaved typed scores", pg.locator("input[value='12']").count() >= 1)
    pg.goto(f"{BASE}/scores/{cls}/{sub}?sort=za"); pg.wait_for_selector("#seSort"); check("?sort=za opens already sorted and selected", pg.locator("#seSort").input_value() == "za" and first_names()[0] == "Zubair", first_names())
    check("no JavaScript errors on Score Entry", not errs, errs[:2]); ctx.close()
    # ---------------- dark theme persists across pages and fixed pages are dark
    ctx = b.new_context(viewport={"width": 1200, "height": 900}); pg = ctx.new_page(); signin(pg, ADMIN); pg.goto(BASE + "/dashboard")
    toggle_theme(pg)
    if pg.evaluate("document.documentElement.getAttribute('data-bs-theme')") != "dark": toggle_theme(pg)
    for page in ("/dashboard", "/admin/students", "/admin/classes", "/admin/result-permissions", "/admin/result-settings", "/admin/school", "/notifications"):
        pg.goto(BASE + page); pg.wait_for_load_state(); pg.wait_for_timeout(150)
        bg = pg.evaluate("getComputedStyle(document.body).backgroundColor"); m = re.findall(r"\d+", bg)
        check(f"dark theme on {page}", pg.evaluate("document.documentElement.getAttribute('data-bs-theme')") == "dark" and sum(map(int, m[:3])) < 250, bg)
    pg.goto(BASE + "/admin/result-settings"); pg.wait_for_timeout(300)
    light = pg.evaluate("""()=>[...document.querySelectorAll('.sty-card')].filter(e=>{const m=getComputedStyle(e).backgroundColor.match(/\\d+/g).map(Number);return m[0]+m[1]+m[2]>600}).length""")
    check("result style cards follow dark theme", light == 0, light)
    pg.reload(); pg.wait_for_timeout(200); check("theme survives a reload (saved to the account)", pg.evaluate("document.documentElement.getAttribute('data-bs-theme')") == "dark")
    ctx2 = b.new_context(); pg3 = ctx2.new_page(); signin(pg3, ADMIN); pg3.goto(BASE + "/dashboard")
    check("a different device/browser gets the same saved theme", pg3.evaluate("document.documentElement.getAttribute('data-bs-theme')") == "dark"); ctx2.close(); ctx.close()
    # Super Admin theme follows them too
    ctx = b.new_context(); pg = ctx.new_page(); signin(pg, "root"); pg.goto(BASE + "/platform/dashboard"); toggle_theme(pg)
    t1 = pg.evaluate("document.documentElement.getAttribute('data-bs-theme')"); ctx2 = b.new_context(); pg2 = ctx2.new_page(); signin(pg2, "root"); pg2.goto(BASE + "/platform/schools")
    check("Super Admin theme is remembered on another device", pg2.evaluate("document.documentElement.getAttribute('data-bs-theme')") == t1, t1); ctx.close(); ctx2.close()
    b.close()
print("\nFAILED: %s" % bad if bad else "\nALL V155 BROWSER CHECKS PASSED"); sys.exit(1 if bad else 0)
