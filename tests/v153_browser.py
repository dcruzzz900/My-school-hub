"""V153 browser check: grouped Enrolment-by-Class + other charts at desktop/tablet/phone widths. Run: python tests/v153_browser.py [outdir]"""
import os, sys, tempfile, re, threading, random, json
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v153b_"); sys.path.insert(0, ROOT); os.chdir(ROOT)
OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/shots"; os.makedirs(OUT, exist_ok=True)
import app as A, logging
from db import get_db
from werkzeug.security import generate_password_hash
logging.disable(logging.CRITICAL)
c = get_db(); PW = generate_password_hash("Pass1234"); c.execute("UPDATE users SET password_hash=?", (PW,))
SID = c.execute("SELECT id FROM schools LIMIT 1").fetchone()["id"]; TEN = c.execute("SELECT tenant_id FROM schools WHERE id=?", (SID,)).fetchone()["tenant_id"]
def user(name, un, pos, rbac, g):
    cur = c.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,position,rbac_role,gender,is_active) VALUES(?,?,?,?,?,'teacher',?,?,?,1)", (SID, TEN, name, un, PW, pos, rbac, g))
    ra = c.execute("INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All',?,'active',1,1,CURRENT_TIMESTAMP)", (cur.lastrowid, SID, TEN, rbac)).lastrowid
    for p in A.ROLE_CATALOG.get(rbac, []): c.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (ra, p))
    return cur.lastrowid
user("Principal P", "prin", "principal", "Principal", "M"); tt = user("Teacher T", "tone", "subject_teacher", "Subject Teacher", "F")
rnd = random.Random(7); k = 0; cls = []
for lv in ("SS1", "SS2", "SS3"):
    for arm in ("Science 1", "Science 2", "Art 1", "Art 2", "Commercial"):
        n = f"{lv} {arm}"; cid = c.execute("INSERT INTO classes(school_id,tenant_id,name,level,arm) VALUES(?,?,?,?,?)", (SID, TEN, n, lv, arm)).lastrowid; cls.append(cid)
        for _ in range(rnd.randint(18, 64)):
            k += 1; c.execute("INSERT INTO students(admission_no,first_name,last_name,gender,class_id,school_id,tenant_id,is_active) VALUES(?,?,?,?,?,?,?,1)", (f"A{k}", f"F{k}", f"L{k}", rnd.choice("MF"), cid, SID, TEN))
sub = c.execute("SELECT id FROM subjects WHERE school_id=? ORDER BY id LIMIT 1", (SID,)).fetchone()["id"]
c.execute("INSERT INTO class_subjects(class_id,subject_id,teacher_id) VALUES(?,?,?)", (cls[0], sub, tt)); c.execute("UPDATE classes SET form_teacher_id=? WHERE id=?", (tt, cls[0])); c.commit(); c.close()
A.app.config["TESTING"] = False
from werkzeug.serving import make_server
srv = make_server("127.0.0.1", 5977, A.app, threaded=True); threading.Thread(target=srv.serve_forever, daemon=True).start()
from playwright.sync_api import sync_playwright
OVERLAP_JS = """() => { const out=[]; for (const svg of document.querySelectorAll('svg.shc2-plot, svg.shc2-axis')) {
  const t=[...svg.querySelectorAll('text')].map(e=>({e, r:e.getBoundingClientRect(), s:e.textContent})).filter(o=>o.r.width>0);
  for (let i=0;i<t.length;i++) for (let j=i+1;j<t.length;j++){ const a=t[i].r,b=t[j].r;
    const ox=Math.min(a.right,b.right)-Math.max(a.left,b.left), oy=Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top);
    if (ox>1.5 && oy>2.5) out.push([t[i].s,t[j].s]); } } return out; }"""
bad = []
def check(n, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + n + (" " + str(extra) if extra and not ok else "")); 
    if not ok: bad.append(n)
