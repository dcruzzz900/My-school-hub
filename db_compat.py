"""Small cross-dialect helpers for database operations shared by SQLite and PostgreSQL."""
from __future__ import annotations


def insert_returning_id(cursor, sql: str, params=(), *, key: str = "id") -> int:
    """Execute one INSERT and return its generated key on either backend.

    PostgreSQL cursors must expose ``execute_returning_id``; SQLite cursors use
    the native ``lastrowid``. This explicit helper avoids pretending that
    PostgreSQL supports SQLite's implicit lastrowid contract.
    """
    pg_method = getattr(cursor, "execute_returning_id", None)
    if callable(pg_method):
        return pg_method(sql, params, key=key)
    result = cursor.execute(sql, params) if params is not None else cursor.execute(sql)
    value = getattr(result, "lastrowid", None)
    if value is None:
        raise RuntimeError("INSERT did not return a generated row id")
    return value


def utc_today_iso():
    """Return today's UTC calendar date as YYYY-MM-DD (SQLite date('now') equivalent)."""
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).date().isoformat()


def utc_date_days_ago_iso(days: int) -> str:
    """Return a UTC calendar date N days ago as YYYY-MM-DD."""
    from datetime import date, timedelta

    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ValueError("days must be a non-negative integer")
    return (date.fromisoformat(utc_today_iso()) - timedelta(days=days)).isoformat()


def days_between_iso_dates(start_date, end_date) -> int | None:
    """Whole calendar days from start_date to end_date; None for absent/invalid input."""
    from datetime import date

    if not start_date or not end_date:
        return None
    try:
        start = date.fromisoformat(str(start_date)[:10])
        end = date.fromisoformat(str(end_date)[:10])
    except (TypeError, ValueError):
        return None
    return (end - start).days


class _InsertResult:
    """Minimal stand-in for a cursor after an INSERT: exposes ``lastrowid`` (the generated key)."""
    __slots__ = ("lastrowid",)

    def __init__(self, lastrowid):
        self.lastrowid = lastrowid


def insert_execute(conn, sql: str, params=(), *, key: str = "id"):
    """``conn.execute(INSERT ...)`` whose result still offers ``.lastrowid`` on BOTH backends.

    SQLite: identical to conn.execute (the real cursor is returned).
    PostgreSQL: runs the INSERT with an explicit ``RETURNING <key>`` and wraps the generated key.
    Use it only for INSERTs into tables that have an ``id`` key and whose generated id is needed.
    """
    cursor = conn.cursor()
    pg_method = getattr(cursor, "execute_returning_id", None)
    if callable(pg_method):
        return _InsertResult(pg_method(sql, params, key=key))
    return cursor.execute(sql, params) if params is not None else cursor.execute(sql)


# ---- schema introspection that works on SQLite and PostgreSQL (V150) ---------------------------------
import sqlite3 as _sqlite3


def is_sqlite(conn) -> bool:
    return isinstance(conn, _sqlite3.Connection)


def table_exists(conn, name: str) -> bool:
    if is_sqlite(conn):
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    row = conn.execute("SELECT to_regclass(?)", (name,)).fetchone()
    return row is not None and row[0] is not None


def table_columns(conn, table: str) -> set:
    if is_sqlite(conn):
        return {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}
    rows = conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() AND table_name = ?",
                        (table,)).fetchall()
    return {r[0] for r in rows}


def table_names(conn) -> list:
    if is_sqlite(conn):
        return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'").fetchall()]
    return [r[0] for r in conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'").fetchall()]


def database_verdict(conn) -> str:
    """'ok' when the database is usable. SQLite: full integrity_check. PostgreSQL: a live round-trip (the server owns integrity)."""
    if is_sqlite(conn):
        row = conn.execute("PRAGMA integrity_check").fetchone()
        return row[0] if row else "unknown"
    row = conn.execute("SELECT 1").fetchone()
    return "ok" if row is not None and row[0] == 1 else "unknown"
