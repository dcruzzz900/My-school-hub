#!/usr/bin/env python3
"""Database health checks and safe recovery for My School Hub.

    python db_health.py                        # read-only report (exit 0 ok, 1 warning, 2 critical)
    python db_health.py --write-status         # also save <DATA_DIR>/db_health.json
    python db_health.py --quarantine-presence --confirm
                                               # MOVE an invalid presence database aside (never school.db, never deletes)

Runs as its own process (CLI, daily monitor, Super Admin page) so integrity checks never run inside ordinary requests,
and reading file headers cannot disturb the web server's SQLite locks. Databases are opened with mode=ro only, and only
after their file signature has been checked.
"""
import datetime as dt
import glob
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import persistent_storage as ps
from sqlite_ops import is_lock_error

log = logging.getLogger("db_health")
HERE = os.path.dirname(os.path.abspath(__file__))
STATUS_NAME = "db_health.json"
RANK = {"ok": 0, "warning": 1, "critical": 2}
WAL_WARN_BYTES = 128 * 1024 * 1024
BACKUP_MAX_AGE_H = 36


def data_dir():
    return ps.resolve_data_dir(os.path.join(HERE, "instance"))


def _sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def check_database(path, required=(), *, immutable=False, bad="critical"):
    """Signature first, then PRAGMA integrity_check on a read-only connection. ``bad`` is the severity of a failure."""
    out = {"path": path, "status": "ok"}
    if not os.path.lexists(path):
        return dict(out, status="absent")
    try:
        st = os.stat(path)
        out.update(size_bytes=st.st_size, mode=oct(stat.S_IMODE(st.st_mode)), uid=st.st_uid, gid=st.st_gid,
                   readable=os.access(path, os.R_OK), writable=os.access(path, os.W_OK))
        for ext in ("-wal", "-shm", "-journal"):
            if os.path.exists(path + ext):
                out[ext[1:] + "_bytes"] = os.path.getsize(path + ext)
        problem = ps.database_file_problem(path) if stat.S_ISREG(st.st_mode) else "it is not a regular file"
        if problem:
            return dict(out, status=bad, problem=problem)
        conn = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro" + ("&immutable=1" if immutable else ""), uri=True, timeout=5)
        try:
            verdict = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
            out.update(integrity=verdict, journal_mode=conn.execute("PRAGMA journal_mode").fetchone()[0])
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            out["row_counts"] = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in required if t in tables}
        finally:
            conn.close()
        missing = [t for t in required if t not in tables]
        if verdict != "ok":
            out.update(status=bad, problem="integrity_check failed")
        elif missing:
            out.update(status=bad, problem="missing tables: " + ", ".join(missing))
        elif out.get("wal_bytes", 0) > WAL_WARN_BYTES:
            out.update(status="warning", problem="the -wal file is large: checkpoints are not completing")
    except (sqlite3.Error, OSError) as exc:
        out.update(status="warning" if is_lock_error(exc) else bad, problem=f"{type(exc).__name__}: {exc}")
    return out


def check_storage(folder):
    required = ps.persistence_required()
    usage = shutil.disk_usage(folder)
    out = {"path": folder, "status": "ok", "persistent_required": required, "mount_point": os.path.ismount(ps.mount_path()),
           "writable": os.access(folder, os.W_OK), "free_bytes": usage.free, "total_bytes": usage.total}
    if not out["writable"]:
        out.update(status="critical", problem="data directory is not writable")
    elif usage.free < max(usage.total // 10, 100 * 1024 * 1024):
        out.update(status="warning", problem="low free disk space")
    return out


def check_backup(folder):
    found = sorted(glob.glob(os.path.join(folder, "backups", "sqlite", "school_*.sqlite")), key=os.path.getmtime)
    if not found:
        return {"status": "warning", "problem": "no verified backup found on this disk (check R2)"}
    newest = found[-1]
    out = check_database(newest, ("schools", "users", "students"), immutable=True)
    out["age_hours"] = round((time.time() - os.path.getmtime(newest)) / 3600, 1)
    try:
        with open(newest + ".json", encoding="utf-8") as fh:
            expected = json.load(fh).get("sha256")
    except (OSError, ValueError):
        expected = None
    if out["status"] == "ok" and expected and _sha(newest) != expected:
        out.update(status="critical", problem="checksum does not match the backup manifest")
    elif out["status"] == "ok" and out["age_hours"] > BACKUP_MAX_AGE_H:
        out.update(status="warning", problem="newest backup is old")
    return out


def check_postgres():
    try:
        import psycopg
        with psycopg.connect(os.environ["DATABASE_URL"].strip(), connect_timeout=5) as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}
    except Exception as exc:                        # message withheld: it can contain the connection string
        return {"status": "critical", "problem": f"cannot connect ({type(exc).__name__})"}


def _presence_path(folder):
    from presence_routes import presence_db_path
    return presence_db_path(folder)


