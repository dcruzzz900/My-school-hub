#!/usr/bin/env python3
"""Guarded PostgreSQL provisioning for My School Hub.

Provisions (or safely upgrades) the PostgreSQL schema from the project's reviewed, verified definitions - it adds
no schema of its own:

    1. baseline   database/postgres/postgres_schema_base.sql + postgres_schema_base_additions.sql
    2. migrate    every migration in pg_migrations/postgres_migration_registry.py (100-187), in version order,
                  through the real runner (pg_migrations/postgres_migrations.py), tracked in app_schema_migrations
    3. sql        the generated SQL files (defaults, uniqueness, triggers), in the order the live run proved
    4. validate   tracking rows == registry (version, name, checksum); required tables/columns present;
                  catalog parity against the effective schema snapshot has 0 ERROR findings

All of it runs in ONE transaction under an advisory lock, so a failure at any point rolls back completely: the
database is left exactly as it was found.  Nothing is committed until validation passes.

Safety rules (each is enforced in code and covered by tests)
    * default mode is --plan: read-only inspection, nothing is written
    * --apply needs --environment disposable|production and the matching confirmation:
        disposable -> --confirm-disposable
        production -> --confirm-production-database <exact database name reported by the server>
    * refuses a pooled (PgBouncer, "-pooler") host: provisioning needs a direct connection
    * refuses any target that already holds tables/functions it did not create (no app_schema_migrations):
      it never adopts, drops, truncates, resets or alters unexpected objects or rows
    * refuses a tracked database whose applied migrations were edited, are unknown, or have gaps
    * repeated runs are no-ops; concurrent runs serialise on pg_advisory_xact_lock and the second one re-inspects
    * the connection string is read from the environment only (never argv) and never written to a report/log
    * it is never imported or run by the web application; Gunicorn startup does not provision anything

Usage (repository root; needs `pip install -r requirements-postgres.txt`):
    export PROVISION_DATABASE_URL='postgresql://USER:PASSWORD@ep-xxxx.region.aws.neon.tech/neondb?sslmode=require'
    python tools/provision_postgres.py --environment disposable                       # plan (read-only)
    python tools/provision_postgres.py --environment disposable --apply --confirm-disposable
    python tools/provision_postgres.py --environment production --apply --confirm-production-database neondb
    python tools/provision_postgres.py --dry-run                                      # no database needed

Exit codes: 0 success / already provisioned / plan   1 apply failed (rolled back)   2 usage error
            3 refused (safety rule)   4 another provisioning run holds the lock   5 cannot connect / driver missing
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
PG_DIR = ROOT / "database" / "postgres"
REQUIRED_SCHEMA_FILE = ROOT / "database" / "postgres" / "postgres_required_schema.json"
for _p in (str(ROOT), str(ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from pg_migrations.postgres_migrations import PostgresMigration, run_postgres_migrations  # noqa: E402
from pg_runtime.postgres_script import (  # noqa: E402
    assert_isolated, execute_script, is_pooled_dsn, quote_schema, set_isolated_search_path)

TOOL_VERSION = 1
# Same key as the migration runner's default: provisioning and any other runner use serialise with each other.
LOCK_KEY = 731_113_001
TRACKING_TABLE = "app_schema_migrations"
TRACKING_COLUMNS = ("version", "name", "checksum", "applied_at")
DSN_ENV_ORDER = ("PROVISION_DATABASE_URL", "DATABASE_URL_DIRECT", "DATABASE_URL", "POSTGRES_DSN")

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_LOCKED, EXIT_CONNECT = 0, 1, 3, 4, 5


# ---------------------------------------------------------------------------------------------- credentials
class Redactor:
    """Removes the DSN, its user name and its password from any text that may be printed or written."""

    _URL_CREDS = re.compile(r"(postgres(?:ql)?://)[^@\s/]*@", re.IGNORECASE)
    _CONNINFO = re.compile(r"\b(password|passfile|user)\s*=\s*('[^']*'|\S+)", re.IGNORECASE)

    def __init__(self, dsn: str | None = None):
        self.secrets: list[str] = []
        if dsn:
            self.secrets.append(dsn)
            try:
                parts = urlsplit(dsn)
                for value in (parts.username, parts.password):
                    if value:
                        self.secrets += [value, unquote(value)]
            except ValueError:
                pass
        self.secrets = sorted({s for s in self.secrets if s and len(s) >= 3}, key=len, reverse=True)

    def __call__(self, text: Any) -> Any:
        if not isinstance(text, str):
            return text
        for secret in self.secrets:
            text = text.replace(secret, "***")
        text = self._URL_CREDS.sub(r"\1***@", text)
        return self._CONNINFO.sub(lambda m: f"{m.group(1)}=***", text)

    def scrub(self, obj: Any) -> Any:
        if isinstance(obj, str):
            return self(obj)
        if isinstance(obj, dict):
            return {self(str(k)): self.scrub(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.scrub(v) for v in obj]
        return obj


def parse_target(dsn: str) -> dict[str, Any]:
    """Host/port/database of a postgres URL - never user, password or query parameters."""
    if not isinstance(dsn, str) or not dsn.lower().startswith(("postgresql://", "postgres://")):
        raise ValueError("the connection string must be a postgresql:// (or postgres://) URL")
    parts = urlsplit(dsn)
    database = unquote(parts.path.lstrip("/"))
    if not parts.hostname or not database:
        raise ValueError("the connection string must include a host and a database name")
    return {"host": parts.hostname, "port": parts.port or 5432, "database_in_url": database,
            "pooled_host": is_pooled_dsn(dsn)}


def resolve_dsn(env: dict[str, str], env_name: str | None = None) -> tuple[str | None, str | None]:
    names = (env_name,) if env_name else DSN_ENV_ORDER
    for name in names:
        value = (env.get(name) or "").strip()
        if value:
            return value, name
    return None, None


# ---------------------------------------------------------------------------------------------- connection
class ProvisionConn:
    """One raw psycopg connection == one transaction.

    The migration runner calls ``commit()`` when it finishes; here that is DEFERRED so the baseline, every
    migration, the SQL files and the validation form a single all-or-nothing transaction. ``commit_for_real()``
    is called exactly once, by the provisioner, after validation passed.  ``rollback()`` is always real.
    """

    def __init__(self, raw: Any, schema: str, script_runner: Callable[[Any, str], None] = execute_script):
        self.raw, self.schema, self._script_runner = raw, schema, script_runner
        self.deferred_commits = 0

    def execute(self, sql: str, params=None):
        from pg_runtime.postgres_dbapi import PostgresCursorAdapter
        return PostgresCursorAdapter(self.raw.cursor()).execute(sql, params)

    def scalar(self, sql: str, params=None):
        row = self.execute(sql, params).fetchone()
        return None if row is None else row[0]

    def rows(self, sql: str, params=None) -> list:
        return list(self.execute(sql, params).fetchall())

    def script(self, text: str) -> None:
        assert_isolated(self.raw, self.schema)          # never run a script unless only the target schema is searched
        self._script_runner(self.raw, text)

    def commit(self) -> None:                           # called by run_postgres_migrations
        self.deferred_commits += 1

    def rollback(self) -> None:
        self.raw.rollback()

    def commit_for_real(self) -> None:
        self.raw.commit()


# ---------------------------------------------------------------------------------------------- inspection
_RELATIONS_SQL = (
    "SELECT c.relname::text FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = ? AND c.relkind IN ('r','p','v','m','S','f') "
    "AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid "
    "AND d.deptype IN ('e','a','i')) ORDER BY 1"   # extension-owned objects and table-owned sequences are not "ours"
)
_FUNCTIONS_SQL = (
    "SELECT p.proname::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
    "WHERE n.nspname = ? AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = 'pg_proc'::regclass "
    "AND d.objid = p.oid AND d.deptype = 'e') ORDER BY 1"
)
_TRACKING_COLUMNS_SQL = ("SELECT column_name::text FROM information_schema.columns "
                         "WHERE table_schema = ? AND table_name = ? ORDER BY ordinal_position")
_TRACKING_ROWS_SQL = f"SELECT version, name, checksum FROM {TRACKING_TABLE} ORDER BY version"


def inspect_target(conn: ProvisionConn, schema: str, migrations: Sequence[PostgresMigration],
                   required_tables: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Read-only classification of the target.  ``state`` is one of:

    empty | tracked | unexpected_objects | inconsistent_tracking | bad_tracking_table |
    modified_migration | unknown_migration | out_of_order | schema_drift
    """
    registry = {m.version: m for m in migrations}
    pre: dict[str, Any] = {
        "database": conn.scalar("SELECT current_database()"),
        "server_version": conn.scalar("SHOW server_version"),
        "schema": schema,
        "schema_exists": conn.scalar("SELECT 1 FROM pg_namespace WHERE nspname = ?", (schema,)) is not None,
    }
    relations = [r[0] for r in conn.rows(_RELATIONS_SQL, (schema,))] if pre["schema_exists"] else []
    functions = [r[0] for r in conn.rows(_FUNCTIONS_SQL, (schema,))] if pre["schema_exists"] else []
    tracking = TRACKING_TABLE in relations
    others = [r for r in relations if r != TRACKING_TABLE]
    pre.update(relation_count=len(relations), function_count=len(functions), tracking_table_present=tracking,
               applied_versions=[], pending_versions=[m.version for m in migrations], problems=[])
    if others or functions:
        pre["unexpected_objects"] = {"relations": others[:25], "functions": functions[:25],
                                     "relation_total": len(others), "function_total": len(functions)}

    if not tracking:
        if others or functions:
            pre["state"] = "unexpected_objects"
            pre["problems"].append(
                f"the schema {schema!r} already holds {len(others)} table(s)/view(s) and {len(functions)} function(s) "
                f"but no {TRACKING_TABLE}: it was not provisioned by this tool, so it will not be touched")
        else:
            pre["state"] = "empty"
        return pre

    columns = [r[0] for r in conn.rows(_TRACKING_COLUMNS_SQL, (schema, TRACKING_TABLE))]
    missing_cols = [c for c in TRACKING_COLUMNS if c not in columns]
    if missing_cols:
        pre["state"] = "bad_tracking_table"
        pre["problems"].append(f"{TRACKING_TABLE} lacks column(s) {missing_cols}; refusing to use it")
        return pre
    applied = {int(r[0]): {"name": str(r[1]), "checksum": str(r[2]).strip()} for r in conn.rows(_TRACKING_ROWS_SQL)}
    pre["applied_versions"] = sorted(applied)

    if not others and not functions:
        if applied:
            pre["state"] = "inconsistent_tracking"
            pre["problems"].append(f"{TRACKING_TABLE} lists {len(applied)} applied migration(s) but no other table exists")
        else:
            pre["state"] = "empty"                       # only an empty tracking table (e.g. an earlier rolled-back start)
            pre["tracking_table_empty"] = True
        return pre

    unknown = sorted(set(applied) - set(registry))
    changed = sorted(v for v in applied if v in registry and (
        applied[v]["checksum"] != registry[v].checksum or applied[v]["name"] != registry[v].name))
    pending = [m.version for m in migrations if m.version not in applied]
    pre["pending_versions"] = pending
    if unknown:
        pre["state"] = "unknown_migration"
        pre["problems"].append(f"the database records migration version(s) {unknown[:10]} that this release does not "
                               "contain (provisioned by a different or newer release)")
    elif changed:
        pre["state"] = "modified_migration"
        pre["problems"].append(f"applied migration(s) {changed[:10]} no longer match their recorded checksum/name; "
                               "never edit an applied migration - add a new one")
    elif pending and applied and min(pending) < max(applied):
        pre["state"] = "out_of_order"
        pre["problems"].append(f"pending migration(s) {[v for v in pending if v < max(applied)][:10]} are older than the "
                               f"newest applied version {max(applied)}")
    else:
        pre["state"] = "tracked"
        if required_tables and not pending:
            from pg_runtime.postgres_schema import validate_schema_shape
            shape = validate_schema_shape(conn, required_tables, schema)
            pre["shape"] = {k: shape[k] for k in ("ok", "required_table_count", "present_table_count",
                                                  "missing_tables", "missing_columns")}
            if not shape["ok"]:
                pre["state"] = "schema_drift"
                pre["problems"].append("every migration is recorded as applied but required tables/columns are missing")
    return pre


