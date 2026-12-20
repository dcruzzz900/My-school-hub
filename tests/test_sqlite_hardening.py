"""Unit tests for sqlite_ops (WAL, busy_timeout, lock retry, atomic backups) and pdf_jobs (background PDF queue).
No Flask app is imported; every test uses its own temporary folder."""
import io
import os
import sqlite3
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import pdf_jobs  # noqa: E402
import sqlite_ops as ops  # noqa: E402


def tmp():
    return tempfile.mkdtemp(prefix="hardening_")


def make_db(path, rows=3, wal=True):
    c = sqlite3.connect(path)
    ops.configure_connection(c, wal=wal)
    c.execute("CREATE TABLE IF NOT EXISTS schools (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS t (id INTEGER PRIMARY KEY, v TEXT)")
    for i in range(rows):
        c.execute("INSERT INTO t(v) VALUES (?)", (f"row{i}",))
    c.execute("INSERT INTO schools(name) VALUES ('S')")
    c.commit()
    return c


# ------------------------------------------------------------------------------------------ settings
def test_wal_busy_timeout_and_safe_pragmas_are_applied():
    d = tmp()
    c = sqlite3.connect(os.path.join(d, "a.db"))
    assert ops.configure_connection(c, wal=True, busy_ms=12345) == "wal"
    assert c.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert c.execute("PRAGMA busy_timeout").fetchone()[0] == 12345
    assert c.execute("PRAGMA synchronous").fetchone()[0] == 1                      # NORMAL
    assert c.execute("PRAGMA journal_size_limit").fetchone()[0] == ops.JOURNAL_SIZE_LIMIT
    assert c.execute("PRAGMA temp_store").fetchone()[0] == 2                       # MEMORY
    assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 0                     # unchanged legacy behaviour
    c.close()


def test_wal_can_be_switched_off_and_is_not_forced_back_on():
    d = tmp()
    c = sqlite3.connect(os.path.join(d, "a.db"))
    assert ops.configure_connection(c, wal=False) == "delete"
    assert c.execute("PRAGMA synchronous").fetchone()[0] == 2                      # FULL stays in rollback-journal mode
    c.close()


def test_wal_policy_from_environment():
    assert ops.wal_wanted({}) is True
    assert ops.wal_wanted({"SQLITE_WAL": "0"}) is False
    assert ops.wal_wanted({"SQLITE_WAL": "1", "PYTHONANYWHERE_DOMAIN": "x"}) is True
    assert ops.wal_wanted({"PYTHONANYWHERE_DOMAIN": "eu.pythonanywhere.com"}) is False
    assert ops.wal_wanted({"PYTHONANYWHERE_SITE": "x"}) is False


def test_busy_timeout_is_clamped_and_falls_back_on_garbage():
    assert ops.busy_timeout_ms({}) == 30000
    assert ops.busy_timeout_ms({"SQLITE_BUSY_TIMEOUT_MS": "5000"}) == 5000
    assert ops.busy_timeout_ms({"SQLITE_BUSY_TIMEOUT_MS": "1"}) == ops.BUSY_TIMEOUT_MIN_MS
    assert ops.busy_timeout_ms({"SQLITE_BUSY_TIMEOUT_MS": "99999999"}) == ops.BUSY_TIMEOUT_MAX_MS
    assert ops.busy_timeout_ms({"SQLITE_BUSY_TIMEOUT_MS": "abc"}) == 30000


def test_readers_do_not_block_a_writer_in_wal_mode():
    d = tmp()
    path = os.path.join(d, "a.db")
    w = make_db(path)
    r = sqlite3.connect(path)
    ops.configure_connection(r, wal=True, busy_ms=200)
    r.execute("BEGIN")
    r.execute("SELECT COUNT(*) FROM t").fetchall()                                 # an open read transaction
    w.execute("INSERT INTO t(v) VALUES ('while-reading')")
    w.commit()                                                                     # would fail/wait in rollback-journal mode
    assert r.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 3                  # the reader keeps its snapshot
    r.rollback()
    assert r.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 4
    r.close(); w.close()


# ------------------------------------------------------------------------------------------ lock retry
def locked():
    return sqlite3.OperationalError("database is locked")


