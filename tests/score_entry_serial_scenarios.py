"""S/N on Score Entry: the view-only table, the no-JavaScript form and the React grid. Own process, fresh DB, real HTTP + Chromium.
Run: python tests/score_entry_serial_scenarios.py"""
import json, logging, os, re, sys, tempfile, threading
from html.parser import HTMLParser
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="se_"); os.environ["BACKUP_SCHEDULER"] = "0"
sys.path.insert(0, ROOT); os.chdir(ROOT)
import app as A
from db import get_db
from werkzeug.security import generate_password_hash
A.app.config["TESTING"] = False; logging.disable(logging.CRITICAL)
PASS, FAIL = 0, []
def check(n, c, d=""):
    global PASS
    if c: PASS += 1
    else: FAIL.append(n); print("FAIL:", n, str(d)[:400])
N = 60
c = get_db(); c.execute("UPDATE users SET password_hash=?", (generate_password_hash("Pass1234"),))
def make_class(name, n, school=1):
    cid = c.execute("INSERT INTO classes (school_id, name) VALUES (?,?)", (school, name)).lastrowid
    c.executemany("INSERT INTO students (admission_no, first_name, last_name, gender, class_id, school_id) VALUES (?,?,?,?,?,?)",
                  [(f"ADM{i:04d}", f"First{i}", f"Last{(i * 37) % 1000:04d}", "M", cid, school) for i in range(1, n + 1)])
    return cid
main = make_class("SE-Main", N); locked = make_class("SE-Locked", 5)
for cid in (main, locked): c.execute("INSERT INTO class_subjects (class_id, subject_id, teacher_id) VALUES (?,?,?)", (cid, 1, 2))
sid2 = c.execute("INSERT INTO schools (name) VALUES ('Other School')").lastrowid; other = make_class("Other-Class", 4, school=sid2)
c.execute("INSERT INTO result_publication (school_id, class_id, term_id, status) VALUES (1,?,1,'published')", (locked,))
c.commit()
def tok(cl, page):
    m = re.search(r'name="csrf_token" value="([^"]+)"', cl.get(page).get_data(as_text=True)); return m.group(1) if m else None
TEACHER = c.execute("SELECT username FROM users WHERE id=2").fetchone()["username"]       # the assigned subject teacher: the only role that enters scores
def client(user):
    k = A.app.test_client(); k.post("/login", data={"username": user, "password": "Pass1234", "csrf_token": tok(k, "/login")}); return k
cl = client(TEACHER); admin = client("admin")

class T(HTMLParser):
    def __init__(s, tid): super().__init__(); s.tid = tid; s.on = False; s.rows = []; s.cur = None; s.cell = None; s.head = []; s.inhead = False; s.depth = 0
    def handle_starttag(s, t, a):
        a = dict(a)
        if t == "table" and a.get("id") == s.tid: s.on = True
        if not s.on: return
        if t == "thead": s.inhead = True
        if t == "tr": s.cur = []; s.cur_attrs = a
        if t in ("td", "th") and s.cur is not None: s.cell = {"t": "", "cls": a.get("class", "")}
    def handle_endtag(s, t):
        if t == "table" and s.on: s.on = False
        if not s.on: return
        if t == "thead": s.inhead = False
        if t in ("td", "th") and s.cell is not None: s.cur.append(s.cell); s.cell = None
        if t == "tr" and s.cur is not None:
            (s.head if s.inhead else s.rows).append((s.cur, s.cur_attrs)); s.cur = None
    def handle_data(s, d):
        if s.cell is not None: s.cell["t"] += d
def table(url, tid):
    r = cl.get(url); assert r.status_code == 200, (url, r.status_code); p = T(tid); p.feed(r.get_data(as_text=True))
    rows = [[x["t"].strip() for x in cells] for cells, at in p.rows if cells and "data-sn-row" in at]
    return p, rows
def seq(rows): return [int(r[0]) for r in rows] == list(range(1, len(rows) + 1))
URL = f"/scores/{main}/1"

# ---- 1. no-JavaScript form (what the React grid replaces once it runs) ----
p, rows = table(URL, "scoreTable")
check("form table: S/N is the FIRST column header", p.head and p.head[0][0][0]["t"].strip() == "S/N" and "sn-col" in p.head[0][0][0]["cls"], p.head[:1])
check(f"form table: S/N 1..{N} in register order, Admission No. kept as its own column", len(rows) == N and seq(rows) and rows[0][1] == "ADM0001" and rows[-1][1] == f"ADM{N:04d}", rows[:2])
for mode in ("az", "za"):
    p, rows = table(URL + f"?sort={mode}", "scoreTable"); names = [r[2] for r in rows]
    check(f"form table sorted {mode}: S/N follows the displayed order (1..{N}), names are in order", seq(rows) and names == sorted(names, key=str.lower, reverse=(mode == "za")), names[:3])
