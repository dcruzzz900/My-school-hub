# Performance, PDF worker and database notes

## Deploying on Render
- Keep ONE web service with its persistent disk. Do **not** create a separate Background Worker: it cannot read this disk.
- Start command (unchanged):
  `gunicorn app:app --workers 1 --threads 8 --timeout 120 --max-requests 2000 --max-requests-jitter 200 --bind 0.0.0.0:$PORT`
- `gunicorn.conf.py` is loaded automatically and logs `pdf job mode: thread` or `external` at start.
- No database migration and no new dependency.
- Deploy to staging first. Take a manual backup before the production deploy.

## PDF job modes (`PDF_JOB_MODE`)
| Value | What renders | Use when |
|---|---|---|
| unset | chosen by memory limit: `thread` below 900 MB, else `external` | normal |
| `thread` | daemon thread in the web worker | 512 MB instances |
| `external` | `pdf_worker.py`, started once by the Gunicorn master | 1 GB or more |

Run the worker by hand (only for debugging): `python pdf_worker.py`.

## Large classes
Class PDFs are rendered `PDF_BATCH_SIZE` (20) students at a time, identical images are stored once, and a retried job
continues from the last finished batch.

Measured in a test sandbox, 150 students with passport photos, external mode: about 620 MB peak for the worker tree (about 690 MB before the Node memory cap), 8.7 MB output, 110 seconds.
A 512 MB instance is not enough for a Chromium class PDF; use 2 GB or more.

## 512 MB instances
Set `PDF_CLASS_ENGINE=simple`. Class PDFs of `PDF_SIMPLE_MIN_STUDENTS` (20) or more are then drawn by ReportLab in the
selected design, without Chromium. `auto` (the default) does the same if the instance reports under 900 MB of memory;
`browser` turns it off.

## Other settings
`PDF_AUTO_BACKGROUND_MIN_STUDENTS` (15; 0 = never queue automatically), `PDF_JOB_MAX_RUNTIME_SECONDS` (900, external only),
`PDF_JOB_SHUTDOWN_GRACE_SECONDS` (20), `PDF_JOB_TTL_SECONDS` (86400), `PDF_JOB_MAX_ACTIVE_PER_SCHOOL` (3),
`PERF_LOG` (`all`, `slow`, `off`), `PERF_SLOW_MS` (1500), `PERF_SLOW_PDF_MS` (15000).
`PDF_JOB_WORKERS` is no longer used: one PDF renders at a time.

## After deploying
1. `/healthz` answers 200 and the start-up log shows the PDF mode.
2. Download a whole class (15+ students): a status page appears, then the PDF.
3. Result Display Settings: six small layout pictures; choosing one updates the live preview.
4. Over the next few days search the logs for `WORKER TIMEOUT`, `Out of memory` and `"slow": true`.

## Rollback
Redeploy the previous commit. No data or schema changed. Job files are in `<DATA_DIR>/pdf_jobs/`.
