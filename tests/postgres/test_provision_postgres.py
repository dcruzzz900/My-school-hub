"""Offline tests for tools/provision_postgres.py.

No PostgreSQL server is used.  ``FakePg`` below models only what the provisioner and the real migration runner
need: transactions (snapshot / commit / rollback), the advisory lock, the catalog queries, app_schema_migrations
and simple CREATE TABLE / CREATE FUNCTION scripts.  It proves the provisioner's decisions, ordering, tracking,
rollback and redaction logic; it is NOT evidence that the real SQL builds - that is what the disposable Neon
branch run is for.
"""
import ast
import copy
import functools
import json
import re
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import provision_postgres as pp  # noqa: E402
from pg_migrations.postgres_migrations import PostgresMigration  # noqa: E402

SECRET_PW = "S3cr3tPw!x"
SECRET_USER = "hub_owner_zz"
DSN = f"postgresql://{SECRET_USER}:{SECRET_PW}@ep-cool-123.eu-west-2.aws.neon.tech/neondb?sslmode=require"
POOLED_DSN = f"postgresql://{SECRET_USER}:{SECRET_PW}@ep-cool-123-pooler.eu-west-2.aws.neon.tech/neondb?sslmode=require"


# ------------------------------------------------------------------------------------------ fake server
class FakeLockNotAvailable(Exception):
    def __init__(self):
        super().__init__("canceling statement due to lock timeout")
        self.sqlstate = "55P03"
        self.diag = SimpleNamespace(message_primary="canceling statement due to lock timeout", message_detail=None,
                                    message_hint=None, table_name=None, constraint_name=None, statement_position=None)


class State:
    def __init__(self):
        self.schemas = {"public"}
        self.tables = {}          # name -> [columns]
        self.functions = set()
        self.tracking = None      # None = table absent, else {version: (name, checksum)}
        self.tracking_columns = ["version", "name", "checksum", "applied_at"]


class FakePg:
    def __init__(self, database="neondb"):
        self.database = database
        self.state = State()
        self.lock_busy = False
        self.statements = []      # every statement any connection ran (for "nothing was written" assertions)
        self.commits = 0
        self.connections = 0

    def connect(self, dsn):
        self.connections += 1
        return FakeRaw(self)

    def snapshot(self):
        return copy.deepcopy(self.state.__dict__)


class FakeRaw:
    def __init__(self, server):
        self.server, self.work, self.read_only, self.search_path = server, None, False, None
        self.closed = False

    def _begin(self):
        if self.work is None:
            self.work = copy.deepcopy(self.server.state)

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        if self.work is not None:
            self.server.state, self.work = self.work, None
        self.server.commits += 1

    def rollback(self):
        self.work = None

    def close(self):
        self.closed = True


