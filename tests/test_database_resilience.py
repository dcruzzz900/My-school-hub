"""Presence failure isolation and database protection (the ten production scenarios). Runs with pytest or unittest.
Each app scenario boots the real app.py in a fresh process against a throwaway DATA_DIR."""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BAD = b"this is not a database " * 50

PRELUDE = """
import os, sys, json, sqlite3, time, threading, hashlib
import app as A, db
D = db.INSTANCE_DIR
store = A.app.config["PRESENCE_STORE"]
store.retry_after = 0
import re
from werkzeug.security import generate_password_hash
c = db.get_db()
adm = c.execute("SELECT id,username,school_id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()
c.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash("Pass1234"), adm["id"])); c.commit()
c.close()
def client():
    cl = A.app.test_client()
    tok = re.search(r'name="csrf_token" value="([^"]+)"', cl.get("/login").get_data(as_text=True)).group(1)
    cl.post("/login", data={"username": adm["username"], "password": "Pass1234", "csrf_token": tok}, follow_redirects=True)
    with cl.session_transaction() as s:
        s["_csrf_token"] = "t"
    return cl
cl = client()
def beat(): return cl.post("/api/presence/heartbeat", headers={"X-CSRF-Token": "t"}).status_code
def online(): return cl.get("/api/presence/online").status_code
def pages():
    out = [cl.get(p).status_code for p in ("/dashboard", "/admin/students", "/admin/classes", "/admin/school-fees")]
    assert out == [200] * 4, out
"""


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