def decide(pre: dict[str, Any], migrations: Sequence[PostgresMigration]) -> dict[str, Any]:
    state = pre["state"]
    if state == "empty":
        return {"action": "bootstrap", "refused": False,
                "summary": f"initialise an empty database: baseline, {len(migrations)} migrations, SQL files"}
    if state == "tracked" and pre["pending_versions"]:
        return {"action": "upgrade", "refused": False,
                "summary": f"apply {len(pre['pending_versions'])} pending migration(s) and re-apply the idempotent SQL files"}
    if state == "tracked":
        return {"action": "noop", "refused": False, "summary": "already provisioned; nothing to apply"}
    return {"action": "refuse", "refused": True, "summary": "; ".join(pre["problems"]) or state}


# ---------------------------------------------------------------------------------------------- validation
def registry_check(conn: ProvisionConn, migrations: Sequence[PostgresMigration]) -> dict[str, Any]:
    rows = {int(r[0]): (str(r[1]), str(r[2]).strip()) for r in conn.rows(_TRACKING_ROWS_SQL)}
    want = {m.version: (m.name, m.checksum) for m in migrations}
    missing = sorted(set(want) - set(rows))
    extra = sorted(set(rows) - set(want))
    wrong = sorted(v for v in set(want) & set(rows) if rows[v] != want[v])
    ok = not (missing or extra or wrong)
    return {"check": "migration tracking matches the registry", "ok": ok, "registry": len(want), "recorded": len(rows),
            "missing": missing[:20], "unexpected": extra[:20], "mismatched": wrong[:20]}