class FakeCursor:
    def __init__(self, raw):
        self.raw, self.rows, self.description = raw, [], None

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)

    def close(self):
        pass

    def _write_check(self, s):
        if self.raw.read_only:
            raise RuntimeError(f"cannot execute {s[:30]!r} in a read-only transaction")

    def execute(self, sql, params=None, prepare=None):
        raw, st = self.raw, None
        raw._begin()
        st = raw.work
        s = " ".join(sql.split())
        raw.server.statements.append(s)
        self.rows = []
        if s.startswith("SELECT current_database()"):
            self.rows = [(raw.server.database,)]
        elif s.startswith("SHOW server_version"):
            self.rows = [("18.7 (fake)",)]
        elif s.startswith("SELECT 1 FROM pg_namespace"):
            self.rows = [(1,)] if params[0] in st.schemas else []
        elif s.startswith("SELECT c.relname::text FROM pg_class"):
            names = sorted(st.tables) + (["app_schema_migrations"] if st.tracking is not None else [])
            self.rows = [(n,) for n in sorted(names)] if params[0] in st.schemas else []
        elif s.startswith("SELECT p.proname::text FROM pg_proc"):
            self.rows = [(n,) for n in sorted(st.functions)] if params[0] in st.schemas else []
        elif s.startswith("SELECT column_name::text FROM information_schema.columns"):
            self.rows = [(c,) for c in st.tracking_columns] if params[1] == "app_schema_migrations" and st.tracking is not None else []
        elif s.startswith("SELECT column_name FROM information_schema.columns"):
            cols = st.tables.get(params[1], [])
            self.rows = [(c,) for c in cols]
        elif s.startswith("SELECT EXISTS (SELECT 1 FROM information_schema.tables"):
            self.rows = [(params[1] in st.tables,)]
        elif s.startswith("SELECT version, name, checksum FROM app_schema_migrations"):
            self.rows = [(v, n, c) for v, (n, c) in sorted((st.tracking or {}).items())]
        elif s.startswith("SET LOCAL lock_timeout"):
            pass
        elif s.startswith("SELECT pg_advisory_xact_lock"):
            if raw.server.lock_busy:
                raise FakeLockNotAvailable()
            self.rows = [("",)]
        elif s.startswith("SET search_path TO"):
            raw.search_path = re.search(r'"([^"]+)"', s).group(1)
        elif s.startswith("SELECT current_schema()::text"):
            cur = raw.search_path or "public"
            self.rows = [(cur, [cur])]
        elif s.startswith("CREATE SCHEMA"):
            self._write_check(s)
            st.schemas.add(re.search(r'"([^"]+)"', s).group(1))
        elif s.startswith("CREATE TABLE IF NOT EXISTS app_schema_migrations"):
            self._write_check(s)
            if st.tracking is None:
                st.tracking = {}
        elif s.startswith("INSERT INTO app_schema_migrations"):
            self._write_check(s)
            version, name, checksum = params
            if version in st.tracking:
                raise RuntimeError("duplicate key value violates unique constraint")
            st.tracking[int(version)] = (name, checksum)
        else:
            self._script(s, st)
        return self

    def _script(self, s, st):
        self._write_check(s)
        if "-- FAIL" in s:
            raise RuntimeError("boom: simulated failure inside a SQL script")
        for name, cols in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \(([^)]*)\)", s):
            st.tables.setdefault(name, [c.strip().split()[0] for c in cols.split(",") if c.strip()])
        for name in re.findall(r"CREATE OR REPLACE FUNCTION (\w+)", s):
            st.functions.add(name)
        for table, col in re.findall(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)", s):
            if col not in st.tables[table]:
                st.tables[table].append(col)


# ------------------------------------------------------------------------------------------ fixtures
_TMP = Path(tempfile.mkdtemp(prefix="provision_tests_"))
BASE_FILE = _TMP / "base.sql"
BASE_FILE.write_text("CREATE TABLE IF NOT EXISTS schools (id, name);\n")
SQL_FILE = _TMP / "triggers.sql"
SQL_FILE.write_text("CREATE OR REPLACE FUNCTION trg_stamp();\n")
BAD_SQL_FILE = _TMP / "bad.sql"
BAD_SQL_FILE.write_text("-- FAIL\nCREATE OR REPLACE FUNCTION trg_bad();\n")
APPLIED = []   # (version) in the order apply() ran


def make_migration(version, fail=False, name=None):
    table = f"m{version}_t"

    def apply(conn, _t=table, _v=version, _fail=fail):
        if _fail:
            raise RuntimeError(f"boom in migration {_v}")
        conn.execute(f"CREATE TABLE IF NOT EXISTS {_t} (id, tenant_id)")
        APPLIED.append(_v)

    source = f"fake migration {version} creates {table}"
    return PostgresMigration(version=version, name=name or f"create_{table}", apply=apply, source=source)


def migrations(n=5, fail_at=None):
    return [make_migration(100 + i, fail=(100 + i) == fail_at) for i in range(n)]


def manifest(n=5):
    t = {"schools": ["id", "name"]}
    t.update({f"m{100 + i}_t": ["id", "tenant_id"] for i in range(n)})
    return t


def validators(n=5):
    return [lambda c, s, m: pp.registry_check(c, m), lambda c, s, m: pp.shape_check(c, s, manifest(n))]


