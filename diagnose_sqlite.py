#!/usr/bin/env python3
"""Diagnose school.db without ever opening the original with SQLite. Standalone (standard library only).

    python tools/diagnose_sqlite.py              # writes nothing on the data disk
    python tools/diagnose_sqlite.py --preserve   # first copies school.db + sidecars to <DATA_DIR>/forensics/<time>/
"""
import glob, hashlib, os, shutil, sqlite3, sys, tempfile, time

DATA = os.environ.get("DATA_DIR") or "/var/data"
MOUNT = os.environ.get("PERSISTENT_MOUNT_PATH") or "/var/data"
DB = os.path.join(DATA, "school.db")
SIDE = ("", "-wal", "-shm", "-journal")
KEY = ("schools", "users", "platform_admins", "students", "enrollments", "scores", "attendance_records", "terms", "classes")


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def show(path):
    st = os.stat(path)
    print(f"  {path}  {st.st_size} bytes  modified {time.strftime('%F %T', time.gmtime(st.st_mtime))}Z")


def check(path, sidecars=True):
    """Integrity and row counts of a THROWAWAY copy of path."""
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "copy.db")
        for ext in SIDE if sidecars else ("",):
            if os.path.exists(path + ext):
                shutil.copyfile(path + ext, copy + ext)
        try:
            con = sqlite3.connect(copy)
            try:
                result = [r[0] for r in con.execute("PRAGMA integrity_check(20)")]
                names = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
                counts = {}
                for t in names:
                    try:
                        counts[t] = con.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
                    except sqlite3.Error as exc:
                        counts[t] = f"UNREADABLE ({exc})"
            finally:
                con.close()
        except sqlite3.Error as exc:
            print(f"    FAILED: {type(exc).__name__}: {exc}")
            return
    print(f"    integrity: {'; '.join(result)[:600]}")
    print(f"    tables: {len(names)}   " + "  ".join(f"{k}={counts.get(k, 'absent')}" for k in KEY))
    if "--all-counts" in sys.argv:
        print("    " + "  ".join(f"{k}={v}" for k, v in sorted(counts.items())))


def main():
    print("== Configuration")
    for k in ("RENDER", "DATA_DIR", "PERSISTENT_MOUNT_PATH", "SQLITE_WAL", "ALLOW_DB_REINIT"):
        print(f"  {k}={os.environ.get(k)!r}")
    print(f"  DATABASE_URL set: {bool(os.environ.get('DATABASE_URL'))}")
    print(f"  resolved database path: {DB}")
    print(f"  {MOUNT} is a mount point: {os.path.ismount(MOUNT)}   writable (permission check): {os.access(DATA, os.W_OK)}")
    if not os.path.isdir(DATA):
        sys.exit(f"{DATA} does not exist: the disk is not attached or DATA_DIR is wrong.")
    usage = shutil.disk_usage(DATA)
    print(f"  disk free: {usage.free} of {usage.total} bytes")

    print("== Database and sidecar files")
    present = [DB + e for e in SIDE if os.path.exists(DB + e)]
    for p in present:
        show(p)
    if DB not in present:
        print("  school.db is MISSING")
    marker = os.path.join(DATA, ".storage_marker.json")
    if os.path.exists(marker):
        print("  marker:", open(marker, errors="replace").read())

    if "--preserve" in sys.argv and present:
        dest = os.path.join(DATA, "forensics", time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
        if usage.free < 2 * sum(os.path.getsize(p) for p in present):
            sys.exit("Not enough free space to preserve copies. Download the files instead; delete nothing.")
        os.makedirs(dest)
        for p in present:
            q = os.path.join(dest, os.path.basename(p))
            shutil.copy2(p, q)
            if sha(p) != sha(q):
                sys.exit(f"Copy of {p} does not match (is something still writing to it?). Stop here.")
            os.chmod(q, 0o400)
            print(f"  preserved {q}  sha256={sha(q)}")

    if os.path.exists(DB):
        with open(DB, "rb") as fh:
            head = fh.read(4096)
        print("== Header")
        print(f"  first 32 bytes: {head[:32].hex(' ')}")
        print(f"  as text: {head[:32]!r}")
        print(f"  SQLite magic present: {head[:16] == b'SQLite format 3' + bytes(1)}   first 4 KiB all zero: {bool(head) and not any(head)}")
        print("== Integrity of a copy, with sidecars")
        check(DB)
        print("== Integrity of a copy, main file only")
        check(DB, sidecars=False)

    print("== Backups on this disk (newest first)")
    found = [p for pat in ("*.db", "*.sqlite") for p in glob.glob(os.path.join(DATA, "backups", "**", pat), recursive=True)]
    for p in sorted(found, key=os.path.getmtime, reverse=True)[:15]:
        show(p)
        check(p)
    if not found:
        print("  none found (check R2 and Render disk snapshots)")


if __name__ == "__main__":
    main()
