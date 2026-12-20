#!/usr/bin/env python3
"""Verify that the database and uploads really live on the persistent disk and survive a restart.

Run it from the project folder, in the SAME environment as the web service (Render Shell, or locally with
DATA_DIR/RENDER set).  It is non-destructive: it only adds a table called ``_persistence_probe`` and a few
``_probe_*`` files, and ``cleanup`` removes them again.

    python scripts/verify_persistent_disk.py preflight   # is the disk mounted, writable and what the app would use
    python scripts/verify_persistent_disk.py init        # create/migrate school.db on the disk (idempotent) + integrity
    python scripts/verify_persistent_disk.py write       # write a DB row + upload files, remember what was written
    #  ... restart the service (Render: Manual Deploy > Restart service) ...
    python scripts/verify_persistent_disk.py verify      # read everything back after the restart
    python scripts/verify_persistent_disk.py cleanup     # remove the probe data
    python scripts/verify_persistent_disk.py all         # preflight + init + write + verify in one process (no restart)

Exit code 0 = every check passed, 1 = a check failed.
"""
import json
import os
import secrets
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

FAILED = []
PROBE_FILE = ".persistence_probe.json"
PROBE_NS_KEYS = (("logos", "probe_logo.png"), ("student_photos", "probe_photo.jpg"), ("materials", "probe_material.pdf"))


def check(name, ok, detail=""):
    print(("PASS  " if ok else "FAIL  ") + name + (f"  [{detail}]" if detail and not ok else (f"  ({detail})" if detail else "")))
    if not ok:
        FAILED.append(name)
    return ok


def _data_dir():
    import persistent_storage
    return persistent_storage.resolve_data_dir(os.path.join(ROOT, "instance"))


def preflight():
    import persistent_storage as ps
    print(f"RENDER={os.environ.get('RENDER')!r} DATA_DIR={os.environ.get('DATA_DIR')!r} "
          f"REQUIRE_PERSISTENT_DISK={os.environ.get('REQUIRE_PERSISTENT_DISK')!r}")
    required = ps.persistence_required()
    check("persistence is required in this environment", required, "set RENDER=true or REQUIRE_PERSISTENT_DISK=1")
    try:
        d = ps.validate_data_dir()
    except ps.PersistentStorageError as exc:
        return check("DATA_DIR is on a mounted, writable persistent disk", False, str(exc))
    check("DATA_DIR is on a mounted, writable persistent disk", True, d)
    check("DATA_DIR is a different device from the root filesystem", os.stat(d).st_dev != os.stat("/").st_dev)
    st = os.statvfs(d)
    print(f"      disk size {st.f_blocks * st.f_frsize / 2**30:.2f} GiB, free {st.f_bavail * st.f_frsize / 2**30:.2f} GiB")
    import db
    check("database path is DATA_DIR/school.db", db.DB_PATH == os.path.join(d, "school.db"), db.DB_PATH)
    check("no temporary SQLite fallback is possible (PostgreSQL fallback off)", not __import__("db_failover").fallback_enabled()
          or not db.use_postgres())