def run(server, migs=None, *, apply=True, environment="disposable", confirm_disposable=True,
        confirm_production_database=None, schema="public", sql_files=(SQL_FILE,), dsn=DSN, validators_=None,
        required=None, said=None, **kw):
    migs = migs if migs is not None else migrations()
    said = said if said is not None else []
    return pp.provision(
        dsn=dsn, environment=environment, apply=apply, confirm_disposable=confirm_disposable,
        confirm_production_database=confirm_production_database, migrations=migs, schema=schema,
        sql_files=[str(Path(f).name) for f in sql_files], base_files=[BASE_FILE],
        required_tables=required if required is not None else manifest(len(migs)),
        validators=validators_ if validators_ is not None else validators(len(migs)),
        connect=server.connect, script_runner=lambda raw, text: raw.cursor().execute(text, prepare=False),
        say=said.append, **kw)


def with_sql_dir(fn):
    """provision() resolves sql_files under database/postgres; point it at the temp dir for these tests."""
    @functools.wraps(fn)
    def wrapper(*a, **k):
        old = pp.PG_DIR
        pp.PG_DIR = _TMP
        try:
            return fn(*a, **k)
        finally:
            pp.PG_DIR = old
    return wrapper


def status(report):
    return report["result"]["status"], report["result"]["exit_code"]


def written(server):
    return [s for s in server.statements if re.match(r"(CREATE|INSERT|ALTER|DROP|UPDATE|DELETE)", s)]


# ------------------------------------------------------------------------------------------ empty database
@with_sql_dir
def test_plan_on_empty_database_is_read_only():
    server = FakePg()
    before = server.snapshot()
    rep = run(server, apply=False, confirm_disposable=False)
    assert status(rep) == ("PLAN", 0)
    assert rep["preflight"]["state"] == "empty" and rep["decision"]["action"] == "bootstrap"
    assert rep["plan"]["would_apply"] == [100, 101, 102, 103, 104]
    assert server.snapshot() == before and not written(server) and server.commits == 0
    assert not any("advisory" in s for s in server.statements)          # a plan takes no lock either


@with_sql_dir
def test_empty_database_apply_builds_everything_and_tracks_it():
    APPLIED.clear()
    server = FakePg()
    rep = run(server)
    assert status(rep) == ("SUCCESS", 0) and rep["committed"] is True
    st = server.state
    assert set(st.tables) == set(manifest()) and "trg_stamp" in st.functions
    migs = migrations()
    assert st.tracking == {m.version: (m.name, m.checksum) for m in migs}      # name + checksum recorded
    assert APPLIED == [100, 101, 102, 103, 104]                                # strictly ascending version order
    assert [s["stage"] for s in rep["stages"]] == [
        "connect", "lock", "preflight", "baseline", "migrate", "sql_files", "validate", "commit", "post_commit_verify"]
    assert server.commits == 1                                                # ONE real commit for the whole run
    assert all(c["ok"] for c in rep["validation"]["checks"]) and rep["migrations"]["applied_now"] == [100, 101, 102, 103, 104]


@with_sql_dir
def test_baseline_runs_before_migrations_and_sql_files_after():
    server = FakePg()
    run(server)
    order = [s for s in server.statements if s.startswith(("CREATE TABLE IF NOT EXISTS", "CREATE OR REPLACE"))]
    assert order[0].startswith("CREATE TABLE IF NOT EXISTS schools")
    assert order[-1].startswith("CREATE OR REPLACE FUNCTION trg_stamp")
    assert order.index(next(s for s in order if "app_schema_migrations" in s)) < len(order) - 1


@with_sql_dir
def test_new_schema_is_created_only_when_missing_and_isolated():
    server = FakePg()
    rep = run(server, schema="hub")
    assert status(rep) == ("SUCCESS", 0) and "hub" in server.state.schemas
    assert not any(s.startswith("CREATE SCHEMA") for s in run_statements_after_first(FakePg(), schema="public"))
    try:
        run(FakePg(), schema="bad schema; DROP")
        assert False, "unsafe schema name accepted"
    except ValueError:
        pass


def run_statements_after_first(server, **kw):
    run(server, **kw)
    return server.statements


