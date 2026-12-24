"""Loaded automatically by gunicorn from the working directory.

The gthread worker wakes its main loop by writing one NUL byte to a pipe, remembering only the pipe's file-descriptor
number. If that number ever comes to mean another file (the pipe closed at shutdown, or by other code), each write goes
into that file, which can destroy a SQLite header. This guard:
  1. moves the pipe to a high descriptor number that ordinary files do not reuse;
  2. before every write, checks the number still refers to the same pipe, and if not, skips the write and logs why;
  3. leaves the pipe open until the process exits.
No effect on gunicorn versions without this pipe.
"""
import os
import subprocess
import sys
import traceback
from functools import partial

HIGH_FD = 700

# ---------------------------------------------------------------------------------------------- dedicated PDF worker
# PDF_JOB_MODE=external: one worker process per Gunicorn MASTER (never one per web worker), inside the same service so it
#                        shares the persistent disk; web workers only queue jobs.
# PDF_JOB_MODE=thread:   the same persistent queue, rendered by a daemon thread in the web worker.
# Unset: chosen by the instance's memory. A separate renderer loads a second copy of the app (about 95 MB more at peak),
# which can push a 512 MB instance out of memory while Chromium is running.
EXTERNAL_MIN_BYTES = 900 * 1024 * 1024


def default_pdf_mode(paths=("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")):
    for path in paths:
        try:
            with open(path) as fh:
                raw = fh.read().strip()
        except OSError:
            continue
        if raw.isdigit():
            return "external" if int(raw) >= EXTERNAL_MIN_BYTES else "thread"
        break                                       # "max": no limit
    return "external"


os.environ.setdefault("PDF_JOB_MODE", default_pdf_mode())


def when_ready(server):
    server.pdf_worker = None
    server.log.info("pdf job mode: %s", os.environ.get("PDF_JOB_MODE"))
    if os.environ.get("PDF_JOB_MODE") != "external":
        return
    here = os.path.dirname(os.path.abspath(__file__))
    server.pdf_worker = subprocess.Popen([sys.executable, os.path.join(here, "pdf_worker.py")], cwd=here)
    server.log.info("pdf worker started (pid %s)", server.pdf_worker.pid)


def on_exit(server):
    proc = getattr(server, "pdf_worker", None)
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=28)
    except subprocess.TimeoutExpired:
        proc.kill()


def post_worker_init(worker):
    queue = getattr(worker, "method_queue", None)
    fd = getattr(queue, "_write_fd", None)
    if fd is None:
        worker.log.warning("pipe guard not installed: this gunicorn worker has no wake-up pipe")
        return
    try:
        import fcntl
        high = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, HIGH_FD)
        os.close(fd)
        queue._write_fd = fd = high
    except (ImportError, AttributeError, OSError):
        pass                                    # low descriptor limit: the check below still applies
    info = os.fstat(fd)
    identity = (info.st_dev, info.st_ino)
    original, reported = queue.defer, []

    def defer(callback, *args):
        try:
            now = os.fstat(fd)
            same = (now.st_dev, now.st_ino) == identity
        except OSError:
            same = False
        if same:
            return original(callback, *args)
        queue._queue.put(partial(callback, *args))
        if not reported:
            reported.append(True)
            try:
                target = os.readlink(f"/proc/self/fd/{fd}")
            except OSError:
                target = "closed"
            worker.log.critical("PIPE GUARD: wake-up descriptor %s is no longer the pipe (now: %s); write blocked\n%s",
                                fd, target, "".join(traceback.format_stack()))

    queue.defer = defer
    queue.close = lambda: None
    worker.log.info("pipe guard installed on descriptor %s", fd)
