"""V150: INSERTs whose generated id is needed go through db_compat.insert_execute (RETURNING on PostgreSQL)."""
import glob
import os
import re
import sqlite3
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from db_compat import insert_execute  # noqa: E402


class _FakePgCursor:
    def __init__(self, sink):
        self.sink = sink

    def execute_returning_id(self, sql, params=(), *, key="id"):
        self.sink.append((sql, params, key))
        return 77


class _FakePgConn:
    def __init__(self):
        self.calls = []

    def cursor(self):
        return _FakePgCursor(self.calls)

    def execute(self, *a, **k):                      # must never be used for these INSERTs on PostgreSQL
        raise AssertionError("conn.execute used instead of RETURNING")


def test_postgres_path_uses_explicit_returning_and_exposes_lastrowid():
    conn = _FakePgConn()
    res = insert_execute(conn, "INSERT INTO t(a) VALUES (?)", ("x",))
    assert res.lastrowid == 77 and conn.calls == [("INSERT INTO t(a) VALUES (?)", ("x",), "id")]


def test_sqlite_path_is_unchanged():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE t(id INTEGER PRIMARY KEY AUTOINCREMENT, a TEXT)")
    first = insert_execute(conn, "INSERT INTO t(a) VALUES (?)", ("x",))
    second = insert_execute(conn, "INSERT INTO t(a) VALUES (?)", ("y",))
    assert (first.lastrowid, second.lastrowid) == (1, 2)


def test_no_runtime_code_reads_lastrowid_from_a_plain_execute():
    """Every .lastrowid in application code must follow an insert_execute( within 30 lines (db.py migrations and tests excluded)."""
    offenders = []
    for path in glob.glob(os.path.join(ROOT, "*.py")):
        name = os.path.basename(path)
        if name in ("db.py", "db_compat.py"):
            continue
        lines = open(path, encoding="utf-8", errors="ignore").read().split("\n")
        for i, line in enumerate(lines):
            if re.search(r"\.lastrowid\b", line) and not any("insert_execute(" in l for l in lines[max(0, i - 30):i + 1]):
                offenders.append(f"{name}:{i + 1}")
    assert not offenders, offenders


# ---- introspection helpers (V150) -------------------------------------------------------------
from db_compat import database_verdict, table_columns, table_exists, table_names  # noqa: E402


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class _FakePgIntrospect:
    """Not an sqlite3.Connection -> takes the PostgreSQL branch."""
    def __init__(self):
        self.sql = []

    def execute(self, sql, params=()):
        self.sql.append(sql)
        if "to_regclass" in sql:
            return _Rows([("staff_documents",)] if params == ("staff_documents",) else [(None,)])
        if "information_schema.columns" in sql:
            return _Rows([("id",), ("arm",)])
        if "information_schema.tables" in sql:
            return _Rows([("users",), ("classes",)])
        if sql.startswith("SELECT 1"):
            return _Rows([(1,)])
        raise AssertionError("SQLite-only SQL reached PostgreSQL: " + sql)


def test_introspection_on_sqlite():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE classes(id INTEGER PRIMARY KEY, name TEXT, arm TEXT)")
    assert table_exists(conn, "classes") and not table_exists(conn, "nope")
    assert table_columns(conn, "classes") == {"id", "name", "arm"} and table_names(conn) == ["classes"]
    assert database_verdict(conn) == "ok"


def test_introspection_on_postgres_uses_catalog_queries_only():
    conn = _FakePgIntrospect()
    assert table_exists(conn, "staff_documents") and not table_exists(conn, "other")
    assert table_columns(conn, "classes") == {"id", "arm"} and table_names(conn) == ["users", "classes"]
    assert database_verdict(conn) == "ok"
    assert not any("sqlite_master" in q or "PRAGMA" in q for q in conn.sql)
