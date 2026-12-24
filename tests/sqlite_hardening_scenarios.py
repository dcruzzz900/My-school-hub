"""End-to-end scenarios for SQLite hardening + background PDFs (own process, fresh DB, real HTTP requests).
Run: python tests/sqlite_hardening_scenarios.py   (exit 0 = all passed)"""
import logging
import os
import re
import sqlite3
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="hardening_app_")
for k in ("SQLITE_WAL", "PYTHONANYWHERE_DOMAIN", "PYTHONANYWHERE_SITE", "DATABASE_URL"):
    os.environ.pop(k, None)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.chdir(ROOT)

import app as A
import db as D
import pdf_jobs
import sqlite_ops
import wf_helper as W
from db import get_db
from werkzeug.security import generate_password_hash

A.app.config["TESTING"] = False
A.app.config["PROPAGATE_EXCEPTIONS"] = False
logging.disable(logging.CRITICAL)

PASS, FAIL = 0, []


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append(name)
        print("FAIL:", name, str(detail)[:300])


def html(r):
    return r.get_data(as_text=True)


def tok(c, page):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html(c.get(page)))
    if m:
        return m.group(1)
    with c.session_transaction() as s:
        return s.get("_csrf_token")


def post(c, path, data=None, page=None):
    d = dict(data or {})
    d["csrf_token"] = tok(c, page or path)
    return c.post(path, data=d)


def staff(u, pw="Pass1234"):
    A._rate_limit_store.clear()
    c = A.app.test_client()
    post(c, "/login", {"username": u, "password": pw}, "/login")
    return c


def run(sql, args=()):
    c = get_db()
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def wait_for(cond, seconds=60):
    end = time.time() + seconds
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


# ------------------------------------------------------------------ fixtures
pw = generate_password_hash("Pass1234")
c0 = get_db()
c0.execute("UPDATE users SET password_hash=?", (pw,))
c0.execute("UPDATE terms SET is_active=1 WHERE id=1")
c0.execute("INSERT INTO schools(name,activation_status,tenant_id,school_code) VALUES('Other College','active','2','SCH-OTHER-0001')")
sid2 = c0.execute("SELECT id FROM schools WHERE name='Other College'").fetchone()[0]
c0.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role) VALUES(?,?,?,?,?,'admin')", (sid2, "2", "Other Admin", "otheradmin", pw))
c0.commit()
c0.close()
W.publish(A, 1)
admin, other = staff("admin"), staff("otheradmin")

# ------------------------------------------------------------------ 1. connection settings + indexes on the real app DB
conn = get_db()
check("new connections use WAL", conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal")
check("busy_timeout is 30 s", conn.execute("PRAGMA busy_timeout").fetchone()[0] == 30000)
check("synchronous is NORMAL", conn.execute("PRAGMA synchronous").fetchone()[0] == 1)
have = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
missing = [n for n, _t, _c in D.SQLITE_PERFORMANCE_INDEXES if n not in have]
check("all performance indexes exist on a fresh database", not missing, missing)
check("the indexes are not part of the migration registry (PostgreSQL migration counts are untouched)", conn.execute("SELECT COUNT(*) FROM schema_steps WHERE name LIKE '%performance_index%'").fetchone()[0] == 0)
check("ensure step is a no-op when everything exists", D.ensure_sqlite_performance_indexes(conn) == [])
conn.execute("DROP INDEX idx_scores_term_subject"); conn.commit()
check("ensure step recreates only what is missing", D.ensure_sqlite_performance_indexes(conn) == ["idx_scores_term_subject"])


def plan(sql, args=()):
    return " | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall())


for label, sql, idx in (
    ("terms of a session", "SELECT * FROM terms WHERE session_id=?", "idx_terms_session_active"),
    ("scores by term + subject", "SELECT * FROM scores WHERE subject_id=? AND term_id=?", "idx_scores_term_subject"),
    ("class roster for a session", "SELECT * FROM enrollments WHERE session_id=? AND class_id=?", "idx_enrollments_session_class"),
    ("score history of a student", "SELECT * FROM score_history WHERE student_id=?", "idx_score_history_student"),
    ("publication lock by class + term", "SELECT status FROM result_publication WHERE class_id=? AND term_id=?", "idx_result_publication_class_term"),
    ("a teacher's assignments", "SELECT 1 FROM class_subjects WHERE teacher_id=? LIMIT 1", "idx_class_subjects_teacher"),
    ("the school's active session", "SELECT id FROM sessions WHERE school_id=? AND is_active=1", "idx_sessions_school_active"),
):
    p = plan(sql, (1,) * sql.count("?"))
    check(f"query plan uses an index: {label}", idx in p and "SCAN" not in p.replace("SCAN CONSTANT", ""), p)
conn.close()
before = sqlite3.connect(D.DB_PATH).execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
D.init_db()                                                   # re-running start-up is a no-op, never an error
after = sqlite3.connect(D.DB_PATH).execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0]
check("re-running start-up changes nothing", before == after, (before, after))

