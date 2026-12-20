"""V149 shared file storage: local disk (standalone / offline) or Cloudflare R2 (Render production)."""
from .base import (ALL_NAMESPACES, NS_CUSTOM_FILES, NS_LOGOS, NS_MATERIALS, NS_PARENT_PHOTOS, NS_SIGNATURES,
                   NS_STAFF_DOCUMENTS, NS_STAFF_PHOTOS, NS_STUDENT_PHOTOS, FileStorage, ObjectInfo,
                   StorageConfigError, StorageError, StorageKeyError, StorageNotFound, StorageUnavailable,
                   guess_content_type, validate_key)
from .config import build_storage, default_roots
from .local import LocalStorage

_storage = None


def init(roots, env=None):
    """Build and remember the process-wide storage. Raises StorageConfigError on bad configuration."""
    global _storage
    _storage = build_storage(roots, env)
    return _storage


def configure(storage):
    """Install a ready-made storage object (tests, tools)."""
    global _storage
    _storage = storage
    return _storage


def get_storage():
    if _storage is None:
        raise StorageConfigError("File storage has not been initialised.")
    return _storage