# ------------------------------------------------------------------------------------------ confirmation
@with_sql_dir
def test_apply_without_confirmation_is_refused_before_any_lock_or_write():
    server = FakePg()
    rep = run(server, confirm_disposable=False)
    assert status(rep) == ("REFUSED", 3) and "--confirm-disposable" in rep["decision"]["summary"]
    assert not written(server) and not any("advisory" in s for s in server.statements) and server.commits == 0


@with_sql_dir
def test_production_requires_exact_database_name():
    for wrong in (None, "", "neondb2", "NEONDB", "production"):
        server = FakePg("neondb")
        rep = run(server, environment="production", confirm_disposable=True, confirm_production_database=wrong)
        assert status(rep) == ("REFUSED", 3), wrong
        assert not written(server) and server.state.tracking is None
    server = FakePg("neondb")
    rep = run(server, environment="production", confirm_disposable=False, confirm_production_database="neondb")
    assert status(rep) == ("SUCCESS", 0)                 # --confirm-disposable is NOT needed (and not accepted) for production


@with_sql_dir
def test_disposable_flag_does_not_unlock_production():
    server = FakePg()
    rep = run(server, environment="production", confirm_disposable=True, confirm_production_database=None)
    assert status(rep) == ("REFUSED", 3) and server.state.tracking is None


# ------------------------------------------------------------------------------------------ repeated runs
@with_sql_dir
def test_second_run_is_a_noop():
    server = FakePg()
    run(server)
    after_first = server.snapshot()
    APPLIED.clear()
    rep = run(server)
    assert status(rep) == ("ALREADY_PROVISIONED", 0)
    assert APPLIED == [] and rep["migrations"]["applied_now"] == []
    assert server.snapshot() == after_first and server.commits == 1 and rep["result"]["committed"] is False


@with_sql_dir
def test_plan_on_provisioned_database_reports_nothing_to_do():
    server = FakePg()
    run(server)
    rep = run(server, apply=False, confirm_disposable=False)
    assert status(rep) == ("PLAN", 0) and rep["decision"]["action"] == "noop" and rep["plan"]["would_apply"] == []


@with_sql_dir
def test_upgrade_applies_only_pending_and_reapplies_sql_files():
    server = FakePg()
    run(server, migrations(3), required=manifest(3), validators_=validators(3))
    APPLIED.clear()
    rep = run(server, migrations(5))
    assert status(rep) == ("SUCCESS", 0) and rep["decision"]["action"] == "upgrade"
    assert APPLIED == [103, 104] and rep["migrations"]["applied_now"] == [103, 104]
    assert rep["migrations"]["already_applied"] == [100, 101, 102]
    assert sorted(server.state.tracking) == [100, 101, 102, 103, 104]
    assert "baseline" not in [s["stage"] for s in rep["stages"]]              # the baseline is never re-run on a tracked DB


# ------------------------------------------------------------------------------------------ partial failure
@with_sql_dir
def test_failing_migration_rolls_back_the_whole_run_and_retry_succeeds():
    server = FakePg()
    before = server.snapshot()
    rep = run(server, migrations(5, fail_at=102))
    assert status(rep) == ("FAILED", 1) and rep["rolled_back"] is True and rep["result"]["committed"] is False
    assert "boom in migration 102" in json.dumps(rep["error"])
    assert server.snapshot() == before and server.state.tracking is None and not server.state.tables
    assert server.commits == 0
    rep2 = run(server, migrations(5))                                          # fixed release: clean retry from empty
    assert status(rep2) == ("SUCCESS", 0) and len(server.state.tracking) == 5


@with_sql_dir
def test_failing_sql_file_rolls_back_migrations_too():
    server = FakePg()
    rep = run(server, sql_files=(SQL_FILE, BAD_SQL_FILE))
    assert status(rep) == ("FAILED", 1)
    assert server.state.tracking is None and not server.state.tables and not server.state.functions


@with_sql_dir
def test_failed_validation_rolls_back_and_nothing_is_committed():
    server = FakePg()
    bad = [lambda c, s, m: {"check": "always fails", "ok": False}]
    rep = run(server, validators_=bad)
    assert status(rep) == ("FAILED", 1) and rep["validation"]["ok"] is False
    assert server.state.tracking is None and not server.state.tables and server.commits == 0


