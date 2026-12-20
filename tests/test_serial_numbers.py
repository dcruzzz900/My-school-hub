"""Dynamic S/N columns: Class Register and Terminal Results (screens, CSV/Excel/PDF, print), never stored.
Each app scenario boots the real app in a fresh process against a throwaway DATA_DIR. Runs with pytest or unittest."""
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

PRELUDE = r'''
import os, re, io, sys, json, csv, html as H, sqlite3
from html.parser import HTMLParser
import app as A, db, serial_numbers
from werkzeug.security import generate_password_hash
c = db.get_db()
adm = c.execute("SELECT id,username,school_id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
c.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash("Pass1234"), adm["id"])); c.commit()
SID = adm["school_id"]
TERM = c.execute("SELECT id, session_id FROM terms ORDER BY id LIMIT 1").fetchone()

def make_class(name, n, school=None):
    school = school or SID
    cur = c.execute("INSERT INTO classes (school_id, name) VALUES (?,?)", (school, name)); cid = cur.lastrowid
    c.executemany("INSERT INTO students (admission_no, first_name, last_name, gender, class_id, school_id) VALUES (?,?,?,?,?,?)",
                  [(f"ADM{i:04d}", f"First{i}", f"Last{(i * 7) % n:04d}x{i}", "M", cid, school) for i in range(1, n + 1)])
    c.commit(); return cid

def login(cl=None):
    cl = cl or A.app.test_client()
    tok = re.search(r'name="csrf_token" value="([^"]+)"', cl.get("/login").get_data(as_text=True)).group(1)
    cl.post("/login", data={"username": adm["username"], "password": "Pass1234", "csrf_token": tok}, follow_redirects=True)
    return cl
cl = login()

class Table(HTMLParser):
    """First <table> that has a header cell 'S/N': returns rows of cell texts, student rows only."""
    def __init__(s): super().__init__(); s.rows=[]; s.cur=None; s.cell=None; s.intbody=False
    def handle_starttag(s, t, a):
        a = dict(a)
        if t == "tbody": s.intbody = True
        if t == "tr" and s.intbody: s.cur = []
        if t in ("td","th") and s.cur is not None: s.cell = {"t": "", "cls": a.get("class","")}
    def handle_endtag(s, t):
        if t in ("td","th") and s.cell is not None and s.cur is not None: s.cur.append(s.cell); s.cell=None
        if t == "tr" and s.cur is not None: s.rows.append(s.cur); s.cur=None
        if t == "tbody": s.intbody = False
    def handle_data(s, d):
        if s.cell is not None: s.cell["t"] += d
def rows_of(url, client=None):
    r = (client or cl).get(url); assert r.status_code == 200, (url, r.status_code)
    p = Table(); p.feed(r.get_data(as_text=True))
    return [[x["t"].strip() for x in row] for row in p.rows if row and "sn-col" in row[0]["cls"]]
def sn_ok(rows):
    got = [int(r[0]) for r in rows]; assert got == list(range(1, len(rows) + 1)), got[:12]
'''


