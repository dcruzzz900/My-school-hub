#!/usr/bin/env python3
"""Cloudflare R2 cut-over tool (V149).

  check    write / read / delete a probe object, proving the R2 credentials and bucket work
  migrate  copy existing local files (data directory) into R2. Never deletes anything locally. Safe to re-run.
  verify   prove every file the database points at exists in R2 (and that local copies match)

R2 settings come from the environment (see R2_ENV.example). STORAGE_BACKEND is forced to r2 here.
  python scripts/storage_tool.py check
  python scripts/storage_tool.py migrate --dry-run
  python scripts/storage_tool.py migrate
  python scripts/storage_tool.py verify
"""
import argparse
import json
import os
import sys
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import file_storage as fs  # noqa: E402
from file_storage import (ALL_NAMESPACES, NS_CUSTOM_FILES, NS_LOGOS, NS_MATERIALS, NS_PARENT_PHOTOS, NS_SIGNATURES,  # noqa: E402
                          NS_STAFF_DOCUMENTS, NS_STAFF_PHOTOS, NS_STUDENT_PHOTOS, StorageError, StorageKeyError,
                          validate_key)
from file_storage.local import LocalStorage  # noqa: E402

LOGO_PREFIX = "school_logo_"      # the logo folder is the data directory itself: only ever touch our own logo files


def run_check(storage, out=print):
    key = f"probe-{uuid.uuid4().hex}.txt"
    payload = b"school-result-system storage probe"
    try:
        storage.put(NS_CUSTOM_FILES, key, payload, "text/plain")
        ok_read = storage.get(NS_CUSTOM_FILES, key) == payload
        info = storage.stat(NS_CUSTOM_FILES, key)
        storage.delete(NS_CUSTOM_FILES, key)
        gone = storage.stat(NS_CUSTOM_FILES, key) is None
    except StorageError as exc:
        out(f"FAIL  storage error: {exc}")
        return False
    good = ok_read and info is not None and info.size == len(payload) and gone
    out("PASS  write, read, stat, delete all work" if good else "FAIL  probe round-trip did not match")
    return good


def local_keys(local, namespace):
    prefix = LOGO_PREFIX if namespace == NS_LOGOS else ""
    for key in local.list_keys(namespace, prefix):
        try:
            validate_key(key)
        except StorageKeyError:
            yield key, False
            continue
        yield key, True


def migrate(local, remote, namespaces=ALL_NAMESPACES, dry_run=False, out=print):
    totals = {"copied": 0, "already_there": 0, "invalid_name": 0, "failed": 0}
    for ns in namespaces:
        for key, valid in local_keys(local, ns):
            if not valid:
                totals["invalid_name"] += 1
                out(f"SKIP  {ns}/{key!r}: name not allowed in storage")
                continue
            try:
                data = local.get(ns, key)
                info = remote.stat(ns, key)
                if info is not None and info.size == len(data):
                    totals["already_there"] += 1
                    continue
                if dry_run:
                    out(f"WOULD COPY  {ns}/{key}  ({len(data)} bytes)")
                    totals["copied"] += 1
                    continue
                remote.put(ns, key, data)
                if remote.get(ns, key) != data:                     # read back and compare: never trust a silent partial write
                    raise StorageError("read-back did not match")
                totals["copied"] += 1
                out(f"COPIED  {ns}/{key}  ({len(data)} bytes)")
            except StorageError as exc:
                totals["failed"] += 1
                out(f"FAIL  {ns}/{key}: {exc}")
    return totals