# ---- 2. view-only table (locked results) ----
for who, url, n in ((admin, f"/scores/{main}/1", N),):
    r = who.get(url); p = T("scoreViewTable"); p.feed(r.get_data(as_text=True))
    rows = [[x["t"].strip() for x in cells] for cells, at in p.rows if cells and "data-sn-row" in at]
    check(f"view-only table (viewer who is not the subject teacher): S/N first, 1..{n}, register order", len(rows) == n and seq(rows) and p.head[0][0][0]["t"].strip() == "S/N" and rows[0][1] == "ADM0001", (len(rows), rows[:1]))
r = admin.get(f"/scores/{main}/1?sort=za"); p = T("scoreViewTable"); p.feed(r.get_data(as_text=True)); names = [cells[3]["t"].strip() for cells, at in p.rows if cells and "data-sn-row" in at]
check("view-only table sorted Z-A: S/N still 1..N in the displayed order", names == sorted(names, key=str.lower, reverse=True) and seq([[c_[0]["t"].strip()] for c_, at in p.rows if c_ and "data-sn-row" in at]), names[:3])
p, rows = table(f"/scores/{locked}/1", "scoreTable")
check("locked results (published): the disabled form still shows S/N 1..5", len(rows) == 5 and seq(rows), rows[:1])
# ---- 3. the main grid: real browser ----
import subprocess, shutil
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server
# The grid loads React from a CDN, which this environment cannot reach: serve a local React bundle in its place (React 19 here, 18.3.1 in production; the grid only uses createElement and hooks).
TOOLS = "/opt/npm-tools"; BUNDLE = os.path.join(os.environ["DATA_DIR"], "react-bundle.js")
open(os.path.join(os.environ["DATA_DIR"], "entry.js"), "w").write("import * as R from 'react'; import * as D from 'react-dom/client'; window.React = R; window.ReactDOM = D;")
built = subprocess.run([os.path.join(TOOLS, "node_modules/.bin/esbuild"), os.path.join(os.environ["DATA_DIR"], "entry.js"), "--bundle", "--format=iife", "--minify", "--define:process.env.NODE_ENV=\"production\"", "--outfile=" + BUNDLE],
                       capture_output=True, text=True, env={**os.environ, "NODE_PATH": TOOLS + "/node_modules"})
if built.returncode != 0:
    print("SKIP browser grid tests: could not build a local React:", built.stderr[-300:]); print(f"\n{PASS} passed, {len(FAIL)} failed (browser part skipped)"); sys.exit(1 if FAIL else 0)
