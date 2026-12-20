# Provisioning the PostgreSQL schema (`tools/provision_postgres.py`)

The application refuses to start on PostgreSQL until the schema exists:

    DATABASE_URL is set, but the PostgreSQL schema has not been provisioned (table app_schema_migrations not found).

`tools/provision_postgres.py` is the one supported way to provision it. It adds no schema of its own: it runs the
reviewed definitions the live Neon run already verified, in the same order.

| Step | Source | 
|---|---|
| baseline | `database/postgres/postgres_schema_base.sql`, then `postgres_schema_base_additions.sql` |
| migrations | every entry of `pg_migrations/postgres_migration_registry.py` (versions 100-187, 88 migrations) through the real runner `pg_migrations/postgres_migrations.py`, recorded in `app_schema_migrations (version, name, checksum, applied_at)` |
| SQL files | `postgres_timestamp_defaults`, `uniqueness`, `tenant_triggers`, `immutability_triggers`, `sync_timestamp_triggers`, `tombstone_triggers`, `audit_history`, `business_rule_triggers` (all idempotent) |
| validation | tracking rows equal the registry (version, name, checksum); every required table/column exists (`postgres_required_schema.json`); catalog parity with the effective schema snapshot has 0 ERROR findings |

## How it stays safe

* **One transaction.** Baseline, migrations, SQL files and validation run in a single transaction under the advisory
  lock `731113001` (the migration runner's own key). Nothing is committed until validation passes. Any failure - a SQL
  error, a failed check, a dropped connection - rolls everything back, so the database is left exactly as found and
  the same command can simply be run again. (Every migration was checked statically: none commits, rolls back or uses
  `CONCURRENTLY`/`VACUUM`.)
* **Concurrent runs serialise.** The lock is taken before the database is inspected, so a second run waits
  (`--lock-timeout`, default 120 s), then sees the first run's result and does nothing. If the lock cannot be obtained it
  exits 4 and changes nothing.
* **Repeated runs are no-ops.** A fully provisioned database reports `ALREADY_PROVISIONED`; no migration is re-applied.
* **Plan first.** Without `--apply` the tool opens a read-only connection, takes no lock, writes nothing and prints what
  it would do.
* **Explicit confirmation.** `--apply` requires `--environment disposable|production` (no default) plus
  `--confirm-disposable`, or for production `--confirm-production-database NAME`, where `NAME` must equal the database
  name the server itself reports. A wrong or missing name is refused before any lock or write.
* **Direct connection only.** A `-pooler` (PgBouncer) host is refused: session settings and transaction-scoped locks are
  not reliable through a transaction pooler. The URL comes from the environment (`PROVISION_DATABASE_URL`, then
  `DATABASE_URL_DIRECT`, `DATABASE_URL`, `POSTGRES_DSN`); there is deliberately no `--dsn` option, so the password never
  appears in the process list or shell history.
* **Never touches what it did not create.** It refuses (exit 3, nothing changed) when:

| State found | Meaning |
|---|---|
| `unexpected_objects` | tables/views/functions exist but there is no `app_schema_migrations` |
| `inconsistent_tracking` | migrations are recorded but no other table exists |
| `bad_tracking_table` | `app_schema_migrations` lacks `version/name/checksum/applied_at` |
| `modified_migration` | an applied migration's recorded checksum or name no longer matches the code |
| `unknown_migration` | the database records a version this release does not contain |
| `out_of_order` | a pending migration is older than the newest applied one |
| `schema_drift` | everything is recorded as applied but required tables/columns are missing |

  It never drops, truncates, resets or alters existing objects or rows, and it never "adopts" an unknown database.
  A lone, empty `app_schema_migrations` (for example left by an earlier rolled-back start) counts as empty.
* **Credentials never reach a report or log.** Reports contain host, port, database name and schema - no user,
  password or query parameters - and every string is scrubbed for the URL, user and password before it is printed or
  written.
* **The web application never provisions.** No application module imports this tool or the migration runner, and
  Gunicorn/platform start commands do not call it (a test enforces both). `db.init_db()` only checks that
  `app_schema_migrations` exists and raises the message above if it does not.

## Exit codes

`0` success, already provisioned, or plan  |  `1` apply failed (rolled back)  |  `2` usage error  |
`3` refused by a safety rule  |  `4` another provisioning run holds the lock  |  `5` cannot connect / driver missing

## Reports

Each run writes `provision_<environment>_<mode>_<UTC time>.txt` and `.json` to `--out-dir` (default
`provisioning_reports/`). They contain the pre-flight classification, the decision, per-stage timings, the migrations
applied now, the validation checks (including the parity WARN/INFO counts) and the result. Examples are in
`docs/postgres/examples/` (`example_plan_empty_database`, `example_apply_success`, `example_rerun_already_provisioned`,
`example_refused_unexpected_tables`). **They were produced by the offline test harness** (a simulated server and stand-in
SQL files, the real registry's 88 versions), so file names, timings and the server version differ from a real run.

## Before you start

```bash
pip install -r requirements-postgres.txt
python tools/provision_postgres.py --dry-run        # registry, checksums and SQL files; no database needed
```

## 1. Rehearse on a disposable Neon branch (do this first)

1. In the Neon console create a branch of the production project (production is still empty, so the branch is a faithful
   rehearsal) and copy the **direct** connection string (host has no `-pooler`).
2. Run, in order:

```bash
export PROVISION_DATABASE_URL='postgresql://USER:PASSWORD@ep-TESTBRANCH.REGION.aws.neon.tech/neondb?sslmode=require'

python tools/provision_postgres.py --environment disposable                                  # plan: expect state=empty, action=bootstrap
python tools/provision_postgres.py --environment disposable --apply --confirm-disposable     # expect SUCCESS, exit 0
python tools/provision_postgres.py --environment disposable --apply --confirm-disposable     # expect ALREADY_PROVISIONED, exit 0
```

3. Check the report: all stages PASS, `88 migrations recorded`, validation `3/3 checks passed`, parity ERROR 0 (the five
   known WARN findings are explained in `PARITY_AND_INTEGRATION_REPORT.md`).
4. Start the application against the branch (pooled URL as `DATABASE_URL`) and confirm the "not been provisioned"
   message is gone, then run the smoke workflows from `PARITY_AND_INTEGRATION_REPORT.md` section 4.

The earlier live run applied each migration in its own transaction. Provisioning uses one all-or-nothing transaction
instead, so **this rehearsal is the first real test of that mode** - run it exactly as above before production. If it
fails, send the `.txt`/`.json` report; nothing will have been changed on the branch.

## 2. Provision production (only after the rehearsal succeeded)

```bash
export PROVISION_DATABASE_URL='postgresql://USER:PASSWORD@ep-PRODUCTION.REGION.aws.neon.tech/neondb?sslmode=require'   # DIRECT host

# a) plan - read-only; confirm "database 'neondb'", state=empty, action=bootstrap, 88 pending
python tools/provision_postgres.py --environment production

# b) apply - NAME must equal the database name shown in the plan (neondb below)
python tools/provision_postgres.py --environment production --apply --confirm-production-database neondb

unset PROVISION_DATABASE_URL
```

Then point the running app at the **pooled** URL (`DATABASE_URL`, host contains `-pooler`), restart it, and check it
boots. Size `PG_POOL_MAX_SIZE` x Gunicorn workers below the Neon connection limit.

## Later upgrades

After a release adds migrations, run the same plan/apply commands. The tool applies only the pending versions, then
re-applies the idempotent SQL files so new tables get their defaults and triggers; the baseline is never re-run on a
tracked database. Never edit an applied migration - add a new one (the tool refuses a modified one).

## If something is refused or fails

* **`unexpected_objects`** - the target already holds tables. Do not force it: use an empty database or a fresh Neon
  branch, or have someone review the objects. The tool will not drop or adopt them.
* **`LOCK_TIMEOUT`** - another provisioning/migration session is running; wait for it, then re-run.
* **Failed** - the whole transaction was rolled back; fix the cause shown in the report and re-run.
* **Pooler refusal** - use the direct host (no `-pooler`).

## Not covered

The tool validates structure, not row data or application workflows; it does not copy data from SQLite
(`tools/migrate_sqlite_to_postgres.py` is separate) and does not manage backups.
