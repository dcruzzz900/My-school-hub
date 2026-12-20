"""SQLite operational hardening for My School Hub (SQLite mode only; PostgreSQL never imports this).

Three small, independent pieces:

* ``configure_connection`` - WAL journal mode, a bounded busy_timeout and a few safe per-connection settings.
* ``retry_on_lock`` / ``run_with_retry`` - bounded, jittered retry for "database is locked" / "database is busy".
* ``safe_backup`` - SQLite online-backup into a ``.partial`` file, integrity-checked, fsynced, then atomically renamed,
  so a crash can never leave a half-written file under a backup's real name.

Why each exists
---------------
Many devices sync at once and SQLite allows ONE writer.  WAL lets readers and the writer run side by side; busy_timeout
makes a second writer wait instead of failing at once.  A wait does not help in one case: a connection that read
first and then tries to write while another writer has committed in between gets SQLITE_BUSY_SNAPSHOT immediately
(no waiting).  Re-running the whole request on a fresh connection fixes that, which is what ``retry_on_lock`` does for
the write routes that are safe to repeat.
"""
from __future__ import annotations

import functools
import logging
import os
import random
import sqlite3
import time
from typing import Any, Callable, Mapping

log = logging.getLogger("sqlite_ops")

BUSY_TIMEOUT_DEFAULT_MS = 30_000          # a writer waits up to 30 s (Gunicorn's worker timeout is 120 s)
BUSY_TIMEOUT_MIN_MS, BUSY_TIMEOUT_MAX_MS = 1_000, 120_000
JOURNAL_SIZE_LIMIT = 64 * 1024 * 1024     # truncate the -wal file back to 64 MiB after a checkpoint
CACHE_KIB = 8 * 1024                      # 8 MiB page cache per connection (negative cache_size = KiB)


# ---------------------------------------------------------------------------------------------- settings
def busy_timeout_ms(env: Mapping[str, str] | None = None) -> int:
    """SQLITE_BUSY_TIMEOUT_MS, clamped to 1-120 s; invalid values fall back to the default."""
    env = os.environ if env is None else env
    raw = (env.get("SQLITE_BUSY_TIMEOUT_MS") or "").strip()
    try:
        value = int(raw)
    except ValueError:
        return BUSY_TIMEOUT_DEFAULT_MS
    return max(BUSY_TIMEOUT_MIN_MS, min(BUSY_TIMEOUT_MAX_MS, value))


def wal_wanted(env: Mapping[str, str] | None = None) -> bool:
    """WAL is on by default.  SQLITE_WAL=0/1 forces it.  It is left off on PythonAnywhere, whose network file system
    does not provide the shared memory WAL needs."""
    env = os.environ if env is None else env
    forced = (env.get("SQLITE_WAL") or "").strip()
    if forced == "1":
        return True
    if forced == "0":
        return False
    return not (env.get("PYTHONANYWHERE_DOMAIN") or env.get("PYTHONANYWHERE_SITE"))


def configure_connection(conn: sqlite3.Connection, *, wal: bool | None = None, busy_ms: int | None = None) -> str:
    """Apply the standard settings to a new connection and return the journal mode in effect."""
    busy_ms = busy_timeout_ms() if busy_ms is None else busy_ms
    wal = wal_wanted() if wal is None else wal
    conn.execute(f"PRAGMA busy_timeout = {int(busy_ms)}")       # first, so every later pragma can wait for a lock
    conn.execute("PRAGMA foreign_keys = OFF")                   # unchanged: the schema's legacy rows are not FK-clean
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute(f"PRAGMA cache_size = -{CACHE_KIB}")
    mode = "delete"
    try:
        mode = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if wal and mode != "wal":
            mode = str(conn.execute("PRAGMA journal_mode = WAL").fetchone()[0]).lower()
        if mode == "wal":                                       # synchronous=NORMAL is only safe in WAL mode
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute(f"PRAGMA journal_size_limit = {JOURNAL_SIZE_LIMIT}")
    except sqlite3.Error:
        pass                                                    # a file system that cannot do WAL: carry on as-is
    return mode


# ---------------------------------------------------------------------------------------------- lock retry
_LOCK_MARKERS = ("database is locked", "database table is locked", "database schema is locked", "database is busy")


def is_lock_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and any(m in str(exc).lower() for m in _LOCK_MARKERS)


def run_with_retry(fn: Callable[..., Any], *args, attempts: int = 4, base_delay: float = 0.15, max_delay: float = 2.0,
                   deadline_s: float = 60.0, sleep: Callable[[float], None] = time.sleep,
                   clock: Callable[[], float] = time.monotonic, **kwargs):
    """Call ``fn`` and retry only when SQLite reports a lock/busy error.

    Retries stop after ``attempts`` calls or once ``deadline_s`` seconds have passed (so the request still finishes
    inside the web server's timeout).  Any other exception is raised immediately and untouched.  The last lock error
    is re-raised if every attempt failed.  Only wrap work that is safe to repeat: it must open its own connection and
    must not have non-database side effects before the write.
    """
    start, delay = clock(), base_delay
    for attempt in range(1, attempts + 1):
        try:
            return fn(*args, **kwargs)
        except sqlite3.OperationalError as exc:
            if not is_lock_error(exc) or attempt == attempts:
                raise
            pause = min(max_delay, delay) * (0.5 + random.random())
            if clock() - start + pause > deadline_s:
                raise
            log.warning("database locked (attempt %d/%d); retrying in %.2fs", attempt, attempts, pause)
            sleep(pause)
            delay *= 2


