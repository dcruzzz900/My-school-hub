"""Cloudflare R2 backend (S3-compatible, accessed with boto3).

The bucket must stay PRIVATE (no public bucket URL, no custom public domain). Every download is
served by the Flask app after its own login and tenant checks; R2 credentials never reach a browser.
"""
import threading
import time
from collections import OrderedDict

from .base import (FileStorage, ObjectInfo, StorageConfigError, StorageNotFound, StorageUnavailable,
                   guess_content_type, validate_key, validate_namespace)

_MISSING_CODES = {"NoSuchKey", "NotFound", "404", "NoSuchObject"}


def _error_code(exc):
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        error = response.get("Error") or {}
        code = str(error.get("Code") or "")
        if code:
            return code
        status = (response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
        if status is not None:
            return str(status)
    return ""


class R2Storage(FileStorage):
    name = "r2"

    def __init__(self, client, bucket, prefix="", cache_seconds=30, cache_max_object_bytes=1024 * 1024, cache_entries=64):
        if not bucket:
            raise StorageConfigError("R2 bucket name is required.")
        self._client = client
        self._bucket = bucket
        self._prefix = prefix
        self._cache_seconds = max(0, int(cache_seconds))
        self._cache_max_object = cache_max_object_bytes
        self._cache_entries = cache_entries
        self._cache = OrderedDict()
        self._lock = threading.Lock()

    # ---- construction -------------------------------------------------------------------------
    @classmethod
    def from_settings(cls, settings):
        try:
            import boto3
            from botocore.config import Config
        except ImportError as exc:
            raise StorageConfigError("boto3 is not installed; add it to requirements.txt to use Cloudflare R2.") from exc
        client = boto3.client(
            "s3",
            endpoint_url=settings["endpoint_url"],
            aws_access_key_id=settings["access_key_id"],
            aws_secret_access_key=settings["secret_access_key"],
            region_name="auto",
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                          retries={"max_attempts": 3, "mode": "standard"},
                          connect_timeout=5, read_timeout=20),
        )
        return cls(client, settings["bucket"], settings.get("prefix", ""), settings.get("cache_seconds", 30))

    # ---- helpers ------------------------------------------------------------------------------
    def _object_key(self, namespace, key):
        validate_namespace(namespace)
        validate_key(key)
        return f"{self._prefix}{namespace}/{key}"

    def _cache_get(self, okey):
        if not self._cache_seconds:
            return None
        with self._lock:
            hit = self._cache.get(okey)
            if not hit:
                return None
            if hit[0] < time.monotonic():
                self._cache.pop(okey, None)
                return None
            self._cache.move_to_end(okey)
            return hit[1]

    def _cache_put(self, okey, data):
        if not self._cache_seconds or len(data) > self._cache_max_object:
            return
        with self._lock:
            self._cache[okey] = (time.monotonic() + self._cache_seconds, data)
            self._cache.move_to_end(okey)
            while len(self._cache) > self._cache_entries:
                self._cache.popitem(last=False)

    def _cache_drop(self, okey):
        with self._lock:
            self._cache.pop(okey, None)

    def _raise_unavailable(self, exc, action):
        raise StorageUnavailable(f"Cloudflare R2 could not {action} the file ({exc.__class__.__name__}).") from exc

    # ---- contract -----------------------------------------------------------------------------
    def put(self, namespace, key, data, content_type=None):
        okey = self._object_key(namespace, key)
        try:
            self._client.put_object(Bucket=self._bucket, Key=okey, Body=bytes(data),
                                    ContentType=content_type or guess_content_type(key))
        except Exception as exc:
            self._raise_unavailable(exc, "store")
        self._cache_drop(okey)

    def get(self, namespace, key):
        okey = self._object_key(namespace, key)
        cached = self._cache_get(okey)
        if cached is not None:
            return cached
        try:
            body = self._client.get_object(Bucket=self._bucket, Key=okey)["Body"]
            data = body.read()
        except Exception as exc:
            if _error_code(exc) in _MISSING_CODES:
                raise StorageNotFound(key)
            self._raise_unavailable(exc, "read")
        self._cache_put(okey, data)
        return data

    def stat(self, namespace, key):
        okey = self._object_key(namespace, key)
        try:
            head = self._client.head_object(Bucket=self._bucket, Key=okey)
        except Exception as exc:
            if _error_code(exc) in _MISSING_CODES:
                return None
            self._raise_unavailable(exc, "look up")
        return ObjectInfo(size=int(head.get("ContentLength", 0)), content_type=head.get("ContentType"))

    def delete(self, namespace, key):
        okey = self._object_key(namespace, key)
        try:
            self._client.delete_object(Bucket=self._bucket, Key=okey)
        except Exception as exc:
            if _error_code(exc) not in _MISSING_CODES:
                self._raise_unavailable(exc, "delete")
        self._cache_drop(okey)

    def list_keys(self, namespace, prefix=""):
        validate_namespace(namespace)
        base = f"{self._prefix}{namespace}/"
        token = None
        while True:
            args = {"Bucket": self._bucket, "Prefix": base + prefix}
            if token:
                args["ContinuationToken"] = token
            try:
                page = self._client.list_objects_v2(**args)
            except Exception as exc:
                self._raise_unavailable(exc, "list")
            for item in page.get("Contents", []):
                yield item["Key"][len(base):]
            if not page.get("IsTruncated"):
                return
            token = page.get("NextContinuationToken")