def shape_check(conn: ProvisionConn, schema: str, required_tables: dict[str, list[str]]) -> dict[str, Any]:
    from pg_runtime.postgres_schema import validate_schema_shape
    r = validate_schema_shape(conn, required_tables, schema)
    return {"check": "required tables and columns exist", "ok": r["ok"], "required_tables": r["required_table_count"],
            "present_tables": r["present_table_count"], "missing_tables": r["missing_tables"][:20],
            "missing_columns": dict(list(r["missing_columns"].items())[:20])}


def parity_check(conn: ProvisionConn, schema: str) -> dict[str, Any]:
    """Catalog parity against the effective schema snapshot; ERROR findings fail provisioning, WARN/INFO are reported."""
    import check_postgres_catalog_parity as parity
    expected = parity.load_expected(PG_DIR / "postgres_effective_schema_snapshot.json")
    report = parity.build_report(expected, parity.read_catalog(conn.raw, schema))
    s = report["summary"]
    errors = [f for f in report["findings"] if f["severity"] == "ERROR"]
    return {"check": "catalog parity with the effective schema snapshot", "ok": s["ERROR"] == 0, "summary": s,
            "errors": errors[:20], "warnings": [f for f in report["findings"] if f["severity"] == "WARN"][:20]}


def default_validators(required_tables: dict[str, list[str]] | None) -> list[Callable]:
    checks: list[Callable] = [lambda c, s, m: registry_check(c, m)]
    if required_tables:
        checks.append(lambda c, s, m: shape_check(c, s, required_tables))
    checks.append(lambda c, s, m: parity_check(c, s))
    return checks


