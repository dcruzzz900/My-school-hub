"""V150: the live runner executes complete multi-statement SQL scripts safely on psycopg 3.

Regression for:  psycopg.errors.SyntaxError: cannot insert multiple commands into a prepared statement
No PostgreSQL server is used. The fakes below model ONLY the contract that matters here (a prepared statement accepts one
command; the simple-query / ClientCursor path accepts many). They are not evidence of how Neon behaves: that needs the live run.
"""
import json
import re
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import run_postgres_migrations_live as live  # noqa: E402
from pg_runtime import postgres_script as ps  # noqa: E402

PG_DIR = ROOT / "database" / "postgres"
SQL_FILES = sorted(PG_DIR.glob("postgres_*.sql"))
SCHEMA = "live_run_20261129_120000"

TRICKY = """CREATE TABLE a (id int);
CREATE FUNCTION f() RETURNS trigger LANGUAGE plpgsql AS $fn$
BEGIN
  IF NEW.id < 0 THEN RAISE EXCEPTION 'bad id %; stop', NEW.id; END IF;
  RETURN NEW;
END;
$fn$;
CREATE TRIGGER t BEFORE INSERT ON a FOR EACH ROW EXECUTE FUNCTION f();
COMMENT ON TABLE a IS 'semi;colon and ? and %s inside a literal';
"""


def n_commands(sql):
    """Crude top-level command counter: enough to model 'prepared statements take one command'."""
    stripped = re.sub(r"\$(\w*)\$.*?\$\1\$", "", sql, flags=re.S)
    stripped = re.sub(r"'[^']*'", "''", stripped)
    return len([c for c in stripped.split(";") if c.strip()])


class FakeRaw:
    """Models a psycopg connection opened with prepare_threshold=0."""

    def __init__(self, fail_script_at=None, searched=None, leak=False):
        self.log, self.scripts, self.commits, self.rollbacks, self.closed = [], [], 0, 0, False
        self.schema = None
        self.fail_script_at = fail_script_at
        self.forced_searched = searched
        self.leak = leak
        self.created = False

    def cursor(self):
        return FakeCursor(self, prepared=True)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        self.closed = True


class FakeCursor:
    def __init__(self, raw, prepared):
        self.raw, self.prepared, self.rows = raw, prepared, []

    def execute(self, sql, params=None, prepare=None):
        raw = self.raw
        if self.prepared and prepare is not False and n_commands(sql) > 1:
            raise RuntimeError("cannot insert multiple commands into a prepared statement")
        if not self.prepared or n_commands(sql) > 1 or "$$" in sql:
            raw.scripts.append((sql, params))            # reached through the script path
            if raw.fail_script_at is not None and len(raw.scripts) == raw.fail_script_at:
                raise RuntimeError("syntax error at or near ...")
            return self
        raw.log.append(sql)
        if "FROM pg_namespace WHERE nspname" in sql:
            self.rows = []
        elif sql.startswith("SHOW server_version"):
            self.rows = [("18.7",)]
        elif sql.startswith("CREATE SCHEMA"):
            raw.created = True
        elif sql.startswith("SET search_path TO"):
            raw.schema = sql.split("TO", 1)[1].strip().strip('"')
        elif "current_schema()" in sql:
            sch = raw.schema or "public"
            self.rows = [(sch, raw.forced_searched if raw.forced_searched is not None else [sch])]
        elif "FROM pg_class c JOIN pg_namespace" in sql:
            self.rows = [("rel:r:leaked_table",)] if (raw.leak and raw.created) else []
        else:
            self.rows = []
        return self

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows

    def close(self):
        pass


class FakeClientCursor(FakeCursor):
    """psycopg.ClientCursor: never server-prepares, never rewrites text when params is None."""

    def __init__(self, raw):
        super().__init__(raw, prepared=False)
        self.executed_with = []

    def execute(self, sql, params=None, **kw):
        self.executed_with.append((sql, params))
        self.raw.scripts.append((sql, params))
        if self.raw.fail_script_at is not None and len(self.raw.scripts) == self.raw.fail_script_at:
            raise RuntimeError("syntax error at or near ...")
        return self


# ------------------------------------------------------------------ the original failure, modelled
def test_prepared_cursor_rejects_a_multi_command_script_but_the_script_path_accepts_it():
    raw = FakeRaw()
    try:
        raw.cursor().execute(TRICKY)                     # what the runner did before V150
        raise AssertionError("the old execution path should have been rejected")
    except RuntimeError as exc:
        assert "multiple commands into a prepared statement" in str(exc)
    ps.execute_script(raw, TRICKY, client_cursor_cls=FakeClientCursor)      # the fix
    assert raw.scripts[-1] == (TRICKY, None)


# ------------------------------------------------------------------ no splitting, no parameters
def test_script_is_sent_whole_in_one_call_with_no_parameters():
    raw = FakeRaw()
    ps.execute_script(raw, TRICKY, client_cursor_cls=FakeClientCursor)
    assert len(raw.scripts) == 1 and raw.scripts[0] == (TRICKY, None)       # one call, exact text, params None
    assert "bad id %; stop" in raw.scripts[0][0] and "$fn$" in raw.scripts[0][0]   # '%' and $$-bodies untouched