REACT_JS = open(BUNDLE, "rb").read(); CORS = {"access-control-allow-origin": "*"}
srv = make_server("127.0.0.1", 0, A.app, threaded=True); port = srv.server_port; threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{port}"
SN = "() => [...document.querySelectorAll('#scoreTable tbody tr')].map(tr => tr.querySelector('td.sn-col').textContent.trim())"
NAMES = "() => [...document.querySelectorAll('#scoreTable tbody tr')].map(tr => tr.children[2].textContent.trim())"
posted = []
with sync_playwright() as pw:
    b = pw.chromium.launch(args=["--no-sandbox"]); ctx = b.new_context(viewport={"width": 1280, "height": 900}); pg = ctx.new_page()
    ctx.route("**/react@18.3.1/**", lambda route: route.fulfill(status=200, body=REACT_JS, content_type="application/javascript", headers=CORS))
    ctx.route("**/react-dom@18.3.1/**", lambda route: route.fulfill(status=200, body="", content_type="application/javascript", headers=CORS))
    pg.on("request", lambda rq: posted.append((rq.url, rq.post_data)) if rq.method == "POST" and "/api/scores/" in rq.url else None)
    pg.goto(base + "/login"); pg.fill("input[name=username]", TEACHER); pg.fill("input[name=password]", "Pass1234"); pg.click("button[type=submit]"); pg.wait_for_load_state("networkidle")
    logs = []; pg.on("console", lambda m: logs.append(m.text)); pg.on("pageerror", lambda e: logs.append("PAGEERROR " + str(e)))
    pg.goto(base + URL)
    try:
        pg.wait_for_selector("#scoreTable thead th.sn-col", timeout=8000)
    except Exception:
        print("DIAG", pg.evaluate("() => ({react: typeof window.React, dom: typeof window.ReactDOM, ui: typeof window.SchoolHubUI, host: !!document.getElementById('scoreApp'), fb: !!document.getElementById('scoreFallback'), scripts: [...document.scripts].map(s => s.src).filter(Boolean).slice(-6)})"), logs[:6]); raise
    pg.wait_for_selector("#scoreTable tbody tr")
    check("grid: the no-JavaScript fallback was replaced by the React grid", pg.locator("#scoreFallback").count() == 0)
    check("grid: S/N is the first header, then Adm / Reg No.", pg.eval_on_selector_all("#scoreTable thead th", "e => e.slice(0, 3).map(x => x.textContent.trim())") == ["S/N", "Adm / Reg No.", "Student"])
    check(f"grid: S/N 1..{N}", pg.evaluate(SN) == [str(i) for i in range(1, N + 1)])
    pg.fill("#seSearch", "ADM001"); pg.wait_for_timeout(150); sn = pg.evaluate(SN)
    check("grid search: numbering restarts at 1 for the rows shown", 0 < len(sn) < N and sn == [str(i) for i in range(1, len(sn) + 1)], sn[:5])
    pg.fill("#seSearch", "no-such-student"); pg.wait_for_timeout(100); check("grid search with no match: no rows, no numbers", pg.evaluate(SN) == [])
    pg.fill("#seSearch", ""); pg.wait_for_timeout(100)
    for mode in ("az", "za"):
        pg.select_option("#seSort", mode); pg.wait_for_timeout(150); names = pg.evaluate(NAMES)
        check(f"grid sort {mode}: S/N 1..{N} follows the displayed order", pg.evaluate(SN) == [str(i) for i in range(1, N + 1)] and names == sorted(names, key=str.lower, reverse=(mode == "za")), names[:3])
    pg.select_option("#seSort", "default"); pg.wait_for_timeout(150)
    # sort + search together
    pg.select_option("#seSort", "za"); pg.fill("#seSearch", "ADM002"); pg.wait_for_timeout(150); sn = pg.evaluate(SN)
    check("grid sort + search together: still 1..k", sn == [str(i) for i in range(1, len(sn) + 1)] and len(sn) == 10, sn); pg.fill("#seSearch", ""); pg.select_option("#seSort", "default"); pg.wait_for_timeout(150)
    # typing, Enter navigation and saving are unaffected by the new column
    first = pg.locator("#scoreTable tbody tr").nth(0).locator("input[data-f=ca1]"); first.fill("12"); first.press("Enter")
    check("grid: Enter still moves down the same column", pg.evaluate("() => document.activeElement.getAttribute('data-f') + ':' + document.activeElement.closest('tr').querySelector('td.sn-col').textContent") == "ca1:2")
    def stored_row():
        c2 = get_db(); r_ = c2.execute("SELECT ca1, exam FROM scores WHERE subject_id=1 AND student_id=(SELECT id FROM students WHERE class_id=? AND admission_no='ADM0001')", (main,)).fetchone(); c2.close(); return r_
    for _ in range(40):                                       # let the first row save finish (as a person typing would)
        if stored_row() is not None: break
        pg.wait_for_timeout(250)
    pg.wait_for_timeout(300)
    pg.locator("#scoreTable tbody tr").nth(0).locator("input[data-f=exam]").fill("30")
    pg.click("text=Save all changes")
    for _ in range(40):                                       # wait for the saved value itself, not just any response
        c2 = get_db(); row = c2.execute("SELECT ca1, exam FROM scores WHERE subject_id=1 AND student_id=(SELECT id FROM students WHERE class_id=? AND admission_no='ADM0001')", (main,)).fetchone(); c2.close()
        if row is not None and float(row["exam"] or 0) == 30: break
        pg.wait_for_timeout(250)
    check("grid: typing a score does not change any S/N", pg.evaluate(SN) == [str(i) for i in range(1, N + 1)])
    check("grid: the saved request contains the scores only, no serial number", posted and all("sn" not in json.loads(d) and "S/N" not in d for _, d in posted), posted[:1])
    c2 = get_db(); row = c2.execute("SELECT ca1, exam FROM scores WHERE subject_id=1 AND student_id=(SELECT id FROM students WHERE class_id=? AND admission_no='ADM0001')", (main,)).fetchone(); c2.close()
    check("grid: the score was saved correctly", row is not None and float(row["ca1"]) == 12 and float(row["exam"]) == 30, row and tuple(row))
    # nothing about S/N in browser storage (IndexedDB / localStorage / sessionStorage)
    dump = pg.evaluate("""async () => { let out = [localStorage, sessionStorage].map(s => JSON.stringify(Object.assign({}, s)));
        for (const d of (await indexedDB.databases())) { const db = await new Promise(r => { const q = indexedDB.open(d.name); q.onsuccess = () => r(q.result); });
          for (const n of db.objectStoreNames) { const rows = await new Promise(r => { const q = db.transaction(n).objectStore(n).getAll(); q.onsuccess = () => r(q.result); }); out.push(JSON.stringify(rows)); } db.close(); }
        return out.join(' '); }""")
    check("offline/browser storage holds no serial numbers", '"sn"' not in dump and "S/N" not in dump and "serial" not in dump.lower(), dump[:200])
    # layouts: phone / tablet / desktop
    for w, h in ((1280, 800), (820, 1100), (390, 800)):
        pg.set_viewport_size({"width": w, "height": h}); pg.wait_for_timeout(120)
        m = pg.evaluate("""() => { const a = document.querySelector('#scoreTable thead th.sn-col').getBoundingClientRect(), n = document.querySelector('#scoreTable thead th:nth-child(2)').getBoundingClientRect();
            const td = document.querySelector('#scoreTable td.sn-col'); return {w: a.width, right: a.right, nleft: n.left, align: getComputedStyle(td).textAlign, first: document.querySelector('#scoreTable thead th').classList.contains('sn-col'), same: getComputedStyle(td).color === getComputedStyle(td.nextElementSibling).color} }""")
        check(f"grid at {w}px: S/N first, narrow, centred, no overlap with the next column", m["first"] and m["w"] <= 70 and m["right"] <= m["nleft"] + 1 and m["align"] == "center" and m["same"], m)
    pg.emulate_media(color_scheme="dark"); pg.wait_for_timeout(60)
    check("dark mode: S/N takes the same text colour as the table", pg.evaluate("() => { const td = document.querySelector('#scoreTable td.sn-col'); return getComputedStyle(td).color === getComputedStyle(td.nextElementSibling).color }"))
    b.close()