# ---------------------------------------------------------------------------------------------- the run
class Stages:
    def __init__(self, say: Callable[[str], None]):
        self.items: list[dict[str, Any]] = []
        self._say = say

    def add(self, name: str, ok: bool, t0: float, **details) -> dict[str, Any]:
        entry = {"stage": name, "ok": ok, "seconds": round(time.time() - t0, 3), **details}
        self.items.append(entry)
        self._say(f"[{'PASS' if ok else 'FAIL'}] {name} ({entry['seconds']:.2f}s) {details.get('headline', '')}".rstrip())
        return entry


def _sql_files(sql_files: Sequence[str]) -> list[Path]:
    return [PG_DIR / name for name in sql_files]


def run_apply(conn: ProvisionConn, *, schema: str, migrations: Sequence[PostgresMigration], stages: Stages,
              sql_files: Sequence[str], base_files: Sequence[Path], required_tables, validators,
              pre: dict[str, Any], action: str) -> dict[str, Any]:
    """Do the work inside the open transaction. Raises on any failure; the caller rolls back."""
    result: dict[str, Any] = {"applied_now": [], "already_applied": list(pre.get("applied_versions", []))}
    if action == "bootstrap" and not pre["schema_exists"]:
        conn.execute(f"CREATE SCHEMA {quote_schema(schema)}")
    set_isolated_search_path(conn.raw, schema)             # only the target schema is searched, for every action
    if action == "bootstrap":
        t0 = time.time()
        for path in base_files:
            conn.script(path.read_text(encoding="utf-8"))
        stages.add("baseline", True, t0, headline=", ".join(p.name for p in base_files))
    t0 = time.time()
    applied = run_postgres_migrations(conn, list(migrations), lock_key=LOCK_KEY)
    result["applied_now"] = applied
    stages.add("migrate", True, t0, applied_count=len(applied), headline=f"applied {len(applied)} of {len(migrations)}")
    t0 = time.time()
    for path in _sql_files(sql_files):
        conn.script(path.read_text(encoding="utf-8"))
    stages.add("sql_files", True, t0, headline=f"{len(sql_files)} files")
    return result


