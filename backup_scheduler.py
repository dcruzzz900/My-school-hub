"""Daily backup scheduler that runs exactly once, whatever Gunicorn does.

Three layers keep it to one:
 1. in this process, ``start_scheduler_once`` returns the existing scheduler instead of making another (and a forked child
    notices the pid changed and starts its own);
 2. across processes, the active scheduler holds an exclusive ``flock`` on ``.scheduler.lock`` for as long as it lives;
    any other process only keeps an idle standby thread that checks the lock every ``poll_s`` seconds;
 3. a backup itself needs the operation lock, so even a mistake could not make two overlap.

The standby thread matters because Gunicorn's ``--max-requests`` recycling starts the replacement worker BEFORE the old
one exits: the newcomer cannot get the lock yet, and takes it over as soon as the old worker is gone.

Schedule: one backup a day at BACKUP_DAILY_AT (UTC, default 02:00).  If the server was off or redeploying at that time, the
backup is taken as soon as the app is up again (after a short start-up grace period), so a restart can never skip a day.
A failed run is retried after 30 minutes, up to 4 times per day.
"""
from __future__ import annotations

import datetime as _dt
import os
import threading
from typing import Callable, Mapping

try:
    import fcntl
except ImportError:                                           # pragma: no cover
    fcntl = None

import backup_service as bs
from backup_service import LOGGER, redact

_TRUE = {"1", "true", "yes", "on"}


def scheduler_enabled(env: Mapping[str, str] | None = None) -> tuple[bool, str]:
    """(enabled, reason). On by default on Render (a real disk is required there); elsewhere only if BACKUP_SCHEDULER=1."""
    env = os.environ if env is None else env
    explicit = (env.get("BACKUP_SCHEDULER") or "").strip().lower()
    if explicit in _TRUE:
        return True, "BACKUP_SCHEDULER=1"
    if explicit:
        return False, "BACKUP_SCHEDULER is off"
    if (env.get("DATABASE_URL") or "").strip():
        return False, "PostgreSQL mode: SQLite backups do not apply"
    import persistent_storage
    if persistent_storage.persistence_required(env):
        return True, "running on a persistent-disk deployment"
    return False, "development mode (set BACKUP_SCHEDULER=1 to enable)"


def latest_slot(now: _dt.datetime, daily_at: tuple[int, int]) -> _dt.datetime:
    slot = now.replace(hour=daily_at[0], minute=daily_at[1], second=0, microsecond=0)
    return slot if slot <= now else slot - _dt.timedelta(days=1)


