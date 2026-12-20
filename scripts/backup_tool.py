#!/usr/bin/env python3
"""Backup / recovery from the command line (Render Shell, or a one-off job). Works even when the web app cannot start.

    python scripts/backup_tool.py status                 # configuration (no secrets), last runs, what exists
    python scripts/backup_tool.py list                   # every backup on the disk and in R2
    python scripts/backup_tool.py backup                 # take, verify and upload a backup now
    python scripts/backup_tool.py check-r2               # can we read the R2 bucket?
    python scripts/backup_tool.py verify NAME [--r2]     # re-check a backup (checksum, size, integrity, schema)
    python scripts/backup_tool.py retention              # apply 30 daily + 12 monthly now
    python scripts/backup_tool.py restore NAME [--r2] [--yes]
                                                         # validate, safety-backup, apply, verify, roll back on failure

Uses the same environment as the web service (DATA_DIR, BACKUP_R2_*). Exit code 0 = success.
For a restore with the site stopped (recommended after a disk loss), suspend the web service in the Render dashboard first.
"""
import argparse
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import backup_restore as br          # noqa: E402
import backup_service as bs          # noqa: E402


def _manager():
    m = bs.get_manager()
    br.GATE.flag_path = os.path.join(m.cfg.backup_dir, ".maintenance")      # a running web process honours the same flag
    return m


def cmd_status(a):
    m = _manager()
    st = m.status.read()
    print(f"database         : {m.cfg.db_path} ({'exists' if os.path.isfile(m.cfg.db_path) else 'MISSING'})")
    print(f"backup folder    : {m.cfg.backup_dir}")
    print(f"R2               : {'configured, bucket ' + m.cfg.r2.bucket + ', folder ' + m.cfg.r2.prefix if m.cfg.r2 else 'NOT configured (server disk only)'}")
    print(f"retention        : {m.cfg.daily_keep} daily + {m.cfg.monthly_keep} monthly (local copies kept with R2: {m.cfg.local_keep})")
    for label, key in (("last success", "last_success"), ("last failure", "last_failure"), ("last restore", "last_restore")):
        e = st.get(key)
        print(f"{label:<17}: " + (f"{e.get('finished_at')}  {e.get('name') or ''}  {e.get('stage')}  {e.get('message') or ''}" if e else "-"))
    print(f"running now      : {'yes' if m.busy() else 'no'}")
    return 0


def cmd_list(a):
    cat = _manager().catalogue()
    if cat["remote_error"]:
        print("R2 could not be read:", cat["remote_error"], file=sys.stderr)
    for e in cat["items"]:
        where = "+".join(w for w, on in (("disk", e["local"]), ("r2", e["remote"])) if on)
        print(f"{e['name']}  {e['size'] or 0:>12,} B  {where:<8} {e['status']}")
    if not cat["items"]:
        print("(no backups)")
    return 0


def cmd_backup(a):
    r = _manager().run_backup("manual", actor="cli")
    print(("OK: " if r["ok"] else "FAILED: ") + (r.get("name") or "") + "  " + r["message"])
    return 0 if r["ok"] else 1


def cmd_check_r2(a):
    m = _manager()
    if not m.store:
        print("R2 is not configured (BACKUP_R2_ACCOUNT_ID / _ACCESS_KEY_ID / _SECRET_ACCESS_KEY / _BUCKET).")
        return 1
    try:
        n = len(m.store.list())
    except Exception as exc:
        print("R2 FAILED:", bs.redact(f"{type(exc).__name__}: {exc}"))
        return 1
    print(f"R2 OK: bucket {m.cfg.r2.bucket} readable, {n} backup(s) under {m.cfg.r2.prefix}")
    return 0


def cmd_verify(a):
    m = _manager()
    path, sha, size, tmp = br.stage_backup(m, a.name, "r2" if a.r2 else "local")
    try:
        rep = br.validate_for_restore(path, config=m.cfg, expected_sha256=sha, expected_size=size)
        print(f"VALID: {a.name}  {rep['size_bytes']:,} B  sha256 {rep['sha256'][:16]}…  integrity ok  {rep['table_count']} tables  counts {rep.get('counts')}")
        return 0
    except bs.BackupError as exc:
        print("INVALID:", exc.message)
        return 1
    finally:
        if tmp:
            os.remove(path)


def cmd_retention(a):
    print(_manager().apply_retention())
    return 0


def cmd_restore(a):
    m = _manager()
    print(f"About to restore {a.name} ({'R2' if a.r2 else 'server disk'}) over {m.cfg.db_path}.")
    print("This replaces the data of EVERY school with the data in that backup. A safety copy is taken first (if a database exists).")
    if not a.yes and input("Type RESTORE to continue: ").strip() != "RESTORE":
        print("Cancelled.")
        return 2
    r = br.restore_backup(m, a.name, "r2" if a.r2 else "local", actor="cli")
    print(("OK: " if r["ok"] else "FAILED: ") + r["message"])
    if r.get("safety_backup"):
        print("Safety copy of the previous data:", r["safety_backup"])
    if r.get("rolled_back"):
        print("The previous data was put back and verified.")
    return 0 if r["ok"] else 1


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("status", cmd_status), ("list", cmd_list), ("backup", cmd_backup), ("check-r2", cmd_check_r2), ("retention", cmd_retention)):
        sub.add_parser(name).set_defaults(fn=fn)
    for name, fn in (("verify", cmd_verify), ("restore", cmd_restore)):
        p = sub.add_parser(name)
        p.add_argument("name")
        p.add_argument("--r2", action="store_true", help="fetch it from R2 instead of the server disk")
        if name == "restore":
            p.add_argument("--yes", action="store_true", help="do not ask for the RESTORE confirmation")
        p.set_defaults(fn=fn)
    args = ap.parse_args()
    try:
        return args.fn(args)
    except bs.BackupError as exc:
        print("ERROR:", exc.message)
        return 1


if __name__ == "__main__":
    sys.exit(main())