def provision(*, dsn: str, environment: str, apply: bool, confirm_disposable: bool, confirm_production_database: str | None,
              migrations: Sequence[PostgresMigration], schema: str = "public", lock_timeout_s: int = 120,
              sql_files: Sequence[str] | None = None, base_files: Sequence[Path] | None = None,
              required_tables: dict[str, list[str]] | None = None, validators: Sequence[Callable] | None = None,
              connect: Callable[[str], Any] | None = None, script_runner: Callable[[Any, str], None] = execute_script,
              say: Callable[[str], None] = print) -> dict[str, Any]:
    """Run (or plan) provisioning and return the report dict. Never raises for expected failures."""
    import run_postgres_migrations_live as live
    redact = Redactor(dsn)
    sql_files = list(sql_files if sql_files is not None else live.DEFAULT_SQL_FILES)
    base_files = list(base_files if base_files is not None else
                      [PG_DIR / "postgres_schema_base.sql", PG_DIR / live.BASE_ADDITIONS_FILE])
    quote_schema(schema)                                   # rejects unsafe schema names up front
    validators = list(validators if validators is not None else default_validators(required_tables))
    migrations = sorted(migrations, key=lambda m: m.version)
    stages = Stages(lambda text: say(redact(text)))
    started = datetime.now(timezone.utc)
    report: dict[str, Any] = {
        "tool": "provision_postgres", "tool_version": TOOL_VERSION, "mode": "apply" if apply else "plan",
        "environment": environment, "started_at": started.isoformat(),
        "registry": {"count": len(migrations), "first": migrations[0].version if migrations else None,
                     "last": migrations[-1].version if migrations else None},
        "target": {**{k: v for k, v in parse_target(dsn).items() if k != "database_in_url"}, "schema": schema},
        "stages": stages.items, "credentials_in_report": False,
    }

    def finish(status: str, code: int, **extra) -> dict[str, Any]:
        report.update(extra)
        report["result"] = {"status": status, "exit_code": code, "committed": bool(report.get("committed"))}
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        return redact.scrub(report)

    if report["target"]["pooled_host"]:
        say("refusing: the connection string uses Neon's pooled (-pooler) host. Provisioning needs the DIRECT host.")
        return finish("REFUSED", EXIT_REFUSED, decision={"action": "refuse", "refused": True,
                      "summary": "pooled (PgBouncer) host; use the direct host"})

    # ---- connect
    t0 = time.time()
    try:
        raw = (connect or _default_connect)(dsn)
    except Exception as exc:
        stages.add("connect", False, t0, error=live.describe_error(exc))
        return finish("CANNOT_CONNECT", EXIT_CONNECT, decision={"action": "none", "refused": False,
                      "summary": "could not connect"})
    conn = ProvisionConn(raw, schema, script_runner)
    try:
        if not apply:
            try:
                raw.read_only = True                      # a plan can never write, whatever happens below
            except Exception:
                pass
        db_name = conn.scalar("SELECT current_database()")
        report["target"]["database"] = db_name
        stages.add("connect", True, t0, headline=f"database {db_name!r}")

        # ---- confirmation gate: before any lock or write
        if apply:
            if environment == "production":
                if confirm_production_database != db_name:
                    conn.rollback()
                    return finish("REFUSED", EXIT_REFUSED, decision={"action": "refuse", "refused": True, "summary": (
                        "production apply needs --confirm-production-database <name>; it must equal the database name "
                        f"reported by the server ({db_name!r}); got {confirm_production_database!r}")})
            elif not confirm_disposable:
                conn.rollback()
                return finish("REFUSED", EXIT_REFUSED, decision={"action": "refuse", "refused": True,
                              "summary": "apply on a disposable database needs --confirm-disposable"})

        # ---- lock (apply only), then inspect UNDER the lock so a concurrent run's result is seen
        if apply:
            t0 = time.time()
            conn.execute(f"SET LOCAL lock_timeout = '{int(lock_timeout_s)}s'")
            conn.execute("SELECT pg_advisory_xact_lock(?)", (LOCK_KEY,))
            stages.add("lock", True, t0, headline=f"advisory lock {LOCK_KEY} held until commit/rollback")
        t0 = time.time()
        pre = inspect_target(conn, schema, migrations, required_tables)
        decision = decide(pre, migrations)
        report.update(preflight=pre, decision=decision)
        stages.add("preflight", not decision["refused"], t0, headline=f"state={pre['state']} action={decision['action']}")
        if decision["refused"]:
            conn.rollback()
            return finish("REFUSED", EXIT_REFUSED)
        if not apply:
            conn.rollback()
            return finish("PLAN", EXIT_OK, plan={"would_apply": pre["pending_versions"] if decision["action"] != "noop" else [],
                          "sql_files": sql_files if decision["action"] != "noop" else [],
                          "note": "read-only: nothing was changed"})

        # ---- apply (single transaction)
        action = decision["action"]
        if action != "noop":
            if environment == "production" and action == "upgrade":
                say("note: upgrading an already-provisioned production database")
            report["migrations"] = run_apply(conn, schema=schema, migrations=migrations, stages=stages,
                                             sql_files=sql_files, base_files=base_files,
                                             required_tables=required_tables, validators=validators, pre=pre, action=action)
        else:
            set_isolated_search_path(raw, schema)
            report["migrations"] = {"applied_now": [], "already_applied": pre["applied_versions"]}

        t0 = time.time()
        checks = [v(conn, schema, migrations) for v in validators]
        ok = all(c["ok"] for c in checks)
        report["validation"] = {"ok": ok, "checks": checks}
        stages.add("validate", ok, t0, headline=f"{sum(1 for c in checks if c['ok'])}/{len(checks)} checks passed")
        if not ok:
            conn.rollback()
            return finish("FAILED", EXIT_FAILED, error={"message": "validation failed; the whole transaction was rolled back"})
        if action == "noop":
            conn.rollback()
            return finish("ALREADY_PROVISIONED", EXIT_OK)

        t0 = time.time()
        conn.commit_for_real()
        report["committed"] = True
        stages.add("commit", True, t0, headline="committed")
        t0 = time.time()
        final = registry_check(conn, migrations)
        conn.rollback()                                   # end the read-only verification transaction
        stages.add("post_commit_verify", final["ok"], t0, headline=f"{final['recorded']} migrations recorded")
        report["post_commit"] = final
        return finish("SUCCESS" if final["ok"] else "FAILED", EXIT_OK if final["ok"] else EXIT_FAILED)
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        err = live.describe_error(exc)
        locked = err.get("sqlstate") == "55P03" or "lock timeout" in str(err.get("message", "")).lower() \
            or "lock timeout" in str(err.get("primary", "")).lower()
        stages.add("failed", False, time.time(), error=err,
                   headline="another provisioning run holds the lock" if locked else "rolled back")
        return finish("LOCK_TIMEOUT" if locked else "FAILED", EXIT_LOCKED if locked else EXIT_FAILED, error=err,
                      rolled_back=not report.get("committed"))
    finally:
        try:
            raw.close()
        except Exception:
            pass