# ------------------------------------------------------------------ 2. database-lock handling at the HTTP layer
def lock_view(*a, **k):
    raise sqlite3.OperationalError("database is locked")


def other_view(*a, **k):
    raise sqlite3.OperationalError("no such table: nope")


orig = A.app.view_functions["pdf_job_status"]
A.app.view_functions["pdf_job_status"] = lock_view
r = admin.get("/pdf-jobs/abcdefghijklmnopqrstu/status", headers={"Accept": "application/json"})
check("a surviving lock error answers 503 (not 500)", r.status_code == 503, r.status_code)
check("503 carries Retry-After", r.headers.get("Retry-After") == "3")
check("503 for an API caller is JSON the sync client understands", (r.get_json() or {}).get("busy") is True)
r = admin.get("/pdf-jobs/abcdefghijklmnopqrstu/status")
check("503 for a browser is a short plain message", r.status_code == 503 and "busy" in html(r).lower(), html(r)[:100])
A.app.view_functions["pdf_job_status"] = other_view
r = admin.get("/pdf-jobs/abcdefghijklmnopqrstu/status")
check("any other database error is still the generic 500 with no SQL details", r.status_code == 500 and "nope" not in html(r) and "internal server error" in html(r).lower(), html(r)[:100])
A.app.view_functions["pdf_job_status"] = orig

# write routes that are safe to repeat are wrapped; others are not
for fn in ("score_entry", "api_score_row", "roll_call", "staff_attendance", "staff_attendance_check_in", "staff_attendance_check_out"):
    check(f"{fn} retries on a transient lock",
          getattr(A.app.view_functions[fn], "retries_on_lock", False))
check("sync report retries on a transient lock", getattr(A.app.view_functions["sync.sync_report"], "retries_on_lock", False))
for fn in ("class_results_pdf", "broadsheet_pdf", "student_result_pdf"):
    check(f"{fn} is NOT wrapped (renders PDFs / has side effects; never repeated)",
          not getattr(A.app.view_functions[fn], "retries_on_lock", False))

# ------------------------------------------------------------------ 3. the synchronous PDF routes are unchanged
r = admin.get("/class/1/results_pdf?term_id=1")
check("synchronous class PDF still downloads", r.status_code == 200 and r.mimetype == "application/pdf" and r.data[:4] == b"%PDF", (r.status_code, r.mimetype))
r = admin.get("/broadsheet/1/pdf?term_id=1")
check("synchronous broadsheet PDF still downloads", r.status_code == 200 and r.data[:4] == b"%PDF", r.status_code)

# ------------------------------------------------------------------ 4. background PDF over HTTP
def start(url, client=admin):
    r = client.get(url)
    m = re.search(r"/pdf-jobs/([A-Za-z0-9_-]+)", r.headers.get("Location", ""))
    return r, (m.group(1) if m else None)


r, job = start("/class/1/results_pdf?term_id=1&background=1")
check("background mode redirects to a status page", r.status_code == 302 and job, r.headers.get("Location"))
page = admin.get(f"/pdf-jobs/{job}")
check("status page renders for the owner", page.status_code == 200 and "Preparing your PDF" in html(page))
check("job finishes", wait_for(lambda: admin.get(f"/pdf-jobs/{job}/status").get_json()["status"] in ("completed", "failed")))
st = admin.get(f"/pdf-jobs/{job}/status").get_json()
check("job completed successfully", st["status"] == "completed" and st["bytes"] > 1000, st)
check("status JSON exposes no school/user ids or paths", not ({"school_id", "user_id", "path"} & set(st)))
dl = admin.get(f"/pdf-jobs/{job}/download")
check("download returns the PDF as an attachment", dl.status_code == 200 and dl.data[:4] == b"%PDF" and "attachment" in dl.headers.get("Content-Disposition", ""), dl.status_code)
check("the background PDF is the same kind of document as the synchronous one", abs(len(dl.data) - len(admin.get("/class/1/results_pdf?term_id=1").data)) < max(len(dl.data) * 0.5, 5000))

