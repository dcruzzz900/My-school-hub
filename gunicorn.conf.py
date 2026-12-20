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
import traceback
from functools import partial

HIGH_FD = 700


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
