"""Environment-driven backend selection.

STORAGE_BACKEND            local (default) | r2
R2_ACCOUNT_ID              Cloudflare account id (used to build the endpoint)
R2_ACCESS_KEY_ID           R2 API token (Object Read & Write, scoped to the one bucket)
R2_SECRET_ACCESS_KEY
R2_BUCKET                  bucket name (keep it private)
R2_ENDPOINT_URL            optional override, e.g. https://<account>.eu.r2.cloudflarestorage.com
R2_KEY_PREFIX              optional, e.g. "prod/" so staging and production can share a bucket safely
R2_CACHE_SECONDS           optional in-memory cache for small objects (default 30, 0 disables)
STORAGE_LOCAL_FALLBACK     1 = also read the old local folders while migrating
"""
import os
import re

from .base import (NS_CUSTOM_FILES, NS_LOGOS, NS_MATERIALS, NS_PARENT_PHOTOS, NS_SIGNATURES, NS_STAFF_DOCUMENTS,
                   NS_STAFF_PHOTOS, NS_STUDENT_PHOTOS, StorageConfigError)
from .fallback import FallbackStorage
from .local import LocalStorage

_PREFIX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,60}$")
_TRUE = {"1", "true", "yes", "on"}


# Where each namespace has always lived on disk (relative to the data directory). The logo folder IS the
# data directory, which is why LocalStorage never walks it recursively.
_LOCAL_FOLDERS = {
    NS_LOGOS: "", NS_STUDENT_PHOTOS: "student_photos", NS_STAFF_PHOTOS: "staff_photos", NS_PARENT_PHOTOS: "parent_photos",
    NS_SIGNATURES: "signatures", NS_STAFF_DOCUMENTS: "staff_documents", NS_MATERIALS: "materials",
    NS_CUSTOM_FILES: "custom_field_files",
}


def default_roots(instance_dir):
    return {ns: (os.path.join(instance_dir, sub) if sub else instance_dir) for ns, sub in _LOCAL_FOLDERS.items()}


def _truthy(value):
    return str(value or "").strip().lower() in _TRUE


def r2_settings(env):
    required = {"R2_ACCESS_KEY_ID": "access_key_id", "R2_SECRET_ACCESS_KEY": "secret_access_key", "R2_BUCKET": "bucket"}
    missing = [name for name in required if not (env.get(name) or "").strip()]
    endpoint = (env.get("R2_ENDPOINT_URL") or "").strip()
    account = (env.get("R2_ACCOUNT_ID") or "").strip()
    if not endpoint and not account:
        missing.append("R2_ACCOUNT_ID (or R2_ENDPOINT_URL)")
    if missing:
        raise StorageConfigError("STORAGE_BACKEND=r2 but these settings are missing: " + ", ".join(missing))
    if not endpoint:
        endpoint = f"https://{account}.r2.cloudflarestorage.com"
    if not endpoint.startswith("https://"):
        raise StorageConfigError("R2_ENDPOINT_URL must start with https://")
    prefix = (env.get("R2_KEY_PREFIX") or "").strip().strip("/")
    if prefix:
        if not _PREFIX.match(prefix) or ".." in prefix or "//" in prefix:
            raise StorageConfigError("R2_KEY_PREFIX contains characters that are not allowed.")
        prefix += "/"
    try:
        cache_seconds = int(env.get("R2_CACHE_SECONDS") or 30)
    except ValueError:
        raise StorageConfigError("R2_CACHE_SECONDS must be a whole number.")
    settings = {k: env[name].strip() for name, k in required.items()}
    settings.update(endpoint_url=endpoint, prefix=prefix, cache_seconds=cache_seconds)
    return settings


def build_storage(roots, env=None):
    """roots: {namespace: local directory}. Raises StorageConfigError on any bad setting (fail closed:
    the app refuses to start rather than silently writing school files to a disk that may be wiped)."""
    env = os.environ if env is None else env
    backend = (env.get("STORAGE_BACKEND") or "local").strip().lower()
    local = LocalStorage(roots, flat_namespaces={NS_LOGOS})
    if backend == "local":
        return local
    if backend == "r2":
        from .r2 import R2Storage
        remote = R2Storage.from_settings(r2_settings(env))
        return FallbackStorage(remote, local) if _truthy(env.get("STORAGE_LOCAL_FALLBACK")) else remote
    raise StorageConfigError(f"Unknown STORAGE_BACKEND {backend!r}. Use 'local' or 'r2'.")