srv.shutdown()
# ---- 4. tenants, storage, other exports ----
r = cl.get(f"/scores/{other}/1")
check("another school's class is not reachable and shows none of its students", r.status_code in (302, 403, 404) and b"ADM0001" not in r.data.split(b"</nav>")[-1] or r.status_code in (302, 403, 404))
bad = [(t, col[1]) for (t,) in get_db().execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() for col in get_db().execute(f'PRAGMA table_info("{t}")') if re.fullmatch(r"(sn|s_n|s/n|serial|serial_no|serial_number)", col[1].lower())]
check("no S/N column exists in any table", not bad, bad)
import csv as _csv, io as _io
tpl = list(_csv.reader(_io.StringIO(cl.get(f"/scores/{main}/1/csv_template").get_data(as_text=True))))
check("score CSV template: S/N first, then exactly the fields the import reads", tpl[0][:3] == ["S/N", "admission_no", "ca1"] and tpl[0][-1] == "exam", tpl[0])
check(f"score CSV template: S/N 1..{N} in the sheet's order, admission numbers separate", [int(r[0]) for r in tpl[1:]] == list(range(1, N + 1)) and tpl[1][1] == "ADM0001" and tpl[-1][1] == f"ADM{N:04d}", tpl[1:3])
# round trip: fill in two rows of the downloaded file (S/N column and all) and upload it back
filled = [r[:] for r in tpl]; filled[1][2:] = ["11", "12", "40"]; filled[2][2:] = ["9", "8", "30"]
body = _io.StringIO(); _csv.writer(body).writerows(filled)
up = cl.post(f"/scores/{main}/1/csv_upload", data={"csrf_token": tok(cl, f"/scores/{main}/1"), "csv_file": (_io.BytesIO(body.getvalue().encode()), "scores.csv")}, follow_redirects=True)
flash_text = " ".join(re.findall(r'class="flash[^"]*"[^>]*>([^<]*)<', up.get_data(as_text=True)))
c3 = get_db(); got = [tuple(r) for r in c3.execute("SELECT s.admission_no, sc.ca1, sc.ca2, sc.exam FROM scores sc JOIN students s ON s.id=sc.student_id WHERE sc.subject_id=1 AND s.class_id=? AND s.admission_no IN ('ADM0001','ADM0002') ORDER BY s.admission_no", (main,))]; c3.close()
check("uploading the downloaded file back (with its S/N column) saves the scores and complains about nothing", got == [("ADM0001", 11.0, 12.0, 40.0), ("ADM0002", 9.0, 8.0, 30.0)] and flash_text.startswith("Updated scores for 2 student(s)") and "S/N" not in flash_text and "ignored" not in flash_text.lower(), (got, flash_text))
sw = open(os.path.join(ROOT, "static/service-worker.js"), encoding="utf-8").read()
check("serial-number.js is in the offline precache so the page works offline", "/static/js/serial-number.js" in sw)
print(f"\n{PASS} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