def test_lock_errors_are_recognised_precisely():
    assert ops.is_lock_error(locked())
    assert ops.is_lock_error(sqlite3.OperationalError("database table is locked: students"))
    assert not ops.is_lock_error(sqlite3.OperationalError("no such table: x"))
    assert not ops.is_lock_error(ValueError("database is locked"))


def test_retry_succeeds_after_transient_locks_with_growing_backoff():
    calls, pauses = [], []

    def flaky():
        calls.append(1)
        if len(calls) < 3:
            raise locked()
        return "saved"
    assert ops.run_with_retry(flaky, sleep=pauses.append) == "saved"
    assert len(calls) == 3 and len(pauses) == 2 and pauses[1] > 0


def test_retry_gives_up_after_the_attempt_limit_and_raises_the_lock_error():
    calls = []

    def always():
        calls.append(1)
        raise locked()
    try:
        ops.run_with_retry(always, attempts=3, sleep=lambda s: None)
        assert False
    except sqlite3.OperationalError as exc:
        assert ops.is_lock_error(exc)
    assert len(calls) == 3


def test_retry_never_repeats_other_errors():
    calls = []

    def broken():
        calls.append(1)
        raise sqlite3.OperationalError("no such column: nope")
    try:
        ops.run_with_retry(broken, sleep=lambda s: None)
        assert False
    except sqlite3.OperationalError:
        pass
    assert len(calls) == 1
    calls.clear()

    def bug():
        calls.append(1)
        raise KeyError("x")
    try:
        ops.run_with_retry(bug, sleep=lambda s: None)
        assert False
    except KeyError:
        pass
    assert len(calls) == 1


def test_retry_respects_the_overall_deadline():
    now = [0.0]
    calls = []

    def always():
        calls.append(1)
        now[0] += 30
        raise locked()
    try:
        ops.run_with_retry(always, attempts=10, deadline_s=45, sleep=lambda s: None, clock=lambda: now[0])
        assert False
    except sqlite3.OperationalError:
        pass
    assert len(calls) == 2                                                         # stopped by time, not by attempts


def test_decorator_preserves_metadata_and_arguments():
    @ops.retry_on_lock
    def view(a, b=2):
        """doc"""
        return a + b

    @ops.retry_on_lock(attempts=2)
    def view2(a):
        return a
    assert view.__name__ == "view" and view.__doc__ == "doc" and view(1, b=5) == 6 and view2(7) == 7
    assert view.retries_on_lock is True and view2.retries_on_lock is True


def test_real_writer_contention_is_cleared_by_retry():
    d = tmp()
    path = os.path.join(d, "a.db")
    make_db(path).close()
    holder = sqlite3.connect(path, check_same_thread=False)                        # committed from a timer thread below
    ops.configure_connection(holder, wal=True)
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO t(v) VALUES ('held')")
    release = threading.Timer(0.5, holder.commit)
    release.start()

    def write():
        c = sqlite3.connect(path)
        ops.configure_connection(c, wal=True, busy_ms=100)                         # gives up after 100 ms each time
        try:
            c.execute("INSERT INTO t(v) VALUES ('retried')")
            c.commit()
        finally:
            c.close()
    try:
        write()                                                                    # while the lock is held: must fail
        assert False, "expected a lock error"
    except sqlite3.OperationalError as exc:
        assert ops.is_lock_error(exc)
    release.join()                                                                 # first hold released
    holder.execute("BEGIN IMMEDIATE"); holder.execute("INSERT INTO t(v) VALUES ('held2')")
    threading.Timer(0.4, holder.commit).start()
    ops.run_with_retry(write, attempts=8, base_delay=0.1, deadline_s=20)
    rows = [r[0] for r in sqlite3.connect(path).execute("SELECT v FROM t")]
    assert "retried" in rows and "held" in rows and "held2" in rows
    holder.close()


# ------------------------------------------------------------------------------------------ backups
def test_backup_is_verified_atomic_and_leaves_no_partial_file():
    d = tmp()
    src = make_db(os.path.join(d, "live.db"), rows=50)
    src.execute("INSERT INTO t(v) VALUES ('only-in-wal')")                         # committed, still in the -wal file
    src.commit()
    target = os.path.join(d, "backups", "school-1.db")
    info = ops.safe_backup(os.path.join(d, "live.db"), target)
    assert info["integrity"] == "ok" and os.path.exists(target) and info["bytes"] > 0
    assert not [f for f in os.listdir(os.path.dirname(target)) if f.endswith((".partial", "-wal", "-shm", "-journal"))]
    b = sqlite3.connect(target)
    assert b.execute("SELECT COUNT(*) FROM t").fetchone()[0] == 51
    assert b.execute("SELECT v FROM t WHERE v='only-in-wal'").fetchone() is not None
    assert b.execute("PRAGMA journal_mode").fetchone()[0] == "delete"              # one self-contained file
    b.close(); src.close()


