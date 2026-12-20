# Testing the PostgreSQL migration on Neon

Goal of this first test: prove that the reviewed schema (base tables + migrations 100-187 + triggers)
builds on a real PostgreSQL server, and send back the report. The app itself still runs on SQLite
until the runtime switch (next stage) is done.

## 1. Use a throw-away Neon branch
In the Neon console create a branch (e.g. `pg-test`) of your project. Never point this test at production data.

## 2. Two connection strings
Neon gives each branch two hosts:
* **Direct** host (no `-pooler` in the name): use this for migrations and the live-run tool.
  The tool sets `search_path` through the connection `options` parameter, which, as far as I know,
  Neon's pooled (PgBouncer) endpoint does not accept.
* **Pooled** host (`-pooler` in the name): use this later for the running web app (many Gunicorn workers).
  The pool already sets `prepare_threshold=0`, which is what PgBouncer transaction mode needs.

Both strings need `?sslmode=require` (Neon's copied string already has it).

## 3. Run
```bash
pip install -r requirements-postgres.txt
export DATABASE_URL='postgresql://USER:PASSWORD@ep-xxxx.region.aws.neon.tech/neondb?sslmode=require'   # direct host

# validate inputs only (no database needed)
python tools/run_postgres_migrations_live.py --dry-run

# real run in a brand-new scratch schema; nothing existing is touched
python tools/run_postgres_migrations_live.py --confirm-scratch --mode each --out-dir live_run_output
```
`--mode each` lists every failing migration instead of stopping at the first. Add `--drop-schema` to remove
the scratch schema afterwards.

## 4. Send back
`live_run_output/live_run_report.txt` and `live_run_report.json` (plus the parity files). They contain no
credentials. Do not paste your connection string anywhere.

## 5. Next stages (after the live run is clean)
1. Wire `db.get_db()` to PostgreSQL when `DATABASE_URL` is set (SQLite stays the default).
2. Convert app SQL in batches (`python tools/pg_compat_audit.py --list`), starting with `app.py`.
3. Rehearse the data copy: `python tools/migrate_sqlite_to_postgres.py --sqlite instance/school.db` (dry run first).

## V150 fix: baseline "cannot insert multiple commands into a prepared statement"
**Cause.** `tools/run_postgres_migrations_live.py` connects with `prepare_threshold=0` (every statement is server-prepared) and sent each
whole `.sql` file through one `cursor.execute(text)`. A prepared statement may hold only one command, so psycopg 3 / PostgreSQL rejected the
multi-statement baseline.

**Fix.** Files are now executed by `pg_runtime/postgres_script.py::execute_script`: the complete text goes to PostgreSQL through the simple-query
protocol (`psycopg.ClientCursor`; fallback `execute(..., prepare=False)`). The file is never split on `;`, so `$$` function/trigger bodies and
literals are parsed by PostgreSQL itself, and no parameters are passed, so `%` in `RAISE EXCEPTION '... %'` stays literal. Each file is still one
transaction (commit on success, rollback on failure). Parameterised statements still use the qmark->`%s` adapter. The SQL files are unchanged.

**Isolation (hardened).**
- The startup `options=-c search_path=...` was removed (Neon's pooled host does not accept it). After `CREATE SCHEMA` the runner runs
  `SET search_path TO "<scratch schema>"` (no `public` fallback) and verifies `current_schema()` / `current_schemas(false)` before EVERY script.
- A DSN containing `-pooler` is refused (use the **direct** Neon host); override only with `--allow-pooler`.
- A new stage `public_untouched` compares the tables/views/sequences/functions in `public` before and after the run; any change fails the run.

Tests: `tests/postgres/test_v150_script_execution.py` (fake connection only - proves the runner's behaviour, NOT Neon's).
The next real evidence is a fresh live run: `python tools/run_postgres_migrations_live.py --confirm-scratch --mode each --drop-schema`.

## Provisioning a real (non-scratch) schema
For the schema the application actually uses, see `PROVISIONING.md` and `tools/provision_postgres.py` (plan first, one all-or-nothing transaction, explicit confirmation, TXT/JSON reports).
