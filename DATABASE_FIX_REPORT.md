# Report: "sqlite3.DatabaseError: file is not a database" (presence service)

## Root cause
- **Affected file:** `$DATA_DIR/presence.sqlite`, on Render `/var/data/presence.sqlite` (assuming DATA_DIR=/var/data as in render.yaml).
  `presence_routes.py` built this path. It is not `school.db` and the two paths cannot collide.
- **Failure:** that file's contents are not a SQLite database. Reproduced with the original code: identical traceback at the CREATE TABLE.
  It surfaces there because `connect()` does not read the file and the preceding WAL pragma swallowed `DatabaseError`.
- **Code defects:** no validation before use, no way to disable the service, so every request retried and logged again;
  the connection also leaked on each failure.
- **Unknown:** *how* the file became invalid. No code found in the project writes to it except the presence store. This needs the production bytes.

## Data-integrity status
**Production data has not been inspected.** There was no access to Render, its disk or its logs. Nothing here shows `school.db`
is damaged, and nothing shows it is healthy. Check it with the steps below.

## Fix
- Presence now uses `/var/data/presence.db` (`PRESENCE_DB_PATH` to change it). The old file is left untouched as evidence.
- Existing files are validated before use; only a genuinely absent file is created (atomically). Invalid or empty files are never replaced.
- A failure disables the online counter for 60 s at a time and logs once. A lock only skips that call.
- Presence refuses to open the school database or any file holding other tables.
- `school.db` handling is unchanged: an invalid main database still stops startup (deliberate: fail closed).
- `db_health.py`: signature + integrity checks, storage, disk space, sizes, permissions, WAL size, newest backup checksum,
  PostgreSQL ping. Daily on Render (`DB_HEALTH_INTERVAL_HOURS`), on demand at `/platform/database-health` (Super Admin).
  Alerts are **log entries only** (no email or push). WAL is monitored by size, not forced to checkpoint.

## Deploy
1. Before deploying, in the Render Shell (read-only):
   `ls -ln /var/data; df -h /var/data; for f in /var/data/school.db /var/data/presence.sqlite; do echo $f; head -c 16 $f | od -c; done`
2. Take a backup from Super Admin > Backups and download it.
3. Deploy (render.yaml has `autoDeploy: false`). If the dashboard manages env vars, the default path already works.
4. In the Shell: `python db_health.py`. Expect main = ok. `legacy_presence` will describe the old bad file.

## Recovery
- Invalid `presence.db`: `python db_health.py --quarantine-presence --confirm` (moves it to `/var/data/forensics/`, deletes nothing).
- Invalid `school.db`: delete nothing, including -wal/-shm. Run `python diagnose_sqlite.py --preserve`, then restore a verified backup.

## Files changed
`presence.py`, `presence_routes.py`, `db_health.py` (new), `app.py` (registers health check), `render.yaml` (PRESENCE_DB_PATH),
`persistent_storage.py` (corrected script path in an error message), `tests/test_database_resilience.py` (new).
No schema, migration or tenant-isolation changes. No new dependencies or paid services.

## Test results (local sandbox, not Render)
New suite: 16/16 passed, three runs.

| # | Scenario | Result |
|---|---|---|
| 1 | Both healthy | pass |
| 2 | Presence unavailable | pass: dashboard, students, classes, fees load |
| 3 | Presence missing | pass: created |
| 4 | Presence invalid, incl. old bad `presence.sqlite` | pass: bytes unchanged |
| 5 | Main invalid | pass: refuses to start, bytes unchanged |
| 6 | Persistent disk unavailable | pass: refuses to start (simulated) |
| 7 | Temporary lock | pass |
| 8 | Restart | pass |
| 9 | Backup restore with broken presence | pass (local backup, not R2) |
| 10 | Initialisation after deployment | pass |

Existing tests, same before and after: presence, hardening and backup suites pass (63 backup tests, 66 hardening checks);
46 pytest-style tests passed through a small stand-in runner because pytest is not installed.
Two failures existed before this change and remain: `v155_permissions_admission_http.py` (IndexError in a permissions check) and
`test_persistent_storage.py::test_vanished_database_is_not_silently_recreated`.

Not tested: a real PostgreSQL server, browser offline storage (unchanged), browser tests, Render itself.
Score entry and results pages are not individually exercised by the new suite.

## Update from the production output (Dec 15)
- `school.db`: integrity ok (2 schools, 48 users, 1145 students, 3033 scores, 14 attendance records).
- Dec 10 copy in `forensics/manual`: first header byte was NUL, so `school.db` has been damaged once before. The Dec 11 `repair` copy passes integrity.
- Both bad presence files have a zeroed header.
- Production runs gunicorn 27.0.1. Hexdumps: the damaged runs all start at byte 0 (school.db 1 byte, presence 23 bytes on
  Dec 14, at least 60 on Dec 10).
- **Candidate cause, not proven:** gunicorn gthread writing its one-byte NUL wake-up to a descriptor number that now belongs
  to a database. A shutdown alone could produce only a few writes, so it does not explain the longer runs; the pipe's number
  being closed while the worker runs would. No code closing it was found in the app (libraries not audited).
- `gunicorn.conf.py` moves the pipe to a high descriptor, checks it before each write and logs `PIPE GUARD` if it changed.
  Tested with a stand-in queue only, not real gunicorn.