def retry_on_lock(_fn: Callable | None = None, **options):
    """Decorator form of ``run_with_retry``; usable bare (``@retry_on_lock``) or with options."""
    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            return run_with_retry(fn, *args, **options, **kwargs)
        wrapper.retries_on_lock = True            # introspectable (functools.wraps in outer decorators copies it)
        return wrapper
    return decorator(_fn) if callable(_fn) else decorator


# ---------------------------------------------------------------------------------------------- backups
def _fsync_path(path: str, directory: bool = False) -> None:
    try:
        fd = os.open(path, os.O_RDONLY | (getattr(os, "O_DIRECTORY", 0) if directory else 0))
    except OSError:
        return                                                  # e.g. Windows cannot open a directory: best effort only
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def integrity_verdict(path: str) -> str:
    """'ok' or the first problem SQLite reports, opening the file read-only."""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    try:
        return str(conn.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        conn.close()


def safe_backup(src_path: str, target: str, *, pages: int = 256, pause_s: float = 0.02, busy_ms: int = 60_000,
                check: Callable[[str], str | None] | None = None) -> dict[str, Any]:
    """Copy the live database to ``target`` safely and atomically.

    1. the online-backup API copies ``pages`` pages at a time, pausing between steps, so a busy site keeps serving
       writes while the copy runs and the copy is a consistent snapshot (a plain file copy of a busy database can be
       corrupt, especially in WAL mode where recent data lives in the -wal file);
    2. the copy is written to ``<target>.partial``, checked with PRAGMA integrity_check (and ``check``, which may
       return a problem string), and fsynced;
    3. only then is it renamed to ``target`` (atomic on one volume).  On any failure the partial file is deleted and
       nothing exists under ``target``; an existing ``target`` is never overwritten.

    Returns ``{"path", "bytes", "integrity", "seconds"}``.  Raises RuntimeError on a failed check, FileNotFoundError if the source
    database does not exist, FileExistsError if ``target`` already exists, and lets sqlite3/OS errors through after cleaning up.
    """
    if not os.path.isfile(src_path):
        raise FileNotFoundError(f"there is no database to back up at {src_path}")   # sqlite3.connect would create an empty one
    if os.path.exists(target):
        raise FileExistsError(f"backup target already exists: {target}")
    partial = target + ".partial"
    started = time.monotonic()
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    for stale in (partial, partial + "-wal", partial + "-shm", partial + "-journal"):
        try:
            os.remove(stale)
        except FileNotFoundError:
            pass
    try:
        src = sqlite3.connect(src_path, timeout=busy_ms / 1000)
        try:
            dst = sqlite3.connect(partial)
            try:
                src.backup(dst, pages=pages, sleep=pause_s)
                dst.execute("PRAGMA journal_mode = DELETE")     # a single self-contained file, no -wal sidecar
            finally:
                dst.close()
        finally:
            src.close()
        verdict = integrity_verdict(partial)
        if verdict != "ok":
            raise RuntimeError(f"The backup failed its integrity check ({verdict}) and was discarded.")
        problem = check(partial) if check else None
        if problem:
            raise RuntimeError(f"The backup failed its content check ({problem}) and was discarded.")
        _fsync_path(partial)
        os.replace(partial, target)
        _fsync_path(os.path.dirname(os.path.abspath(target)), directory=True)
    except BaseException:
        for leftover in (partial, partial + "-wal", partial + "-shm", partial + "-journal"):
            try:
                os.remove(leftover)
            except FileNotFoundError:
                pass
        raise
    return {"path": target, "bytes": os.path.getsize(target), "integrity": "ok",
            "seconds": round(time.monotonic() - started, 3)}


def prune_backups(directory: str, prefix: str, suffix: str, keep: int) -> list[str]:
    """Delete all but the newest ``keep`` finished backups named ``<prefix>*<suffix>``.  ``.partial`` files never match."""
    if keep <= 0:
        return []
    names = sorted(f for f in os.listdir(directory) if f.startswith(prefix) and f.endswith(suffix))
    removed = []
    for old in names[:-keep]:
        try:
            os.remove(os.path.join(directory, old))
            removed.append(old)
        except OSError:
            pass
    return removed


def remove_stale_partials(directory: str, max_age_s: float = 3600.0) -> list[str]:
    """Clean up ``*.partial`` files left by a crashed backup (older than ``max_age_s``)."""
    removed, now = [], time.time()
    for f in os.listdir(directory):
        if f.endswith(".partial"):
            p = os.path.join(directory, f)
            try:
                if now - os.path.getmtime(p) > max_age_s:
                    os.remove(p)
                    removed.append(f)
            except OSError:
                pass
    return removed
