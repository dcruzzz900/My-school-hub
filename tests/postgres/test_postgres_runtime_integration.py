"""Adapter behaviours the SQLite-written routes rely on (offline, fake pool): close() must not commit,
and SQLite's BEGIN IMMEDIATE must not reach PostgreSQL as a syntax error."""
import pytest

from pg_runtime.postgres_dbapi import (
    BEGIN_WRITE_LOCK_KEY, PostgresConnectionAdapter, translate_begin)
from test_postgres_dbapi import FakePool


def test_close_without_commit_rolls_back_like_sqlite():
    pool = FakePool()
    conn = PostgresConnectionAdapter(pool=pool)
    conn.execute("INSERT INTO t(a) VALUES (?)", (1,))
    conn.close()                       # route returned early: nothing was committed
    assert pool.conn.commits == 0
    assert pool.conn.rollbacks == 1
    assert pool.context.exits == 1


def test_close_after_commit_does_not_roll_back_again():
    pool = FakePool()
    conn = PostgresConnectionAdapter(pool=pool)
    conn.execute("INSERT INTO t(a) VALUES (?)", (1,))
    conn.commit()
    conn.close()
    assert (pool.conn.commits, pool.conn.rollbacks) == (1, 0)


def test_close_of_untouched_connection_costs_no_round_trip():
    pool = FakePool()
    PostgresConnectionAdapter(pool=pool).close()
    assert (pool.conn.commits, pool.conn.rollbacks, pool.context.exits) == (0, 0, 1)


def test_close_survives_a_broken_connection_and_still_returns_it_to_pool():
    pool = FakePool()
    conn = PostgresConnectionAdapter(pool=pool)
    conn.execute("SELECT 1")
    def boom(): raise RuntimeError("connection lost")
    pool.conn.rollback = boom
    conn.close()
    assert pool.context.exits == 1


@pytest.mark.parametrize("sql,kind", [
    ("BEGIN IMMEDIATE", "lock"), ("begin immediate;", "lock"), ("  BEGIN EXCLUSIVE TRANSACTION ", "lock"),
    ("BEGIN", "noop"), ("BEGIN DEFERRED", "noop"),
    ("SELECT 1", None), ("BEGIN_X", None), ("UPDATE t SET a=1", None)])
def test_translate_begin(sql, kind):
    assert translate_begin(sql) == kind


def test_begin_immediate_becomes_transaction_scoped_advisory_lock():
    pool = FakePool()
    conn = PostgresConnectionAdapter(pool=pool)
    conn.execute("BEGIN IMMEDIATE")
    calls = pool.conn.cursors[0].calls
    assert calls == [("execute", "SELECT pg_advisory_xact_lock(%s)", (BEGIN_WRITE_LOCK_KEY,))]
    conn.close()                       # releases the lock via rollback
    assert pool.conn.rollbacks == 1


def test_plain_sql_is_untouched_by_begin_translation():
    pool = FakePool()
    conn = PostgresConnectionAdapter(pool=pool)
    conn.execute("SELECT ?", (1,))
    assert pool.conn.cursors[0].calls[0][1] == "SELECT %s"


# ---- guard: SQLite-only SQL that PostgreSQL rejects must not creep back into request-time code -------------
import ast, re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_RUNTIME = [p for p in _ROOT.glob("*.py")
            if p.name not in ("db.py",) and not p.name.startswith(("modify", "px_", "test_"))]
_FORBIDDEN = {
    "last_insert_rowid": re.compile(r"last_insert_rowid\s*\(", re.I),
    "COLLATE NOCASE": re.compile(r"COLLATE\s+NOCASE", re.I),
    "ifnull/group_concat": re.compile(r"\b(ifnull|group_concat)\s*\(", re.I),
    "INSERT OR REPLACE": re.compile(r"INSERT\s+OR\s+REPLACE", re.I),
}


def _executed_sql(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("execute", "executemany") and n.args:
            a = n.args[0]
            if isinstance(a, ast.Constant) and isinstance(a.value, str):
                yield n.lineno, a.value
            elif isinstance(a, ast.JoinedStr):
                yield n.lineno, "".join(v.value if isinstance(v, ast.Constant) else "{}" for v in a.values)


def test_no_postgres_incompatible_sql_in_request_time_modules():
    hits = []
    for path in _RUNTIME:
        for lineno, sql in _executed_sql(path):
            for label, rx in _FORBIDDEN.items():
                if rx.search(sql):
                    hits.append(f"{path.name}:{lineno} {label}")
    assert not hits, hits