with sync_playwright() as pw:
    b = pw.chromium.launch()
    for name, w, h in (("desktop", 1366, 900), ("tablet", 820, 1100), ("phone", 390, 844)):
        for who in ("admin", "prin"):
            ctx = b.new_context(viewport={"width": w, "height": h}); pg = ctx.new_page()
            pg.route(re.compile(r"^https?://(?!127\.0\.0\.1)"), lambda r: r.abort())
            errs = []; pg.on("pageerror", lambda e: errs.append(str(e)))
            pg.goto("http://127.0.0.1:5977/login"); pg.fill("input[name=username]", who); pg.fill("input[name=password]", "Pass1234"); pg.click("button[type=submit]"); pg.wait_for_url(re.compile(r".*/(dashboard|app).*"), timeout=15000)
            pg.goto("http://127.0.0.1:5977/dashboard"); pg.wait_for_selector("[data-sh-grouped][data-shc-ready], #classEnrolChart[data-shc-ready]", timeout=15000); pg.wait_for_timeout(500)
            host = "#classEnrolChart" if who == "admin" else "#enrolment-by-class [data-sh-grouped]"
            ov = pg.evaluate(OVERLAP_JS); check(f"{name}/{who}: no overlapping chart text", not ov, ov[:4])
            check(f"{name}/{who}: page has no sideways overflow", pg.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1"))
            labels = pg.evaluate("[...document.querySelectorAll('%s svg.shc2-plot text.shc-ax')].map(e=>[...e.querySelectorAll('tspan')].map(s=>s.textContent).join(' '))" % host)
            names = [r[0] for r in get_db().execute("SELECT name FROM classes WHERE school_id=?", (SID,)).fetchall()]
            check(f"{name}/{who}: every class name is shown in full, in the required order", sorted(labels) == sorted(names) and [l for l in labels if l.startswith("SS")] == ["SS1 Science 1","SS1 Science 2","SS1 Art 1","SS1 Art 2","SS1 Commercial","SS2 Science 1","SS2 Science 2","SS2 Art 1","SS2 Art 2","SS2 Commercial","SS3 Science 1","SS3 Science 2","SS3 Art 1","SS3 Art 2","SS3 Commercial"], labels)
            vals = pg.evaluate("[...document.querySelectorAll('%s svg.shc2-plot rect.shc2-bar title')].map(e=>e.textContent)" % host)
            NCL = get_db().execute("SELECT COUNT(*) FROM classes WHERE school_id=?", (SID,)).fetchone()[0]
            check(f"{name}/{who}: one Boys/Girls/Total bar triple per class ({NCL} classes)", len(vals) == 3 * NCL, len(vals))
            sc = pg.evaluate("(()=>{const s=document.querySelector('%s .shc2-scroll'); return [s.clientWidth, s.scrollWidth]})()" % host)
            if name == "phone": check("phone: chart scrolls inside its panel", sc[1] > sc[0], sc)
            if name == "desktop" and who == "admin": check("desktop: all classes fit without scrolling", sc[1] <= sc[0] + 1, sc)
            check(f"{name}/{who}: legend lists Boys, Girls, Total", pg.evaluate("[...document.querySelectorAll('%s .shc2-key')].map(e=>e.textContent.trim()).join('|')" % host).count("|") == 2)
            check(f"{name}/{who}: no JS errors", not errs, errs[:2])
            pg.screenshot(path=f"{OUT}/{who}_{name}.png", full_page=True)
            ctx.close()
    # numbers shown == database
    ctx = b.new_context(viewport={"width": 1366, "height": 900}); pg = ctx.new_page(); pg.route(re.compile(r"^https?://(?!127\.0\.0\.1)"), lambda r: r.abort())
    pg.goto("http://127.0.0.1:5977/login"); pg.fill("input[name=username]", "admin"); pg.fill("input[name=password]", "Pass1234"); pg.click("button[type=submit]"); pg.wait_for_url(re.compile(r".*/(dashboard|app).*"))
    pg.goto("http://127.0.0.1:5977/dashboard"); pg.wait_for_selector("#classEnrolChart[data-shc-ready]")
    shown = pg.evaluate("[...document.querySelectorAll('#classEnrolChart svg.shc2-plot rect.shc2-bar title')].map(e=>e.textContent)")
    db = get_db(); ok = True
    for t in shown:
        m = re.match(r"(.+?) · (Boys|Girls|Total): (\d+)$", t); cname, ser, v = m.group(1), m.group(2), int(m.group(3))
        g = {"Boys": "M", "Girls": "F"}.get(ser)
        exp = db.execute("SELECT COUNT(*) FROM students s JOIN classes c ON c.id=s.class_id WHERE c.name=? AND s.is_active=1" + (" AND s.gender=?" if g else ""), (cname, g) if g else (cname,)).fetchone()[0]
        ok &= (exp == v)
    check("every plotted number equals the database count", ok)
    # sticky axis + score overview + my classes shots
    pg.goto("http://127.0.0.1:5977/scores/overview"); pg.screenshot(path=f"{OUT}/admin_score_overview.png", full_page=True)
    b.close()
print("\nPASSED" if not bad else "\nFAILED: %s" % bad); sys.exit(1 if bad else 0)
