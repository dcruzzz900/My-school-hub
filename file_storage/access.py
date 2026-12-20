"""Read helpers for code that needs an image as a path or an inline data URI (PDF and print engines)."""
import base64
import hashlib
import logging
import os
import tempfile
import time

from .base import StorageError, StorageKeyError, StorageNotFound, guess_content_type

log = logging.getLogger("file_storage")
_CACHE_TTL = 3600
_cache_dir_ready = None


def read_bytes(storage, namespace, key, max_bytes=None):
    """Bytes or None. Missing file, bad key and backend outage all give None so a broken logo
    never breaks a result PDF."""
    if not key:
        return None
    try:
        data = storage.get(namespace, key)
    except (StorageNotFound, StorageKeyError):
        return None
    except StorageError as exc:
        log.warning("file storage read failed for %s/%s: %s", namespace, key, exc)
        return None
    if max_bytes is not None and len(data) > max_bytes:
        return None
    return data


def data_uri(storage, namespace, key, max_bytes=600 * 1024):
    data = read_bytes(storage, namespace, key, max_bytes)
    if data is None:
        return None
    mime = guess_content_type(key, "image/png")
    if not mime.startswith("image/"):
        return None
    return f"data:{mime};base64," + base64.b64encode(data).decode()


def _cache_dir():
    global _cache_dir_ready
    path = os.path.join(tempfile.gettempdir(), "srs_file_cache")
    if _cache_dir_ready != path:
        os.makedirs(path, exist_ok=True)
        _cache_dir_ready = path
    return path


def _sweep(folder):
    cutoff = time.time() - _CACHE_TTL
    try:
        for name in os.listdir(folder):
            full = os.path.join(folder, name)
            try:
                if os.path.getmtime(full) < cutoff:
                    os.remove(full)
            except OSError:
                pass
    except OSError:
        pass


def path_for(storage, namespace, key):
    """A readable filesystem path for the object, or None. Local storage returns the real file;
    R2 returns a short-lived, content-addressed copy (safe to share because the name is the content hash)."""
    if not key:
        return None
    try:
        real = storage.local_path(namespace, key)
    except StorageKeyError:
        return None
    if real:
        return real
    data = read_bytes(storage, namespace, key)
    if data is None:
        return None
    ext = os.path.splitext(key)[1].lower()[:8]
    folder = _cache_dir()
    target = os.path.join(folder, hashlib.sha256(data).hexdigest() + ext)
    if not os.path.isfile(target):
        tmp = f"{target}.{os.getpid()}.tmp"
        try:
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, target)
            _sweep(folder)
        except OSError:
            return None
    return target
