"""Backup + recovery through the REAL app (real 113-table schema, real HTTP requests, fake R2).  Run: python tests/v150j_backup_scenarios.py"""
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = tempfile.mkdtemp(prefix="v150j_")
os.environ["DATA_DIR"] = DATA
os.environ.pop("RENDER", None)
os.environ.pop("BACKUP_SCHEDULER", None)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.chdir(ROOT)

import app as A
import backup_restore as br
import backup_scheduler as sched
import backup_service as bs
import db as D
from fake_r2_backup import FakeR2
from werkzeug.security import generate_password_hash

A.app.config["TESTING"] = False
A.app.config["PROPAGATE_EXCEPTIONS"] = False
logging.disable(logging.CRITICAL)
PASS, FAIL = 0, []
KEY_ID, SECRET = "AKIAFAKEKEYID123456", "s3cr3t-ValUe-do-not-leak-9876"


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


def post(c, path, data=None, page=None, follow=True):
    d = dict(data or {})
    d["csrf_token"] = tok(c, page or path)
    return c.post(path, data=d, follow_redirects=follow)


def q(sql, args=()):
    c = D.get_db()
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def run(sql, args=()):
    c = D.get_db()
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def client(path, user, pw="Pass1234"):
    A._rate_limit_store.clear()
    c = A.app.test_client()
    post(c, path, {"username": user, "password": pw}, path)
    return c