def test_backup_refuses_to_overwrite_an_existing_file():
    d = tmp()
    make_db(os.path.join(d, "live.db")).close()
    target = os.path.join(d, "b.db")
    Path(target).write_bytes(b"precious")
    try:
        ops.safe_backup(os.path.join(d, "live.db"), target)
        assert False
    except FileExistsError:
        pass
    assert Path(target).read_bytes() == b"precious"


def test_failed_content_check_discards_the_backup_completely():
    d = tmp()
    make_db(os.path.join(d, "live.db")).close()
    target = os.path.join(d, "b.db")
    try:
        ops.safe_backup(os.path.join(d, "live.db"), target, check=lambda p: "not a school database")
        assert False
    except RuntimeError as exc:
        assert "discarded" in str(exc)
    assert os.listdir(d) == ["live.db"] or sorted(f for f in os.listdir(d) if not f.startswith("live.db")) == []


def test_crash_during_the_final_rename_leaves_nothing_behind():
    d = tmp()
    make_db(os.path.join(d, "live.db")).close()
    target = os.path.join(d, "b.db")
    real = os.replace

    def boom(a, b):
        raise OSError("disk vanished")
    os.replace = boom
    try:
        try:
            ops.safe_backup(os.path.join(d, "live.db"), target)
            assert False
        except OSError:
            pass
    finally:
        os.replace = real
    assert not os.path.exists(target) and not os.path.exists(target + ".partial")


def test_backup_of_a_missing_database_fails_cleanly():
    d = tmp()
    try:
        ops.safe_backup(os.path.join(d, "nope.db"), os.path.join(d, "b.db"))
        assert False
    except FileNotFoundError:
        pass
    assert not os.listdir(d)                                                       # no empty "backup", no stray database


def test_backup_taken_while_writers_are_active_is_consistent():
    d = tmp()
    path = os.path.join(d, "live.db")
    make_db(path, rows=2000).close()
    stop, errors, written = threading.Event(), [], []

    def writer():
        c = sqlite3.connect(path)
        ops.configure_connection(c, wal=True, busy_ms=20000)
        try:
            while not stop.is_set():
                c.execute("INSERT INTO t(v) VALUES ('w')")
                c.commit()
                written.append(1)
                time.sleep(0.001)
        except Exception as exc:                                                   # pragma: no cover
            errors.append(exc)
        finally:
            c.close()
    th = threading.Thread(target=writer)
    th.start()
    try:
        time.sleep(0.1)
        info = ops.safe_backup(path, os.path.join(d, "b.db"), pages=16, pause_s=0.001)
    finally:
        stop.set(); th.join()
    assert not errors and info["integrity"] == "ok" and written
    b = sqlite3.connect(os.path.join(d, "b.db"))
    assert b.execute("SELECT COUNT(*) FROM t").fetchone()[0] >= 2000
    b.close()


def test_prune_keeps_the_newest_and_ignores_partial_files():
    d = tmp()
    for i in range(1, 6):
        Path(d, f"school-2026010{i}.db").write_bytes(b"x")
    Path(d, "school-20260106.db.partial").write_bytes(b"x")
    Path(d, "pre-restore-1.db").write_bytes(b"x")
    removed = ops.prune_backups(d, "school-", ".db", 2)
    assert removed == ["school-20260101.db", "school-20260102.db", "school-20260103.db"]
    assert sorted(os.listdir(d)) == ["pre-restore-1.db", "school-20260104.db", "school-20260105.db", "school-20260106.db.partial"]
    assert ops.prune_backups(d, "school-", ".db", 0) == []


def test_stale_partials_are_cleaned_but_fresh_ones_survive():
    d = tmp()
    old, new = Path(d, "a.db.partial"), Path(d, "b.db.partial")
    old.write_bytes(b"x"); new.write_bytes(b"x")
    os.utime(old, (time.time() - 7200, time.time() - 7200))
    assert ops.remove_stale_partials(d) == ["a.db.partial"] and new.exists()


