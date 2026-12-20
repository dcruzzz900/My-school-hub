"""Persistent-storage guard (Render disk / any host that must not lose data).

Problem this solves
-------------------
``db.INSTANCE_DIR`` used to be ``DATA_DIR or ./instance``.  On Render the application folder is ephemeral: if
``DATA_DIR`` was missing, mistyped, or the disk was not mounted yet, the app quietly created ``school.db`` (and every
upload) on a filesystem that is wiped on each deploy/restart.  Nothing failed - the data just vanished later.

What this module does
---------------------
When persistence is *required* (automatically on Render, or with ``REQUIRE_PERSISTENT_DISK=1``) the app refuses to
start unless ALL of these hold:

1. ``DATA_DIR`` is set, absolute, and not inside the application folder or a temp directory.
2. It lives on the configured mount (``PERSISTENT_MOUNT_PATH``, default ``/var/data``) and that path is a REAL mount
   point (a different device from ``/``).  The directory is never created here: creating ``/var/data`` on the ephemeral
   root filesystem is exactly the silent fallback we are preventing.
3. The directory is writable (a probe file is written, fsynced and removed).
4. A previously initialised database has not disappeared (a marker file remembers it).  Starting with an empty database
   in that situation needs an explicit ``ALLOW_DB_REINIT=1``.

Outside those environments (local development, tests) behaviour is unchanged: ``DATA_DIR`` or ``./instance``.

Nothing here touches database contents.  The marker file is ``<DATA_DIR>/.storage_marker.json``.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Mapping

DEFAULT_MOUNT_PATH = "/var/data"
MARKER_NAME = ".storage_marker.json"
DB_FILE_NAME = "school.db"
_TRUE = {"1", "true", "yes", "on"}


class PersistentStorageError(RuntimeError):
    """Raised at startup when the persistent disk is missing or unusable. The message says what to fix."""


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in _TRUE


def is_render(env: Mapping[str, str] | None = None) -> bool:
    """Render sets RENDER=true in every service container."""
    env = os.environ if env is None else env
    return _truthy(env.get("RENDER"))


def persistence_required(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    explicit = (env.get("REQUIRE_PERSISTENT_DISK") or "").strip()
    if explicit:
        return _truthy(explicit)
    return is_render(env)


def mount_path(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    return os.path.normpath((env.get("PERSISTENT_MOUNT_PATH") or DEFAULT_MOUNT_PATH).strip() or DEFAULT_MOUNT_PATH)


def _inside(child: str, parent: str) -> bool:
    child, parent = os.path.realpath(child), os.path.realpath(parent)
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _probe_writable(directory: str) -> None:
    probe = os.path.join(directory, f".write_probe_{os.getpid()}_{int(time.time() * 1000)}")
    try:
        with open(probe, "wb") as fh:
            fh.write(b"ok")
            fh.flush()
            os.fsync(fh.fileno())
        with open(probe, "rb") as fh:
            if fh.read() != b"ok":
                raise OSError("read-back mismatch")
    except OSError as exc:
        raise PersistentStorageError(
            f"DATA_DIR {directory!r} is not writable ({exc}). Check that the Render disk is attached to this service."
        ) from exc
    finally:
        try:
            os.remove(probe)
        except OSError:
            pass


def validate_data_dir(env: Mapping[str, str] | None = None, *, app_dir: str | None = None, ismount=os.path.ismount,
                      temp_roots=None) -> str:
    """Return the verified persistent data directory, or raise PersistentStorageError. Never creates directories."""
    env = os.environ if env is None else env
    app_dir = app_dir or os.path.dirname(os.path.abspath(__file__))
    raw = (env.get("DATA_DIR") or "").strip()
    mount = mount_path(env)
    if not raw and os.path.isdir(mount) and ismount(os.path.realpath(mount)):
        raw = mount        # DATA_DIR forgotten, but the persistent disk IS attached: use it (never temporary storage)
    if not raw:
        raise PersistentStorageError(
            f"DATA_DIR is not set, so the database would be created on temporary storage and lost on restart. "
            f"Set DATA_DIR={mount} (the mount path of the Render disk)."
        )
    if not os.path.isabs(raw):
        raise PersistentStorageError(f"DATA_DIR must be an absolute path (got {raw!r}); use {mount}.")
    data_dir = os.path.normpath(raw)

    if temp_roots is None:
        temp_roots = (tempfile.gettempdir(), "/tmp", "/var/tmp", "/dev/shm")
    if any(_inside(data_dir, t) for t in temp_roots):
        raise PersistentStorageError(f"DATA_DIR {data_dir!r} is inside a temporary directory; it would be wiped on restart.")
    if _inside(data_dir, app_dir):
        raise PersistentStorageError(f"DATA_DIR {data_dir!r} is inside the application folder, which is rebuilt on every deploy.")
    if not _inside(data_dir, mount):
        raise PersistentStorageError(
            f"DATA_DIR {data_dir!r} is not on the persistent disk mount {mount!r}. Set DATA_DIR={mount} "
            f"(or PERSISTENT_MOUNT_PATH if the disk is mounted elsewhere)."
        )
    if not os.path.isdir(mount) or not ismount(os.path.realpath(mount)):
        raise PersistentStorageError(
            f"{mount!r} is not a mounted disk. The Render persistent disk is not attached to this service "
            f"(Dashboard > service > Disks, mount path {mount}). Refusing to start rather than write to temporary storage."
        )
    if not os.path.isdir(data_dir):
        raise PersistentStorageError(f"DATA_DIR {data_dir!r} does not exist on the mounted disk. Create it or use {mount}.")
    _probe_writable(data_dir)
    return data_dir


def resolve_data_dir(default_dir: str, env: Mapping[str, str] | None = None) -> str:
    """The single place db.INSTANCE_DIR comes from."""
    env = os.environ if env is None else env
    if persistence_required(env):
        data_dir = validate_data_dir(env)
        if env is os.environ and not (os.environ.get("DATA_DIR") or "").strip():
            os.environ["DATA_DIR"] = data_dir          # keep every other reader of DATA_DIR in agreement
        return data_dir
    return env.get("DATA_DIR") or default_dir


# ---------------------------------------------------------------- marker (detects a disk that came back empty)
def marker_path(data_dir: str) -> str:
    return os.path.join(data_dir, MARKER_NAME)


def read_marker(data_dir: str) -> dict:
    try:
        with open(marker_path(data_dir), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_marker(data_dir: str, data: dict) -> None:
    tmp = marker_path(data_dir) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, marker_path(data_dir))


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class DatabaseUnusableError(PersistentStorageError):
    """The database file is invalid, or missing/empty where creating a new one is not allowed."""


def database_file_problem(db_path: str) -> str | None:
    """Why a non-empty file cannot be a usable SQLite database, or None. Reads bytes only and never opens the file with
    SQLite, because merely opening and closing a damaged database can checkpoint and delete its -wal file."""
    try:
        size = os.path.getsize(db_path)
        with open(db_path, "rb") as fh:
            head = fh.read(100)
    except OSError as exc:
        return f"it cannot be read ({exc})"
    if len(head) < 100:
        return f"it is only {size} bytes, shorter than a SQLite header"
    if head[:16] != b"SQLite format 3\x00":
        return f"its header is not a SQLite header (first 16 bytes: {head[:16].hex()})"
    page_size = int.from_bytes(head[16:18], "big")
    page_size = 65536 if page_size == 1 else page_size
    if page_size < 512 or page_size & (page_size - 1):
        return f"its header has an impossible page size ({page_size})"
    pages = int.from_bytes(head[28:32], "big")
    pending = any(os.path.exists(db_path + e) and os.path.getsize(db_path + e) for e in ("-wal", "-journal"))
    if not pending and head[24:28] == head[92:96] and pages * page_size > size:
        return f"it is truncated ({size} bytes, header expects {pages * page_size})"
    return None


_HELP = ("Nothing was changed. Do not delete school.db or its -wal/-shm/-journal files. Run "
         "diagnose_sqlite.py and see docs/PERSISTENT_DISK.md.")


def assert_safe_to_initialise(data_dir: str, db_path: str, env: Mapping[str, str] | None = None) -> None:
    """Call BEFORE sqlite3 touches the file. An invalid database is always refused. Where persistence is required, a
    missing or empty database is refused too; ALLOW_DB_REINIT=1 permits creating one only if no file is there."""
    env = os.environ if env is None else env
    required = persistence_required(env)
    if os.path.lexists(db_path):
        if os.path.isfile(db_path) and os.path.getsize(db_path) == 0:
            if required:
                raise DatabaseUnusableError(f"{db_path} is empty (0 bytes). {_HELP}")
            return
        problem = database_file_problem(db_path) if os.path.isfile(db_path) else "it is not a readable file"
        if problem:
            raise DatabaseUnusableError(f"{db_path} is not a usable database: {problem}. {_HELP}")
        return
    if not required:
        return
    leftovers = [db_path + e for e in ("-wal", "-journal") if os.path.exists(db_path + e)]
    if leftovers:
        raise DatabaseUnusableError(f"{db_path} is missing but {', '.join(leftovers)} exists. {_HELP}")
    if not _truthy(env.get("ALLOW_DB_REINIT")):
        raise DatabaseUnusableError(
            f"{db_path} is missing. Refusing to silently create an empty database. {_HELP} For a genuinely new installation "
            f"only, set ALLOW_DB_REINIT=1 for one boot and then remove it."
        )


def record_initialised(data_dir: str, db_path: str, *, tables: int, env: Mapping[str, str] | None = None) -> dict:
    """Call after migrations succeed. Updates the marker (boot counter, last boot, db facts)."""
    env = os.environ if env is None else env
    if not persistence_required(env):
        return {}
    marker = read_marker(data_dir)
    marker.setdefault("created_at", _now())
    if not marker.get("db_initialised"):
        marker["db_initialised"] = True
        marker["db_initialised_at"] = _now()
    marker["db_file"] = os.path.basename(db_path)
    marker["last_boot_at"] = _now()
    marker["boot_count"] = int(marker.get("boot_count", 0)) + 1
    marker["table_count"] = int(tables)
    _write_marker(data_dir, marker)
    return marker


def status(data_dir: str, db_path: str, env: Mapping[str, str] | None = None) -> dict:
    """Non-sensitive summary for /readyz (no paths)."""
    env = os.environ if env is None else env
    required = persistence_required(env)
    marker = read_marker(data_dir) if required else {}
    return {
        "persistent_required": required,
        "db_present": os.path.exists(db_path),
        "boot_count": marker.get("boot_count"),
    }
