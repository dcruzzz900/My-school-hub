# V150 - PostgreSQL runtime compatibility, batch 1 (Neon preparation)

**Status: preparation only. The application has NOT been run against a real PostgreSQL/Neon database.**
This sandbox had no PostgreSQL server and no psycopg, so everything below is verified on SQLite plus fake-connection unit tests.

## Important: do not set DATABASE_URL on Render yet
`db.get_db()` already switches to PostgreSQL whenever `DATABASE_URL` is set. Batch 1 removes the first groups of SQLite-only
code, but the audit (`python tools/pg_compat_audit.py`) still lists many other SQLite-specific patterns that have never run on
PostgreSQL. Keep Render on SQLite (+ disk) until the remaining batches and a live Neon acceptance run are complete.

## Done in V150 batch 1
1. `db_compat.insert_execute(conn, sql, params)`: INSERTs whose generated id is needed use an explicit `RETURNING id` on
   PostgreSQL and the normal cursor on SQLite. All 28 `.lastrowid` call sites in `app.py`, `v61_routes.py`, `v63_spec.py`,
   `announcements.py`, `offline_sync.py`, `profile_routes.py` and the demo seed in `db.py` were converted.
   A test fails if a new `.lastrowid` is added without it (migrations inside `db.py` are SQLite-only and excluded).
2. `db_compat.table_exists / table_columns / table_names / database_verdict`: portable schema introspection replacing
   `sqlite_master` / `PRAGMA table_info` in `app.py`, `billing_finalization.py` and `security_audit.py`.
3. `/readyz` no longer depends on `PRAGMA integrity_check` (PostgreSQL gets a live `SELECT 1` round-trip).
   `/healthz` and Render's health check path were not changed.

## Still open (found by the audit, not yet converted)
- `INSERT OR IGNORE` (6 runtime sites) is handled by the adapter's ON CONFLICT DO NOTHING translation; `INSERT OR REPLACE`
  and any site that needs the id of an ignored insert still need review.
- LIKE case-sensitivity (40), strict GROUP BY (44), TEXT-vs-INTEGER `tenant_id` comparisons (74) and `?`-placeholder edge
  cases inside f-strings/dynamic SQL need review on a real PostgreSQL.
- SQLite-file features that do not apply to Neon: `backup_db.py` / `local_backup.py` (use Neon point-in-time restore instead),
  the SQLite integrity check on stored backups, and the `executescript` seed path.
- Offline-sync, tenant-isolation, RBAC and load tests have never been run on PostgreSQL.

## Acceptance sequence (needs your Neon branch)
1. `python tools/run_postgres_migrations_live.py --confirm-scratch --mode each` on a throw-away Neon branch (direct host).
2. Start the app against that branch (`DATABASE_URL`, pooled host) and run `scripts/production_smoke.py` plus the scenario suites.
3. Fix whatever fails, in batches; then rehearse `tools/migrate_sqlite_to_postgres.py` (dry run, row counts, checksums).
4. Only then cut Render over.

## Addendum: live runner fix (baseline execution)
See `docs/postgres/NEON_TESTING.md` ("V150 fix"). The runner now executes whole multi-statement scripts safely on psycopg 3.3.x, keeps the
scratch schema isolated and verified, and proves `public` was untouched. **Not yet re-run against Neon** - that run needs your connection string.
Production provisioning remains blocked until the baseline, migration, rerun/idempotency, SQL-file and parity stages all pass live.
