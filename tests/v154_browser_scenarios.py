"""V154 real-browser checks (Playwright + Chromium): Super Admin sidebar at 3 screen sizes, greetings in device-local time, live online counts.
Run: python tests/v154_browser_scenarios.py   (skips with exit 0 if Playwright/Chromium is unavailable)"""
import os, sys, tempfile, threading, logging, re
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v154b_"); os.environ["ONLINE_TIMEOUT_SECONDS"] = "40"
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
_u = c.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,position,rbac_role,is_active) VALUES(?,?,?,?,?,'teacher','subject_teacher','Subject Teacher',1)", (SID, TEN, "Tunde Teacher", "tt", PW)).lastrowid
_ra = c.execute("INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All','Subject Teacher','active',1,1,CURRENT_TIMESTAMP)", (_u, SID, TEN)).lastrowid
for _p in A.ROLE_CATALOG.get("Subject Teacher", []): c.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (_ra, _p))
_u2 = c.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,position,rbac_role,is_active) VALUES(?,?,?,?,?,'teacher','subject_teacher','Subject Teacher',1)", (SID, TEN, "Ugo Newcomer", "tu", PW)).lastrowid
_ra2 = c.execute("INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All','Subject Teacher','active',1,1,CURRENT_TIMESTAMP)", (_u2, SID, TEN)).lastrowid
for _p in A.ROLE_CATALOG.get("Subject Teacher", []): c.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (_ra2, _p))
c.execute("UPDATE users SET password_hash=?, name='Mrs Grace Okoye' WHERE role='admin' AND school_id=?", (PW, SID))
ADMIN = c.execute("SELECT username FROM users WHERE role='admin' AND school_id=?", (SID,)).fetchone()["username"]
c.commit(); c.close()
srv = make_server("127.0.0.1", 5066, A.app, threaded=True); threading.Thread(target=srv.serve_forever, daemon=True).start()
BASE = "http://127.0.0.1:5066"

def signin(pg, user):
    pg.goto(BASE + "/login"); pg.fill("input[name=username]", user); pg.fill("input[name=password]", "Pass1234"); pg.click("button[type=submit]"); pg.wait_for_url(lambda u: "/login" not in u, timeout=15000); pg.wait_for_load_state()

