"""Automated, verified SQLite backups with off-site copies on Cloudflare R2.

What it does
------------
* ``BackupManager.run_backup()`` takes a consistent snapshot of the LIVE database with SQLite's online-backup API
  (WAL content included, writers are never blocked), verifies it, uploads it to R2 and confirms the upload.
* Every backup is verified three ways before it counts: ``PRAGMA integrity_check``, file-size validation, and a
  SHA-256 checksum that travels with the file (manifest + R2 object metadata); the upload is confirmed with a HEAD
  request (size + checksum), optionally by re-downloading it.
* Retention: the newest backup of each of the last 30 days + the first backup of each of the last 12 months.
* Nothing here ever deletes or overwrites the live database.  Restoration lives in ``backup_restore.py``.

Layout on the persistent disk (separate from the older ``backups/school-*.db`` files, which are left alone):

    <DATA_DIR>/backups/sqlite/school_backup_YYYY-MM-DD_HH-MM-SS.sqlite        verified snapshot
    <DATA_DIR>/backups/sqlite/school_backup_YYYY-MM-DD_HH-MM-SS.sqlite.json   manifest (size, sha256, upload facts)
    <DATA_DIR>/backups/sqlite/status.json, runs.jsonl                          what the dashboard shows

Credentials come only from environment variables and are scrubbed from every log line and error message.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

try:                                    # POSIX only; on Windows the in-process lock still applies
    import fcntl
except ImportError:                     # pragma: no cover
    fcntl = None

import sqlite_ops

LOGGER = logging.getLogger("school.backup")

BACKUP_PREFIX = "school_backup_"
PRERESTORE_PREFIX = "school_prerestore_"
SUFFIX = ".sqlite"
NAME_RE = re.compile(r"^(school_backup|school_prerestore)_(\d{4})-(\d{2})-(\d{2})_(\d{2})-(\d{2})-(\d{2})\.sqlite$")
CORE_TABLES = ("schools", "users", "students")
MIN_BACKUP_BYTES = 8192
MB = 1024 * 1024
_TRUE = {"1", "true", "yes", "on"}


# ------------------------------------------------------------------------------------------------ errors
class BackupError(Exception):
    """A backup/restore step failed. ``stage`` says which one; the message is already free of secrets."""

    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage
        self.message = message


class BackupBusy(BackupError):
    def __init__(self, message="Another backup or restore is already running."):
        super().__init__("busy", message)


class BackupVerificationError(BackupError):
    def __init__(self, problems: list[str]):
        super().__init__("verify", "; ".join(problems))
        self.problems = problems


# ------------------------------------------------------------------------------------------------ secrets / logging
_SECRETS: set[str] = set()
_PATTERNS = [
    re.compile(r"(?i)(secret[_-]?(access[_-]?)?key|access[_-]?key[_-]?id|x-amz-signature|x-amz-credential|signature|token|password)(\s*[=:]\s*)\S+"),
    re.compile(r"https?://[A-Za-z0-9._-]+\.r2\.cloudflarestorage\.com\S*"),
]


def register_secrets(*values: str | None) -> None:
    for v in values:
        if v and len(v) >= 4:
            _SECRETS.add(v)


def redact(text: Any) -> str:
    """Remove every configured credential (and credential-looking text) from ``text``."""
    out = str(text)
    for secret in sorted(_SECRETS, key=len, reverse=True):
        out = out.replace(secret, "[redacted]")
    out = _PATTERNS[0].sub(lambda m: f"{m.group(1)}{m.group(3)}[redacted]", out)
    out = _PATTERNS[1].sub("[r2-endpoint]", out)
    return out


class _RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact(record.getMessage())
            record.args = ()
        except Exception:
            pass
        return True


_logging_ready = False


def configure_logging() -> None:
    """Render shows stdout/stderr, and gunicorn does not configure the root logger, so give our logger a handler."""
    global _logging_ready
    if _logging_ready:
        return
    _logging_ready = True
    LOGGER.setLevel(logging.INFO)
    LOGGER.addFilter(_RedactingFilter())
    if not LOGGER.handlers and not logging.getLogger().handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [backup] %(message)s"))
        LOGGER.addHandler(h)


# ------------------------------------------------------------------------------------------------ configuration
def _truthy(v) -> bool:
    return str(v or "").strip().lower() in _TRUE


def _int(env, key, default, lo=0):
    try:
        return max(lo, int(str(env.get(key, "")).strip()))
    except (TypeError, ValueError):
        return default


@dataclass
class R2Settings:
    endpoint_url: str
    bucket: str
    prefix: str = "db-backups/"
    access_key_id: str = field(default="", repr=False)
    secret_access_key: str = field(default="", repr=False)

    def __repr__(self) -> str:                                   # never print credentials
        return f"R2Settings(bucket={self.bucket!r}, prefix={self.prefix!r})"


@dataclass
class BackupConfig:
    db_path: str
    backup_dir: str
    r2: R2Settings | None = None
    daily_keep: int = 30
    monthly_keep: int = 12
    local_keep: int = 7
    prerestore_keep: int = 5
    min_free_bytes: int = 200 * MB
    min_backup_bytes: int = MIN_BACKUP_BYTES
    verify_download: bool = False
    required_tables: tuple = CORE_TABLES
    daily_at: tuple = (2, 0)                                       # UTC
    max_deletes_per_run: int = 10

    @property
    def remote_enabled(self) -> bool:
        return self.r2 is not None

    @classmethod
    def from_env(cls, db_path: str, instance_dir: str, env: Mapping[str, str] | None = None) -> "BackupConfig":
        env = os.environ if env is None else env

        def pick(*keys):
            for k in keys:
                v = (env.get(k) or "").strip()
                if v:
                    return v
            return ""
        account = pick("BACKUP_R2_ACCOUNT_ID", "R2_ACCOUNT_ID")
        endpoint = pick("BACKUP_R2_ENDPOINT_URL", "R2_ENDPOINT_URL") or (f"https://{account}.r2.cloudflarestorage.com" if account else "")
        key_id = pick("BACKUP_R2_ACCESS_KEY_ID", "R2_ACCESS_KEY_ID")
        secret = pick("BACKUP_R2_SECRET_ACCESS_KEY", "R2_SECRET_ACCESS_KEY")
        bucket = pick("BACKUP_R2_BUCKET", "R2_BUCKET")
        prefix = (env.get("BACKUP_R2_PREFIX") or "db-backups/").strip()
        register_secrets(key_id, secret)
        r2 = None
        if endpoint and key_id and secret and bucket:
            prefix = prefix.lstrip("/")
            if ".." in prefix or not re.fullmatch(r"[A-Za-z0-9._/-]*", prefix):
                raise BackupError("config", "BACKUP_R2_PREFIX may only contain letters, digits, . _ - and /")
            if prefix and not prefix.endswith("/"):
                prefix += "/"
            r2 = R2Settings(endpoint, bucket, prefix, key_id, secret)
        hh, _, mm = (env.get("BACKUP_DAILY_AT") or "02:00").partition(":")
        try:
            daily_at = (min(23, max(0, int(hh))), min(59, max(0, int(mm or 0))))
        except ValueError:
            daily_at = (2, 0)
        return cls(
            db_path=db_path,
            backup_dir=os.path.join(instance_dir, "backups", "sqlite"),
            r2=r2,
            daily_keep=_int(env, "BACKUP_DAILY_KEEP", 30, 1),
            monthly_keep=_int(env, "BACKUP_MONTHLY_KEEP", 12, 0),
            local_keep=_int(env, "BACKUP_LOCAL_KEEP", 7, 1),
            min_free_bytes=_int(env, "BACKUP_MIN_FREE_MB", 200, 0) * MB,
            verify_download=_truthy(env.get("BACKUP_VERIFY_DOWNLOAD")),
            daily_at=daily_at,
        )


# ------------------------------------------------------------------------------------------------ small helpers
def utcnow() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def iso(dt: _dt.datetime) -> str:
    return dt.astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_name(name: str) -> _dt.datetime | None:
    m = NAME_RE.match(name or "")
    if not m:
        return None
    y, mo, d, h, mi, s = (int(x) for x in m.groups()[1:])
    try:
        return _dt.datetime(y, mo, d, h, mi, s, tzinfo=_dt.timezone.utc)
    except ValueError:
        return None


def kind_of_name(name: str) -> str:
    return "pre-restore" if name.startswith(PRERESTORE_PREFIX) else "backup"


def make_name(when: _dt.datetime, prefix: str = BACKUP_PREFIX) -> str:
    return f"{prefix}{when.astimezone(_dt.timezone.utc):%Y-%m-%d_%H-%M-%S}{SUFFIX}"


def sha256_file(path: str, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def atomic_write_json(path: str, data: Any) -> None:
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def read_json(path: str, default=None):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


# ------------------------------------------------------------------------------------------------ verification
def inspect_backup(path: str, *, required_tables: Iterable[str] = CORE_TABLES, min_bytes: int = MIN_BACKUP_BYTES,
                   expected_size: int | None = None, expected_sha256: str | None = None) -> dict:
    """Open ``path`` read-only and run every check. Returns a report; ``report['problems']`` lists what is wrong."""
    problems: list[str] = []
    report: dict[str, Any] = {"path": path, "problems": problems}
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        problems.append(f"cannot read the file ({exc.strerror or exc})")
        return report
    report["size_bytes"] = size
    if size < min_bytes:
        problems.append(f"file is too small to be a database ({size} bytes)")
    if expected_size is not None and size != expected_size:
        problems.append(f"file size {size} does not match the recorded size {expected_size}")
    with open(path, "rb") as fh:
        if fh.read(16) != b"SQLite format 3\x00":
            problems.append("not a SQLite database file")
            return report
    report["sha256"] = sha256_file(path)
    if expected_sha256 and report["sha256"] != expected_sha256:
        problems.append("SHA-256 checksum does not match the recorded checksum")
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error as exc:
        problems.append(f"cannot open as a database ({exc})")
        return report
    try:
        try:
            verdict = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        except sqlite3.Error as exc:
            verdict = f"integrity_check could not run ({exc})"
        report["integrity"] = verdict
        if verdict != "ok":
            problems.append(f"integrity_check: {verdict[:200]}")
            return report
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        report.update(page_size=page_size, page_count=page_count)
        if page_size * page_count != size:
            problems.append(f"file size {size} does not match its {page_count} pages of {page_size} bytes")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        report["table_count"] = len([t for t in tables if not t.startswith("sqlite_")])
        missing = [t for t in required_tables if t not in tables]
        if missing:
            problems.append("missing required tables: " + ", ".join(missing))
        report["journal_mode"] = conn.execute("PRAGMA journal_mode").fetchone()[0]
        if "schema_version" in tables:
            row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
            report["schema_version"] = row[0] if row else None
        if "schema_steps" in tables:
            report["schema_steps"] = sorted(r[0] for r in conn.execute("SELECT name FROM schema_steps"))
        counts = {}
        for t in ("schools", "users", "students"):
            if t in tables:
                counts[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
        report["counts"] = counts
    except sqlite3.Error as exc:
        problems.append(f"database could not be read ({exc})")
    finally:
        conn.close()
    return report


# ------------------------------------------------------------------------------------------------ locks and status
class OperationLock:
    """One backup/restore at a time: a thread lock plus a file lock so a second process cannot overlap either."""

    _thread_lock = threading.Lock()

    def __init__(self, backup_dir: str):
        self.path = os.path.join(backup_dir, ".operation.lock")
        self._fd = None

    def __enter__(self):
        if not self._thread_lock.acquire(blocking=False):
            raise BackupBusy()
        try:
            if fcntl is not None:
                os.makedirs(os.path.dirname(self.path), exist_ok=True)
                self._fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    os.close(self._fd)
                    self._fd = None
                    raise BackupBusy()
        except BaseException:
            self._thread_lock.release()
            raise
        return self

    def __exit__(self, *exc):
        try:
            if self._fd is not None:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                finally:
                    os.close(self._fd)
                    self._fd = None
        finally:
            self._thread_lock.release()
        return False


def operation_running(backup_dir: str) -> bool:
    """True only if a backup/restore really holds the operation lock right now (in this or another process).
    status.json can be stale after a crash and container PIDs repeat, so the lock is the source of truth."""
    if not OperationLock._thread_lock.acquire(blocking=False):
        return True
    try:
        if fcntl is None:
            return False
        path = os.path.join(backup_dir, ".operation.lock")
        if not os.path.exists(path):
            return False
        fd = os.open(path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return False
        finally:
            os.close(fd)
    finally:
        OperationLock._thread_lock.release()


class StatusStore:
    """status.json (what is happening now, last success/failure) and runs.jsonl (history) for the dashboard."""

    def __init__(self, backup_dir: str):
        self.dir = backup_dir
        self.path = os.path.join(backup_dir, "status.json")
        self.runs_path = os.path.join(backup_dir, "runs.jsonl")
        self._lock = threading.Lock()

    def read(self) -> dict:
        return read_json(self.path, {}) or {}

    def update(self, **changes) -> dict:
        with self._lock:
            os.makedirs(self.dir, exist_ok=True)
            data = self.read()
            data.update(changes)
            atomic_write_json(self.path, data)
            return data

    def set_current(self, op: str | None, **info) -> None:
        self.update(current=None if op is None else dict(op=op, pid=os.getpid(), started_at=iso(utcnow()), **info))

    def current(self) -> dict | None:
        cur = self.read().get("current")
        if not cur:
            return None
        started = cur.get("started_at", "")
        try:
            age = (utcnow() - _dt.datetime.strptime(started, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc)).total_seconds()
        except ValueError:
            age = 0
        pid = cur.get("pid")
        alive = True
        if isinstance(pid, int) and pid != os.getpid():
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                alive = False
            except PermissionError:
                pass
        return cur if alive and age < 4 * 3600 else None

    def record_run(self, entry: dict, keep: int = 200) -> None:
        with self._lock:
            os.makedirs(self.dir, exist_ok=True)
            lines = []
            try:
                with open(self.runs_path, encoding="utf-8") as fh:
                    lines = fh.read().splitlines()[-(keep - 1):]
            except OSError:
                pass
            lines.append(json.dumps(entry, sort_keys=True))
            tmp = f"{self.runs_path}.tmp{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write("\n".join(lines) + "\n")
            os.replace(tmp, self.runs_path)

    def runs(self, limit: int = 30) -> list[dict]:
        out = []
        try:
            with open(self.runs_path, encoding="utf-8") as fh:
                for line in fh.read().splitlines()[-limit:]:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
        return list(reversed(out))


# ------------------------------------------------------------------------------------------------ retention
def plan_retention(names: Iterable[str], daily_keep: int = 30, monthly_keep: int = 12) -> tuple[dict[str, list[str]], set[str]]:
    """Which backups to keep. Returns ({name: [reasons]}, delete_set).

    * daily:   the NEWEST backup of each of the ``daily_keep`` most recent days that have a backup;
    * monthly: the FIRST backup of each of the ``monthly_keep`` most recent months that have a backup.

    It counts days/months that actually have backups (not calendar time), so a long outage cannot erode good history,
    and the wall clock is never consulted, so a wrong server clock cannot age everything out.
    Names that are not strict backup names are ignored (never deleted)."""
    stamped = sorted((parse_name(n), n) for n in set(names) if parse_name(n) is not None)
    by_day: dict[tuple, list[tuple]] = {}
    by_month: dict[tuple, list[tuple]] = {}
    for when, name in stamped:
        by_day.setdefault((when.year, when.month, when.day), []).append((when, name))
        by_month.setdefault((when.year, when.month), []).append((when, name))
    keep: dict[str, list[str]] = {}
    for day in sorted(by_day, reverse=True)[:max(1, daily_keep)]:
        keep.setdefault(by_day[day][-1][1], []).append("daily")
    for month in sorted(by_month, reverse=True)[:max(0, monthly_keep)]:
        keep.setdefault(by_month[month][0][1], []).append("monthly")
    delete = {name for _, name in stamped} - set(keep)
    return keep, delete


# ------------------------------------------------------------------------------------------------ R2
class R2BackupStore:
    """The few S3 calls we need, against Cloudflare R2 (``client`` is a boto3 S3 client, or a fake in tests)."""

    def __init__(self, client, bucket: str, prefix: str = "db-backups/"):
        self.client, self.bucket, self.prefix = client, bucket, prefix

    @classmethod
    def from_settings(cls, s: R2Settings) -> "R2BackupStore":
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:
            raise BackupError("config", "boto3 is not installed; add boto3 to requirements.txt") from exc
        opts = dict(signature_version="s3v4", s3={"addressing_style": "path"}, retries={"max_attempts": 5, "mode": "standard"},
                    connect_timeout=10, read_timeout=60)
        try:    # boto3 >= 1.36 adds checksum headers R2 does not need; keep them off unless required
            cfg = Config(request_checksum_calculation="when_required", response_checksum_validation="when_required", **opts)
        except TypeError:
            cfg = Config(**opts)
        client = boto3.client("s3", endpoint_url=s.endpoint_url, aws_access_key_id=s.access_key_id,
                              aws_secret_access_key=s.secret_access_key, region_name="auto", config=cfg)
        return cls(client, s.bucket, s.prefix)

    def key(self, name: str) -> str:
        if not NAME_RE.match(name) and not (name.endswith(".json") and NAME_RE.match(name[:-5])):
            raise BackupError("config", "refusing an unexpected backup object name")
        return f"{self.prefix}{name}"

    def upload(self, local_path: str, name: str, *, sha256: str, size: int, created_at: str) -> None:
        self.client.upload_file(local_path, self.bucket, self.key(name), ExtraArgs={
            "ContentType": "application/vnd.sqlite3",
            "Metadata": {"sha256": sha256, "size": str(size), "created-at": created_at, "app": "my-school-hub"}})

    def head(self, name: str) -> dict:
        return self.client.head_object(Bucket=self.bucket, Key=self.key(name))

    def put_manifest(self, name: str, manifest: dict) -> None:
        self.client.put_object(Bucket=self.bucket, Key=self.key(name + ".json"), ContentType="application/json",
                               Body=json.dumps(manifest, sort_keys=True).encode())

    def get_manifest(self, name: str) -> dict | None:
        try:
            body = self.client.get_object(Bucket=self.bucket, Key=self.key(name + ".json"))["Body"].read()
            data = json.loads(body)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def download(self, name: str, dest: str) -> None:
        self.client.download_file(self.bucket, self.key(name), dest)

    def list(self) -> list[dict]:
        out, token = [], None
        while True:
            kw = dict(Bucket=self.bucket, Prefix=self.prefix)
            if token:
                kw["ContinuationToken"] = token
            page = self.client.list_objects_v2(**kw)
            for obj in page.get("Contents", []) or []:
                name = obj["Key"][len(self.prefix):]
                if NAME_RE.match(name):
                    out.append({"name": name, "size": obj.get("Size"), "last_modified": obj.get("LastModified")})
            if not page.get("IsTruncated"):
                return out
            token = page.get("NextContinuationToken")

    def delete(self, name: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self.key(name))
        try:
            self.client.delete_object(Bucket=self.bucket, Key=self.key(name + ".json"))
        except Exception:
            pass


# ------------------------------------------------------------------------------------------------ the manager
class BackupManager:
    def __init__(self, config: BackupConfig, store: R2BackupStore | None = None, clock: Callable[[], _dt.datetime] = utcnow,
                 sleep: Callable[[float], None] = time.sleep):
        configure_logging()
        self.cfg, self.clock, self.sleep = config, clock, sleep
        self.store = store
        self.store_error: str | None = None
        if store is None and config.remote_enabled:
            try:
                self.store = R2BackupStore.from_settings(config.r2)
            except BackupError as exc:                                  # e.g. boto3 missing: keep backing up locally and say so loudly
                self.store_error = exc.message
                LOGGER.error("R2 is configured but cannot be used: %s", exc.message)
        os.makedirs(config.backup_dir, exist_ok=True)
        self.status = StatusStore(config.backup_dir)
        self._remote_cache: tuple[float, list[dict], str | None] | None = None

    # ---- paths
    def path(self, name: str) -> str:
        if not NAME_RE.match(name):
            raise BackupError("config", "not a backup file name")
        return os.path.join(self.cfg.backup_dir, name)

    def manifest_path(self, name: str) -> str:
        return self.path(name) + ".json"

    def operation(self) -> OperationLock:
        return OperationLock(self.cfg.backup_dir)

    def busy(self) -> bool:
        return operation_running(self.cfg.backup_dir)

    def current(self) -> dict | None:
        """What is running right now (for the dashboard), or None. A leftover record from a crashed run is ignored."""
        return self.status.current() if self.busy() else None

    # ---- snapshot ------------------------------------------------------------------------------
    def _preflight(self) -> int:
        if not os.path.isfile(self.cfg.db_path):
            raise BackupError("preflight", "there is no database to back up yet")
        db_bytes = os.path.getsize(self.cfg.db_path)
        wal = self.cfg.db_path + "-wal"
        if os.path.exists(wal):
            db_bytes += os.path.getsize(wal)
        free = shutil.disk_usage(self.cfg.backup_dir).free
        need = db_bytes * 2 + self.cfg.min_free_bytes
        if free < need:
            raise BackupError("preflight", f"not enough free disk space for a backup (free {free // MB} MB, need about {need // MB} MB); "
                                           "the live database was not touched")
        return db_bytes

    def _unique_name(self, prefix: str) -> tuple[str, _dt.datetime]:
        when = self.clock().replace(microsecond=0)
        for _ in range(120):
            name = make_name(when, prefix)
            if not os.path.exists(self.path(name)):
                return name, when
            when += _dt.timedelta(seconds=1)
        raise BackupError("preflight", "could not find a free backup file name")

    def snapshot(self, kind: str = "manual") -> dict:
        """Take, verify and register one local snapshot. Returns its manifest. Raises BackupError on any failure and
        leaves no half-written file behind. The caller must hold ``operation()``."""
        started = time.monotonic()
        source_bytes = self._preflight()
        prefix = PRERESTORE_PREFIX if kind == "pre-restore" else BACKUP_PREFIX
        name, when = self._unique_name(prefix)
        target = self.path(name)
        sqlite_ops.remove_stale_partials(self.cfg.backup_dir, max_age_s=3600)
        required = self.cfg.required_tables
        try:
            # pages=-1: ONE atomic step = a consistent snapshot that includes the WAL. (Chunked copies restart whenever a
            # writer commits in between: measured 59 s and 100,000 restarts on a busy 40 MB database versus 0.1 s here.)
            result = sqlite_ops.safe_backup(
                self.cfg.db_path, target, pages=-1,
                check=lambda p: "; ".join(inspect_backup(p, required_tables=required, min_bytes=self.cfg.min_backup_bytes)["problems"]) or None)
        except (RuntimeError, FileExistsError, FileNotFoundError, sqlite3.Error, OSError) as exc:
            raise BackupError("snapshot", redact(exc)) from exc
        try:
            report = inspect_backup(target, required_tables=required, min_bytes=self.cfg.min_backup_bytes, expected_size=result["bytes"])
            if report["problems"]:
                raise BackupVerificationError(report["problems"])
            manifest = {
                "name": name, "kind": kind, "created_at": iso(when), "size_bytes": report["size_bytes"], "sha256": report["sha256"],
                "integrity": report["integrity"], "page_size": report["page_size"], "page_count": report["page_count"],
                "table_count": report["table_count"], "schema_version": report.get("schema_version"), "counts": report.get("counts", {}),
                "source_bytes": source_bytes, "duration_s": round(time.monotonic() - started, 2),
                "upload_status": "pending" if self.cfg.remote_enabled else "not_configured", "r2_key": None, "upload_confirmed_at": None,
                "upload_error": None, "status": "verified_local"}
            atomic_write_json(self.manifest_path(name), manifest)
        except BaseException:
            for p in (target, self.manifest_path(name)):
                try:
                    os.remove(p)
                except OSError:
                    pass
            raise
        return manifest

    # ---- upload --------------------------------------------------------------------------------
    def upload(self, manifest: dict) -> dict:
        """Upload one local backup and CONFIRM it (size + checksum on the stored object). Updates and returns the manifest.
        Failure leaves the verified local copy in place and records the (redacted) reason."""
        if not self.store:
            return manifest
        name = manifest["name"]
        path = self.path(name)
        problems = inspect_backup(path, required_tables=self.cfg.required_tables, min_bytes=self.cfg.min_backup_bytes,
                                  expected_size=manifest["size_bytes"], expected_sha256=manifest["sha256"])["problems"]
        if problems:        # the local file rotted between the snapshot and now: never ship a bad copy
            manifest.update(upload_status="failed", upload_error="local copy failed re-verification: " + "; ".join(problems), status="upload_failed")
            atomic_write_json(self.manifest_path(name), manifest)
            raise BackupVerificationError(problems)
        last_error = ""
        for attempt in range(1, 4):
            try:
                self.store.upload(path, name, sha256=manifest["sha256"], size=manifest["size_bytes"], created_at=manifest["created_at"])
                head = self.store.head(name)
                remote_size = head.get("ContentLength")
                remote_sha = {str(k).lower(): v for k, v in (head.get("Metadata") or {}).items()}.get("sha256")
                if remote_size != manifest["size_bytes"]:
                    raise BackupError("upload", f"R2 reports {remote_size} bytes for a {manifest['size_bytes']}-byte backup")
                if remote_sha != manifest["sha256"]:
                    raise BackupError("upload", "R2 object checksum metadata does not match the backup")
                if self.cfg.verify_download:
                    tmp = os.path.join(self.cfg.backup_dir, f".verify-{name}.partial")
                    try:
                        self.store.download(name, tmp)
                        if sha256_file(tmp) != manifest["sha256"]:
                            raise BackupError("upload", "re-downloaded copy does not match the checksum")
                    finally:
                        try:
                            os.remove(tmp)
                        except OSError:
                            pass
                manifest.update(upload_status="confirmed", r2_key=self.store.key(name), upload_confirmed_at=iso(self.clock()),
                                upload_error=None, status="verified")
                atomic_write_json(self.manifest_path(name), manifest)
                try:
                    self.store.put_manifest(name, manifest)
                except Exception as exc:                    # the object is already confirmed; the manifest is a convenience copy
                    LOGGER.warning("backup %s uploaded but its manifest copy was not stored: %s", name, redact(exc))
                self._remote_cache = None
                return manifest
            except BackupError as exc:
                last_error = exc.message
            except Exception as exc:
                last_error = redact(f"{type(exc).__name__}: {exc}")
            LOGGER.warning("upload of %s failed (attempt %d/3): %s", name, attempt, last_error)
            if attempt < 3:
                self.sleep(2 * attempt)
        manifest.update(upload_status="failed", upload_error=last_error[:500], status="upload_failed")
        atomic_write_json(self.manifest_path(name), manifest)
        raise BackupError("upload", last_error)

    def retry_pending_uploads(self) -> int:
        """Re-send verified local backups whose upload failed earlier. Returns how many were confirmed."""
        if not self.store:
            return 0
        done = 0
        for entry in self.local_entries():
            if entry["upload_status"] in ("failed", "pending") and entry["kind"] == "backup":
                try:
                    self.upload(read_json(self.manifest_path(entry["name"])))
                    done += 1
                except BackupError as exc:
                    LOGGER.warning("retry upload of %s failed: %s", entry["name"], exc.message)
                    break
        return done

    # ---- one full run --------------------------------------------------------------------------
    def run_backup(self, kind: str = "manual", actor: str | None = None) -> dict:
        """snapshot -> verify -> upload+confirm -> retention. Never raises: returns {'ok', 'name', 'stage', 'message', ...}."""
        began = self.clock()
        try:
            lock = self.operation().__enter__()
        except BackupBusy as exc:
            return {"ok": False, "stage": "busy", "message": exc.message, "name": None}
        result: dict[str, Any] = {"ok": False, "name": None, "stage": "snapshot", "message": "", "kind": kind, "actor": actor}
        try:
            self.status.set_current("backup", kind=kind, step="snapshot")
            if self.store:
                try:
                    self.retry_pending_uploads()
                except Exception as exc:
                    LOGGER.warning("pending-upload retry skipped: %s", redact(exc))
            manifest = self.snapshot(kind)
            result.update(name=manifest["name"], size_bytes=manifest["size_bytes"], sha256=manifest["sha256"])
            LOGGER.info("backup verified name=%s bytes=%d sha256=%s integrity=ok", manifest["name"], manifest["size_bytes"], manifest["sha256"][:16])
            if self.cfg.remote_enabled and not self.store:
                result["stage"] = "upload"
                raise BackupError("upload", f"R2 is configured but cannot be used ({self.store_error}); the verified backup is kept on the server disk")
            if self.store:
                self.status.set_current("backup", kind=kind, step="upload")
                result["stage"] = "upload"
                self.upload(manifest)
                LOGGER.info("backup uploaded and confirmed name=%s key=%s", manifest["name"], manifest["r2_key"])
            result.update(ok=True, stage="done", uploaded=bool(self.store),
                          message="Backup verified" + (" and stored in R2." if self.store else " (R2 is not configured: stored on the server disk only)."))
            try:
                self.apply_retention()
            except Exception as exc:        # a retention problem must never turn a good backup into a failure
                LOGGER.warning("retention skipped: %s", redact(exc))
        except BackupError as exc:
            result.update(ok=False, stage=exc.stage, message=exc.message)
            LOGGER.error("backup FAILED stage=%s: %s", exc.stage, exc.message)
        except Exception as exc:
            result.update(ok=False, stage=result["stage"], message=redact(f"{type(exc).__name__}: {exc}"))
            LOGGER.error("backup FAILED stage=%s: %s", result["stage"], result["message"])
        finally:
            finished = self.clock()
            result["finished_at"], result["started_at"] = iso(finished), iso(began)
            entry = {k: result.get(k) for k in ("ok", "name", "kind", "stage", "message", "size_bytes", "started_at", "finished_at", "actor")}
            self.status.record_run(entry)
            self.status.update(current=None, **({"last_success": entry} if result["ok"] else {"last_failure": entry}))
            lock.__exit__(None, None, None)
        return result

    def start_background(self, kind: str = "manual", actor: str | None = None) -> bool:
        """Run a backup in a thread (so a web request returns at once). False if one is already running."""
        if self.busy():
            return False
        threading.Thread(target=self.run_backup, args=(kind, actor), name="sh-backup-run", daemon=True).start()
        return True

    # ---- retention -----------------------------------------------------------------------------
    def apply_retention(self) -> dict:
        report = {"local_deleted": [], "remote_deleted": []}
        # remote: the authoritative history
        if self.store:
            remote = [o["name"] for o in self.store.list()]
            keep, delete = plan_retention([n for n in remote if kind_of_name(n) == "backup"], self.cfg.daily_keep, self.cfg.monthly_keep)
            _, pre_delete = plan_retention_prerestore([n for n in remote if kind_of_name(n) == "pre-restore"], self.cfg.prerestore_keep)
            doomed = sorted(delete | pre_delete)
            newest = sorted(remote)[-3:]
            doomed = [n for n in doomed if n not in newest][: self.cfg.max_deletes_per_run]
            for name in doomed:
                self.store.delete(name)
                report["remote_deleted"].append(name)
            if doomed:
                self._remote_cache = None
                LOGGER.info("retention removed %d old object(s) from R2", len(doomed))
        # local
        entries = self.local_entries()
        names = [e["name"] for e in entries if e["kind"] == "backup"]
        protected = {e["name"] for e in entries if self.store and e["kind"] == "backup" and e["upload_status"] != "confirmed"}   # only copy: keep
        if self.store:
            keep_names = set(sorted(names)[-self.cfg.local_keep:])
            local_delete = set(names) - keep_names
        else:
            _, local_delete = plan_retention(names, self.cfg.daily_keep, self.cfg.monthly_keep)
        _, pre_delete = plan_retention_prerestore([e["name"] for e in entries if e["kind"] == "pre-restore"], self.cfg.prerestore_keep)
        for name in sorted((local_delete | pre_delete) - protected):
            for p in (self.path(name), self.manifest_path(name)):
                try:
                    os.remove(p)
                except OSError:
                    pass
            report["local_deleted"].append(name)
        return report

    # ---- catalogue -----------------------------------------------------------------------------
    def local_entries(self) -> list[dict]:
        out = []
        try:
            names = sorted(os.listdir(self.cfg.backup_dir), reverse=True)
        except OSError:
            return out
        for fname in names:
            when = parse_name(fname)
            if not when:
                continue
            m = read_json(os.path.join(self.cfg.backup_dir, fname + ".json"), {}) or {}
            out.append({"name": fname, "kind": kind_of_name(fname), "created_at": when, "size": os.path.getsize(os.path.join(self.cfg.backup_dir, fname)),
                        "sha256": m.get("sha256"), "integrity": m.get("integrity"), "upload_status": m.get("upload_status", "unknown"),
                        "status": m.get("status", "unverified"), "upload_error": m.get("upload_error"), "counts": m.get("counts", {}),
                        "local": True, "remote": False})
        return out

    def remote_entries(self, max_age_s: float = 60.0) -> tuple[list[dict], str | None]:
        if not self.store:
            return [], None
        now = time.monotonic()
        if self._remote_cache and now - self._remote_cache[0] < max_age_s:
            return self._remote_cache[1], self._remote_cache[2]
        try:
            items = [{"name": o["name"], "size": o.get("size"), "created_at": parse_name(o["name"]), "remote": True} for o in self.store.list()]
            result = (items, None)
        except Exception as exc:
            result = ([], redact(f"{type(exc).__name__}: {exc}")[:300])
        self._remote_cache = (now, result[0], result[1])
        return result

    def catalogue(self) -> dict:
        """Merged local + R2 list, newest first, for the dashboard."""
        local = {e["name"]: e for e in self.local_entries()}
        remote, remote_error = self.remote_entries()
        merged = dict(local)
        for r in remote:
            if r["name"] in merged:
                merged[r["name"]]["remote"] = True
            else:
                merged[r["name"]] = {"name": r["name"], "kind": kind_of_name(r["name"]), "created_at": r["created_at"], "size": r["size"], "sha256": None,
                                     "integrity": None, "upload_status": "confirmed", "status": "remote_only", "upload_error": None, "counts": {},
                                     "local": False, "remote": True}
        items = sorted(merged.values(), key=lambda e: e["name"], reverse=True)
        return {"items": items, "remote_error": remote_error, "remote_configured": self.cfg.remote_enabled}


def plan_retention_prerestore(names: Iterable[str], keep: int) -> tuple[set[str], set[str]]:
    ordered = sorted(n for n in set(names) if parse_name(n))
    keepers = set(ordered[-max(1, keep):])
    return keepers, set(ordered) - keepers


# ------------------------------------------------------------------------------------------------ process-wide manager
_manager: BackupManager | None = None
_manager_lock = threading.Lock()


def get_manager(env: Mapping[str, str] | None = None) -> BackupManager:
    """The manager for this process, built from the environment and the app's real database path."""
    global _manager
    with _manager_lock:
        if _manager is None:
            import db
            _manager = BackupManager(BackupConfig.from_env(db.DB_PATH, db.INSTANCE_DIR, env))
        return _manager


def reset_manager() -> None:                         # tests
    global _manager
    with _manager_lock:
        _manager = None