class SerialNumbers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.tmp.cleanup()

    def app(self, body, timeout=240):
        env = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "RENDER", "REQUIRE_PERSISTENT_DISK")}
        env.update(DATA_DIR=self.tmp.name, BACKUP_SCHEDULER="0", PYTHONPATH=ROOT)
        r = subprocess.run([sys.executable, "-c", PRELUDE + textwrap.dedent(body)], cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout)
        self.assertEqual(r.returncode, 0, (r.stdout[-1500:] + r.stderr[-3500:]))
        return r.stdout

    # ---- pure helper -------------------------------------------------------------------------------------------
    def test_00_helper_numbering_rules(self):
        sys.path.insert(0, ROOT)
        import serial_numbers as S
        recs = [{"id": i} for i in range(200)]
        for page, first, last in ((1, 1, 50), (2, 51, 100), (3, 101, 150), (4, 151, 200)):
            out = S.add_serial_numbers(recs[(page - 1) * 50: page * 50], page=page, page_size=50)
            self.assertEqual((out[0]["sn"], out[-1]["sn"], len(out)), (first, last, 50))
        self.assertEqual([r["sn"] for r in S.add_serial_numbers([])], [])
        self.assertEqual([r["sn"] for r in S.add_serial_numbers(recs[:3])], [1, 2, 3])
        self.assertEqual(S.serial_start("x", "y"), 0)
        self.assertEqual(S.with_serial_column(["A"], [["a"], ["b"]]), (["S/N", "A"], [[1, "a"], [2, "b"]]))
        self.assertNotIn("sn", recs[0])                                   # inputs are never modified

    # ---- 1,2,6,7: screens, sizes, class and term switching ---------------------------------------------------------
    def test_01_screens_for_1_50_100_1000_students(self):
        self.app("""
            for n in (1, 50, 100, 1000):
                cid = make_class(f"Size{n}", n)
                reg = rows_of(f"/my-class/{cid}/register"); sn_ok(reg); assert len(reg) == n, (n, len(reg))
                res = rows_of(f"/class/{cid}/results");     sn_ok(res); assert len(res) == n, (n, len(res))
                ros = rows_of(f"/my-class/{cid}");          sn_ok(ros); assert len(ros) == n
                # admission numbers stay their own column, untouched by S/N
                want = {f"ADM{i:04d}" for i in range(1, n + 1)}
                assert {r[1] for r in reg} == want and {r[1] for r in res} == want and {r[1] for r in ros} == want   # separate column, unchanged
        """)

    def test_02_switching_classes_and_terms_restarts_at_one(self):
        self.app("""
            a, b = make_class("SwA", 7), make_class("SwB", 4)
            c.execute("INSERT INTO terms (name, session_id, is_active, is_auto_created) VALUES ('2nd Term', ?, 0, 0)", (TERM["session_id"],)); c.commit()
            t2 = c.execute("SELECT id FROM terms WHERE name='2nd Term'").fetchone()[0]
            for url in (f"/class/{a}/results", f"/class/{b}/results", f"/class/{a}/results?term_id={t2}", f"/class/{b}/results?term_id={TERM['id']}"):
                rows = rows_of(url); sn_ok(rows)
            assert len(rows_of(f"/class/{a}/results?term_id={t2}")) == 7 and len(rows_of(f"/class/{b}/results")) == 4
        """)

    # ---- 4,5,8: order, filter and pagination arithmetic come from the displayed order ---------------------------------
    def test_03_screen_order_equals_export_order_and_numbering(self):
        self.app("""
            cid = make_class("Order", 120)
            screen = rows_of(f"/my-class/{cid}/register")
            names = [r[2] for r in screen]
            for fmt in ("csv", "xlsx"):
                r = cl.get(f"/my-class/{cid}/register/export?format={fmt}"); assert r.status_code == 200, (fmt, r.status_code)
                if fmt == "csv":
                    table = list(csv.reader(io.StringIO(r.get_data(as_text=True))))
                else:
                    import openpyxl
                    table = [[("" if v is None else str(v)) for v in row] for row in openpyxl.load_workbook(io.BytesIO(r.data)).active.iter_rows(values_only=True)]
                body = [row for row in table if row and row[0].isdigit()]
                assert table[0][0] == "S/N" and table[0][1] == "Admission No.", table[0]
                assert [int(x[0]) for x in body] == list(range(1, 121)), fmt
                assert [x[2] for x in body] == names, fmt           # same order as the screen
                assert [x[1] for x in body] == [r[1] for r in screen], fmt
            # PDF export is built from the same headers/rows
            seen = {}
            orig = A.build_generic_table_pdf
            A.build_generic_table_pdf = lambda title, sub, headers, rows, **kw: (seen.update(h=headers, r=rows), orig(title, sub, headers, rows, **kw))[1]
            pdf = cl.get(f"/my-class/{cid}/register/export?format=pdf")
            assert pdf.status_code == 200 and pdf.data[:4] == b"%PDF" and seen["h"][0] == "S/N" and [r[0] for r in seen["r"]] == list(range(1, 121))
        """)

    # ---- broadsheet (terminal results table): screen, print page, exports, PDF ----------------------------------------------
    def test_04_broadsheet_screen_print_export_and_pdf(self):
        self.app("""
            cid = make_class("Broad", 30)
            sub = c.execute("INSERT INTO subjects (school_id, name) VALUES (?, 'Maths')", (SID,)).lastrowid if 'school_id' in [r[1] for r in c.execute('PRAGMA table_info(subjects)')] else None
            c.commit()
            screen = rows_of(f"/broadsheet/{cid}?term_id={TERM['id']}"); sn_ok(screen); assert len(screen) == 30
            blocked = cl.get(f"/broadsheet/{cid}/print?term_id={TERM['id']}")
            assert blocked.status_code == 403             # existing rule, untouched: no print/PDF before publication
            c.execute("INSERT INTO result_publication (school_id, class_id, term_id, status) VALUES (?,?,?,'published')", (SID, cid, TERM['id'])); c.commit()
            printed = A.app.test_client(); login(printed)
            r = printed.get(A.app.url_map.bind('x').build('broadsheet_print', {'class_id': cid, 'term_id': TERM['id']}))
            assert r.status_code == 200
            html = r.get_data(as_text=True)
            cells = re.findall(r'<tr><td class="sn">(\\d+)</td>', html)
            assert [int(x) for x in cells] == list(range(1, 31)), cells[:5]
            assert html.index('>S/N<') < html.index('>Student<')
            csvr = cl.get(f"/reports/broadsheet?class_id={cid}&term_id={TERM['id']}&format=csv")
            table = list(csv.reader(io.StringIO(csvr.get_data(as_text=True))))
            assert table[0][0] == "S/N" and [int(r[0]) for r in table[1:]] == list(range(1, 31))
            names = [r[2] for r in table[1:]]
            assert [r[1] for r in screen] == names, (screen[:2], names[:2])       # export order == screen order
            pdf = cl.get(f"/broadsheet/{cid}/pdf?term_id={TERM['id']}")
            assert pdf.status_code == 200 and pdf.data[:4] == b"%PDF", pdf.status_code
            open(os.path.join(db.INSTANCE_DIR, "broadsheet.pdf"), "wb").write(pdf.data)
        """)
        pdf = os.path.join(self.tmp.name, "broadsheet.pdf")
        text = subprocess.run(["pdftotext", "-layout", pdf, "-"], capture_output=True, text=True).stdout
        self.assertIn("S/N", text)
        self.assertRegex(text, r"(?m)^\s*1\s+\S")
        self.assertRegex(text, r"(?m)^\s*30\s+\S")

    # ---- 7 / 13: other schools stay invisible ------------------------------------------------------------------------------
    def test_05_multi_tenant_isolation(self):
        self.app("""
            sid2 = c.execute("INSERT INTO schools (name) VALUES ('Other School')").lastrowid; c.commit()
            other = make_class("OtherClass", 9, school=sid2); mine = make_class("MineClass", 5)
            for url in (f"/my-class/{other}/register", f"/class/{other}/results", f"/my-class/{other}", f"/my-class/{other}/register/export?format=csv",
                        f"/my-class/{other}/csv_template", f"/broadsheet/{other}?term_id={TERM['id']}"):
                r = cl.get(url)
                assert r.status_code in (302, 403, 404), (url, r.status_code)
                assert b"ADM0009" not in r.data and b"First9" not in r.data, url
            assert len(rows_of(f"/class/{mine}/results")) == 5      # own school is numbered from 1, independent of the other school
        """)

    # ---- 15 + offline: nothing stored ----------------------------------------------------------------------------------------
    def test_06_no_database_column_or_migration_and_no_offline_storage(self):
        out = self.app("""
            make_class("Probe", 3); rows_of(f"/class/{c.execute('SELECT MAX(id) FROM classes').fetchone()[0]}/results")
            bad = []
            for (t,) in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                for col in c.execute(f'PRAGMA table_info("{t}")'):
                    if re.fullmatch(r"(sn|s_n|s/n|serial|serial_no|serial_number|serial_num)", col[1].lower()): bad.append((t, col[1]))
            assert not bad, bad
            print("COLUMNS_OK")
        """)
        self.assertIn("COLUMNS_OK", out)
        banned = ("serial_numbers", "serial-number", "data-sn", "shSerial")

        def mentions(path):
            with open(path, encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
            return any(b in text for b in banned)
        for path in ("offline_sync.py", "db.py", "schema.sql"):
            self.assertFalse(mentions(os.path.join(ROOT, path)), path)
        for folder in ("pg_migrations", os.path.join("static", "js", "offline")):
            for dp, _dn, files in os.walk(os.path.join(ROOT, folder)):
                for f in files:
                    self.assertFalse(mentions(os.path.join(dp, f)), f)

    def test_07_downloaded_register_csv_can_be_uploaded_again(self):
        self.app("""
            import csv_import
            from werkzeug.datastructures import FileStorage
            cid = make_class("RoundTrip", 3)
            r = cl.get(f"/my-class/{cid}/csv_template"); text = r.get_data(as_text=True)
            assert text.splitlines()[0].startswith("S/N,admission_no,"), text.splitlines()[0]
            rows, ignored = csv_import.read_table(FileStorage(io.BytesIO(text.encode()), filename="r.csv"),
                required=("admission_no", "first_name", "last_name", "gender", "date_of_birth"), optional=("other_names", "religion", "parent_name", "parent_address", "parent_email", "parent_phone", "parent_relationship"))
            assert ignored == [], ignored
            assert [row["admission_no"] for _n, row in rows] == ["ADM0001", "ADM0002", "ADM0003"]
        """)

    # ---- 3,4,5,8,11: the browser: search, sort, pagination offset, layouts, print ------------------------------------------------
    def test_08_browser_search_sort_pagination_layouts_and_print(self):
        try:
            from playwright.sync_api import sync_playwright  # noqa: F401
        except ImportError:
            self.skipTest("playwright is not installed")
        out = self.app(r'''
            import threading
            from werkzeug.serving import make_server
            from playwright.sync_api import sync_playwright
            cid = make_class("Browser", 120)
            srv = make_server("127.0.0.1", 0, A.app, threaded=True); port = srv.server_port
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{port}"
            with sync_playwright() as p:
                b = p.chromium.launch(); ctx = b.new_context(viewport={"width": 1280, "height": 900}); pg = ctx.new_page()
                pg.goto(base + "/login"); pg.fill("input[name=username]", adm["username"]); pg.fill("input[name=password]", "Pass1234")
                pg.click("button[type=submit]"); pg.wait_for_load_state("networkidle")
                def visible_sn(sel):
                    return pg.eval_on_selector_all(sel + " tbody tr[data-sn-row]:not([hidden]) td.sn-col", "els => els.map(e => e.textContent.trim())")
                for url, tid in ((f"/class/{cid}/results", "#resultsTable"), (f"/my-class/{cid}/register", "#registerTable")):
                    pg.goto(base + url); pg.wait_for_selector(tid)
                    sn = visible_sn(tid); assert sn == [str(i) for i in range(1, 121)], (url, sn[:5])
                    pg.fill(f"input[data-filter-table='{tid}']", "ADM001")                 # search: ADM0010-ADM0019 + ADM0100-ADM0119 etc.
                    pg.wait_for_timeout(150)
                    sn = visible_sn(tid); assert sn == [str(i) for i in range(1, len(sn) + 1)] and 0 < len(sn) < 120, (url, "search", len(sn))
                    pg.fill(f"input[data-filter-table='{tid}']", "zzzz-no-match"); pg.wait_for_timeout(150)
                    assert visible_sn(tid) == []
                    pg.fill(f"input[data-filter-table='{tid}']", ""); pg.wait_for_timeout(150)
                    assert len(visible_sn(tid)) == 120
                    # sort by admission number descending, then by name: numbers stay 1..N, top row follows the sort
                    th = pg.locator(f"{tid} th[data-sort]").first; th.click(); th.click(); pg.wait_for_timeout(150)
                    assert visible_sn(tid) == [str(i) for i in range(1, 121)]
                    first_adm = pg.eval_on_selector(f"{tid} tbody tr[data-sn-row] td:nth-child(2)", "e => e.textContent.trim()")
                    assert first_adm == "ADM0120", first_adm
                    # page 3 of a 50-row page size starts at 101
                    pg.evaluate("(t) => { document.querySelector(t).setAttribute('data-sn-start', '100'); shSerial.refresh(); }", tid); pg.wait_for_timeout(100)
                    assert visible_sn(tid)[0] == "101" and visible_sn(tid)[-1] == "220"
                # layouts: S/N visible, first, narrow, not overlapping the next column; text colour inherited (dark mode / size settings)
                pg.goto(base + f"/class/{cid}/results")
                for w, h in ((1280, 800), (820, 1100), (390, 800)):
                    pg.set_viewport_size({"width": w, "height": h}); pg.wait_for_timeout(100)
                    m = pg.evaluate("""() => { const a = document.querySelector('#resultsTable thead th.sn-col').getBoundingClientRect();
                        const b = document.querySelector('#resultsTable thead th:nth-child(2)').getBoundingClientRect();
                        const row = document.querySelector('#resultsTable tbody td.sn-col');
                        return {aw: a.width, right: a.right, bleft: b.left, first: document.querySelector('#resultsTable thead th').classList.contains('sn-col'),
                                align: getComputedStyle(row).textAlign, vis: a.width > 0 && getComputedStyle(row).visibility === 'visible'} }""")
                    assert m["first"] and m["vis"] and m["aw"] <= 70 and m["right"] <= m["bleft"] + 1 and m["align"] == "center", (w, m)
                pg.emulate_media(color_scheme="dark"); pg.wait_for_timeout(50)
                col = pg.evaluate("() => [getComputedStyle(document.querySelector('#resultsTable td.sn-col')).color, getComputedStyle(document.querySelector('#resultsTable td:nth-child(2)')).color]")
                assert col[0] == col[1], col
                pg.emulate_media(media="print", color_scheme="light")
                assert pg.evaluate("() => getComputedStyle(document.querySelector('#resultsTable td.sn-col')).display") == "table-cell"
                b.close()
            srv.shutdown(); print("BROWSER_OK")
        ''', timeout=280)
        self.assertIn("BROWSER_OK", out)


if __name__ == "__main__":
    unittest.main()