with sync_playwright() as p:
    b = p.chromium.launch()
    # ---------------------------------------------------------------- sidebar
    for name, (w, h) in {"desktop": (1366, 800), "tablet": (820, 1100), "phone": (390, 800)}.items():
        ctx = b.new_context(viewport={"width": w, "height": h}); pg = ctx.new_page(); errs = []
        pg.on("pageerror", lambda e: errs.append(str(e)))
        signin(pg, "root"); pg.wait_for_url("**/platform/dashboard")
        side = pg.locator("aside.sidebar"); ham = pg.locator(".hamburger")
        def open_drawer():
            if not side.evaluate("e=>e.classList.contains('open')"): ham.click(); pg.wait_for_timeout(350)
        open_drawer()
        top = pg.eval_on_selector_all("#platformNav a", "els=>els.map(e=>e.getAttribute('href'))")
        top = [t for t in top if "logout" not in t]
        sub_hidden_before = pg.locator("#platformNav .nav-sub[hidden]").count()
        # submenu toggle works and does NOT close the drawer
        tog = pg.locator("#platformNav [data-nav-group=schools] .nav-toggle"); tog.click(); pg.wait_for_timeout(200)
        check(f"[{name}] submenu toggle expands and keeps drawer open", tog.get_attribute("aria-expanded") == "true" and side.evaluate("e=>e.classList.contains('open')") and pg.locator("#platformNav .nav-sub[hidden]").count() == sub_hidden_before - 1)
        tog.click(); pg.wait_for_timeout(150); check(f"[{name}] submenu toggle collapses again", tog.get_attribute("aria-expanded") == "false")
        failed = []
        for href in dict.fromkeys(top):
            pg.goto(BASE + "/platform/dashboard"); pg.wait_for_load_state()
            open_drawer()
            link = pg.locator(f'#platformNav a[href="{href}"]').first
            if not link.is_visible():                       # inside a collapsed group: expand it first, as a person would
                link.evaluate("e=>e.closest('.nav-group-wrap').querySelector('.nav-toggle').click()"); pg.wait_for_timeout(150)
            try:
                link.click(timeout=3000); pg.wait_for_load_state()
                if not (pg.url.replace(BASE, "").split("?")[0].rstrip("/") == href.rstrip("/") and pg.locator("#platformNav .active").count() >= 1):
                    failed.append((href, pg.url, "no active item"))
            except Exception as e:
                failed.append((href, str(e).split("\n")[0][:90]))
        check(f"[{name}] all {len(set(top))} menu items clickable, reach their page and highlight", not failed, failed[:3])
        pg.goto(BASE + "/platform/dashboard"); open_drawer()
        pg.mouse.click(w - 5, h // 2) if w > 600 else pg.mouse.click(w - 3, h // 2)
        pg.wait_for_timeout(350); check(f"[{name}] tapping outside closes the drawer", not side.evaluate("e=>e.classList.contains('open')"))
        open_drawer(); pg.keyboard.press("Escape"); pg.wait_for_timeout(300); check(f"[{name}] Escape closes the drawer", not side.evaluate("e=>e.classList.contains('open')"))
        box = side.bounding_box(); check(f"[{name}] no horizontal page scroll", pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"))
        check(f"[{name}] footer visible and not overlapping content", pg.locator(".site-copyright").first.is_visible() and pg.evaluate("(()=>{const f=document.querySelector('.site-copyright').getBoundingClientRect(),m=document.querySelector('main').getBoundingClientRect();return f.top>=m.bottom-1})()"))
        check(f"[{name}] no JavaScript errors", not errs, errs[:2]); ctx.close()
    # ---------------------------------------------------------------- greetings in the person's own time
    for label, iso, want in (("morning", "2026-12-08T09:15:00+01:00", "Good Morning"), ("afternoon", "2026-12-08T14:30:00+01:00", "Good Afternoon"), ("night", "2026-12-08T21:05:00+01:00", "Good Night"), ("early hours", "2026-12-08T02:00:00+01:00", "Good Night"), ("noon", "2026-12-08T12:00:00+01:00", "Good Afternoon")):
        ctx = b.new_context(viewport={"width": 1200, "height": 800}, timezone_id="Africa/Lagos"); pg = ctx.new_page(); signin(pg, "tt")
        pg.clock.install(time=iso); pg.goto(BASE + "/dashboard"); pg.wait_for_timeout(400)
        got = pg.locator("h1 [data-greeting]").first.inner_text(); who = pg.locator("h1 [data-first-name]").first.inner_text()
        check(f"teacher greeting at {label}: 'Welcome, Tunde! {want}'", got == want and who == "Tunde" and "Welcome, Tunde! " + want in pg.locator("h1:has([data-first-name])").first.inner_text().replace("\n", " "), (who, got))
        ctx.close()
    ctx = b.new_context(timezone_id="America/New_York"); pg = ctx.new_page(); signin(pg, "tt"); pg.clock.install(time="2026-12-08T09:00:00-05:00"); pg.goto(BASE + "/dashboard"); pg.wait_for_timeout(300)
    check("greeting follows the DEVICE's local time (New York 09:00 = morning, whatever the school clock says)", pg.locator("h1 [data-greeting]").first.inner_text() == "Good Morning"); ctx.close()
    ctx = b.new_context(timezone_id="Africa/Lagos"); pg = ctx.new_page(); signin(pg, "root"); pg.clock.install(time="2026-12-08T20:00:00+01:00"); pg.goto(BASE + "/platform/dashboard"); pg.wait_for_timeout(300)
    check("super admin greeting 'Welcome, Augustine! Good Evening'", "Welcome, Augustine! Good Evening" in pg.locator("h1:has([data-first-name])").first.inner_text().replace("\n", " ")); ctx.close()
    # ---------------------------------------------------------------- live online counts
    ctx = b.new_context(viewport={"width": 1200, "height": 800}); pg = ctx.new_page(); signin(pg, ADMIN); pg.goto(BASE + "/dashboard"); pg.wait_for_timeout(500)
    before = int(pg.locator("[data-online-total]").first.inner_text())
    ctx2 = b.new_context(); pg2 = ctx2.new_page(); signin(pg2, "tu"); pg2.goto(BASE + "/dashboard")
    try:
        pg.wait_for_function(f"parseInt(document.querySelector('[data-online-total]').textContent) > {before}", timeout=25000); ok = True
    except Exception: ok = False
    check("School Admin's online count rises by itself (no refresh) when a teacher signs in", ok, int(pg.locator("[data-online-total]").first.inner_text()))
    check("newly signed-in teacher appears by name in the school list", "Ugo Newcomer" in pg.locator("[data-online-users]").inner_text())
    ctx2.close(); ctx.close(); b.close()
print("\nPASSED" if not bad else "\nFAILED: %s" % bad); sys.exit(1 if bad else 0)
