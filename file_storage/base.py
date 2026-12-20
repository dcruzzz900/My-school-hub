"""Shared file-storage interface (V149).

Every uploaded file in the application (logos, passport photographs, signatures, staff documents,
learning materials, custom-field files) goes through one ``FileStorage`` object. The database keeps
storing only the file *name*; the (namespace, key) pair below is how the bytes are found, so no
schema change or data rewrite is needed when the backend changes from local disk to Cloudflare R2.
"""
import mimetypes
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Iterator, Optional

# ---- namespaces (fixed set: a typo can never create a new top-level folder in the bucket) ----
NS_LOGOS = "logos"
NS_STUDENT_PHOTOS = "student_photos"
NS_STAFF_PHOTOS = "staff_photos"
NS_PARENT_PHOTOS = "parent_photos"
NS_SIGNATURES = "signatures"
NS_STAFF_DOCUMENTS = "staff_documents"
NS_MATERIALS = "materials"
NS_CUSTOM_FILES = "custom_field_files"

ALL_NAMESPACES = (
    NS_LOGOS, NS_STUDENT_PHOTOS, NS_STAFF_PHOTOS, NS_PARENT_PHOTOS,
    NS_SIGNATURES, NS_STAFF_DOCUMENTS, NS_MATERIALS, NS_CUSTOM_FILES,
)


class StorageError(Exception):
    """Base class for every storage failure."""


class StorageConfigError(StorageError):
    """The storage backend is selected or configured incorrectly (fail closed at start-up)."""


class StorageNotFound(StorageError):
    """The requested object does not exist."""


class StorageUnavailable(StorageError):
    """The backend could not be reached or answered with a server-side error (safe to retry later)."""


class StorageKeyError(StorageError, ValueError):
    """The namespace or key is not acceptable (path traversal, odd characters, too long)."""


@dataclass(frozen=True)
class ObjectInfo:
    size: int
    content_type: Optional[str] = None


_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,149}$")
_MAX_KEY_LEN = 300


def validate_namespace(namespace):
    if namespace not in ALL_NAMESPACES:
        raise StorageKeyError(f"Unknown storage namespace: {namespace!r}")
    return namespace


def validate_key(key):
    """Keys are ``a/b/c.ext`` made of safe segments. No leading slash, no empty segment, no ``..``."""
    if not isinstance(key, str) or not key or len(key) > _MAX_KEY_LEN:
        raise StorageKeyError("Invalid storage key.")
    for part in key.split("/"):
        if part in (".", "..") or not _SEGMENT.match(part) or ".." in part:
            raise StorageKeyError("Invalid storage key.")
    return key


def guess_content_type(key, default="application/octet-stream"):
    return mimetypes.guess_type(key)[0] or default


class FileStorage(ABC):
    """Backend-independent contract. All methods validate namespace and key first."""

    name = "abstract"

    @abstractmethod
    def put(self, namespace, key, data, content_type=None):
        """Create or replace an object. ``data`` is bytes. Must be all-or-nothing."""

    @abstractmethod
    def get(self, namespace, key):
        """Return the object's bytes or raise StorageNotFound."""

    @abstractmethod
    def stat(self, namespace, key):
        """Return ObjectInfo, or None when the object does not exist."""

    @abstractmethod
    def delete(self, namespace, key):
        """Remove an object. Idempotent: deleting something that is already gone is not an error."""

    @abstractmethod
    def list_keys(self, namespace, prefix="") -> Iterator[str]:
        """Yield keys (relative to the namespace) that start with ``prefix``."""

    def exists(self, namespace, key):
        return self.stat(namespace, key) is not None

    def local_path(self, namespace, key):
        """A real filesystem path when the object lives on local disk, otherwise None."""
        return None
