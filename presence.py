"""Real-time online-user monitoring (V154).

* Storage: a tiny SQLite file (presence.db, or PRESENCE_DB_PATH) beside the main database. Heartbeats are frequent, disposable and need no backup, sync or
  tenant triggers, so they stay out of school.db / PostgreSQL (no new tables there, no write contention with school data). It works the
  same whichever database the app runs on; every Gunicorn worker on the host shares the file.
* One row per PERSON: primary key (actor_type, actor_id), so several tabs or devices of one account are counted once.
* "Online" = last heartbeat within the inactivity timeout (ONLINE_TIMEOUT_SECONDS, default 120, clamped 30..3600). Time is the server's.
* Tenant isolation: every read for a school takes the school id from the SERVER-SIDE session, never from the request.
"""
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path

from persistent_storage import database_file_problem
from sqlite_ops import is_lock_error, wal_wanted

log = logging.getLogger("presence")

TIMEOUT_DEFAULT, TIMEOUT_MIN, TIMEOUT_MAX = 120, 30, 3600
TOUCH_THROTTLE_S = 15
GROUPS = ("admin", "staff", "student", "parent", "platform")


def timeout_seconds(env=None):
    raw = (env if env is not None else os.environ).get("ONLINE_TIMEOUT_SECONDS", "")
    try:
        v = int(str(raw).strip())
    except ValueError:
        v = TIMEOUT_DEFAULT
    return max(TIMEOUT_MIN, min(TIMEOUT_MAX, v))


