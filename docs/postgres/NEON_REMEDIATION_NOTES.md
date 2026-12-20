# Neon live-run remediation (PostgreSQL 18.7, run `live_run_20261129_205853`)

First live run: 61/88 migrations applied, 27 failed, 293 parity errors. Root causes and fixes:

| Failure | Root cause | Fix |
|---|---|---|
| v100 `42601` | `CREATE TABLE security_events (` never closed (the final `)` closed `to_char(`) | closing `)` added |
| v101 | guard demanded `schools.id BIGINT`; the baseline (and ~30 other guards) use `INTEGER` | guard and `school_id` column are `INTEGER`; `schools.id` is **not** changed |
| v131-v165 validators | compared the full `table_constraints` / `pg_constraint` set; PostgreSQL also reports NOT NULL columns (CHECK rows; `contype 'n'` on PG 18) | shared `TABLE_CONSTRAINTS_SQL` / `contype <> 'n'` in `pg_migrations/postgres_migration_support.py` |
| v136 | unique constraint is named `uq_parent_accounts_school_username`, validator expected the auto name | expected name corrected |
| v142/143/147/148/150 | `app_reject_immutable_row()` was only created inside v100 | each migration creates it (idempotent `CREATE OR REPLACE`) before its triggers |
| v131/v143/v144 | indexes dropped trailing columns of the SQLite source index | DDL and validators match the source |
| v147/v149 | `score_audit.action/class_arm/roles_held/server_timestamp`, `result_publication.sheet_snapshot` missing | columns added |
| v152/153/154/162 | `TIMESTAMP` columns where the source (and app) use `TEXT` | `TEXT` |

Parity (about 226 base-table columns, 30+ indexes, one NOT NULL/DEFAULT missing from the baseline):
`postgres_schema_base.sql` is generated from `schema.sql` only. `tools/build_postgres_base_additions.py`
now generates `postgres_schema_base_additions.sql` from the effective-schema snapshot (additive, idempotent);
the live runner applies it right after the baseline. The baseline builder maps SQLite `REAL` to
`DOUBLE PRECISION` (PostgreSQL `REAL` is 4 bytes).

Parity-tool corrections (`tools/check_postgres_catalog_parity.py`): balanced-paren index parsing (greedy regex mis-read
partial/expression indexes); SQLite `*_old` foreign-key leftovers resolve to the live table; one-to-one FK primary keys
are not "ungenerated"; the ISO-UTC `strftime`/`to_char` default pair compares equal; trigger names match under the
`_pg` and `sync_timestamp` port conventions plus one reviewed alias (`trg_students_stamp_tenant`).

Reviewed, intentionally remaining warnings: three natural-key primary keys (`result_display_settings.school_id`,
`school_ai_settings.school_id`, `student_ai_consent.student_id`); `security_events.created_at` stores UTC ISO-8601 `Z`
(source: `CURRENT_TIMESTAMP`); PostgreSQL's extra tenant FK on `skill_traits.school_id`.

Offline gate (no database): `python tools/static_pg_parity.py`. It checks DDL text only and does **not** replace the live run.
