"""Persistent background queue for the large, slow PDFs (whole-class results, broadsheet).

Job state is one small JSON file per job under ``<data folder>/pdf_jobs/`` (on the persistent disk), so queued work
survives Gunicorn worker recycling, restarts and deploys.  Statuses: queued -> processing -> completed | failed.

Who renders
* On Gunicorn: ``pdf_worker.py``, ONE process started by the Gunicorn master (see gunicorn.conf.py).  The web workers
  only write jobs, so recycling a web worker never waits for, or interrupts, a PDF.
* Without Gunicorn (run_local.py, ``flask run``, tests): a daemon thread in the web process.  Daemon threads never hold
  up shutdown.  (A ThreadPoolExecutor does: Python joins its threads at exit, which is what Gunicorn was killing.)

Safety
* One consumer at a time (file lock).  A job found "processing" by a new lock holder was interrupted: it is queued again,
  at most ``max_attempts`` times.
* The same school + user + document that is already queued or processing is not queued twice.
* A job belongs to one school and one user.  Job ids are unguessable.  Job files are readable by the app user only.
* Single-host design, like the SQLite deployment it belongs to.
"""
from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import re
import secrets
import threading
import time
from typing import Any, Callable, Mapping

try:
    import fcntl
except ImportError:                                  # Windows local install: threads of one process only
    fcntl = None

log = logging.getLogger("pdf_jobs")

QUEUED, RUNNING, DONE, FAILED = "queued", "processing", "completed", "failed"
ACTIVE = (QUEUED, RUNNING)
_LEGACY = {"running": RUNNING, "done": DONE}         # names written by the previous version
_ID = re.compile(r"[A-Za-z0-9_-]{20,40}")
INTERRUPTED = "The PDF job was interrupted (the server restarted). Please start it again."


def _int_env(env: Mapping[str, str], name: str, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int((env.get(name) or "").strip())))
    except ValueError:
        return default


class TooManyJobs(RuntimeError):
    pass


