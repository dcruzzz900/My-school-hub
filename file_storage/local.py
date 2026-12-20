"""Local-disk backend: standalone installations, offline schools and the default for development.

Each namespace maps to the folder the application already used before V149, so existing files keep
working untouched.
"""
import os
import secrets

from .base import (FileStorage, ObjectInfo, StorageNotFound, StorageKeyError, StorageUnavailable,
                   guess_content_type, validate_key, validate_namespace)


class LocalStorage(FileStorage):
    name = "local"

    def __init__(self, roots, flat_namespaces=()):
        """roots: {namespace: directory}. flat_namespaces: namespaces whose directory is shared with
        other things (the logo folder is the data directory itself) and must never be walked recursively."""
        self._roots = {ns: os.path.abspath(path) for ns, path in roots.items()}
        self._flat = set(flat_namespaces)

    def _root(self, namespace):
        validate_namespace(namespace)
        try:
            return self._roots[namespace]
        except KeyError:
            raise StorageKeyError(f"Namespace {namespace!r} is not configured for local storage.")

    def _path(self, namespace, key):
        root = self._root(namespace)
        validate_key(key)
        path = os.path.abspath(os.path.join(root, *key.split("/")))
        if os.path.commonpath([root, path]) != root or path == root:
            raise StorageKeyError("Invalid storage key.")
        return path

    def put(self, namespace, key, data, content_type=None):
        path = self._path(namespace, key)
        folder = os.path.dirname(path)
        tmp = os.path.join(folder, f".tmp-{secrets.token_hex(8)}")
        try:
            os.makedirs(folder, exist_ok=True)
            with open(tmp, "wb") as fh:
                fh.write(data)
            os.replace(tmp, path)                      # atomic: readers never see half a file
        except OSError as exc:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise StorageUnavailable(f"Could not write file: {exc.__class__.__name__}") from exc

    def get(self, namespace, key):
        path = self._path(namespace, key)
        try:
            with open(path, "rb") as fh:
                return fh.read()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            raise StorageNotFound(key)
        except OSError as exc:
            raise StorageUnavailable(f"Could not read file: {exc.__class__.__name__}") from exc

    def stat(self, namespace, key):
        path = self._path(namespace, key)
        try:
            if not os.path.isfile(path):
                return None
            return ObjectInfo(size=os.path.getsize(path), content_type=guess_content_type(key))
        except OSError:
            return None

    def delete(self, namespace, key):
        path = self._path(namespace, key)
        try:
            os.remove(path)
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
            pass
        except OSError as exc:
            raise StorageUnavailable(f"Could not delete file: {exc.__class__.__name__}") from exc

    def list_keys(self, namespace, prefix=""):
        root = self._root(namespace)
        if not os.path.isdir(root):
            return
        if namespace in self._flat:
            for name in sorted(os.listdir(root)):
                if name.startswith(prefix) and os.path.isfile(os.path.join(root, name)) and not name.startswith(".tmp-"):
                    yield name
            return
        for base, _dirs, files in os.walk(root):
            for name in sorted(files):
                if name.startswith(".tmp-"):
                    continue
                rel = os.path.relpath(os.path.join(base, name), root).replace(os.sep, "/")
                if rel.startswith(prefix):
                    yield rel

    def local_path(self, namespace, key):
        path = self._path(namespace, key)
        return path if os.path.isfile(path) else None