def heartbeat_interval(timeout=None):
    """How often the browser pings: a quarter of the timeout, 10..60 s, so one missed ping never shows someone offline."""
    t = timeout or timeout_seconds()
    return max(10, min(60, t // 4))


def group_for(role):
    return "admin" if role in ("admin", "sub_admin") else "staff"


class PresenceUnavailable(RuntimeError):
    """Presence storage cannot be used right now. Callers hide the online counter; nothing else is affected."""


_COLUMNS = {"actor_type", "actor_id", "school_id", "grp", "display", "last_seen"}


def _schema(c):
    c.execute("CREATE TABLE IF NOT EXISTS presence (actor_type TEXT NOT NULL, actor_id INTEGER NOT NULL, school_id INTEGER NOT NULL DEFAULT 0, "
              "grp TEXT NOT NULL, display TEXT, last_seen INTEGER NOT NULL, PRIMARY KEY (actor_type, actor_id))")
    c.execute("CREATE INDEX IF NOT EXISTS idx_presence_school_seen ON presence(school_id, last_seen)")
    c.execute("CREATE INDEX IF NOT EXISTS idx_presence_seen ON presence(last_seen)")
    c.commit()


class PresenceStore:
    """Its own SQLite file. An existing file is validated before SQLite may write to it, and is never deleted, truncated
    or replaced. Any failure disables presence for ``retry_after`` seconds, then it is checked again."""

    def __init__(self, path, protected=(), *, timeout=2.0, retry_after=60.0, make_dirs=True):
        self.path = os.path.abspath(path)
        self.protected = tuple(protected)          # files presence must never open (the school database)
        self.timeout, self.retry_after, self.make_dirs = timeout, retry_after, make_dirs
        self.reason = None
        self._ready = False
        self._down_until = 0.0
        self._lock = threading.Lock()
        self._last_touch = {}

    @property
    def available(self):
        return time.monotonic() >= self._down_until

    def _disable(self, reason):
        first = self.reason is None
        self.reason, self._ready = str(reason), False
        self._down_until = time.monotonic() + self.retry_after
        if first:                                  # one alert per outage, not one per request
            log.error("online-user presence disabled (%s): %s. The file was not modified. The rest of the app is unaffected; "
                      "run `python db_health.py` to diagnose.", self.path, self.reason)

    def _open(self, path, mode):
        c = sqlite3.connect(Path(path).as_uri() + "?mode=" + mode, uri=True, timeout=self.timeout)
        c.row_factory = sqlite3.Row
        return c

    def _create(self):
        """Build the database under a temporary name, then link it into place: no process ever sees a half-made file,
        and an existing file can never be overwritten."""
        tmp = f"{self.path}.new-{os.getpid()}-{threading.get_ident()}"
        try:
            c = self._open(tmp, "rwc")
            try:
                _schema(c)
            finally:
                c.close()
            try:
                os.link(tmp, self.path)
            except FileExistsError:
                pass                               # another worker created it first; it is validated below
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)

    def _prepare(self):
        for p in self.protected:
            if os.path.realpath(self.path) == os.path.realpath(p) or (os.path.exists(p) and os.path.exists(self.path) and os.path.samefile(p, self.path)):
                raise PresenceUnavailable("the presence path points at the school database")
        parent = os.path.dirname(self.path)
        if self.make_dirs:
            os.makedirs(parent, exist_ok=True)
        if not os.path.lexists(self.path):
            left = [e for e in ("-wal", "-journal") if os.path.exists(self.path + e)]
            if left and not os.path.lexists(self.path):
                raise PresenceUnavailable(f"the database is missing but its {', '.join(left)} file exists")
            self._create()
        if not os.path.isfile(self.path):
            raise PresenceUnavailable("the path is not a regular file")
        # Read the header BEFORE SQLite opens the file. Only done while this process has no connection to it, because
        # closing a plain file handle would drop SQLite's POSIX locks.
        problem = database_file_problem(self.path)
        if problem:
            raise PresenceUnavailable(f"not a usable SQLite database: {problem}")
        c = self._open(self.path, "rw")
        try:
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            if tables - {"presence"}:
                raise PresenceUnavailable("the file holds other tables, so it is not a presence database")
            if tables and not _COLUMNS <= {r[1] for r in c.execute("PRAGMA table_info(presence)")}:
                raise PresenceUnavailable("the presence table has an unexpected layout")
            if wal_wanted():
                c.execute("PRAGMA journal_mode=WAL")
            _schema(c)
        finally:
            c.close()

    def _run(self, work):
        if not self.available:
            raise PresenceUnavailable(self.reason)
        try:
            if not self._ready:
                with self._lock:
                    if not self.available:
                        raise PresenceUnavailable(self.reason)
                    if not self._ready:
                        self._prepare()
                        self._ready = True
            c = self._open(self.path, "rw")        # rw never creates: a vanished file must not come back half-made
            try:
                result = work(c)
                c.commit()
            finally:
                c.close()
        except PresenceUnavailable as exc:
            if self.available:
                self._disable(exc)
            raise
        except (sqlite3.Error, OSError) as exc:
            if not is_lock_error(exc):             # a lock is momentary: skip this call, stay enabled
                self._disable(f"{type(exc).__name__}: {exc}")
            raise PresenceUnavailable(str(exc)) from exc
        if self.reason:
            log.warning("online-user presence is available again")
            self.reason = None
        return result

    def touch(self, actor_type, actor_id, school_id, grp, display="", now=None, throttle=0):
        now = int(now if now is not None else time.time())
        key = (actor_type, int(actor_id))
        if throttle and now - self._last_touch.get(key, 0) < throttle:
            return False
        def work(c):
            c.execute("INSERT INTO presence(actor_type,actor_id,school_id,grp,display,last_seen) VALUES (?,?,?,?,?,?) "
                      "ON CONFLICT(actor_type,actor_id) DO UPDATE SET school_id=excluded.school_id, grp=excluded.grp, "
                      "display=excluded.display, last_seen=excluded.last_seen",
                      (actor_type, int(actor_id), int(school_id or 0), grp, (display or "")[:80], now))
            if now % 20 == 0:                      # opportunistic clean-up of rows idle for over a day
                c.execute("DELETE FROM presence WHERE last_seen < ?", (now - 86400,))

        self._run(work)
        self._last_touch[key] = now
        return True

    def remove(self, actor_type, actor_id):
        self._last_touch.pop((actor_type, int(actor_id)), None)
        self._run(lambda c: c.execute("DELETE FROM presence WHERE actor_type=? AND actor_id=?", (actor_type, int(actor_id))))

    def online(self, now=None, timeout=None, school_id=None):
        now = int(now if now is not None else time.time())
        cutoff = now - (timeout or timeout_seconds())
        sql, args = "SELECT * FROM presence WHERE last_seen >= ?", [cutoff]
        if school_id is not None:
            sql, args = sql + " AND school_id = ?", args + [int(school_id)]
        rows = self._run(lambda c: c.execute(sql, args).fetchall())
        return [dict(r) for r in rows]


def _empty():
    return {g: 0 for g in GROUPS}


GROUP_LABELS = {"admin": "Admin", "staff": "Staff", "student": "Student", "parent": "Parent", "platform": "Super Admin"}
GROUP_ORDER = {"platform": 0, "admin": 1, "staff": 2, "student": 3, "parent": 4}
PEOPLE_LIMIT = 300                      # the list is a glance, not a report: never ship thousands of rows to a phone


def _people(rows, school_names=None):
    """V155: the individual people behind the counter, sorted Admin -> Staff -> Student -> Parent, then by name. ``school_names``
    ({id: name}) is passed ONLY for the Super Admin's platform-wide list; a School Admin's list never carries other schools."""
    out = []
    for r in rows:
        item = {"name": r["display"] or GROUP_LABELS.get(r["grp"], "User"), "group": r["grp"], "label": GROUP_LABELS.get(r["grp"], "User")}
        if school_names is not None:
            item["school"] = "Platform" if r["grp"] == "platform" else school_names.get(int(r["school_id"]), "")
        out.append(item)
    out.sort(key=lambda u: (GROUP_ORDER.get(u["group"], 9), (u.get("school") or "").lower(), u["name"].lower()))
    return out[:PEOPLE_LIMIT]


def school_summary(store, school_id, now=None, timeout=None, names=True):
    """Online users of ONE school (staff names listed for the School Admin; students and parents are counted only)."""
    rows = store.online(now, timeout, school_id=school_id)
    counts = _empty()
    for r in rows:
        counts[r["grp"]] = counts.get(r["grp"], 0) + 1
    users = sorted(({"name": r["display"] or "Staff", "group": r["grp"]} for r in rows if r["grp"] in ("admin", "staff")),
                   key=lambda u: (u["group"], u["name"].lower())) if names else []
    return {"scope": "school", "school_id": int(school_id), "total": len(rows), "admins": counts["admin"], "staff": counts["staff"],
            "students": counts["student"], "parents": counts["parent"], "users": users,
            "people": _people(rows) if names else [],
            "timeout": timeout or timeout_seconds(), "as_of": int(now if now is not None else time.time())}


def platform_summary(store, schools, now=None, timeout=None):
    """Every school (zero-filled) plus platform admins. ``schools`` = [(id, name), ...] supplied by the caller."""
    rows = store.online(now, timeout)
    per = {int(sid): _empty() for sid, _ in schools}
    platform_admins = 0
    for r in rows:
        if r["grp"] == "platform":
            platform_admins += 1
        elif r["school_id"] in per:
            per[r["school_id"]][r["grp"]] += 1
    out = []
    for sid, name in schools:
        c = per[int(sid)]
        out.append({"id": int(sid), "name": name, "total": sum(c.values()), "admins": c["admin"], "staff": c["staff"],
                    "students": c["student"], "parents": c["parent"]})
    out.sort(key=lambda s: (-s["total"], (s["name"] or "").lower()))
    names = {int(sid): name for sid, name in schools}
    return {"scope": "platform", "total": sum(s["total"] for s in out) + platform_admins, "platform_admins": platform_admins,
            "schools": out, "people": _people([r for r in rows if r["grp"] == "platform" or r["school_id"] in per], names), "timeout": timeout or timeout_seconds(), "as_of": int(now if now is not None else time.time())}
