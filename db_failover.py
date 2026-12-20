"""Automatic SQLite fallback when PostgreSQL is configured but unusable.

Why this exists
---------------
``DATABASE_URL`` selects PostgreSQL.  If PostgreSQL is then unreachable, not provisioned, or its driver is missing,
the app used to exit.  With this module the app keeps running on its local SQLite database instead, and says so
loudly (log, ``/healthz``, ``sqlite_fallback_state.json``).

What it deliberately does NOT do
--------------------------------
* It does not copy data between the two databases.  The SQLite file is a *separate* database.  Anything written
  while in fallback stays in SQLite until someone reconciles it.
* It does not silently go back to PostgreSQL after SQLite received writes (that would make data entered during the
  outage vanish from view).  Recovery is automatic only while SQLite is untouched; otherwise a restart (which always
  tries PostgreSQL first) is the explicit step.
* It does not hide configuration mistakes: a malformed ``DATABASE_URL`` still raises ``ValueError``.
* It cannot rescue a request whose PostgreSQL connection dies half-way; that request fails, the next one falls back.

State is per process (one Gunicorn worker on the Render blueprint).  With several workers each decides on its own.

Environment
-----------
DB_FALLBACK_TO_SQLITE          "1" (default) enable fallback; "0" restore the old fail-fast behaviour
DB_FALLBACK_AUTO_RECOVER       "1" (default) return to PostgreSQL once healthy AND SQLite saw no writes
DB_FALLBACK_RECHECK_SECONDS    seconds between PostgreSQL re-checks while in fallback (default 60, 5-3600)
DB_FALLBACK_PROBE_TIMEOUT      connect timeout of one check in seconds (default 5, 1-60)
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone

log = logging.getLogger("db_failover")

STATE_FILE_NAME = "sqlite_fallback_state.json"

_lock = threading.RLock()
_probe_lock = threading.Lock()
_state = {
    "fallback": False,          # True while running on SQLite instead of the configured PostgreSQL
    "reason_code": None,        # e.g. connection_failed / schema_not_provisioned / driver_missing
    "detail": None,             # scrubbed one-line explanation
    "since": None,              # ISO UTC time the fallback began
    "last_probe": 0.0,          # monotonic time of the last PostgreSQL re-check
    "wrote": False,             # True once a fallback-mode SQLite connection committed changes
    "recovered_at": None,
}
_state_dir = None


# ---------------------------------------------------------------- configuration
def _flag(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def _int_env(name: str, default: int, lo: int, hi: int) -> int:
    try:
        value = int((os.environ.get(name) or "").strip() or default)
    except ValueError:
        return default
    return max(lo, min(hi, value))


def fallback_enabled() -> bool:
    # Where a persistent disk is required (Render) the automatic PostgreSQL->SQLite fallback is OFF unless
    # DB_FALLBACK_TO_SQLITE=1 is set explicitly: no silent switch of storage backend.
    import persistent_storage
    return _flag("DB_FALLBACK_TO_SQLITE", not persistent_storage.persistence_required())


def auto_recover_enabled() -> bool:
    return _flag("DB_FALLBACK_AUTO_RECOVER", True)


def recheck_seconds() -> int:
    return _int_env("DB_FALLBACK_RECHECK_SECONDS", 60, 5, 3600)


def probe_timeout() -> int:
    return _int_env("DB_FALLBACK_PROBE_TIMEOUT", 5, 1, 60)


def configure(state_dir: str) -> None:
    """Tell the module where to keep sqlite_fallback_state.json (the app's data directory)."""
    global _state_dir
    _state_dir = state_dir


# ---------------------------------------------------------------- helpers
def scrub(text) -> str:
    """One short line with no connection string, user or password in it."""
    s = " ".join(str(text or "").split())
    s = re.sub(r"postgres(?:ql)?://\S+", "postgresql://[redacted]", s, flags=re.I)
    dsn = (os.environ.get("DATABASE_URL") or "").strip()
    m = re.match(r"postgres(?:ql)?://([^:@/]*)(?::([^@]*))?@", dsn, flags=re.I)
    if m:
        for part in (m.group(2), m.group(1)):
            if part and len(part) >= 3:
                s = s.replace(part, "[redacted]")
    return s[:300]


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write_state_file() -> None:
    if not _state_dir:
        return
    try:
        os.makedirs(_state_dir, exist_ok=True)
        path = os.path.join(_state_dir, STATE_FILE_NAME)
        payload = {k: v for k, v in _state.items() if k != "last_probe"}
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
        os.replace(tmp, path)
    except OSError:
        log.warning("could not write %s", STATE_FILE_NAME)


def previous_fallback_had_writes() -> bool:
    """True if a state file from an earlier run says SQLite received writes during a fallback."""
    if not _state_dir:
        return False
    try:
        with open(os.path.join(_state_dir, STATE_FILE_NAME), encoding="utf-8") as fh:
            return bool(json.load(fh).get("wrote"))
    except (OSError, ValueError):
        return False


# ---------------------------------------------------------------- state
def in_fallback() -> bool:
    return _state["fallback"]


def status() -> dict:
    """Safe-to-expose summary (no credentials)."""
    with _lock:
        return {
            "backend": "sqlite-fallback" if _state["fallback"] else None,
            "reason_code": _state["reason_code"] if _state["fallback"] else None,
            "since": _state["since"] if _state["fallback"] else None,
            "writes_during_fallback": bool(_state["wrote"]) if _state["fallback"] else False,
        }


def reset_for_tests() -> None:
    global _state_dir
    with _lock:
        _state.update(fallback=False, reason_code=None, detail=None, since=None, last_probe=0.0,
                      wrote=False, recovered_at=None)
        _state_dir = None


def trip(reason_code: str, detail) -> None:
    """Switch this process to SQLite.  Idempotent: the first reason wins."""
    with _lock:
        if _state["fallback"]:
            return
        _state.update(fallback=True, reason_code=reason_code, detail=scrub(detail), since=_now_iso(),
                      last_probe=time.monotonic(), wrote=False, recovered_at=None)
        log.error("PostgreSQL unavailable (%s: %s). Running on the SQLite fallback database. "
                  "Data saved now is NOT in PostgreSQL.", reason_code, _state["detail"])
        _write_state_file()
    _release_pool()


def _release_pool() -> None:
    """Close the half-open psycopg pool so its worker threads cannot linger (and so a later recovery starts fresh)."""
    try:
        from pg_runtime.postgres_pool import close_postgres_pool
        close_postgres_pool()
    except Exception:       # driver missing, pool never created, close raced: nothing to release
        pass


def note_writes(total_changes: int) -> None:
    if total_changes and _state["fallback"] and not _state["wrote"]:
        with _lock:
            _state["wrote"] = True
            log.warning("SQLite fallback received its first write; automatic return to PostgreSQL is now disabled "
                        "until the service restarts.")
            _write_state_file()


class TrackedConnection(sqlite3.Connection):
    """SQLite connection that records whether the fallback database has been written to."""

    def commit(self):
        try:
            return super().commit()
        finally:
            note_writes(self.total_changes)

    def close(self):
        try:
            note_writes(self.total_changes)
        finally:
            super().close()


def maybe_recover(probe) -> bool:
    """While in fallback, re-check PostgreSQL at most every recheck_seconds().  Returns True if it switched back.

    ``probe()`` returns ``(ok, reason_code, detail)``.  Only one thread probes at a time; the others keep using SQLite.
    """
    if not _state["fallback"] or not auto_recover_enabled() or _state["wrote"]:
        return False
    if time.monotonic() - _state["last_probe"] < recheck_seconds():
        return False
    if not _probe_lock.acquire(blocking=False):
        return False
    try:
        _state["last_probe"] = time.monotonic()
        ok, _code, _detail = probe()
        if not ok:
            return False
        with _lock:
            if _state["wrote"]:         # a write slipped in while probing
                return False
            _state.update(fallback=False, recovered_at=_now_iso())
            log.warning("PostgreSQL is available again; leaving SQLite fallback (no writes were made to SQLite).")
            _write_state_file()
        return True
    finally:
        _probe_lock.release()