def test_backup_scripts_use_the_safe_path_and_restore_removes_wal_sidecars():
    import db, backup_db, local_backup
    d = tmp()
    old = (db.INSTANCE_DIR, db.DB_PATH)
    db.INSTANCE_DIR, db.DB_PATH = d, os.path.join(d, "school.db")
    try:
        c = make_db(db.DB_PATH, rows=5)
        c.execute("DROP TABLE schools"); c.execute("CREATE TABLE schools (id INTEGER PRIMARY KEY, name TEXT)")
        c.execute("INSERT INTO schools(name) VALUES ('Alpha')"); c.commit()
        path, schools = backup_db.make_backup(os.path.join(d, "out"), keep=2)
        assert schools == 1 and os.path.exists(path)
        local = local_backup.make_backup(keep=2, include_files=False)
        assert os.path.exists(local) and local_backup.verify(local)
        c.execute("INSERT INTO t(v) VALUES ('after-backup')"); c.commit()
        assert os.path.exists(db.DB_PATH + "-wal")                                  # WAL sidecar exists while the DB is open
        c.close()
        safety = local_backup.restore_backup(os.path.basename(local))
        assert safety and os.path.exists(safety)
        assert not os.path.exists(db.DB_PATH + "-wal") and not os.path.exists(db.DB_PATH + "-shm")
        r = sqlite3.connect(db.DB_PATH)
        assert r.execute("SELECT COUNT(*) FROM t WHERE v='after-backup'").fetchone()[0] == 0     # rolled back to the snapshot
        r.close()
        for _ in range(3):
            time.sleep(1.05)
            backup_db.make_backup(os.path.join(d, "out"), keep=2)
        assert len([f for f in os.listdir(os.path.join(d, "out")) if f.endswith(".db")]) == 2
    finally:
        db.INSTANCE_DIR, db.DB_PATH = old


# ------------------------------------------------------------------------------------------ pdf jobs
PDF = b"%PDF-1.4\n%fake\n"


def store(**kw):
    return pdf_jobs.PdfJobStore(os.path.join(tmp(), "jobs"), **kw)


def test_job_ids_are_validated_before_touching_the_file_system():
    s = store()
    for bad in ("../etc/passwd", "a/b", "short", "x" * 41, "", None, 5, "id with space......."):
        assert s.read(bad) is None and not s.valid_id(bad)


def test_job_lifecycle_and_ownership():
    s = store()
    job = s.create(kind="class_results", school_id=7, user_id=11, filename="r.pdf")
    assert job["status"] == "queued" and s.valid_id(job["id"]) and len(job["id"]) >= 20
    assert s.owned_by(job["id"], 7, 11)["id"] == job["id"]
    assert s.owned_by(job["id"], 8, 11) is None                                    # another school
    assert s.owned_by(job["id"], 7, 12) is None                                    # another user
    view = pdf_jobs.public_view(s.read(job["id"]))
    assert set(view) == {"id", "status", "filename", "kind", "bytes", "error"} and "school_id" not in view


def test_inline_runner_writes_the_pdf_and_marks_done():
    s = store()
    r = pdf_jobs.PdfJobRunner(s, inline=True)
    job = s.create(kind="k", school_id=1, user_id=1, filename="r.pdf")
    r.submit(job, lambda: io.BytesIO(PDF))
    done = s.read(job["id"])
    assert done["status"] == "done" and done["bytes"] == len(PDF) and Path(s.pdf_path(job["id"])).read_bytes() == PDF
    assert not [f for f in os.listdir(s.dir) if f.endswith(".tmp")]


def test_context_wrapper_is_used_around_the_render():
    s = store()
    seen = []
    r = pdf_jobs.PdfJobRunner(s, inline=True)
    job = s.create(kind="k", school_id=1, user_id=1, filename="r.pdf")
    r.submit(job, lambda: seen.append("render") or PDF, context=lambda fn: (seen.append("enter"), fn())[1])
    assert seen == ["enter", "render"] and s.read(job["id"])["status"] == "done"