def _default_connect(dsn: str):
    import psycopg
    from pg_runtime.postgres_dbapi import hybrid_row_factory
    return psycopg.connect(dsn, row_factory=hybrid_row_factory, prepare_threshold=0, connect_timeout=10)


# ---------------------------------------------------------------------------------------------- reports
def render_text(report: dict[str, Any]) -> str:
    t, r = report["target"], report["result"]
    lines = ["My School Hub - PostgreSQL provisioning report", "=" * 48,
             f"result        : {r['status']} (exit {r['exit_code']}; committed={r['committed']})",
             f"mode          : {report['mode']}   environment: {report['environment']}",
             f"target        : {t.get('host')}:{t.get('port')}  database={t.get('database')}  schema={t['schema']}  "
             f"pooled_host={t['pooled_host']}",
             f"started       : {report['started_at']}", f"finished      : {report.get('finished_at')}",
             f"registry      : {report['registry']['count']} migrations "
             f"({report['registry']['first']}-{report['registry']['last']})"]
    pre = report.get("preflight")
    if pre:
        lines += ["", "Pre-flight", f"  state={pre['state']}  server={pre.get('server_version')}",
                  f"  applied={len(pre['applied_versions'])}  pending={len(pre['pending_versions'])}  "
                  f"relations={pre['relation_count']}  functions={pre['function_count']}"]
        lines += [f"  PROBLEM: {p}" for p in pre["problems"]]
        if pre.get("unexpected_objects"):
            lines.append(f"  unexpected objects (names only): {pre['unexpected_objects']}")
    if report.get("decision"):
        lines += ["", f"Decision: {report['decision']['action']} - {report['decision']['summary']}"]
    if report.get("plan"):
        lines += [f"  plan: would apply {len(report['plan']['would_apply'])} migration(s); {report['plan']['note']}"]
    lines += ["", "Stages"]
    lines += [f"  [{'PASS' if s['ok'] else 'FAIL'}] {s['stage']:<20} {s['seconds']:>8.2f}s  {s.get('headline', '')}"
              for s in report["stages"]]
    if report.get("migrations"):
        m = report["migrations"]
        lines += ["", f"Migrations applied now: {len(m['applied_now'])}  already applied: {len(m['already_applied'])}"]
    if report.get("validation"):
        lines += ["", f"Validation: {'PASS' if report['validation']['ok'] else 'FAIL'}"]
        for c in report["validation"]["checks"]:
            extra = f"  {c['summary']}" if "summary" in c else ""
            lines.append(f"  [{'PASS' if c['ok'] else 'FAIL'}] {c['check']}{extra}")
    if report.get("error"):
        lines += ["", f"Error: {report['error']}"]
    lines += ["", "No credentials are included in this report."]
    return "\n".join(lines) + "\n"


