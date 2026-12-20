"""Safe execution of complete multi-statement SQL scripts on a psycopg 3 connection (V150).

Why this module exists
----------------------
The live runner opens its connection with ``prepare_threshold=0`` (every statement is server-prepared). A
prepared statement may contain exactly ONE command, so ``cursor.execute(<whole .sql file>)`` fails with
``psycopg.errors.SyntaxError: cannot insert multiple commands into a prepared statement``.

How scripts are executed here
-----------------------------
* The WHOLE file is sent as one text to PostgreSQL's *simple query* protocol, which accepts many commands.
  PostgreSQL itself parses it, so ``$$ ... $$`` function bodies, trigger definitions and string literals that
  contain semicolons are handled correctly. The script is never split on ';'.
* ``psycopg.ClientCursor`` is used because it never server-prepares and never rewrites the text when no
  parameters are passed: ``%`` inside ``RAISE EXCEPTION '... %'`` stays a literal ``%``.
* Scripts take NO parameters. Parameterised statements keep using the normal cursors (qmark -> %s adapter).
* Transaction safety is unchanged: the connection is not autocommit, so a script runs in one transaction that
  the caller commits or rolls back as a unit.
"""
from __future__ import annotations

import re
from typing import Any, Sequence

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_POOLED_HOST = re.compile(r"-pooler(?:[.\-]|$)", re.IGNORECASE)


def quote_schema(name: str) -> str:
    """Quote a schema name; only plain identifiers are accepted (no dots, quotes, spaces)."""
    if not isinstance(name, str) or not _IDENT.fullmatch(name):
        raise ValueError(f"unsafe schema name: {name!r}")
    return '"' + name + '"'


def is_pooled_dsn(dsn: str | None) -> bool:
    """True for Neon's PgBouncer host (``...-pooler...``). Session settings such as search_path are NOT
    reliable through a transaction-pooling endpoint, so isolated schema runs must use the direct host."""
    return bool(dsn and _POOLED_HOST.search(dsn))


def execute_script(raw: Any, script: str, *, client_cursor_cls: Any = None) -> None:
    """Run a complete multi-statement script on ``raw`` (a psycopg 3 connection). Does not commit."""
    if not isinstance(script, str) or not script.strip():
        raise ValueError("SQL script is empty")
    if client_cursor_cls is None:
        try:
            import psycopg
            client_cursor_cls = getattr(psycopg, "ClientCursor", None)
        except ImportError:                                   # pragma: no cover - psycopg is a hard requirement at runtime
            client_cursor_cls = None
    if client_cursor_cls is not None:
        cursor = client_cursor_cls(raw)
        try:
            cursor.execute(script)                             # params=None: text is sent untouched
        finally:
            cursor.close()
        return
    cursor = raw.cursor()                                      # very old psycopg 3.0: ask for "never prepare" explicitly
    try:
        cursor.execute(script, prepare=False)
    finally:
        cursor.close()


# ------------------------------------------------------------------ schema isolation
def set_isolated_search_path(raw: Any, schema: str) -> None:
    """Make ``schema`` the ONLY schema on the search_path (no ``public`` fallback), for this session."""
    raw.cursor().execute(f"SET search_path TO {quote_schema(schema)}")


def search_path_state(raw: Any) -> tuple[str | None, list[str]]:
    row = raw.cursor().execute("SELECT current_schema()::text, current_schemas(false)::text[]").fetchone()
    return row[0], list(row[1] or [])


def assert_isolated(raw: Any, schema: str) -> None:
    """Raise unless ``schema`` is the current schema AND the only one searched. Called before every script so a
    connection that silently lost its session settings (pooler, reconnect) can never create objects in ``public``."""
    current, searched = search_path_state(raw)
    if current != schema or searched != [schema]:
        raise RuntimeError(
            f"schema isolation lost: expected only {schema!r} on the search_path, got current_schema={current!r}, "
            f"searched={searched!r}. Use the DIRECT (non-pooled) Neon host."
        )


# pg_class.relkind is the internal single-byte type "char", and relname / proname are type "name". Concatenating them
# with an untyped literal raises  AmbiguousFunction: operator is not unique: unknown || "char"  on PostgreSQL, so EVERY
# catalog column in a concatenation is cast to text explicitly (literals too).
_FOOTPRINT_SQL = (
    "SELECT 'rel:'::text || c.relkind::text || ':'::text || c.relname::text FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = 'public' AND c.relkind IN ('r','p','v','m','S','f') "
    "UNION ALL "
    "SELECT 'fn:'::text || p.proname::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
    "WHERE n.nspname = 'public' "
    "ORDER BY 1"
)


def public_footprint(raw: Any) -> list[str]:
    """Names of every table/view/sequence/function in ``public`` (to prove a scratch run left it untouched)."""
    return [r[0] for r in raw.cursor().execute(_FOOTPRINT_SQL).fetchall()]


def footprint_changes(before: Sequence[str], after: Sequence[str]) -> dict[str, list[str]]:
    b, a = set(before), set(after)
    return {"added": sorted(a - b), "removed": sorted(b - a)}