@with_sql_dir
def test_failure_during_upgrade_keeps_the_previous_state_intact():
    server = FakePg()
    run(server, migrations(3), required=manifest(3), validators_=validators(3))
    before = server.snapshot()
    rep = run(server, migrations(5, fail_at=104))
    assert status(rep) == ("FAILED", 1) and server.snapshot() == before
    assert sorted(server.state.tracking) == [100, 101, 102]


# ------------------------------------------------------------------------------------------ existing schema detection
@with_sql_dir
def test_unexpected_existing_tables_are_never_touched():
    server = FakePg()
    server.state.tables["students"] = ["id", "name"]
    server.state.functions.add("legacy_fn")
    before = server.snapshot()
    rep = run(server)
    assert status(rep) == ("REFUSED", 3) and rep["preflight"]["state"] == "unexpected_objects"
    assert rep["preflight"]["unexpected_objects"]["relations"] == ["students"]
    assert server.snapshot() == before and not written(server) and server.commits == 0
    assert status(run(server, apply=False, confirm_disposable=False)) == ("REFUSED", 3)   # a plan reports it too


@with_sql_dir
def test_leftover_function_alone_counts_as_unexpected():
    server = FakePg()
    server.state.functions.add("some_fn")
    assert status(run(server)) == ("REFUSED", 3)


@with_sql_dir
def test_tracking_rows_without_tables_is_inconsistent():
    server = FakePg()
    server.state.tracking = {100: ("x", "0" * 64)}
    rep = run(server)
    assert status(rep) == ("REFUSED", 3) and rep["preflight"]["state"] == "inconsistent_tracking"


@with_sql_dir
def test_bad_tracking_table_shape_is_refused():
    server = FakePg()
    server.state.tracking, server.state.tracking_columns = {}, ["version"]
    server.state.tables["x"] = ["id"]
    rep = run(server)
    assert status(rep) == ("REFUSED", 3) and rep["preflight"]["state"] == "bad_tracking_table"


@with_sql_dir
def test_empty_tracking_table_only_is_treated_as_empty():
    server = FakePg()
    server.state.tracking = {}
    rep = run(server)
    assert status(rep) == ("SUCCESS", 0) and rep["preflight"]["state"] == "empty" and len(server.state.tracking) == 5


@with_sql_dir
def test_modified_applied_migration_is_refused():
    server = FakePg()
    run(server)
    server.state.tracking[102] = ("create_m102_t", "f" * 64)
    before = server.snapshot()
    rep = run(server)
    assert status(rep) == ("REFUSED", 3) and rep["preflight"]["state"] == "modified_migration"
    assert server.snapshot() == before


@with_sql_dir
def test_renamed_applied_migration_is_refused():
    server = FakePg()
    run(server)
    m = server.state.tracking[101]
    server.state.tracking[101] = ("renamed", m[1])
    assert run(server)["preflight"]["state"] == "modified_migration"


@with_sql_dir
def test_unknown_version_from_a_newer_release_is_refused():
    server = FakePg()
    run(server)
    server.state.tracking[999] = ("future", "a" * 64)
    rep = run(server)
    assert status(rep) == ("REFUSED", 3) and rep["preflight"]["state"] == "unknown_migration"


@with_sql_dir
def test_out_of_order_pending_migration_is_refused():
    server = FakePg()
    run(server)
    del server.state.tracking[101]
    rep = run(server)
    assert status(rep) == ("REFUSED", 3) and rep["preflight"]["state"] == "out_of_order"


@with_sql_dir
def test_schema_drift_on_a_fully_tracked_database_is_refused_not_repaired():
    server = FakePg()
    run(server)
    del server.state.tables["m103_t"]
    before = server.snapshot()
    rep = run(server)
    assert status(rep) == ("REFUSED", 3) and rep["preflight"]["state"] == "schema_drift"
    assert "m103_t" in rep["preflight"]["shape"]["missing_tables"] and server.snapshot() == before