def write_reports(report: dict[str, Any], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = out_dir / f"provision_{report['environment']}_{report['mode']}_{stamp}"
    jpath, tpath = base.with_suffix(".json"), base.with_suffix(".txt")
    jpath.write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
    tpath.write_text(render_text(report), encoding="utf-8")
    return jpath, tpath


# ---------------------------------------------------------------------------------------------- CLI
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--environment", choices=("disposable", "production"),
                    help="required: what the target database is (there is no default)")
    ap.add_argument("--apply", action="store_true", help="modify the database (default is a read-only plan)")
    ap.add_argument("--confirm-disposable", action="store_true",
                    help="apply on a disposable (throw-away) database, e.g. a Neon test branch")
    ap.add_argument("--confirm-production-database", metavar="DBNAME",
                    help="apply on production: must equal the database name the server reports")
    ap.add_argument("--dsn-env", metavar="VAR", help=f"environment variable holding the DIRECT connection URL "
                    f"(default: first set of {', '.join(DSN_ENV_ORDER)}). There is deliberately no --dsn option.")
    ap.add_argument("--schema", default="public", help="target schema (default: public, where the application reads)")
    ap.add_argument("--lock-timeout", type=int, default=120, metavar="SECONDS",
                    help="how long to wait for a concurrent provisioning run (default 120)")
    ap.add_argument("--out-dir", default="provisioning_reports", help="where the TXT and JSON reports are written")
    ap.add_argument("--dry-run", action="store_true", help="validate the local registry and files only; no database")
    return ap