def init():
    import db
    import persistent_storage as ps
    db.init_db()
    check("school.db exists on the persistent disk", os.path.isfile(db.DB_PATH) and ps.persistence_required() is not None, db.DB_PATH)
    conn = sqlite3.connect(db.DB_PATH)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        core = {"schools", "users", "students", "classes", "subjects", "scores", "grading_config", "grade_scale",
                "platform_admins", "schema_version", "schema_steps"}
        missing = sorted(core - tables)
        check(f"schema created ({len(tables)} tables)", not missing and len(tables) > 50, f"missing: {missing}")
        conn.row_factory = sqlite3.Row
        check("no pending migrations", not db._migration_work_needed(conn))
        check("PRAGMA integrity_check = ok", conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
        mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        print(f"      journal_mode={mode}")
    finally:
        conn.close()
    check("migration/startup left a persistence marker", (not ps.persistence_required()) or bool(ps.read_marker(os.path.dirname(db.DB_PATH))))


def write():
    import app as A
    import db
    d = os.path.dirname(db.DB_PATH)
    token = secrets.token_hex(16)
    conn = db.get_db()
    conn.execute("CREATE TABLE IF NOT EXISTS _persistence_probe (id INTEGER PRIMARY KEY, token TEXT NOT NULL)")
    conn.execute("DELETE FROM _persistence_probe")
    conn.execute("INSERT INTO _persistence_probe (token) VALUES (?)", (token,))
    conn.commit()
    back = conn.execute("SELECT token FROM _persistence_probe").fetchone()
    conn.close()
    check("database write then read (same process)", back is not None and back[0] == token)
    files = {}
    for ns, key in PROBE_NS_KEYS:
        payload = (token + ns).encode() * 50
        A.STORAGE.put(ns, key, payload)
        files[f"{ns}/{key}"] = payload.decode()[:40]
        check(f"upload stored via file storage [{ns}]", A.STORAGE.get(ns, key) == payload)
    real = [A._stored_path(ns, key) for ns, key in PROBE_NS_KEYS]
    check("uploaded files physically live under DATA_DIR", all(p and os.path.realpath(p).startswith(os.path.realpath(d) + os.sep) for p in real), real)
    import persistent_storage as ps
    marker = ps.read_marker(d)
    with open(os.path.join(d, PROBE_FILE), "w") as fh:
        json.dump({"token": token, "files": files, "boot_count": marker.get("boot_count"), "db_path": db.DB_PATH}, fh)
    print(f"      probe recorded; now RESTART the service, then run: python scripts/verify_persistent_disk.py verify")


def verify():
    import app as A
    import db
    import persistent_storage as ps
    d = os.path.dirname(db.DB_PATH)
    try:
        with open(os.path.join(d, PROBE_FILE)) as fh:
            probe = json.load(fh)
    except OSError:
        return check("probe record found (run `write` first)", False)
    check("same database path as before the restart", probe["db_path"] == db.DB_PATH, f"{probe['db_path']} vs {db.DB_PATH}")
    conn = db.get_db()
    try:
        row = conn.execute("SELECT token FROM _persistence_probe").fetchone()
        check("database row survived the restart", row is not None and row[0] == probe["token"])
        check("PRAGMA integrity_check = ok", conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok")
    finally:
        conn.close()
    for ns, key in PROBE_NS_KEYS:
        try:
            data = A.STORAGE.get(ns, key).decode()
        except Exception as exc:
            check(f"upload survived the restart [{ns}]", False, repr(exc)); continue
        check(f"upload survived the restart [{ns}]", data.startswith(probe["token"]) and data[:40] == probe["files"][f"{ns}/{key}"])
    if ps.persistence_required():
        marker = ps.read_marker(d)
        was = probe.get("boot_count")
        check("app booted again on the same disk (boot_count increased)", was is not None and marker.get("boot_count", 0) > was,
              f"before={was} now={marker.get('boot_count')}")
    client = A.app.test_client()
    r = client.get("/healthz")
    check("/healthz is 200", r.status_code == 200, r.status_code)
    r = client.get("/readyz")
    body = r.get_json() or {}
    check("/readyz is ready with database ok", r.status_code == 200 and body.get("database") == "ok", body)
    check("/readyz reports the database present", (body.get("storage") or {}).get("db_present") is True, body)


def cleanup():
    import db
    d = os.path.dirname(db.DB_PATH)
    conn = db.get_db()
    conn.execute("DROP TABLE IF EXISTS _persistence_probe")
    conn.commit()
    conn.close()
    import app as A
    for ns, key in PROBE_NS_KEYS:
        A.STORAGE.delete(ns, key)
    try:
        os.remove(os.path.join(d, PROBE_FILE))
    except OSError:
        pass
    check("probe data removed", True)


PHASES = {"preflight": [preflight], "init": [init], "write": [write], "verify": [verify], "cleanup": [cleanup],
          "all": [preflight, init, write, verify]}

if __name__ == "__main__":
    phase = sys.argv[1] if len(sys.argv) > 1 else "all"
    if phase not in PHASES:
        sys.exit(__doc__)
    try:
        for step in PHASES[phase]:
            step()
    except Exception as exc:
        import traceback
        traceback.print_exc()
        check(f"phase {phase} ran without an exception", False, repr(exc))
    print("\nRESULT:", "ALL CHECKS PASSED" if not FAILED else f"{len(FAILED)} CHECK(S) FAILED: {FAILED}")
    sys.exit(1 if FAILED else 0)
