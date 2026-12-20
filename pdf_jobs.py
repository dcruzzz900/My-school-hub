"""Background PDF generation for the large, slow documents (whole-class result PDF, broadsheet).

Why: rendering a class of result sheets prints every sheet through headless Chromium; for a big class that can take
a minute or more.  Done inside the request it ties up a web worker thread, can hit the browser/proxy timeout and
makes the download look hung.  Here the request only validates access, snapshots the data and enqueues; a small
worker pool renders it; the browser polls a status page and downloads when it is ready.

Design
* The synchronous download routes are unchanged.  Background mode is opt-in per request (``?background=1``).
* Job state lives in small JSON files (and the finished PDF) under ``<data folder>/pdf_jobs/``, written atomically.
  Any Gunicorn worker can therefore answer status/download requests, whichever worker is rendering.
* The render function receives NO database connection: the request loads everything first and closes its connection,
  so a long render never holds a database transaction (short-transactions rule).
* A job belongs to one school and one user; status/download are refused to anyone else.  Job ids are unguessable.
* Bounded: at most ``PDF_JOB_WORKERS`` (default 1) renders at once, at most ``PDF_JOB_MAX_ACTIVE_PER_SCHOOL`` (default 3)
  queued/running jobs per school; finished files expire after ``PDF_JOB_TTL_SECONDS`` (default 24 h).
* A queued/running job nobody has touched for ``PDF_JOB_STALE_SECONDS`` (default 20 min, e.g. the process was
  restarted mid-render) is reported as failed so the user is never left polling forever.
* Single-host design: it assumes the web workers share the data folder, as the SQLite deployment already does.
"""
from __future__ import annotations

import io
import json
import logging
import os
import re
import secrets
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Mapping

log = logging.getLogger("pdf_jobs")

QUEUED, RUNNING, DONE, FAILED = "queued", "running", "done", "failed"
ACTIVE = (QUEUED, RUNNING)
_ID = re.compile(r"[A-Za-z0-9_-]{20,40}")


def _int_env(env: Mapping[str, str], name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int((env.get(name) or "").strip())))
    except ValueError:
        return default


class PdfJobStore:
    def __init__(self, directory: str, *, ttl_s: int = 24 * 3600, stale_s: int = 20 * 60, max_active_per_school: int = 3,
                 clock: Callable[[], float] = time.time):
        self.dir, self.ttl_s, self.stale_s, self.max_active, self.clock = directory, ttl_s, stale_s, max_active_per_school, clock
        self._lock = threading.Lock()

    # ---- paths -------------------------------------------------------------------------------------------------
    def _json(self, job_id: str) -> str:
        return os.path.join(self.dir, f"{job_id}.json")

    def pdf_path(self, job_id: str) -> str:
        return os.path.join(self.dir, f"{job_id}.pdf")

    @staticmethod
    def valid_id(job_id: Any) -> bool:
        return isinstance(job_id, str) and bool(_ID.fullmatch(job_id))

    # ---- state -------------------------------------------------------------------------------------------------
    def _write(self, job: dict) -> None:
        os.makedirs(self.dir, exist_ok=True)
        tmp = self._json(job["id"]) + f".{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(job, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._json(job["id"]))

    def read(self, job_id: str) -> dict | None:
        if not self.valid_id(job_id):
            return None
        try:
            with open(self._json(job_id), encoding="utf-8") as fh:
                job = json.load(fh)
        except (OSError, ValueError):
            return None
        if job.get("status") in ACTIVE and self.clock() - float(job.get("updated_at", 0)) > self.stale_s:
            job.update(status=FAILED, error="The PDF job was interrupted (the server restarted). Please start it again.")
        return job

    def active_count(self, school_id: int) -> int:
        n = 0
        try:
            names = os.listdir(self.dir)
        except OSError:
            return 0
        for name in names:
            if name.endswith(".json"):
                job = self.read(name[:-5])
                if job and job.get("school_id") == school_id and job.get("status") in ACTIVE:
                    n += 1
        return n

    def create(self, *, kind: str, school_id: int, user_id: int, filename: str) -> dict:
        with self._lock:
            self.cleanup()
            if self.active_count(school_id) >= self.max_active:
                raise TooManyJobs(f"{self.max_active} PDF jobs are already in progress for this school.")
            now = self.clock()
            job = {"id": secrets.token_urlsafe(18), "kind": kind, "school_id": school_id, "user_id": user_id,
                   "filename": filename, "status": QUEUED, "created_at": now, "updated_at": now, "error": None, "bytes": None}
            self._write(job)
            return job

    def update(self, job_id: str, **fields) -> dict:
        job = self.read(job_id) or {}
        job.update(fields, updated_at=self.clock())
        self._write(job)
        return job

    def owned_by(self, job_id: str, school_id: Any, user_id: Any) -> dict | None:
        job = self.read(job_id)
        if job and job.get("school_id") == school_id and job.get("user_id") == user_id:
            return job
        return None

    def cleanup(self) -> list[str]:
        removed, now = [], self.clock()
        try:
            names = os.listdir(self.dir)
        except OSError:
            return removed
        for name in names:
            path = os.path.join(self.dir, name)
            try:
                if name.endswith((".json", ".pdf", ".tmp")) and now - os.path.getmtime(path) > self.ttl_s:
                    os.remove(path)
                    removed.append(name)
            except OSError:
                pass
        return removed


class TooManyJobs(RuntimeError):
    pass


class PdfJobRunner:
    """Runs ``render`` for a job on a small thread pool and records the outcome in the store."""

    def __init__(self, store: PdfJobStore, *, workers: int = 1, inline: bool = False):
        self.store, self.inline = store, inline
        self._pool = None if inline else ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="pdf-job")

    def submit(self, job: dict, render: Callable[[], Any], *, context: Callable[[Callable[[], Any]], Any] | None = None) -> None:
        """``render()`` returns bytes or a BytesIO.  ``context`` wraps it (the app uses it to push a Flask context)."""
        task = lambda: self._run(job["id"], render, context)           # noqa: E731
        if self.inline:
            task()
        else:
            self._pool.submit(task)

    def _run(self, job_id: str, render: Callable[[], Any], context) -> None:
        try:
            self.store.update(job_id, status=RUNNING)
            data = context(render) if context else render()
            data = data.getvalue() if isinstance(data, io.BytesIO) else bytes(data)
            if not data.startswith(b"%PDF"):
                raise RuntimeError("the renderer did not produce a PDF")
            os.makedirs(self.store.dir, exist_ok=True)
            final = self.store.pdf_path(job_id)
            tmp = final + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, final)                                     # the file appears only when complete
            self.store.update(job_id, status=DONE, bytes=len(data), error=None)
        except Exception as exc:                                       # never let a render error kill the worker thread
            log.exception("PDF job %s failed", job_id)
            try:
                self.store.update(job_id, status=FAILED, error=f"{type(exc).__name__}: {str(exc)[:300]}")
            except Exception:
                log.exception("could not record failure of PDF job %s", job_id)


def public_view(job: dict) -> dict:
    """What the browser may see (no school/user ids, no server paths)."""
    return {"id": job["id"], "status": job["status"], "filename": job["filename"], "kind": job["kind"],
            "bytes": job.get("bytes"), "error": job.get("error") if job["status"] == FAILED else None}