def dry_run(say: Callable[[str], None] = print) -> int:
    import run_postgres_migrations_live as live
    migs = live.load_migrations()
    versions = [m.version for m in migs]
    gaps = sorted(set(range(versions[0], versions[-1] + 1)) - set(versions))
    files = [PG_DIR / "postgres_schema_base.sql", PG_DIR / live.BASE_ADDITIONS_FILE, *_sql_files(live.DEFAULT_SQL_FILES)]
    say(f"migrations: {len(migs)} (versions {versions[0]}-{versions[-1]})  gaps: {gaps or 'none'}  "
        f"duplicates: {len(versions) != len(set(versions))}")
    say(f"every migration has a 64-char checksum: {all(len(m.checksum) == 64 for m in migs)}")
    missing = [p.name for p in files if not p.exists()]
    for p in files:
        say(f"{'ok     ' if p.exists() else 'MISSING'} {p.name}")
    try:
        import psycopg  # noqa: F401
        say("psycopg: installed")
    except ImportError:
        say("psycopg: NOT installed (pip install -r requirements-postgres.txt) - required for a real run")
    return 0 if not gaps and not missing else EXIT_REFUSED


def main(argv: Sequence[str] | None = None, *, env: dict[str, str] | None = None,
         connect: Callable[[str], Any] | None = None, **overrides) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    env = dict(os.environ if env is None else env)
    if args.dry_run:
        return dry_run()
    if not args.environment:
        ap.error("--environment disposable|production is required (there is no default)")
    dsn, source = resolve_dsn(env, args.dsn_env)
    if not dsn:
        ap.error(f"set the connection URL in {args.dsn_env or ' / '.join(DSN_ENV_ORDER)}")
    try:
        parse_target(dsn)
    except ValueError as exc:
        ap.error(Redactor(dsn)(str(exc)))
    if connect is None:
        try:
            import psycopg  # noqa: F401
        except ImportError as exc:
            print(f"psycopg 3 is required: {exc}. Run: pip install -r requirements-postgres.txt", file=sys.stderr)
            return EXIT_CONNECT
    import run_postgres_migrations_live as live
    required = json.loads(REQUIRED_SCHEMA_FILE.read_text(encoding="utf-8"))["tables"]
    print(f"connection URL taken from ${source} (not printed)")
    report = provision(dsn=dsn, environment=args.environment, apply=args.apply,
                       confirm_disposable=args.confirm_disposable,
                       confirm_production_database=args.confirm_production_database,
                       migrations=overrides.pop("migrations", None) or live.load_migrations(), schema=args.schema,
                       lock_timeout_s=args.lock_timeout, required_tables=overrides.pop("required_tables", required),
                       connect=connect, **overrides)
    jpath, tpath = write_reports(report, Path(args.out_dir))
    print(f"\n{report['result']['status']}: {report.get('decision', {}).get('summary', '')}")
    print(f"reports: {tpath}  {jpath}")
    return report["result"]["exit_code"]


if __name__ == "__main__":
    raise SystemExit(main())
