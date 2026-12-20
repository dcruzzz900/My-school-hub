# PostgreSQL parity warnings and application-integration report (v150d)

Basis: live Neon run PASS (PG 18.7, psycopg 3.3.9, 88/88 migrations, parity ERROR 0 / WARN 5 / INFO 11).
Evidence here is offline (static parity, fake-pool unit tests, SQLite scenario tests). No live PostgreSQL was
available when this report was written, so application workflows have NOT been executed against PostgreSQL.

## 1. The five WARN findings
| # | Object | SQLite | PostgreSQL | Verdict | Action |
|---|---|---|---|---|---|
| 1 | result_display_settings.school_id | INTEGER PRIMARY KEY (rowid alias) | plain INTEGER PK, no identity | Accepted | Key is the school id, 1:1 with schools; every insert (db.py) supplies it. No change. |
| 2 | school_ai_settings.school_id | same | same | Accepted | Insert in app.py / db.py supplies school_id. No change. |
| 3 | student_ai_consent.student_id | same | same | Accepted | Key is the student id; insert supplies it. No change. |
| 4 | security_events.created_at | DEFAULT CURRENT_TIMESTAMP -> `YYYY-MM-DD HH:MM:SS` | DEFAULT UTC `YYYY-MM-DDTHH:MM:SSZ` | Accepted difference, one migration caveat | New rows are consistent on PG. Rows copied from SQLite keep the space format; string-sorting a merged feed would order same-day items wrongly. Normalise on data copy (see section 6). Do not change the PG default. |
| 5 | skill_traits FK school_id -> schools.id | The effective SQLite table (rebuilt in db.py) has NO FK | FK present (from schema.sql) | Accepted, stricter | Verified both school-deletion paths (app.py) delete skill_traits before schools, so the FK cannot block them. Keep it; it strengthens tenant integrity. |

## 2. INFO findings
Static run lists 10 (the live run reports 11; the 11th is a live-catalog-only item and its text was not in the
material available for this report - take it from parity.md / the JSON written by the live run).
- schema_steps: deliberately not ported (Stage 117) - by design.
- 7 expression-index notes (custom_fields, result_custom_fields, school_custom_info, students email, users staff_id,
  lower(username), lower(email)): existence checked, expression text not compared - cosmetic, covered by uniqueness tests.
- trigger_names_ok: every source trigger has a PG counterpart (PG names carry `_pg`; sync defaults+touch are merged
  into one `*_sync_timestamp` trigger).
- trigger_counts 158 vs 162: net +4 on PG; bodies are not compared by the tool and the 4 were not attributed one by one.

## 3. Integration gaps found and fixed in this pass
| Gap | Effect on PG | Fix |
|---|---|---|
| `BEGIN IMMEDIATE` (17 call sites in app.py, v61/v62, profile_routes) | syntax error -> route failure | Adapter maps it to a transaction-scoped advisory lock (same single-writer guarantee SQLite gave); plain/DEFERRED BEGIN is a no-op |
| `close()` returned the connection through psycopg_pool's context, which COMMITS on clean exit | Early-return routes would persist uncommitted writes (SQLite discards them) | close() rolls back uncommitted work first (skipped when nothing is pending) |
| `SELECT last_insert_rowid()` (5 sites, timetable/schedule code in app.py) | function does not exist | Replaced with insert_execute(...).lastrowid (RETURNING id on PG) |
| `COLLATE NOCASE` (1 site, billing reminder query) | collation "nocase" does not exist | LOWER(a)=LOWER(b) |

## 4. Remaining gaps (not changed - need a live PostgreSQL to verify safely)
- 28 queries use GROUP BY; PostgreSQL rejects non-aggregated selected columns that SQLite tolerates. Needs a live run.
- 6 LIKE sites (v61 people search, profile custom fields, announcements): SQLite LIKE is case-insensitive, PG's is not.
  Move to ILIKE or LOWER() per site after testing.
- Boolean/integer and TEXT tenant_id vs INTEGER id comparisons (74 candidates in the audit) can raise type errors on PG.
- SQLite-only code remains in db.py migrations (intentionally skipped on PG), local_backup.py and backup_db.py
  (SQLite file backups). PG needs provider backups (Neon branches / pg_dump).
- Tenant isolation on PG is enforced by the stamp/immutability triggers plus per-query school_id filters; there is no
  row-level security. That matches SQLite behaviour; RLS would be an additive hardening.
- Offline sync: server-side sync_changes/sync_conflicts writes use insert_execute and are covered by the live probe
  (ON CONFLICT upsert). Browser IndexedDB and SQLite paths are untouched by this change.

## 5. Tests
- tests/postgres: 846 passed, 0 failed, 14 skipped (skips are fixture-based tests the offline runner cannot supply).
- New: tests/postgres/test_postgres_runtime_integration.py (15 tests: close/rollback, BEGIN translation, source guard).
- SQLite end-to-end scenarios v60-v79 and v149, online-first stability: all pass. Pre-existing and unrelated:
  test_rbac_system_fixes::test_production_navigation_is_merged_and_renamed fails identically on v150c.
- Not run: any workflow against live PostgreSQL (auth, students/staff, attendance, scores, results, publication,
  broadsheets, audit); pytest itself was unavailable offline, so a small compatible runner executed the suites.

## 6. Production requirements
1. Run the application smoke workflows on the Neon schema (not `public`) with DATABASE_URL set before any cut-over.
2. Resolve section-4 items (GROUP BY, LIKE, type comparisons) from that run.
3. Size PG_POOL_MAX_SIZE x worker count below the Neon connection limit (use the pooled endpoint; prepare_threshold=0 is already set).
4. Normalise SQLite timestamps (`created_at` etc.) to ISO-8601 when copying data; verify row counts per tenant.
5. Replace SQLite file backups with Neon branch/pg_dump backups; keep file storage (R2) settings unchanged.
6. Keep SQLite + IndexedDB offline mode as the field fallback; test sync replay against PG after cut-over.