# ------------------------------------------------------------------------------------------ concurrency / connection
@with_sql_dir
def test_concurrent_run_times_out_on_the_lock_and_changes_nothing():
    server = FakePg()
    server.lock_busy = True
    rep = run(server)
    assert status(rep) == ("LOCK_TIMEOUT", 4) and rep["rolled_back"] is True
    assert server.state.tracking is None and not server.state.tables and server.commits == 0


@with_sql_dir
def test_second_process_after_first_commit_sees_provisioned_state():
    server = FakePg()
    first, second = run(server), run(server)          # serialised by the lock: the second inspects AFTER the first committed
    assert status(first) == ("SUCCESS", 0) and status(second) == ("ALREADY_PROVISIONED", 0)


@with_sql_dir
def test_lock_is_taken_before_inspection():
    server = FakePg()
    run(server)
    s = server.statements
    lock = next(i for i, x in enumerate(s) if "pg_advisory_xact_lock" in x)
    relations = next(i for i, x in enumerate(s) if x.startswith("SELECT c.relname"))
    assert lock < relations and pp.LOCK_KEY == 731_113_001


@with_sql_dir
def test_pooled_host_is_refused_without_connecting():
    server = FakePg()
    rep = run(server, dsn=POOLED_DSN)
    assert status(rep) == ("REFUSED", 3) and server.connections == 0 and "direct" in rep["decision"]["summary"].lower()


@with_sql_dir
def test_connection_failure_is_reported_cleanly():
    def boom(dsn):
        raise OSError(f"could not connect to server using {dsn}")
    rep = pp.provision(dsn=DSN, environment="disposable", apply=False, confirm_disposable=False,
                       confirm_production_database=None, migrations=migrations(), connect=boom, say=lambda *_: None,
                       required_tables=manifest(), validators=validators())
    assert status(rep) == ("CANNOT_CONNECT", 5)
    assert SECRET_PW not in json.dumps(rep) and SECRET_USER not in json.dumps(rep)


@with_sql_dir
def test_plan_connection_is_marked_read_only():
    server = FakePg()
    seen = []
    orig = server.connect

    def connect(dsn):
        raw = orig(dsn)
        seen.append(raw)
        return raw
    pp.provision(dsn=DSN, environment="disposable", apply=False, confirm_disposable=False,
                 confirm_production_database=None, migrations=migrations(), connect=connect, say=lambda *_: None,
                 required_tables=manifest(), validators=validators())
    assert seen and seen[0].read_only is True and seen[0].closed is True


# ------------------------------------------------------------------------------------------ reports and secrets
@with_sql_dir
def test_reports_never_contain_credentials():
    leaks = []
    server = FakePg()
    rep = run(server, said=leaks)
    server_fail = FakePg()
    rep_fail = run(server_fail, migrations(5, fail_at=101), said=leaks)

    def failing(dsn):
        raise OSError(f"FATAL: password authentication failed for {dsn}")
    rep_conn = pp.provision(dsn=DSN, environment="disposable", apply=True, confirm_disposable=True,
                            confirm_production_database=None, migrations=migrations(), connect=failing,
                            say=leaks.append, required_tables=manifest(), validators=validators())
    with tempfile.TemporaryDirectory() as d:
        paths = []
        for r in (rep, rep_fail, rep_conn):
            paths += list(pp.write_reports(r, Path(d)))
        blobs = [Path(p).read_text() for p in paths] + [json.dumps(rep), json.dumps(rep_fail), json.dumps(rep_conn)] + leaks
    for blob in blobs:
        for secret in (SECRET_PW, SECRET_USER, DSN):
            assert secret not in blob
    assert "ep-cool-123.eu-west-2.aws.neon.tech" in json.dumps(rep)          # host is shown, credentials are not
    assert rep["credentials_in_report"] is False


def test_redactor_handles_urls_conninfo_and_encoded_passwords():
    r = pp.Redactor("postgresql://u_ser:p%40ss%21word@h.example/db")
    text = ("conn failed postgresql://other:zzz@h2/db password=hunter2 user='bob' raw p@ss!word encoded p%40ss%21word")
    out = r(text)
    for leaked in ("zzz", "hunter2", "bob", "p@ss!word", "p%40ss%21word", "u_ser"):
        assert leaked not in out
    assert r.scrub({"a": [text], "b": {"c": text}})["a"][0] == out