def test_scripts_are_never_split_or_rewritten_for_every_real_sql_file():
    assert len(SQL_FILES) >= 9
    for path in SQL_FILES:
        raw = FakeRaw()
        ps.execute_script(raw, path.read_text(encoding="utf-8"), client_cursor_cls=FakeClientCursor)
        assert raw.scripts == [(path.read_text(encoding="utf-8"), None)], path.name


def test_fallback_path_without_client_cursor_disables_preparation_explicitly(monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", types.SimpleNamespace())    # no ClientCursor available
    seen = []

    class Cur:
        def execute(self, sql, params=None, prepare=None):
            seen.append((sql, params, prepare))

        def close(self):
            pass

    class Raw:
        def cursor(self):
            return Cur()

    ps.execute_script(Raw(), TRICKY)
    assert seen == [(TRICKY, None, False)]


def test_empty_script_is_rejected():
    for bad in ("", "   \n", None):
        try:
            ps.execute_script(FakeRaw(), bad, client_cursor_cls=FakeClientCursor)
            raise AssertionError("empty script accepted")
        except ValueError:
            pass


def test_parameterised_statements_still_use_the_qmark_adapter_and_scripts_are_never_rewritten():
    from pg_runtime.postgres_compat import qmark_to_format
    assert qmark_to_format("SELECT * FROM students WHERE id = ? AND name = 'a?b'", (1,)) == \
        "SELECT * FROM students WHERE id = %s AND name = 'a?b'"
    assert qmark_to_format(TRICKY) == TRICKY                  # params=None: text is untouched, '%' and '?' stay literal


# ------------------------------------------------------------------ run_script_file: transaction safety
def test_run_script_file_commits_on_success_and_rolls_back_on_failure(monkeypatch):
    monkeypatch.setattr(ps, "execute_script", lambda raw, text, **k: raw.scripts.append((text, None)))
    raw = FakeRaw()
    ok = live.run_script_file(raw, SQL_FILES[0])
    assert ok["ok"] and raw.commits == 1 and raw.rollbacks == 0
    raw = FakeRaw(fail_script_at=1)
    monkeypatch.setattr(ps, "execute_script", lambda r, text, **k: (_ for _ in ()).throw(RuntimeError("syntax error")))
    bad = live.run_script_file(raw, SQL_FILES[0])
    assert not bad["ok"] and raw.commits == 0 and raw.rollbacks == 1 and "error" in bad


# ------------------------------------------------------------------ schema / search_path isolation
def test_schema_names_are_validated():
    assert ps.quote_schema("live_run_1") == '"live_run_1"'
    for bad in ('x"; DROP SCHEMA public; --', "a.b", "", "1abc", "has space", None):
        try:
            ps.quote_schema(bad)
            raise AssertionError(bad)
        except ValueError:
            pass


def test_search_path_contains_only_the_scratch_schema():
    raw = FakeRaw()
    ps.set_isolated_search_path(raw, SCHEMA)
    assert raw.log == [f'SET search_path TO "{SCHEMA}"'] and "public" not in raw.log[0]
    ps.assert_isolated(raw, SCHEMA)


def test_isolation_assertion_fails_when_public_is_searched_or_session_was_lost():
    for searched, schema_set in ((["public"], "public"), ([SCHEMA, "public"], SCHEMA), ([], SCHEMA)):
        raw = FakeRaw(searched=searched)
        raw.schema = schema_set
        try:
            ps.assert_isolated(raw, SCHEMA)
            raise AssertionError(f"isolation not enforced for {searched}")
        except RuntimeError as exc:
            assert "isolation lost" in str(exc)


def test_script_is_not_executed_when_isolation_is_lost():
    raw = FakeRaw()
    raw.schema = "public"                                  # e.g. a pooled connection that dropped the SET
    res = live.run_script_file(raw, SQL_FILES[0], SCHEMA)
    assert not res["ok"] and "isolation lost" in json.dumps(res["error"]) and raw.scripts == [] and raw.rollbacks == 1


def test_pooled_neon_hosts_are_detected():
    assert ps.is_pooled_dsn("postgresql://u:p@ep-cool-1234-pooler.eu-central-1.aws.neon.tech/db?sslmode=require")
    assert not ps.is_pooled_dsn("postgresql://u:p@ep-cool-1234.eu-central-1.aws.neon.tech/db?sslmode=require")
    assert not ps.is_pooled_dsn("postgresql://u:p@localhost/db") and not ps.is_pooled_dsn(None)


def test_public_footprint_diff():
    assert ps.footprint_changes(["rel:r:a"], ["rel:r:a", "fn:f"]) == {"added": ["fn:f"], "removed": []}
    assert ps.footprint_changes(["rel:r:a"], ["rel:r:a"]) == {"added": [], "removed": []}


# ------------------------------------------------------------------ whole-runner orchestration against the fake
def _run_main(monkeypatch, tmp_path, raw, extra=(), dsn="postgresql://u:p@ep-x.eu.neon.tech/db"):
    connect_kwargs = {}

    def connect(d, **kw):
        connect_kwargs.update(kw)
        connect_kwargs["_dsn"] = d
        return raw

    fake = types.SimpleNamespace(connect=connect, ClientCursor=FakeClientCursor, __version__="3.3.9")
    monkeypatch.setitem(sys.modules, "psycopg", fake)
    monkeypatch.setattr(live, "load_migrations", lambda: [])
    monkeypatch.setattr(live, "migrate", lambda conn, migs, mode: {"applied": [], "failures": [], "timings": {}})
    monkeypatch.setattr(live, "run_postgres_migrations", lambda conn, migs: [])
    monkeypatch.setattr(live, "reapply_each", lambda conn, migs: [])
    monkeypatch.setattr(live, "run_probes", lambda conn: [])
    out = tmp_path / "out"
    rc = live.main(["--dsn", dsn, "--schema", SCHEMA, "--confirm-scratch", "--skip-parity", "--out-dir", str(out), *extra])
    report = json.loads((out / "live_run_report.json").read_text()) if (out / "live_run_report.json").exists() else None
    return rc, connect_kwargs, report


def test_runner_executes_every_script_whole_in_an_isolated_schema(monkeypatch, tmp_path):
    raw = FakeRaw()
    rc, kw, report = _run_main(monkeypatch, tmp_path, raw)
    assert rc == 0, report
    assert "options" not in kw and kw.get("prepare_threshold") == 0          # no startup search_path (pooler-safe); prepare setting untouched
    order = [s for s in raw.log if s.startswith(("CREATE SCHEMA", "SET search_path"))]
    assert order == [f'CREATE SCHEMA "{SCHEMA}"', f'SET search_path TO "{SCHEMA}"']
    texts = [t for t, p in raw.scripts]
    assert len(texts) == 2 + len(live.DEFAULT_SQL_FILES)
    assert texts[0] == (PG_DIR / "postgres_schema_base.sql").read_text(encoding="utf-8")
    assert texts[1] == (PG_DIR / live.BASE_ADDITIONS_FILE).read_text(encoding="utf-8")   # baseline columns/indexes come before migrations
    assert texts[2:] == [(PG_DIR / n).read_text(encoding="utf-8") for n in live.DEFAULT_SQL_FILES]
    assert all(p is None for _t, p in raw.scripts)
    stages = {s["stage"]: s for s in report["stages"]}
    assert stages["base"]["ok"] and stages["public_untouched"]["ok"]


def test_runner_stops_after_a_failing_baseline_and_rolls_back(monkeypatch, tmp_path):
    raw = FakeRaw(fail_script_at=1)
    rc, _kw, report = _run_main(monkeypatch, tmp_path, raw)
    assert rc == 2 and len(raw.scripts) == 1 and raw.rollbacks >= 1 and raw.closed


def test_runner_flags_objects_that_leak_into_public(monkeypatch, tmp_path):
    raw = FakeRaw(leak=True)
    rc, _kw, report = _run_main(monkeypatch, tmp_path, raw)
    stages = {s["stage"]: s for s in report["stages"]}
    assert rc == 2 and not stages["public_untouched"]["ok"] and "leaked_table" in json.dumps(stages["public_untouched"])


def test_runner_refuses_the_pooled_host_before_connecting(monkeypatch, tmp_path):
    raw = FakeRaw()
    rc, kw, _report = _run_main(monkeypatch, tmp_path, raw, dsn="postgresql://u:p@ep-x-pooler.eu.neon.tech/db")
    assert rc == 3 and kw == {} and raw.log == []


def test_runner_source_no_longer_executes_files_through_a_prepared_cursor():
    src = (ROOT / "tools" / "run_postgres_migrations_live.py").read_text(encoding="utf-8")
    assert "raw.cursor().execute(path.read_text" not in src and "options=f" not in src


# ------------------------------------------------------------------ footprint query typing (Neon: unknown || "char")
def test_footprint_query_casts_every_catalog_column_in_a_concatenation_to_text():
    sql = ps._FOOTPRINT_SQL
    assert "c.relkind::text" in sql and "c.relname::text" in sql and "p.proname::text" in sql
    assert "'rel:'::text || c.relkind::text || ':'::text || c.relname::text" in sql
    # no catalog column (relkind is "char"; relname/proname are "name") may sit next to || without a ::text cast
    for col in ("relkind", "relname", "proname"):
        for m in re.finditer(rf"(\|\|\s*\w+\.{col}\b(?!::text))|(\b\w+\.{col}(?!::text)\s*\|\|)", sql):
            raise AssertionError(f"uncast {col} in concatenation: {m.group(0)!r}")
    assert re.search(r"'rel:'(?!::text)\s*\|\|", sql) is None and re.search(r"'fn:'(?!::text)\s*\|\|", sql) is None


def test_public_footprint_returns_plain_strings_from_the_query():
    raw = FakeRaw(leak=True)
    raw.created = True
    assert ps.public_footprint(raw) == ["rel:r:leaked_table"]
    assert raw.log[-1] == ps._FOOTPRINT_SQL
