# Neon live-run remediation (v100-v189)

Status: fixes implemented and unit-tested offline. **The fresh-branch Neon run has NOT been executed from this
change set.** Run it before any production provisioning:

    python tools/static_schema_precheck.py                      # offline prediction, expects 0 errors
    python tools/run_postgres_migrations_live.py --confirm-scratch --mode each --drop-schema

| Item | Root cause | Fix |
|---|---|---|
| v100 | CREATE TABLE missing closing `)` | added |
| v101 | expected schools.id BIGINT; baseline (and ~35 migrations) use INTEGER | expects INTEGER, school_id INTEGER |
| constraint checks (27 files) | exact-match on constraints saw NOT NULL rows (information_schema CHECK rows; PG18 pg_constraint contype 'n') | `postgres_catalog_checks.TABLE_CONSTRAINTS_SQL` / `contype <> 'n'` |
| v136 | explicit UNIQUE constraint name is also the index name | expectation corrected |
| immutable-row function | only created in v100; lost when v100 rolled back | created (CREATE OR REPLACE) before triggers in v142/143/147/148/150 |
| v152/153/154/162 | TIMESTAMP columns where source/app use ISO TEXT | TEXT |
| v131/v143/v144 | indexes narrower than source | columns aligned with source |
| baseline | 226 columns and 30 indexes added by SQLite migrations absent in PG | new v188, v189 (additive) |
| parity tool | `*_old` FK rename artefact; FK-derived PKs flagged as lacking identity | expectations corrected |

Registry is now 90 migrations (100-189). Remaining WARNs are listed in the live report.