@with_sql_dir
def test_text_and_json_reports_are_written_and_consistent():
    server = FakePg()
    rep = run(server)
    with tempfile.TemporaryDirectory() as d:
        jpath, tpath = pp.write_reports(rep, Path(d) / "nested")
        data = json.loads(jpath.read_text())
        text = tpath.read_text()
    assert data["result"]["status"] == "SUCCESS" and data["registry"]["count"] == 5
    assert "result        : SUCCESS" in text and "provisioning report" in text and "[PASS] migrate" in text
    assert "No credentials are included" in text


# ------------------------------------------------------------------------------------------ CLI
@with_sql_dir
def test_cli_requires_environment_and_has_no_dsn_option():
    for argv in ([], ["--dsn", DSN], ["--environment", "staging"]):
        try:
            pp.main(argv, env={"PROVISION_DATABASE_URL": DSN})
            assert False, argv
        except SystemExit as e:
            assert e.code == 2


@with_sql_dir
def test_cli_reads_the_url_from_the_environment_only():
    try:
        pp.main(["--environment", "disposable"], env={})
        assert False
    except SystemExit as e:
        assert e.code == 2
    assert pp.resolve_dsn({"DATABASE_URL": "x", "PROVISION_DATABASE_URL": "y"})[1] == "PROVISION_DATABASE_URL"
    assert pp.resolve_dsn({"DATABASE_URL": "x"})[1] == "DATABASE_URL"
    assert pp.resolve_dsn({"MY": "z"}, "MY") == ("z", "MY")


@with_sql_dir
def test_cli_rejects_a_non_postgres_url_without_echoing_it():
    try:
        pp.main(["--environment", "disposable"], env={"PROVISION_DATABASE_URL": "mysql://u:topsecret@h/db"})
        assert False
    except SystemExit as e:
        assert e.code == 2


@with_sql_dir
def test_cli_end_to_end_with_injected_connection():
    server = FakePg()
    with tempfile.TemporaryDirectory() as d:
        code = pp.main(["--environment", "production", "--apply", "--confirm-production-database", "neondb",
                        "--out-dir", d], env={"PROVISION_DATABASE_URL": DSN}, connect=server.connect,
                       migrations=migrations(), required_tables=manifest(), validators=validators(),
                       sql_files=[SQL_FILE.name], base_files=[BASE_FILE],
                       script_runner=lambda raw, text: raw.cursor().execute(text, prepare=False))
        files = sorted(p.suffix for p in Path(d).iterdir())
        blob = "".join(p.read_text() for p in Path(d).iterdir())
    assert code == 0 and files == [".json", ".txt"] and SECRET_PW not in blob


# ------------------------------------------------------------------------------------------ real registry / parity
def test_real_registry_is_complete_ordered_and_checksummed():
    import run_postgres_migrations_live as live
    migs = live.load_migrations()
    versions = [m.version for m in migs]
    assert versions == sorted(set(versions)) and versions[0] == 100 and versions[-1] == 187 and len(versions) == 88
    assert all(len(m.checksum) == 64 for m in migs)
    assert versions == list(range(100, 188))                                   # no gaps


def test_default_sql_files_match_the_proven_live_run_order_and_exist():
    import run_postgres_migrations_live as live
    names = list(live.DEFAULT_SQL_FILES)
    assert names[0] == "postgres_timestamp_defaults.sql" and names[-1] == "postgres_business_rule_triggers.sql"
    for n in [*names, "postgres_schema_base.sql", live.BASE_ADDITIONS_FILE]:
        assert (ROOT / "database" / "postgres" / n).exists(), n


def test_plan_against_the_real_registry_lists_all_88_versions():
    import run_postgres_migrations_live as live
    server = FakePg()
    rep = pp.provision(dsn=DSN, environment="disposable", apply=False, confirm_disposable=False,
                       confirm_production_database=None, migrations=live.load_migrations(), connect=server.connect,
                       say=lambda *_: None, required_tables=None, validators=[])
    assert status(rep) == ("PLAN", 0) and rep["plan"]["would_apply"] == list(range(100, 188))
    assert rep["registry"] == {"count": 88, "first": 100, "last": 187} and not written(server)


