# Automatic SQLite fallback

If `DATABASE_URL` is set but PostgreSQL cannot be used, the app now keeps running on its local SQLite database instead
of exiting. "Cannot be used" means: unreachable / timing out, schema not provisioned
(`app_schema_migrations` missing), or the psycopg driver not installed.

## What you see
* Log line: `PostgreSQL unavailable (<reason>). Running on the SQLite fallback database. Data saved now is NOT in PostgreSQL.`
* `GET /healthz` still returns 200 and adds `"database": "sqlite-fallback"`, `reason`, `since`, `writes_during_fallback`.
* `<DATA_DIR>/sqlite_fallback_state.json` (no credentials) records reason, start time and whether SQLite was written to.

## Read this before relying on it
The SQLite file is a **separate database**, not a copy of PostgreSQL.
* A brand-new fallback database is empty. With `SKIP_DEMO_SEED=1` nobody can log in until you create a Super Admin
  (`python create_super_admin.py`, run in the Render shell). Set up that account on the persistent disk once, ahead of time.
  If `DATA_DIR` has no persistent disk the SQLite file disappears on redeploy.
* Data saved during fallback is **not** in PostgreSQL, and nothing merges it back automatically.
* A request whose PostgreSQL connection breaks mid-request fails; the next request uses SQLite.
* State is per process (one Gunicorn worker in `render.yaml`).

## Returning to PostgreSQL
* Every start tries PostgreSQL first.
* While running in fallback, PostgreSQL is re-checked every `DB_FALLBACK_RECHECK_SECONDS` (default 60). The app switches
  back automatically **only if SQLite received no writes**. After the first write it stays on SQLite until a restart, so
  data entered during the outage does not silently vanish from view. If the state file says `"wrote": true`, decide
  deliberately which copy is authoritative before restarting.

## Settings
| Variable | Default | Meaning |
|---|---|---|
| `DB_FALLBACK_TO_SQLITE` | `1` | `0` = old fail-fast behaviour (exit with the "not provisioned" message) |
| `DB_FALLBACK_AUTO_RECOVER` | `1` | `0` = never switch back without a restart |
| `DB_FALLBACK_RECHECK_SECONDS` | `60` | 5-3600 |
| `DB_FALLBACK_PROBE_TIMEOUT` | `5` | connect timeout of one check, 1-60 s |

A malformed `DATABASE_URL` (not `postgresql://`) is still a hard error: that is a configuration mistake, not an outage.
The fallback also closes the half-open connection pool, which removes the `PythonFinalizationError` noise at shutdown.
