# SQLite hardening and background PDFs

Applies to SQLite mode only (no `DATABASE_URL`). PostgreSQL mode never imports `sqlite_ops.py`, and the verified
PostgreSQL migration set (88 migrations) is unchanged by any of this.

## 1. WAL mode and busy_timeout  (`sqlite_ops.configure_connection`, used by `db.get_db()`)

| Setting | Value | Why |
|---|---|---|
| `journal_mode` | **WAL** (now the default) | readers no longer block the writer and the writer no longer blocks readers |
| `busy_timeout` | **30 000 ms** (`SQLITE_BUSY_TIMEOUT_MS`, clamped 1-120 s) | a second writer waits instead of failing; well under Gunicorn's 120 s worker timeout |
| `synchronous` | NORMAL (only when WAL is active) | safe in WAL, far fewer fsyncs |
| `journal_size_limit` | 64 MiB | the `-wal` file is truncated back after a checkpoint instead of growing forever |
| `temp_store` / `cache_size` | memory / 8 MiB per connection | cheaper sorts and repeated lookups |
| `foreign_keys` | OFF (unchanged) | legacy rows are not FK-clean |

`SQLITE_WAL=0` forces WAL off, `SQLITE_WAL=1` forces it on. With neither set, WAL is **on everywhere except PythonAnywhere**
(detected from `PYTHONANYWHERE_DOMAIN`/`PYTHONANYWHERE_SITE`), whose network file system cannot provide WAL's shared memory.
Previously WAL was only on when `DATA_DIR` was set. WAL is stored in the database file, so turning the variable off later does
not convert an existing database back; use `sqlite3 school.db "PRAGMA journal_mode=DELETE"` with the app stopped if you must.
WAL adds `school.db-wal` and `school.db-shm` beside the database: **never copy `school.db` alone while the app is running** -
use the backup commands below.

## 2. Short transactions

The app opens a connection per request and commits explicitly. An audit of every function (a write followed by a slow call
before `commit`/`close`) found two places that held a write lock across an SMTP call - the billing e-mail job and platform
school activation - and both now commit first. Nothing else sends e-mail, renders a PDF, calls the AI provider or sleeps while
a write transaction is open. PDF routes already closed their connection before rendering; background PDFs keep that rule.

## 3. Database-lock retry  (`sqlite_ops.retry_on_lock`, `_database_busy` handler)

`busy_timeout` cannot help one case: a connection that read first and then tries to write after another writer committed gets
`SQLITE_BUSY` immediately. The write routes that are safe to repeat are therefore wrapped: they re-run on a fresh connection
up to 4 times with jittered back-off, never beyond 60 s in total, and only for "database is locked/busy" errors (any other
error is raised at once, untouched).

Wrapped: score entry (form and per-row API), class roll call, staff attendance (admin page, check-in, check-out), sync report.
Deliberately **not** wrapped: PDF/CSV downloads, uploads and anything that sends e-mail or touches files before writing.

If a lock outlives all that, the app answers **503 + `Retry-After: 3`** (JSON `{"busy": true}` for API/JSON callers, a short
message for browsers) instead of a 500. The offline sync client already treats 5xx as "retry later", so queued changes are kept
and replayed.

## 4. Indexes  (`db.SQLITE_PERFORMANCE_INDEXES`, `db.ensure_sqlite_performance_indexes`)

Found by running `EXPLAIN QUERY PLAN` over all ~1,180 queries in the code on a fresh database. Full scans of `terms` fell
from 12 queries to 1, `score_history` 4 to 0, `class_subjects` 2 to 0, `students` 2 to 0, `scores` 1 to 0, `classes` 1 to 0,
and the one on-the-fly temporary index disappeared.

| Index | Serves |
|---|---|
| `idx_terms_session_active (session_id, is_active)` | terms of a session, the active term |
| `idx_sessions_school_active (school_id, is_active)` | the school's active session |
| `idx_enrollments_session_class (session_id, class_id)` | class roster for a session |
| `idx_scores_term_subject (term_id, subject_id)` | score sheet / results per term and subject |
| `idx_score_history_student (student_id, term_id)` | score history, student deletion |
| `idx_class_subjects_subject (subject_id)`, `idx_class_subjects_teacher (teacher_id)` | subject's classes, a teacher's assignments |
| `idx_classes_form_teacher (form_teacher_id)` | a teacher's form class |
| `idx_result_publication_class_term (class_id, term_id)` | publication-lock checks |
| `idx_students_school_active_name (school_id, is_active, last_name)` | school-wide student lists |
| `idx_students_lower_username (lower(username))` | case-insensitive username checks |