def wait_idle(m, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        if m.status.current() is None and not [t for t in threading.enumerate() if t.name in ("sh-backup-run", "sh-restore")]:
            return True
        time.sleep(0.1)
    return False


# ------------------------------------------------------------------ fixtures
pw = generate_password_hash("Pass1234")
run("UPDATE users SET password_hash=?", (pw,))
run("INSERT INTO platform_admins(name,username,password_hash) VALUES('Root','root',?)", (pw,))
fake = FakeR2()
bs.register_secrets(KEY_ID, SECRET)
cfg = bs.BackupConfig.from_env(D.DB_PATH, D.INSTANCE_DIR, {"BACKUP_R2_ACCOUNT_ID": "acct1", "BACKUP_R2_ACCESS_KEY_ID": KEY_ID,
                                                         "BACKUP_R2_SECRET_ACCESS_KEY": SECRET, "BACKUP_R2_BUCKET": "school-backups"})
cfg.min_free_bytes = 0
manager = bs.BackupManager(cfg, store=bs.R2BackupStore(fake, "school-backups", cfg.r2.prefix))
bs.reset_manager()
bs._manager = manager
PLATFORM, ADMIN, TEACHER, ANON = client("/platform/login", "root"), client("/login", "admin"), client("/login", "aokafor"), A.app.test_client()
TABLES = q("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")[0][0]      # the 113 application tables

# ------------------------------------------------------------------ 0) wiring
print("=== 0) wiring")
check("the real schema is in place: 113 application tables", TABLES == 113, TABLES)
check("the maintenance gate is the FIRST before_request hook", A.app.before_request_funcs[None][0].__name__ == "_before")
check("no scheduler thread starts in development by default", not [t for t in threading.enumerate() if t.name == "sh-backup-scheduler"])
check("the platform dashboard link to backups still exists", "/platform/backups" in html(PLATFORM.get("/platform/dashboard")))

# ------------------------------------------------------------------ 1) access control
print("=== 1) only a Super Admin can see, download or restore backups")
paths = ["/platform/backups", "/platform/backups/status", "/platform/backups/restore/school_backup_2026-01-01_00-00-00.sqlite", "/platform/backups/file/school_backup_2026-01-01_00-00-00.sqlite"]
for label, who in (("anonymous", ANON), ("school admin", ADMIN), ("teacher", TEACHER)):
    for p in paths:
        r = who.get(p)
        check(f"{label} cannot open {p}", r.status_code in (302, 401, 403, 404) and "Database Backups" not in html(r), r.status_code)
for label, who in (("anonymous", ANON), ("school admin", ADMIN)):
    before = len(os.listdir(cfg.backup_dir)) if os.path.isdir(cfg.backup_dir) else 0
    r = who.post("/platform/backups/create", data={"csrf_token": tok(who, "/login")}, follow_redirects=False)
    check(f"{label} cannot start a backup", r.status_code in (302, 401, 403) and (not r.headers.get("Location", "").endswith("/platform/backups")), r.status_code)
    r = who.post("/platform/backups/restore", data={"name": "x", "csrf_token": tok(who, "/login")}, follow_redirects=False)
    check(f"{label} cannot restore", r.status_code in (302, 401, 403) and "restore" not in r.headers.get("Location", ""), r.status_code)
check("nothing was created by the refused attempts", not manager.local_entries())
r = PLATFORM.post("/platform/backups/create", data={}, follow_redirects=False)
check("a POST without a CSRF token is rejected and starts nothing", r.status_code in (302, 400, 403) and not manager.local_entries() and not manager.status.current(), r.status_code)

# ------------------------------------------------------------------ 2) dashboard
print("=== 2) dashboard")
page = html(PLATFORM.get("/platform/backups"))
check("dashboard loads for the Super Admin", "Database Backups" in page and "Back up now" in page)
check("it shows R2 is configured (bucket only)", "school-backups" in page and "db-backups/" in page)
check("it shows retention 30 daily + 12 monthly", "30 daily + 12 monthly" in page)
check("it shows the empty state", "No backups yet" in page)
check("it explains the scheduler is not running in development", "Not running" in page)
check("the existing restore-procedure help text is still there", "Restoring a production database" in page)
for secret in (KEY_ID, SECRET, "acct1.r2.cloudflarestorage"):
    check(f"the page never contains the R2 credential/endpoint {secret[:8]}…", secret not in page)

# ------------------------------------------------------------------ 3) manual backup
print("=== 3) manual backup from the dashboard")
r = post(PLATFORM, "/platform/backups/create", page="/platform/backups")
check("the manual backup is accepted", "Backup started" in html(r) or "already running" in html(r), html(r)[:200])
check("it finishes", wait_idle(manager))
entries = manager.local_entries()
check("exactly one verified backup was made", len(entries) == 1 and entries[0]["status"] == "verified", entries)
name = entries[0]["name"] if entries else ""
check("timestamped file name", re.fullmatch(r"school_backup_\d{4}-\d\d-\d\d_\d\d-\d\d-\d\d\.sqlite", name) is not None, name)
man = json.load(open(manager.manifest_path(name)))
check("manifest records size, sha256, integrity and the 113 tables", man["integrity"] == "ok" and len(man["sha256"]) == 64 and man["table_count"] == TABLES, man)
check("it was uploaded to R2 and confirmed", fake.names("school-backups") == [name] and man["upload_status"] == "confirmed")
check("the backup contains the same schools/users/students as production", man["counts"] == {"schools": q("select count(*) from schools")[0][0], "users": q("select count(*) from users")[0][0], "students": q("select count(*) from students")[0][0]}, man["counts"])
bc = sqlite3.connect(manager.path(name))
check("the backup is a complete, openable database with all tables", bc.execute("select count(*) from sqlite_master where type='table' and name not like 'sqlite_%'").fetchone()[0] == TABLES and bc.execute("pragma integrity_check").fetchone()[0] == "ok")
bc.close()
check("the action was audited", any(row["action"] == "database_backup_started" for row in q("SELECT action FROM audit_log")))
page = html(PLATFORM.get("/platform/backups"))
check("the dashboard lists it with date, size, status and a restore button", name in page and "Verified, stored in R2" in page and "Restore…" in page and re.search(r"\d+(\.\d)? (KB|MB)", page) is not None and re.search(r"\d{2} \w{3} \d{4}, \d\d:\d\d:\d\d UTC", page) is not None, page[page.find("<h3>Backups"):][:600])
check("last successful backup is shown", "Last successful backup" in page and name in page)
check("the run history shows it", "Recent backup and restore runs" in page and "✅ OK" in page)
r = PLATFORM.get("/platform/backups/status")
js = r.get_json()
check("status endpoint reports the last success", r.status_code == 200 and js["last_success"]["name"] == name and js["maintenance"] is False, js)
r = PLATFORM.post("/platform/backups/test-r2", data={"csrf_token": tok(PLATFORM, "/platform/backups")}, follow_redirects=True)
check("Test R2 connection works", "R2 connection works" in html(r), html(r)[:200])

# ------------------------------------------------------------------ 4) download
print("=== 4) download")
r = PLATFORM.get(f"/platform/backups/file/{name}")
check("Super Admin can download a backup and it matches its checksum", r.status_code == 200 and __import__("hashlib").sha256(r.data).hexdigest() == man["sha256"], r.status_code)
for bad in ("..%2F..%2Fetc%2Fpasswd", "school.db", "school_backup_2026-01-01_00-00-00.sqlite", "%2E%2E%2Fschool.db"):
    check(f"download refuses {bad}", PLATFORM.get(f"/platform/backups/file/{bad}").status_code == 404)
check("a school admin cannot download it", ADMIN.get(f"/platform/backups/file/{name}").status_code in (302, 403, 404))

# ------------------------------------------------------------------ 5) restore
print("=== 5) restore: authorisation, confirmation, safety backup, rollback")
students_a = q("select count(*) from students")[0][0]
users_a = q("select count(*) from users")[0][0]
run("INSERT INTO students (school_id, class_id, first_name, last_name, is_active, admission_no) VALUES (1,1,'After','Backup',1,'AFTER-1')")
students_b = q("select count(*) from students")[0][0]
check("state B differs from the backup (a student was added after it)", students_b == students_a + 1)
sha_live = lambda: __import__("hashlib").sha256(open(D.DB_PATH, "rb").read()).hexdigest()


def restore(who, **kw):
    data = {"name": name, "source": "local", "understand": "1", "confirm_word": "RESTORE", "password": "Pass1234"}
    data.update(kw)
    return post(who, "/platform/backups/restore", data, page="/platform/backups")


page = html(PLATFORM.get(f"/platform/backups/restore/{name}"))
check("the confirmation page shows the validation result and the consequences", "Checked just now" in page and "Everything entered after" in page and "RESTORE" in page)
check("it asks for the password and the word RESTORE", 'name="password"' in page and 'name="confirm_word"' in page)
before = students_b
for label, kw in (("wrong password", {"password": "nope"}), ("wrong confirmation word", {"confirm_word": "restore please"}), ("box not ticked", {"understand": "0"}), ("empty password", {"password": ""})):
    r = restore(PLATFORM, **kw)
    check(f"restore refused: {label}", "Restore not started" in html(r) or "Too many" in html(r), html(r)[:150])
    check(f"database untouched after: {label}", q("select count(*) from students")[0][0] == before and not manager.status.current())
r = restore(ADMIN)
check("a school admin cannot restore even with the right words", q("select count(*) from students")[0][0] == before and "Restore started" not in html(r))
check("refusals were audited", sum(1 for row in q("SELECT action FROM audit_log") if row["action"] == "database_restore_refused") >= 3)
check("a name that is not a backup is refused", "could not be found" in html(restore(PLATFORM, name="../../school.db")))

r = restore(PLATFORM)
check("a confirmed restore starts", "Restore started" in html(r), html(r)[:200])
check("it completes", wait_idle(manager, 90))
last = manager.status.read().get("last_restore", {})
check("restore reported success", last.get("ok") is True, last)
check("the data is back to the backup state (the later student is gone)", q("select count(*) from students")[0][0] == students_a and not q("select 1 from students where admission_no='AFTER-1'"))
check("staff accounts intact", q("select count(*) from users")[0][0] == users_a)
check("all tables present and integrity ok", q("select count(*) from sqlite_master where type='table' and name not like 'sqlite_%'")[0][0] == TABLES and q("pragma integrity_check")[0][0] == "ok")
check("WAL mode preserved", q("pragma journal_mode")[0][0] == "wal", q("pragma journal_mode")[0][0])
safety = last.get("safety_backup", "")
check("a safety backup of the replaced data exists and holds the later student", safety.startswith("school_prerestore_") and sqlite3.connect(manager.path(safety)).execute("select count(*) from students where admission_no='AFTER-1'").fetchone()[0] == 1, safety)
check("the restore was audited (in the restored database)", any(row["action"] == "database_restored" for row in q("SELECT action FROM audit_log")))
check("the site is open again", not br.GATE.is_engaged() and A.app.test_client().get("/healthz").status_code == 200)
r = PLATFORM.get("/platform/backups")
check("the Super Admin session survives and the dashboard reports the restore", r.status_code == 200 and "Last restore: succeeded" in html(r))
check("staff can still sign in after the restore", "Dashboard" in html(client("/login", "admin").get("/dashboard")) or client("/login", "admin").get("/dashboard").status_code == 200)
check("results pages still render from restored data", A.app.test_client().get("/healthz").status_code == 200 and client("/login", "admin").get("/result/1?term_id=1").status_code == 200)

print("=== 5b) rollback when a restore fails half-way")
run("INSERT INTO students (school_id, class_id, first_name, last_name, is_active, admission_no) VALUES (1,1,'Keep','Me',1,'KEEP-1')")
keep_count = q("select count(*) from students")[0][0]
res = br.restore_backup(manager, name, "local", actor="test", hooks={"after_apply": lambda: (_ for _ in ()).throw(RuntimeError("simulated crash"))})
check("the failed restore is reported as rolled back", res["rolled_back"] and not res["ok"], res)
check("the data written before the attempt is exactly back", q("select count(*) from students")[0][0] == keep_count and q("select 1 from students where admission_no='KEEP-1'"))
check("integrity ok and WAL after rollback", q("pragma integrity_check")[0][0] == "ok" and q("pragma journal_mode")[0][0] == "wal")
check("the site reopened", not br.GATE.is_engaged() and A.app.test_client().get("/healthz").status_code == 200)

print("=== 5c) refused restore of damaged / foreign files leaves production byte-identical")
bad = bs.make_name(bs.utcnow().replace(year=2026, month=1, day=2))
shutil.copyfile(manager.path(name), manager.path(bad))
json.dump(man | {"name": bad}, open(manager.manifest_path(bad), "w"))
with open(manager.path(bad), "r+b") as fh:
    fh.seek(20000)
    fh.write(b"corruption!")
live = sha_live()
res = br.restore_backup(manager, bad, "local", actor="test")
check("a damaged backup is refused at validation", not res["ok"] and res["stage"] == "validate" and res["safety_backup"] is None, res)
check("production database file is byte-identical", sha_live() == live)
page = html(PLATFORM.get(f"/platform/backups/restore/{bad}"))
check("the confirmation page for a damaged backup shows the problem and no restore form", "failed its checks" in page and 'name="password"' not in page)
os.remove(manager.path(bad)); os.remove(manager.manifest_path(bad))

print("=== 5d) maintenance window with the real app")
check("engaging the gate succeeds with no requests running", br.GATE.engage("scenario", 2))
r = A.app.test_client().post("/login", data={"username": "admin", "password": "Pass1234"})
check("writes (login) get 503 + Retry-After during the window", r.status_code == 503 and r.headers.get("Retry-After") == "20", r.status_code)
check("health checks stay green", A.app.test_client().get("/healthz").status_code == 200 and A.app.test_client().get("/readyz").status_code == 200)
check("the offline-sync API gets a JSON 503 (devices keep their queue and retry)", A.app.test_client().get("/api/sync/ping").status_code == 503)
check("the admin status poll still works", PLATFORM.get("/platform/backups/status").get_json()["maintenance"] is True)
br.GATE.release()
check("after release everything works again", A.app.test_client().get("/api/sync/ping").status_code in (200, 401))

# ------------------------------------------------------------------ 6) lockout
print("=== 6) repeated wrong confirmations are throttled")
for _ in range(6):
    restore(PLATFORM, password="wrong")
r = restore(PLATFORM)
check("after 5 failures even the right password is refused for a while", "Too many failed" in html(r) and q("select count(*) from students")[0][0] == keep_count, html(r)[:150])

# ------------------------------------------------------------------ 7) scheduler starts once in the real app
print("=== 7) the scheduler starts exactly once")
code = ("import threading, app, backup_scheduler as s\n"
        "import app as again\n"
        "s.maybe_start(); s.maybe_start()\n"
        "print('THREADS', len([t for t in threading.enumerate() if t.name == 'sh-backup-scheduler']))\n")
env = dict(os.environ, DATA_DIR=tempfile.mkdtemp(prefix="v150j_sched_"), BACKUP_SCHEDULER="1", SKIP_DEMO_SEED="1", SECRET_KEY="x")
out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
check("importing the app twice and calling maybe_start twice yields ONE scheduler thread", "THREADS 1" in out.stdout, out.stdout[-200:] + out.stderr[-400:])
check("it published its state for the dashboard", os.path.exists(os.path.join(env["DATA_DIR"], "backups", "sqlite", ".scheduler.lock")))
env2 = dict(env, BACKUP_SCHEDULER="0", DATA_DIR=tempfile.mkdtemp(prefix="v150j_off_"))
out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env2, capture_output=True, text=True, timeout=120)
check("BACKUP_SCHEDULER=0 disables it", "THREADS 0" in out.stdout, out.stdout[-200:])

print(f"\n{PASS} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", FAIL)
sys.exit(1 if FAIL else 0)