class BackupScheduler:
    def __init__(self, manager: bs.BackupManager, *, clock: Callable[[], _dt.datetime] = bs.utcnow, poll_s: float = 30.0,
                 startup_grace_s: float = 90.0, retry_after_s: float = 1800.0, max_attempts: int = 4):
        self.manager, self.clock = manager, clock
        self.poll_s, self.startup_grace_s, self.retry_after_s, self.max_attempts = poll_s, startup_grace_s, retry_after_s, max_attempts
        self.pid = os.getpid()
        self.started = clock()
        self._stop = threading.Event()
        self._fd: int | None = None
        self.thread = threading.Thread(target=self._loop, name="sh-backup-scheduler", daemon=True)
        self.lock_path = os.path.join(manager.cfg.backup_dir, ".scheduler.lock")

    # ---- single-instance lock
    @property
    def active(self) -> bool:
        return self._fd is not None or fcntl is None

    def _try_acquire(self) -> bool:
        if self._fd is not None or fcntl is None:
            return True
        os.makedirs(os.path.dirname(self.lock_path), exist_ok=True)
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode())
        self._fd = fd
        LOGGER.info("backup scheduler is now ACTIVE in pid %d", os.getpid())
        return True

    def _release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    # ---- schedule
    def _state(self) -> dict:
        return (self.manager.status.read().get("scheduler") or {})

    def last_success_at(self) -> _dt.datetime | None:
        last = self.manager.status.read().get("last_success") or {}
        if last.get("kind") == "pre-restore" or not last.get("finished_at"):
            return None
        try:
            return _dt.datetime.strptime(last["finished_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
        except ValueError:
            return None

    def due(self, now: _dt.datetime | None = None) -> bool:
        now = now or self.clock()
        if (now - self.started).total_seconds() < self.startup_grace_s:
            return False
        if not os.path.isfile(self.manager.cfg.db_path):
            return False
        slot = latest_slot(now, self.manager.cfg.daily_at)
        last_ok = self.last_success_at()
        if last_ok is not None and last_ok >= slot:
            return False
        att = self._state().get("attempts") or {}
        if att.get("slot") == bs.iso(slot):
            if att.get("count", 0) >= self.max_attempts:
                return False
            try:
                last = _dt.datetime.strptime(att["last_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)
                if (now - last).total_seconds() < self.retry_after_s:
                    return False
            except (KeyError, ValueError):
                pass
        return True

    def next_run_at(self, now: _dt.datetime | None = None) -> _dt.datetime:
        now = now or self.clock()
        slot = latest_slot(now, self.manager.cfg.daily_at)
        last_ok = self.last_success_at()
        if last_ok is None or last_ok < slot:
            return now                                          # overdue: runs on the next check
        return slot + _dt.timedelta(days=1)

    def run_due(self) -> dict | None:
        now = self.clock()
        slot = bs.iso(latest_slot(now, self.manager.cfg.daily_at))
        att = self._state().get("attempts") or {}
        count = att.get("count", 0) + 1 if att.get("slot") == slot else 1
        self._publish(attempts={"slot": slot, "count": count, "last_at": bs.iso(now)})
        LOGGER.info("scheduled backup starting (slot %s, attempt %d)", slot, count)
        result = self.manager.run_backup("daily", actor="scheduler")
        if not result.get("ok") and result.get("stage") != "busy":
            LOGGER.error("scheduled backup attempt %d failed at %s; will retry in %d min", count, result.get("stage"), self.retry_after_s // 60)
        return result

    def _publish(self, **extra) -> None:
        try:
            state = dict(self._state())
            state.update(state="active", pid=self.pid, last_check=bs.iso(self.clock()), daily_at="%02d:%02d UTC" % self.manager.cfg.daily_at,
                         next_run_at=bs.iso(self.next_run_at()), **extra)
            self.manager.status.update(scheduler=state)
        except Exception as exc:
            LOGGER.warning("could not publish scheduler state: %s", redact(exc))

    # ---- thread
    def start(self) -> "BackupScheduler":
        self.thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self._release()

    def is_alive(self) -> bool:
        return self.thread.is_alive() and not self._stop.is_set()

    def tick(self) -> str:
        """One pass of the loop (also used by tests). Returns 'standby', 'idle' or 'ran'."""
        if not self._try_acquire():
            return "standby"
        self._publish()
        if self.due():
            self.run_due()
            self._publish()
            return "ran"
        return "idle"

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:                             # the scheduler must never die from one bad pass
                LOGGER.error("scheduler pass failed: %s", redact(f"{type(exc).__name__}: {exc}"))
            self._stop.wait(self.poll_s)


_instance: BackupScheduler | None = None
_guard = threading.Lock()


def start_scheduler_once(manager: bs.BackupManager | None = None, **kwargs) -> BackupScheduler:
    """Start the scheduler for this process, once. Calling it again (or from many threads) returns the same instance."""
    global _instance
    with _guard:
        if _instance is not None and _instance.pid == os.getpid() and _instance.is_alive():
            return _instance
        _instance = BackupScheduler(manager or bs.get_manager(), **kwargs).start()
        return _instance


def stop_scheduler() -> None:                                      # tests / graceful shutdown
    global _instance
    with _guard:
        if _instance is not None:
            _instance.stop()
        _instance = None


def maybe_start(env: Mapping[str, str] | None = None) -> BackupScheduler | None:
    """What app.py calls at start-up. Never raises: a backup problem must not stop the school from working."""
    try:
        enabled, reason = scheduler_enabled(env)
        if not enabled:
            LOGGER.info("backup scheduler not started: %s", reason)
            return None
        manager = bs.get_manager(env)
        if not manager.cfg.remote_enabled:
            LOGGER.warning("R2 is not configured: backups will be kept on the server disk only (set BACKUP_R2_* to store them off-site)")
        return start_scheduler_once(manager)
    except Exception as exc:
        LOGGER.error("backup scheduler could not start: %s", redact(f"{type(exc).__name__}: {exc}"))
        return None


def _after_fork_in_child() -> None:                                # a forked child has none of the parent's threads
    global _instance
    _instance = None


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