class PdfJobStore:
    def __init__(self, directory: str, *, ttl_s: int = 24 * 3600, stale_s: int = 20 * 60, max_active_per_school: int = 3,
                 max_attempts: int = 3, clock: Callable[[], float] = time.time):
        self.dir, self.ttl_s, self.stale_s, self.max_active, self.clock = directory, ttl_s, stale_s, max_active_per_school, clock
        self.max_attempts = max_attempts
        self._lock = threading.RLock()

    # ---- paths and locks ---------------------------------------------------------------------------------------
    def _json(self, job_id: str) -> str:
        return os.path.join(self.dir, f"{job_id}.json")

    def pdf_path(self, job_id: str) -> str:
        return os.path.join(self.dir, f"{job_id}.pdf")

    @staticmethod
    def valid_id(job_id: Any) -> bool:
        return isinstance(job_id, str) and bool(_ID.fullmatch(job_id))

    def _open_lock(self, name: str) -> int:
        os.makedirs(self.dir, exist_ok=True)
        return os.open(os.path.join(self.dir, name), os.O_RDWR | os.O_CREAT, 0o600)

    @contextlib.contextmanager
    def _locked(self):
        """Serialises read-modify-write between the web process(es) and the PDF worker."""
        with self._lock:
            if fcntl is None:
                yield
                return
            fd = self._open_lock(".state.lock")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                os.close(fd)

    @contextlib.contextmanager
    def consumer_lock(self):
        """Yields True if this caller is now the only consumer of the queue, False if someone else is."""
        if fcntl is None:
            yield True
            return
        fd = self._open_lock(".consumer.lock")
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                yield False
                return
            yield True
        finally:
            os.close(fd)

    # ---- state -------------------------------------------------------------------------------------------------
    def _write(self, job: dict) -> None:
        os.makedirs(self.dir, exist_ok=True)
        tmp = self._json(job["id"]) + f".{os.getpid()}.{threading.get_ident()}.tmp"
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            json.dump(job, fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._json(job["id"]))

    def _load(self, job_id: str) -> dict | None:
        if not self.valid_id(job_id):
            return None
        try:
            with open(self._json(job_id), encoding="utf-8") as fh:
                job = json.load(fh)
        except (OSError, ValueError):
            return None
        job["status"] = _LEGACY.get(job.get("status"), job.get("status"))
        return job

    def _all(self) -> list[dict]:
        try:
            names = os.listdir(self.dir)
        except OSError:
            return []
        return [j for j in (self._load(n[:-5]) for n in names if n.endswith(".json")) if j]

    def read(self, job_id: str) -> dict | None:
        job = self._load(job_id)
        if job and job["status"] in ACTIVE and self.clock() - float(job.get("updated_at", 0)) > self.stale_s:
            job.update(status=FAILED, error=INTERRUPTED)      # nothing has touched it: no worker is running
        return job

    def _active(self, school_id: int) -> list[dict]:
        jobs = (self.read(j["id"]) for j in self._all())
        return [j for j in jobs if j and j.get("school_id") == school_id and j["status"] in ACTIVE]

    def active_count(self, school_id: int) -> int:
        return len(self._active(school_id))

    def _check_slot(self, school_id, user_id, kind, path) -> dict | None:
        active = self._active(school_id)
        if path:
            for job in active:
                if job.get("user_id") == user_id and job.get("kind") == kind and job.get("path") == path:
                    return job
        if len(active) >= self.max_active:
            raise TooManyJobs(f"{self.max_active} PDF jobs are already in progress for this school.")
        return None

    def create(self, *, kind: str, school_id: int, user_id: int, filename: str, path: str | None = None,
               session: dict | None = None) -> dict:
        with self._locked():
            self.cleanup()
            same = self._check_slot(school_id, user_id, kind, path)
            if same:
                return same                                                  # duplicate submission
            now = self.clock()
            job = {"id": secrets.token_urlsafe(18), "kind": kind, "school_id": school_id, "user_id": user_id,
                   "filename": filename, "path": path, "session": session, "status": QUEUED, "attempts": 0,
                   "created_at": now, "updated_at": now, "started_at": None, "error": None, "bytes": None}
            self._write(job)
            return job

    def update(self, job_id: str, **fields) -> dict:
        with self._locked():
            job = self._load(job_id) or {}
            job.update(fields, updated_at=self.clock())
            if job.get("status") in (DONE, FAILED):
                job["session"] = None                                        # keep the session copy no longer than needed
            self._write(job)
            return job

    def retry(self, job_id: str, *, session: dict) -> dict | None:
        """Queue a failed job again (with the caller's CURRENT session, so today's permissions apply).  None if not retryable."""
        with self._locked():
            job = self.read(job_id)
            if not job or job["status"] != FAILED or not job.get("path"):
                return None
            same = self._check_slot(job["school_id"], job["user_id"], job["kind"], job["path"])
            if same:
                return same
            job.update(status=QUEUED, attempts=0, error=None, session=session, started_at=None, progress=None, updated_at=self.clock())
            self._write(job)
            return job

    def owned_by(self, job_id: str, school_id: Any, user_id: Any) -> dict | None:
        job = self.read(job_id)
        if job and job.get("school_id") == school_id and job.get("user_id") == user_id:
            return job
        return None

    # ---- consumer side -----------------------------------------------------------------------------------------
    def has_work(self) -> bool:
        return any(j["status"] in ACTIVE for j in self._all())

    def claim_next(self) -> dict | None:
        with self._locked():
            waiting = sorted((j for j in self._all() if j["status"] == QUEUED), key=lambda j: j.get("created_at", 0))
            if not waiting:
                return None
            job = waiting[0]
            now = self.clock()
            job.update(status=RUNNING, attempts=job.get("attempts", 0) + 1, started_at=now, updated_at=now)
            self._write(job)
            return job

    def requeue_orphans(self) -> None:
        """Only for the holder of consumer_lock(): anything still "processing" lost its renderer."""
        with self._locked():
            for job in self._all():
                if job["status"] != RUNNING:
                    continue
                if job.get("path") and job.get("attempts", 0) < self.max_attempts:
                    job.update(status=QUEUED, started_at=None, updated_at=self.clock())
                else:
                    job.update(status=FAILED, error=INTERRUPTED, session=None, updated_at=self.clock())
                self._write(job)
                log.warning("pdf job %s (%s) was interrupted; now %s", job["id"], job.get("kind"), job["status"])

    def heartbeat(self) -> None:
        """Called by a live consumer: keeps the running job and those waiting behind it from being reported as dead."""
        with self._locked():
            for job in self._all():
                if job["status"] in ACTIVE:
                    job["updated_at"] = self.clock()
                    self._write(job)

    def fail_queued(self, error: str) -> None:
        for job in self._all():
            if job["status"] == QUEUED:
                self.update(job["id"], status=FAILED, error=error)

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