def test_render_errors_and_non_pdf_output_fail_the_job_but_not_the_worker():
    s = store()
    r = pdf_jobs.PdfJobRunner(s, inline=True)
    a = s.create(kind="k", school_id=1, user_id=1, filename="a.pdf")
    r.submit(a, lambda: (_ for _ in ()).throw(RuntimeError("chromium crashed")))
    b = s.create(kind="k", school_id=1, user_id=1, filename="b.pdf")
    r.submit(b, lambda: b"<html>not a pdf</html>")
    c = s.create(kind="k", school_id=1, user_id=1, filename="c.pdf")
    r.submit(c, lambda: PDF)
    assert s.read(a["id"])["status"] == "failed" and "chromium crashed" in s.read(a["id"])["error"]
    assert s.read(b["id"])["status"] == "failed" and not os.path.exists(s.pdf_path(b["id"]))
    assert s.read(c["id"])["status"] == "done"
    assert pdf_jobs.public_view(s.read(a["id"]))["error"]                          # the user is told why


def test_threaded_runner_completes_in_the_background_and_limits_concurrency():
    s = store()
    r = pdf_jobs.PdfJobRunner(s, workers=1)
    gate, running, peak = threading.Event(), [0], [0]

    def slow():
        running[0] += 1; peak[0] = max(peak[0], running[0])
        gate.wait(5)
        running[0] -= 1
        return PDF
    jobs = [s.create(kind="k", school_id=i, user_id=1, filename=f"{i}.pdf") for i in range(3)]
    for j in jobs:
        r.submit(j, slow)
    time.sleep(0.2)
    assert s.read(jobs[0]["id"])["status"] == "running" and s.read(jobs[1]["id"])["status"] == "queued"
    gate.set()
    for _ in range(100):
        if all(s.read(j["id"])["status"] == "done" for j in jobs):
            break
        time.sleep(0.05)
    assert all(s.read(j["id"])["status"] == "done" for j in jobs) and peak[0] == 1


def test_per_school_active_job_limit():
    s = store(max_active_per_school=2)
    s.create(kind="k", school_id=1, user_id=1, filename="1.pdf")
    s.create(kind="k", school_id=1, user_id=2, filename="2.pdf")
    try:
        s.create(kind="k", school_id=1, user_id=3, filename="3.pdf")
        assert False
    except pdf_jobs.TooManyJobs:
        pass
    assert s.create(kind="k", school_id=2, user_id=1, filename="x.pdf")["status"] == "queued"   # other schools unaffected


def test_finished_jobs_do_not_count_toward_the_limit():
    s = store(max_active_per_school=1)
    r = pdf_jobs.PdfJobRunner(s, inline=True)
    for _ in range(3):
        j = s.create(kind="k", school_id=1, user_id=1, filename="x.pdf")
        r.submit(j, lambda: PDF)


def test_interrupted_jobs_are_reported_failed_instead_of_polling_forever():
    now = [1000.0]
    s = store(stale_s=60, clock=lambda: now[0])
    job = s.create(kind="k", school_id=1, user_id=1, filename="x.pdf")
    now[0] += 30
    assert s.read(job["id"])["status"] == "queued"
    now[0] += 120
    stale = s.read(job["id"])
    assert stale["status"] == "failed" and "interrupted" in stale["error"]
    assert s.active_count(1) == 0                                                  # and it frees the school's slot


def test_expired_jobs_and_files_are_removed():
    now = [1000.0]
    s = store(ttl_s=100, clock=lambda: now[0])
    job = s.create(kind="k", school_id=1, user_id=1, filename="x.pdf")
    Path(s.pdf_path(job["id"])).write_bytes(PDF)
    for f in os.listdir(s.dir):
        os.utime(os.path.join(s.dir, f), (now[0] - 500, now[0] - 500))
    assert sorted(s.cleanup()) == sorted([f"{job['id']}.json", f"{job['id']}.pdf"]) and s.read(job["id"]) is None


def test_job_state_writes_are_atomic_and_leave_no_tmp_files():
    s = store()
    job = s.create(kind="k", school_id=1, user_id=1, filename="x.pdf")
    for _ in range(20):
        s.update(job["id"], status="running")
    assert not [f for f in os.listdir(s.dir) if f.endswith(".tmp")]


def test_env_int_parsing():
    assert pdf_jobs._int_env({}, "X", 3, 1, 9) == 3
    assert pdf_jobs._int_env({"X": "7"}, "X", 3, 1, 9) == 7
    assert pdf_jobs._int_env({"X": "70"}, "X", 3, 1, 9) == 9
    assert pdf_jobs._int_env({"X": "zzz"}, "X", 3, 1, 9) == 3