class Resilience(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def p(self, *names):
        return os.path.join(self.d, *names)

    def put(self, name, data=BAD):
        with open(self.p(name), "wb") as fh:
            fh.write(data)
        return sha(self.p(name))

    def run_py(self, args, **env):
        base = {k: v for k, v in os.environ.items() if k not in ("DATABASE_URL", "RENDER", "REQUIRE_PERSISTENT_DISK", "PRESENCE_DB_PATH")}
        base.update({"DATA_DIR": self.d, "BACKUP_SCHEDULER": "0", **env})
        return subprocess.run([sys.executable] + args, cwd=ROOT, env=base, capture_output=True, text=True, timeout=120)

    def app(self, body, **env):
        r = self.run_py(["-c", PRELUDE + textwrap.dedent(body)], **env)
        self.assertEqual(r.returncode, 0, r.stderr[-4000:])
        return r

    def test_01_both_healthy(self):
        self.app("pages(); assert beat() == 200; assert online() == 200; assert os.path.isfile(os.path.join(D, 'presence.db'))")

    def test_02_presence_unavailable(self):
        os.mkdir(self.p("presence.db"))                    # cannot be opened as a database
        r = self.app("pages(); assert beat() == 503; assert online() == 503; pages()")
        self.assertIn("presence disabled", r.stderr)

    def test_03_presence_missing_is_created_and_recreated(self):
        self.app("""
            path = os.path.join(D, 'presence.db')
            assert beat() == 200
            for e in ('', '-wal', '-shm'):
                if os.path.exists(path + e): os.remove(path + e)
            assert beat() == 503          # never silently reopened as an empty file mid-operation
            assert beat() == 200          # genuinely absent at the next check, so created
        """)

    def test_04_presence_invalid_is_left_untouched(self):
        for data in (BAD, b"", b"SQLite format 3\x00" + b"\x00" * 10):
            before = self.put("presence.db", data)
            self.app("pages(); assert beat() == 503; assert online() == 503; pages()")
            self.assertEqual(sha(self.p("presence.db")), before)

    def test_04b_production_case_bad_legacy_file(self):
        before = self.put("presence.sqlite")
        self.app("assert beat() == 200; assert online() == 200; pages()")
        self.assertEqual(sha(self.p("presence.sqlite")), before)

    def test_04c_presence_never_opens_school_database(self):
        self.app("pages(); assert beat() == 503; pages()", PRESENCE_DB_PATH="school.db")
        con = sqlite3.connect(self.p("school.db"))
        self.assertIsNone(con.execute("SELECT 1 FROM sqlite_master WHERE name='presence'").fetchone())
        con.close()

    def test_05_main_invalid_refuses_to_start_and_keeps_bytes(self):
        before = self.put("school.db")
        r = self.run_py(["-c", "import app"])
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("DatabaseUnusableError", r.stderr)
        self.assertEqual(sha(self.p("school.db")), before)

    @unittest.skipIf(os.path.ismount("/var/data"), "a real disk is mounted here")
    def test_06_persistent_disk_unavailable(self):
        existed = os.path.exists("/var/data")
        r = self.run_py(["-c", "import app"], REQUIRE_PERSISTENT_DISK="1", DATA_DIR="/var/data", PERSISTENT_MOUNT_PATH="/var/data")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("is not a mounted disk", r.stderr)
        self.assertEqual(os.path.exists("/var/data"), existed)     # never created on temporary storage

    def test_06b_concurrent_first_use(self):
        self.app("""
            import presence
            stores = [presence.PresenceStore(os.path.join(D, 'race.db')) for _ in range(8)]
            errors = []
            def go(i):
                for _ in range(5):
                    try: stores[i].touch('staff', i, 1, 'staff')
                    except Exception as e: errors.append(str(e))
            ts = [threading.Thread(target=go, args=(i,)) for i in range(8)]
            [t.start() for t in ts]; [t.join() for t in ts]
            assert not errors, errors
            assert len(stores[0].online()) == 8
        """)

    def test_07_locked(self):
        self.app("""
            assert beat() == 200
            lock = sqlite3.connect(os.path.join(D, 'presence.db')); lock.execute('BEGIN IMMEDIATE')
            store.timeout = 0.5; store._last_touch.clear()
            t = time.time(); assert beat() == 503; assert time.time() - t < 5
            assert store.available                 # a lock does not disable the service
            pages(); lock.rollback(); lock.close(); assert beat() == 200

            main = sqlite3.connect(db.DB_PATH, check_same_thread=False); main.execute('BEGIN IMMEDIATE')
            threading.Timer(1.0, main.rollback).start()
            w = db.get_db(); w.execute("UPDATE schools SET name = name"); w.commit(); w.close()   # waits, then succeeds
        """)

    def test_08_restart_keeps_data(self):
        self.app("""
            c = db.get_db(); c.execute("UPDATE schools SET name='Restart Marker' WHERE id=?", (adm['school_id'],)); c.commit(); c.close()
            assert beat() == 200
        """)
        self.app("""
            c = db.get_db(); assert c.execute("SELECT name FROM schools WHERE id=?", (adm['school_id'],)).fetchone()[0] == 'Restart Marker'; c.close()
            assert len(store.online()) == 1
        """)

    def test_09_backup_restore_with_broken_presence(self):
        before = self.put("presence.db")
        self.app("""
            import backup_service, backup_restore
            m = backup_service.get_manager()
            def name(v=None):
                c = db.get_db()
                if v: c.execute("UPDATE schools SET name=? WHERE id=?", (v, adm['school_id'])); c.commit()
                out = c.execute("SELECT name FROM schools WHERE id=?", (adm['school_id'],)).fetchone()[0]; c.close(); return out
            name('Before backup')
            with m.operation():
                snap = m.snapshot('manual')
            name('After backup')
            res = backup_restore.restore_backup(m, snap['name'], 'local')
            assert res['ok'], res
            assert name() == 'Before backup'
            pages(); assert beat() == 503
        """)
        self.assertEqual(sha(self.p("presence.db")), before)

    def test_10_initialisation_after_deployment(self):
        self.app("pages(); assert beat() == 200")
        con = sqlite3.connect(self.p("school.db"))
        first = con.execute("SELECT (SELECT COUNT(*) FROM schools), (SELECT COUNT(*) FROM users), (SELECT COUNT(*) FROM students)").fetchone()
        con.close()
        self.app("pages()")
        con = sqlite3.connect(self.p("school.db"))
        self.assertEqual(con.execute("SELECT (SELECT COUNT(*) FROM schools), (SELECT COUNT(*) FROM users), (SELECT COUNT(*) FROM students)").fetchone(), first)
        con.close()

    def test_11_backup_storage_broken(self):
        self.app("pages()")
        import shutil
        shutil.rmtree(self.p("backups"), ignore_errors=True)
        self.put("backups")                                # a file where the folder should be
        self.app("pages(); assert beat() == 200")

    def test_12_health_report_and_approved_quarantine(self):
        self.app("pages()")
        before = self.put("presence.db")
        r = self.run_py(["db_health.py"])
        report = json.loads(r.stdout)
        self.assertEqual((r.returncode, report["main"]["integrity"], report["presence"]["status"]), (1, "ok", "warning"), r.stdout)
        self.assertNotEqual(self.run_py(["db_health.py", "--quarantine-presence"]).returncode, 0)     # no approval
        self.assertEqual(sha(self.p("presence.db")), before)
        self.assertEqual(self.run_py(["db_health.py", "--quarantine-presence", "--confirm"]).returncode, 0)
        self.assertFalse(os.path.exists(self.p("presence.db")))
        kept = os.listdir(self.p("forensics"))[0]
        self.assertEqual(sha(self.p("forensics", kept, "presence.db")), before)
        bad_main = self.put("school.db")
        r = self.run_py(["db_health.py"])
        self.assertEqual((r.returncode, json.loads(r.stdout)["main"]["status"]), (2, "critical"))
        self.assertEqual(sha(self.p("school.db")), bad_main)
        r = self.run_py(["db_health.py", "--quarantine-presence", "--confirm"], PRESENCE_DB_PATH="school.db")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(sha(self.p("school.db")), bad_main)

    def test_13_platform_health_page_is_super_admin_only(self):
        self.app("""
            assert cl.get('/platform/database-health').status_code in (302, 403)
            c = db.get_db(); c.execute("INSERT INTO platform_admins (name,username,password_hash) VALUES ('R','rootx','x')"); c.commit()
            pid = c.execute("SELECT id FROM platform_admins WHERE username='rootx'").fetchone()[0]; c.close()
            p = A.app.test_client()
            with p.session_transaction() as s: s.update(platform_admin_id=pid, platform_admin_name='R')
            r = p.get('/platform/database-health'); assert r.status_code == 200, r.status_code
            assert r.get_json()['main']['integrity'] == 'ok', r.get_json()
        """)

    @unittest.skipIf(os.name != "posix", "needs POSIX descriptors")
    def test_14_gunicorn_pipe_guard_blocks_writes_into_a_database(self):
        r = self.run_py(["-c", textwrap.dedent("""
            import os, sqlite3, queue, runpy, types, logging
            class Q:                                   # same attributes and write as gunicorn's PollableMethodQueue
                def __init__(self): self._r, self._write_fd = os.pipe(); self._queue = queue.SimpleQueue()
                def defer(self, cb, *a): self._queue.put(cb); os.write(self._write_fd, b'\\x00')
                def close(self): os.close(self._write_fd)
            q = Q(); old = q._write_fd
            runpy.run_path('gunicorn.conf.py')['post_worker_init'](types.SimpleNamespace(method_queue=q, log=logging.getLogger()))
            q.defer(print); assert os.read(q._r, 9) == b'\\x00'      # normal wake-up still works
            p = os.path.join(os.environ['DATA_DIR'], 'x.db')
            c = sqlite3.connect(p); c.execute('create table t(x)'); c.commit(); c.close()
            f = os.open(p, os.O_RDWR); os.dup2(f, q._write_fd)         # worst case: the pipe's number now means a database
            for _ in range(95): q.defer(print)
            assert open(p, 'rb').read(16) == b'SQLite format 3\\x00'
        """)])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("PIPE GUARD", r.stderr)


if __name__ == "__main__":
    unittest.main()