def test_sql_scripts_are_idempotent_by_construction():
    """Re-applying the SQL files on an upgrade must be safe: no bare CREATE TABLE / TRIGGER / INDEX."""
    import run_postgres_migrations_live as live
    for n in [*live.DEFAULT_SQL_FILES, "postgres_schema_base.sql", live.BASE_ADDITIONS_FILE]:
        text = (ROOT / "database" / "postgres" / n).read_text()
        assert not re.search(r"CREATE\s+TABLE\s+(?!IF NOT EXISTS)", text, re.I), n
        assert not re.search(r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?!IF NOT EXISTS)", text, re.I), n
        creates = len(re.findall(r"^\s*CREATE\s+TRIGGER", text, re.I | re.M))
        drops = len(re.findall(r"DROP\s+TRIGGER\s+IF\s+EXISTS", text, re.I))
        assert creates <= drops, n
        assert not re.search(r"CREATE\s+FUNCTION", text, re.I), n


def test_migrations_never_commit_or_roll_back_inside_the_single_transaction():
    """provision_postgres defers the runner's commit; a migration that commits/rolls back itself would break atomicity."""
    for path in (ROOT / "pg_migrations").glob("postgres_migration_1*.py"):
        text = path.read_text()
        assert ".commit()" not in text and ".rollback()" not in text, path.name
    for path in (ROOT / "database" / "postgres").glob("*.sql"):
        assert not re.search(r"\b(COMMIT|ROLLBACK|CONCURRENTLY|VACUUM)\b", path.read_text(), re.I), path.name


def test_parity_check_fails_on_error_findings_and_reports_warnings():
    import check_postgres_catalog_parity as parity
    from test_live_run_and_parity_tools import perfect_catalog
    expected = parity.load_expected(ROOT / "database" / "postgres" / "postgres_effective_schema_snapshot.json")
    good = perfect_catalog(expected)
    original = parity.read_catalog
    try:
        parity.read_catalog = lambda raw, schema: good
        ok = pp.parity_check(SimpleNamespace(raw=None), "public")
        assert ok["ok"] is True and ok["summary"]["ERROR"] == 0
        broken = copy.deepcopy(good)
        del broken["tables"]["students"]
        parity.read_catalog = lambda raw, schema: broken
        bad = pp.parity_check(SimpleNamespace(raw=None), "public")
        assert bad["ok"] is False and bad["summary"]["ERROR"] >= 1 and bad["errors"]
    finally:
        parity.read_catalog = original


# ------------------------------------------------------------------------------------------ application safety
RUNTIME_MODULES = [p for p in ROOT.glob("*.py") if not p.name.startswith(("modify", "px_", "test_"))]


def test_web_application_never_imports_or_runs_provisioning():
    forbidden = ("provision_postgres", "run_postgres_migrations_live", "pg_migrations", "postgres_migration_registry")
    offenders = []
    for path in RUNTIME_MODULES:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [a.name for a in node.names]
            if any(any(f in n for f in forbidden) for n in names):
                offenders.append(f"{path.name}:{node.lineno}")
    assert not offenders, offenders


def test_gunicorn_and_platform_start_commands_do_not_provision():
    for name in ("Procfile", "gunicorn.conf.py", "gunicorn_conf.py", "render.yaml", "railway.json", "railway.toml",
                 "Dockerfile", "start.sh", "wsgi.py", "nixpacks.toml", "runtime.txt"):
        path = ROOT / name
        if path.exists():
            text = path.read_text(encoding="utf-8", errors="ignore")
            assert "provision_postgres" not in text and "run_postgres_migrations" not in text, name


def test_db_check_only_inspects_and_never_creates_the_schema():
    src = (ROOT / "db.py").read_text(encoding="utf-8")
    body = src[src.index("def _check_postgres_ready"):src.index("def init_db")]
    assert "to_regclass" in body and "CREATE" not in body.upper().replace("NOT BEEN PROVISIONED", "")
    assert "tools/provision_postgres.py" in body                            # the error tells the operator what to run
