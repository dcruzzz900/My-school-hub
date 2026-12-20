"""Migration helper: read from R2 first, then from the old local folders; write only to R2.

Switch it on with STORAGE_LOCAL_FALLBACK=1 during the cut-over so files that have not been copied
yet keep working, then switch it off once ``scripts/storage_tool.py verify`` passes.
"""
from .base import FileStorage, StorageNotFound


class FallbackStorage(FileStorage):
    name = "r2+local-fallback"

    def __init__(self, primary, secondary):
        self.primary, self.secondary = primary, secondary

    def put(self, namespace, key, data, content_type=None):
        self.primary.put(namespace, key, data, content_type)

    def get(self, namespace, key):
        try:
            return self.primary.get(namespace, key)
        except StorageNotFound:
            return self.secondary.get(namespace, key)

    def stat(self, namespace, key):
        return self.primary.stat(namespace, key) or self.secondary.stat(namespace, key)

    def delete(self, namespace, key):
        self.primary.delete(namespace, key)
        self.secondary.delete(namespace, key)        # a stale local copy must not resurrect a deleted file

    def list_keys(self, namespace, prefix=""):
        seen = set()
        for source in (self.primary, self.secondary):
            for key in source.list_keys(namespace, prefix):
                if key not in seen:
                    seen.add(key)
                    yield key

    # local_path stays None on purpose: a stale local copy of a re-uploaded logo must never shadow R2.