# tenant isolation and access control on jobs
check("another school's admin cannot see the status", other.get(f"/pdf-jobs/{job}/status").status_code == 404)
check("another school's admin cannot download", other.get(f"/pdf-jobs/{job}/download").status_code == 404)
check("another school's admin cannot open the page", other.get(f"/pdf-jobs/{job}").status_code == 404)
check("anonymous users are sent to log in", A.app.test_client().get(f"/pdf-jobs/{job}/download").status_code in (302, 401, 403))
for bad in ("../../etc/passwd", "short", "x" * 60, "a%2Fb"):
    check(f"malformed job id {bad!r} is a 404", admin.get(f"/pdf-jobs/{bad}/download").status_code == 404)
check("an unknown (well-formed) id is a 404", admin.get("/pdf-jobs/AAAAAAAAAAAAAAAAAAAAAAAA/status").status_code == 404)
check("a background request for another school's class is refused like the normal one", other.get("/class/1/results_pdf?term_id=1&background=1").status_code in (302, 403, 404) and not os.path.exists(os.path.join(D.INSTANCE_DIR, "pdf_jobs", "x")))
store, runner = A._pdf_job_runtime()
check("no job was created for the refused request", all(store.read(n[:-5])["school_id"] == 1 for n in os.listdir(store.dir) if n.endswith(".json")))

# broadsheet in the background
r, bjob = start("/broadsheet/1/pdf?term_id=1&background=1")
check("broadsheet background redirects to a status page", r.status_code == 302 and bjob)
check("broadsheet job finishes", wait_for(lambda: admin.get(f"/pdf-jobs/{bjob}/status").get_json()["status"] == "completed"))
check("broadsheet download is a PDF", admin.get(f"/pdf-jobs/{bjob}/download").data[:4] == b"%PDF")

# a failing render is reported, and the worker keeps working
real_builder = A.build_class_results_pdf
A.build_class_results_pdf = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("renderer exploded"))
r, fjob = start("/class/1/results_pdf?term_id=1&background=1")
check("failing job ends as failed with a reason", wait_for(lambda: admin.get(f"/pdf-jobs/{fjob}/status").get_json()["status"] == "failed"))
check("the failure message reaches the user", "renderer exploded" in (admin.get(f"/pdf-jobs/{fjob}/status").get_json().get("error") or ""))
check("a failed job has nothing to download", admin.get(f"/pdf-jobs/{fjob}/download").status_code == 404)
A.build_class_results_pdf = real_builder
r, again = start("/class/1/results_pdf?term_id=1&background=1")
check("the worker survived the failure", wait_for(lambda: admin.get(f"/pdf-jobs/{again}/status").get_json()["status"] == "completed"))

# ------------------------------------------------------------------ 5. a long render never holds a database transaction
gate, started = threading.Event(), threading.Event()


def slow_builder(*a, **k):
    started.set()
    gate.wait(20)
    return real_builder(*a, **k)


A.build_class_results_pdf = slow_builder
r, sjob = start("/class/1/results_pdf?term_id=1&background=1")
check("slow job starts", started.wait(20))
t0 = time.time()
w = sqlite3.connect(D.DB_PATH, timeout=1)                       # 1 s busy timeout: fails if a long transaction holds the write lock
w.execute("UPDATE schools SET name=name WHERE id=1")
w.commit()
w.close()
check("a database write succeeds immediately while a PDF is rendering", time.time() - t0 < 1.0, time.time() - t0)
check("the page that serves status is responsive meanwhile", admin.get(f"/pdf-jobs/{sjob}/status").get_json()["status"] == "processing")

# per-school queue limit
store.max_active = 2
r2, j2 = start("/broadsheet/1/pdf?term_id=1&background=1")          # second active job (queued behind the slow one)
r3 = admin.get("/broadsheet/1/pdf?term_id=1&background=1&scale=1.1")          # third: over the limit
check("over the per-school limit the request is refused with a message, no job created",
      r3.status_code == 302 and "/pdf-jobs/" not in r3.headers.get("Location", ""), r3.headers.get("Location"))
check("...and the message says why", "already in progress" in html(admin.get(r3.headers.get("Location", "/dashboard"))), "")
gate.set()
check("queued jobs complete once the slow one is released", wait_for(lambda: all(admin.get(f"/pdf-jobs/{j}/status").get_json()["status"] == "completed" for j in (sjob, j2))))
A.build_class_results_pdf = real_builder
store.max_active = 3

# ------------------------------------------------------------------ 6. same-site 'back' links only
page = admin.get(f"/pdf-jobs/{job}?back=https://evil.example/")
check("an off-site back link is ignored", "evil.example" not in html(page))
check("the 'Prepare in background' button appears on the class results page", "background=1" in html(admin.get("/class/1/results?term_id=1")))
check("the 'Prepare in background' button appears on the broadsheet page", "background=1" in html(admin.get("/broadsheet/1?term_id=1")))

print(f"\n{PASS} checks passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