Existing indexes already cover student/class lookups (`students(class_id, admission_no)`, `scores(student_id, subject_id,
term_id)`, `enrollments(student_id, session_id)`, attendance by class/term/date). The new ones are created at start-up inside
the existing cross-worker migration lock, with `IF NOT EXISTS`; when all exist the step only reads `sqlite_master`. They are
**not** a registered migration step, so PostgreSQL's migration inventory and snapshot are unaffected (PostgreSQL does not get
these indexes; add a PostgreSQL migration for them separately if you want parity there).

## 5. Safe backups  (`sqlite_ops.safe_backup`; used by `backup_db.py`, `local_backup.py`, the pre-migration snapshot)

```bash
python backup_db.py                       # verified copy in <data folder>/backups, newest 14 kept
python backup_db.py --keep 30 --dest /some/folder
python local_backup.py backup | list | restore <file>      # restore: stop the server first
```

* SQLite's online-backup API copies 256 pages at a time with short pauses, so the site keeps writing during a backup and the copy
  is a consistent snapshot (including data still in the `-wal` file).
* It is written to `<name>.partial`, checked with `PRAGMA integrity_check` (plus "has a schools table" for the scripts), fsynced
  and only then renamed into place. A crash or a failed check leaves **no file under the backup's name**; an existing backup is
  never overwritten; a missing source database is an error (not an empty "backup").
* Backups are single self-contained files (no `-wal` sidecar). Restore removes the live `-wal`/`-shm` before swapping the file
  and first saves the current database as `pre-restore-<time>.db`. Stale `.partial` files are cleaned, pruning only ever
  touches finished backups.
* Uploaded files (`materials/`, logos...) are separate: `local_backup.py` zips them; for a server, back up the data volume
  too. Keep copies **off** the machine (provider volume snapshots, `rclone`, etc.).

## 6. Background PDF generation  (`pdf_jobs.py`, routes in `app.py`)

Whole-class result PDFs and broadsheets can take a minute or more (each sheet is printed through headless Chromium). Two
buttons - **Prepare in background** on the class results page and on the broadsheet page - (or `?background=1` on
`/class/<id>/results_pdf` and `/broadsheet/<id>/pdf`) queue the job and open a status page that updates itself and downloads
the PDF when it is ready. The existing **Download** buttons are unchanged and still render synchronously. Single-student
PDFs stay synchronous (fast, and the user is waiting for exactly that file).

* The request checks access exactly as before, loads the data, **closes its database connection**, then queues the render.
  The render never holds a database transaction.
* Job state is one small JSON file (and the finished PDF) in `<data folder>/pdf_jobs/`, written atomically, so any Gunicorn
  worker can answer `/pdf-jobs/<id>`, `/pdf-jobs/<id>/status`, `/pdf-jobs/<id>/download`.
* A job belongs to one school **and** one user; anyone else (another school, another user, anonymous) gets 404/login. Ids are
  24 random characters; malformed ids never touch the file system; the status JSON never contains school/user ids or paths.
* Limits (environment variables): `PDF_JOB_WORKERS` 1 renders at a time per process (Chromium is memory-hungry),
  `PDF_JOB_MAX_ACTIVE_PER_SCHOOL` 3, `PDF_JOB_TTL_SECONDS` 24 h, `PDF_JOB_STALE_SECONDS` 20 min (a job whose process
  restarted is shown as failed instead of polling forever).
* A render error is shown to the user and does not stop the worker. If Chromium is unavailable the existing reportlab fallback
  is used, as before.
* Assumes the web workers share the data folder (true for one server/volume). With several separate replicas, use a shared
  volume or keep using the synchronous download.

## 7. Verify

```bash
python tests/sqlite_hardening_scenarios.py        # 66 end-to-end checks over real HTTP, fresh database
python -m pytest tests/test_sqlite_hardening.py tests/test_sqlite_hardening_behavior.py
sqlite3 instance/school.db "PRAGMA journal_mode; PRAGMA busy_timeout;"   # busy_timeout is per connection: shows 0 from the CLI
```