def db_references(conn):
    """(namespace, key, description) for every file the database says should exist."""
    refs = []
    def rows(sql):
        return conn.execute(sql).fetchall()
    for r in rows("SELECT id, logo_filename FROM schools WHERE logo_filename IS NOT NULL AND logo_filename <> ''"):
        refs.append((NS_LOGOS, r[1], f"school {r[0]} logo"))
    for r in rows("SELECT id, photo_filename FROM students WHERE photo_filename IS NOT NULL AND photo_filename <> ''"):
        refs.append((NS_STUDENT_PHOTOS, r[1], f"student {r[0]} photo"))
    for r in rows("SELECT id, photo_filename FROM users WHERE photo_filename IS NOT NULL AND photo_filename <> ''"):
        refs.append((NS_STAFF_PHOTOS, r[1], f"staff {r[0]} photo"))
    for r in rows("SELECT id, signature_filename FROM users WHERE signature_filename IS NOT NULL AND signature_filename <> ''"):
        refs.append((NS_SIGNATURES, r[1], f"staff {r[0]} signature"))
    for r in rows("SELECT id, photo_filename FROM parent_accounts WHERE photo_filename IS NOT NULL AND photo_filename <> ''"):
        refs.append((NS_PARENT_PHOTOS, r[1], f"parent {r[0]} photo"))
    for r in rows("SELECT id, school_id, user_id, stored_filename FROM staff_documents"):
        refs.append((NS_STAFF_DOCUMENTS, f"{r[1]}/{r[2]}/{r[3]}", f"staff document {r[0]}"))
    for r in rows("SELECT id, school_id, filename FROM materials WHERE filename IS NOT NULL AND filename <> ''"):
        refs.append((NS_MATERIALS, f"{r[1]}/{r[2]}", f"material {r[0]}"))
    for r in rows("SELECT v.id, v.value FROM custom_field_values v JOIN custom_fields f ON f.id=v.field_id WHERE f.field_type='file' AND v.value IS NOT NULL"):
        try:
            stored = json.loads(r[1]).get("stored")
        except (ValueError, AttributeError):
            continue
        if stored:
            refs.append((NS_CUSTOM_FILES, stored, f"custom-field file {r[0]}"))
    return refs


def verify(storage, references, out=print):
    missing = []
    for ns, key, what in references:
        try:
            present = storage.stat(ns, key) is not None
        except StorageKeyError:
            present = False
        if not present:
            missing.append((ns, key, what))
            out(f"MISSING  {ns}/{key}  ({what})")
    out(f"checked {len(references)} database reference(s); {len(missing)} missing")
    return missing


def _remote_from_env():
    env = dict(os.environ, STORAGE_BACKEND="r2")
    env.pop("STORAGE_LOCAL_FALLBACK", None)
    return fs.build_storage({}, env)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "migrate", "verify"])
    ap.add_argument("--dry-run", action="store_true", help="migrate: list what would be copied, change nothing")
    ap.add_argument("--data-dir", default=os.environ.get("DATA_DIR") or os.path.join(ROOT, "instance"),
                    help="local data directory that holds the existing uploads (default: DATA_DIR or ./instance)")
    ap.add_argument("--no-db", action="store_true", help="verify: skip the database cross-check")
    args = ap.parse_args(argv)
    try:
        remote = _remote_from_env()
    except StorageError as exc:
        print(f"CONFIG ERROR: {exc}")
        return 2
    if args.command == "check":
        return 0 if run_check(remote) else 1
    local = LocalStorage(fs.default_roots(args.data_dir), flat_namespaces={NS_LOGOS})
    if args.command == "migrate":
        totals = migrate(local, remote, dry_run=args.dry_run)
        print(json.dumps(totals))
        return 1 if totals["failed"] else 0
    problems = 0
    if not args.no_db:
        os.environ["DATA_DIR"] = args.data_dir
        import db
        conn = db.get_db()
        try:
            problems += len(verify(remote, db_references(conn)))
        finally:
            conn.close()
    for ns in ALL_NAMESPACES:                                       # local files that never reached R2
        for key, valid in local_keys(local, ns):
            if valid and remote.stat(ns, key) is None:
                problems += 1
                print(f"NOT IN R2  {ns}/{key}")
    print("VERIFY PASSED" if not problems else f"VERIFY FAILED ({problems} problem(s))")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