def run_checks():
    now = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    try:
        folder = data_dir()
        if not os.path.isdir(folder):
            raise OSError(f"{folder} does not exist")
    except (ps.PersistentStorageError, OSError) as exc:
        return {"checked_at": now, "status": "critical", "storage": {"status": "critical", "problem": str(exc)}}
    pg = bool((os.environ.get("DATABASE_URL") or "").strip())
    main = check_database(os.path.join(folder, ps.DB_FILE_NAME), ("schools", "users", "students"))
    if main["status"] == "absent" and not pg:
        main.update(status="critical", problem="school.db is missing")
    report = {"checked_at": now, "storage": check_storage(folder), "main": main,
              "presence": check_database(_presence_path(folder), ("presence",), bad="warning"), "backup": check_backup(folder)}
    legacy = os.path.join(folder, "presence.sqlite")
    if os.path.lexists(legacy):                     # informational: the pre-fix file, no longer used
        report["legacy_presence"] = check_database(legacy, bad="ok")
    if pg:
        report["postgres"] = check_postgres()
    report["status"] = max((RANK.get(v["status"], 0), v["status"]) for v in report.values() if isinstance(v, dict))[1]
    if report["status"] == "absent":
        report["status"] = "ok"
    return report


def quarantine_presence():
    """Move an INVALID presence database (and sidecars) into <DATA_DIR>/forensics/. Returns the folder."""
    folder = data_dir()
    path = _presence_path(folder)
    school = os.path.join(folder, ps.DB_FILE_NAME)
    if os.path.realpath(path) == os.path.realpath(school) or (os.path.exists(path) and os.path.exists(school) and os.path.samefile(path, school)):
        raise SystemExit("Refused: the presence path is the school database.")
    result = check_database(path, ("presence",), bad="warning")
    if result["status"] != "warning" or result.get("wal_bytes", 0) > WAL_WARN_BYTES:
        raise SystemExit(f"Refused: {path} is not invalid (status: {result['status']}). Nothing was changed.")
    problem = result.get("problem", "")
    if "locked" in problem or "busy" in problem:
        raise SystemExit("Refused: the file is only locked. Try again later.")
    head = ps.database_file_problem(path) if os.path.isfile(path) else "not a file"
    if not head and result.get("integrity") == "ok":
        with sqlite3.connect(Path(path).absolute().as_uri() + "?mode=ro", uri=True) as c:
            names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if names - {"presence"}:
            raise SystemExit("Refused: this file holds other data. Nothing was changed.")
    dest = os.path.join(folder, "forensics", "presence-" + time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
    os.makedirs(dest)
    for ext in ("", "-wal", "-shm", "-journal"):
        if os.path.isfile(path + ext):
            target = os.path.join(dest, os.path.basename(path) + ext)
            before = _sha(path + ext)
            os.rename(path + ext, target)           # same disk: the bytes are preserved exactly
            if _sha(target) != before:
                raise SystemExit(f"Checksum changed while moving; the file is at {target}. Stop and investigate.")
            print(f"preserved {target} sha256={before}")
    return dest


# ------------------------------------------------------------------ automation
_run_lock = threading.Lock()


def run_in_subprocess(write_status=True, timeout=600):
    args = [sys.executable, os.path.join(HERE, "db_health.py")] + (["--write-status"] if write_status else [])
    with _run_lock:
        done = subprocess.run(args, cwd=HERE, capture_output=True, text=True, timeout=timeout)
    return json.loads(done.stdout)


def _alert(report):
    bad = {k: v.get("problem") for k, v in report.items() if isinstance(v, dict) and v.get("status") in ("warning", "critical")}
    if bad:
        (log.critical if report["status"] == "critical" else log.warning)("DATABASE HEALTH %s: %s", report["status"].upper(), bad)


def _interval_hours():
    try:
        return float(os.environ.get("DB_HEALTH_INTERVAL_HOURS") or (24 if ps.persistence_required() else 0))
    except ValueError:
        return 24.0


def _monitor(folder, hours):
    time.sleep(300)                                 # let the deploy settle
    while True:
        try:
            status = os.path.join(folder, STATUS_NAME)
            if not os.path.exists(status) or time.time() - os.path.getmtime(status) >= hours * 3600:
                _alert(run_in_subprocess())
        except Exception as exc:
            log.error("database health check could not run: %s", type(exc).__name__)
        time.sleep(min(3600, hours * 3600))


def register(app, platform_admin_required):
    """Super Admin on-demand report, plus the daily background check on persistent-disk deployments. Never raises."""
    from flask import jsonify

    @app.route("/platform/database-health")
    @platform_admin_required
    def platform_database_health():
        try:
            resp = jsonify(run_in_subprocess(timeout=100))
        except Exception as exc:
            resp = jsonify({"status": "critical", "problem": f"health check failed ({type(exc).__name__})"})
        resp.headers["Cache-Control"] = "no-store"
        return resp

    try:
        hours = _interval_hours()
        if hours > 0:
            threading.Thread(target=_monitor, args=(data_dir(), max(hours, 1.0)), daemon=True, name="db-health").start()
    except Exception:
        log.exception("database health monitor not started")


def main(argv):
    if "--quarantine-presence" in argv:
        if "--confirm" not in argv:
            raise SystemExit("Add --confirm to approve moving the invalid presence database. Nothing was changed.")
        quarantine_presence()
        return 0
    report = run_checks()
    if "--write-status" in argv and report.get("storage", {}).get("status") != "critical":
        target = os.path.join(data_dir(), STATUS_NAME)
        with open(target + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(report, fh, indent=2)
        os.replace(target + ".tmp", target)
    print(json.dumps(report, indent=2))
    return RANK.get(report["status"], 2)


if __name__ == "__main__":
    logging.basicConfig(level=logging.ERROR)
    sys.exit(main(sys.argv[1:]))