def run_job(store: PdfJobStore, job: dict, render: Callable[[dict], Any], *, beat_s: float = 10.0) -> str:
    """Render one claimed job and record the outcome.  Never raises."""
    job_id, started, stop = job["id"], time.perf_counter(), threading.Event()

    def beat():
        while not stop.wait(beat_s):
            try:
                store.heartbeat()
            except OSError:
                pass
    threading.Thread(target=beat, name="pdf-job-beat", daemon=True).start()
    status = FAILED
    try:
        data = render(job)
        data = data.getvalue() if isinstance(data, io.BytesIO) else bytes(data)
        if not data.startswith(b"%PDF"):
            raise RuntimeError("the renderer did not produce a PDF")
        final = store.pdf_path(job_id)
        tmp = final + ".tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, final)                                               # the file appears only when complete
        stop.set()
        store.update(job_id, status=DONE, bytes=len(data), error=None)
        status = DONE
    except Exception as exc:                                                 # one bad job must not stop the queue
        stop.set()
        log.error("pdf job %s failed: %s", job_id, type(exc).__name__)       # type only: messages can quote records
        with contextlib.suppress(OSError):
            os.remove(store.pdf_path(job_id) + ".tmp")
        try:
            store.update(job_id, status=FAILED, error=f"{type(exc).__name__}: {str(exc)[:300]}")
        except Exception:
            log.error("could not record the failure of pdf job %s", job_id)
    finally:
        stop.set()
        log.info(json.dumps({"event": "pdf_job", "job": job_id, "kind": job.get("kind"), "status": status,
                             "attempt": job.get("attempts"), "ms": round((time.perf_counter() - started) * 1000)}))
    return status


def drain(store: PdfJobStore, render: Callable[[dict], Any], *, stopping: Callable[[], bool] = lambda: False) -> int:
    """Work through the queue as its only consumer.  Returns the number of jobs processed."""
    count = 0
    while not stopping():
        with store.consumer_lock() as mine:
            if not mine:
                return count                                                 # the other consumer will see the new job
            store.requeue_orphans()
            while not stopping():
                job = store.claim_next()
                if not job:
                    break
                run_job(store, job, render)
                count += 1
        if not any(j["status"] == QUEUED for j in store._all()):             # nothing arrived while letting go
            return count
    return count


class LocalConsumer:
    """In-process consumer (no Gunicorn): a daemon thread that exists only while there is work."""

    def __init__(self, store: PdfJobStore, render: Callable[[dict], Any]):
        self.store, self.render = store, render
        self._lock, self._thread, self._again = threading.Lock(), None, False

    def kick(self) -> None:
        with self._lock:
            self._again = True
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="pdf-job", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        while True:
            with self._lock:
                if not self._again:
                    self._thread = None
                    return
                self._again = False
            try:
                drain(self.store, self.render)
            except Exception:
                log.exception("the PDF queue could not be processed")


def public_view(job: dict) -> dict:
    """What the browser may see (no school/user ids, session or server paths)."""
    view = {"id": job["id"], "status": job["status"], "filename": job["filename"], "kind": job["kind"],
            "bytes": job.get("bytes"), "error": job.get("error") if job["status"] == FAILED else None}
    if job.get("progress"):
        view["progress"] = job["progress"]
    return view
