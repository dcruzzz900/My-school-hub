#!/usr/bin/env python3
"""The dedicated PDF worker.  gunicorn.conf.py starts exactly one per Gunicorn master.

``python pdf_worker.py``          supervisor: a small process (standard library only) that watches the queue.
``python pdf_worker.py --drain``  renderer: started by the supervisor when there is work; loads the app, empties the
                                  queue, exits.  So Chromium and a second copy of the app use memory only while needed.

A renderer that hangs longer than PDF_JOB_MAX_RUNTIME_SECONDS (default 900) is stopped and its job marked failed.
On shutdown the renderer gets PDF_JOB_SHUTDOWN_GRACE_SECONDS (default 20) to finish; an unfinished job stays on disk
and is queued again at the next start.
"""
from __future__ import annotations

import logging
import os
import signal
import subprocess
import sys
import time

import pdf_jobs

HERE = os.path.dirname(os.path.abspath(__file__))
log = logging.getLogger("pdf_worker")
_stop = False


def _on_signal(_signum, _frame):
    global _stop
    _stop = True


def make_store(data_dir: str, env=os.environ) -> pdf_jobs.PdfJobStore:
    return pdf_jobs.PdfJobStore(
        os.path.join(data_dir, "pdf_jobs"),
        ttl_s=pdf_jobs._int_env(env, "PDF_JOB_TTL_SECONDS", 24 * 3600, 60, 7 * 24 * 3600),
        stale_s=pdf_jobs._int_env(env, "PDF_JOB_STALE_SECONDS", 20 * 60, 60, 24 * 3600),
        max_active_per_school=pdf_jobs._int_env(env, "PDF_JOB_MAX_ACTIVE_PER_SCHOOL", 3, 1, 20))


def heartbeat_path(store) -> str:
    return os.path.join(store.dir, ".supervisor")


def drain_child() -> None:
    # This second copy of the app must not start the web service's background services.
    os.environ.update(PDF_JOB_MODE="worker", BACKUP_SCHEDULER="0", DB_HEALTH_INTERVAL_HOURS="0")
    import app as application
    store, _consumer = application._pdf_job_runtime()
    pdf_jobs.drain(store, application.render_pdf_job, stopping=lambda: _stop)


def _kill(child) -> None:
    try:
        os.killpg(child.pid, signal.SIGKILL)                  # the renderer AND its Chromium processes
    except (OSError, AttributeError):
        child.kill()
    child.wait()


def supervise(store, *, poll_s: float = 1.0, command=None, max_runtime_s: int | None = None, grace_s: int | None = None) -> None:
    command = command or [sys.executable, os.path.join(HERE, "pdf_worker.py"), "--drain"]
    max_runtime_s = max_runtime_s or pdf_jobs._int_env(os.environ, "PDF_JOB_MAX_RUNTIME_SECONDS", 900, 60, 3600)
    grace_s = grace_s if grace_s is not None else pdf_jobs._int_env(os.environ, "PDF_JOB_SHUTDOWN_GRACE_SECONDS", 20, 0, 25)
    parent, child, failures, next_start = os.getppid(), None, 0, 0.0
    os.makedirs(store.dir, exist_ok=True)
    while not _stop and os.getppid() == parent:               # leave if the Gunicorn master disappears
        with open(heartbeat_path(store), "w") as fh:
            fh.write(str(os.getpid()))
        if child is None:
            if time.monotonic() >= next_start and store.has_work():
                child = subprocess.Popen(command, cwd=HERE, start_new_session=True)
        elif child.poll() is None:
            for job in store._all():
                if job["status"] == pdf_jobs.RUNNING and time.time() - (job.get("started_at") or time.time()) > max_runtime_s:
                    log.error("pdf job %s exceeded %s s; stopping the renderer", job["id"], max_runtime_s)
                    _kill(child)
                    store.update(job["id"], status=pdf_jobs.FAILED, error="The PDF took too long to prepare. Please try again.")
        else:
            if child.returncode == 0:
                failures, next_start = 0, 0.0
            else:
                failures += 1
                next_start = time.monotonic() + min(60, 2 ** failures)
                log.error("pdf renderer exited with code %s (%s in a row)", child.returncode, failures)
                if failures >= 3:
                    store.fail_queued("The PDF service could not start. Please try again later.")
            child = None
        time.sleep(poll_s)
    if child is not None and child.poll() is None:
        child.terminate()                                     # finish the current job, take no more
        try:
            child.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            _kill(child)


def main(argv) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s [%(name)s] %(message)s")
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)
    if "--drain" in argv:
        drain_child()
        return 0
    try:
        from db import INSTANCE_DIR
        supervise(make_store(INSTANCE_DIR))
    except Exception:
        log.exception("pdf worker supervisor stopped")
    return 0                       # Gunicorn's master reaps this process; some non-zero codes would halt the server


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
