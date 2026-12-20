"""Safe restoration of the SQLite database from a verified backup.

Order of events (the live database is not touched until step 5):

 1. take the operation lock (no backup/restore can overlap);
 2. stage the chosen backup (copy from R2 if needed) and VALIDATE it: checksum, size, integrity_check, required tables,
    schema compatible with this version of the application, same page size as the live database;
 3. take a SAFETY BACKUP of the current database (verified; also sent to R2 on a best-effort basis);
 4. close the site for writes: new requests get a 503 "maintenance" page (health checks stay green) and in-flight
    requests are allowed to finish (drained);
 5. apply the backup IN PLACE with SQLite's backup API. That is one atomic, locked transaction on the live database:
    other connections see either the old or the new data, never a mix, and the -wal/-shm files are never deleted.
    (It also keeps WAL mode; plain file replacement while WAL files exist can corrupt a database.)
 6. migrate if the backup is from an older schema, then re-verify the live database (integrity_check + record counts);
 7. any failure in 5-6 puts the safety backup back the same way (ROLLBACK) and re-verifies it;
 8. reopen the site.  If even the rollback fails the site stays closed for writes and the safety file is named in the log.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import threading
import time
from typing import Any, Callable, Mapping

import backup_service as bs
from backup_service import LOGGER, BackupError, BackupBusy, inspect_backup, redact


# ------------------------------------------------------------------------------------------------ maintenance gate
class MaintenanceGate:
    """Counts in-flight requests and, once engaged, refuses new ones. ``flag_path`` lets other processes see it too."""

    STALE_FLAG_S = 15 * 60

    def __init__(self):
        self._cond = threading.Condition()
        self.active = 0
        self.engaged = False
        self.reason = ""
        self.flag_path: str | None = None

    def _flag_active(self) -> bool:
        p = self.flag_path
        if not p or not os.path.exists(p):
            return False
        try:
            if time.time() - os.path.getmtime(p) > self.STALE_FLAG_S:      # a crashed restore must not lock the site forever
                os.remove(p)
                return False
        except OSError:
            return False
        return True

    def is_engaged(self) -> bool:
        return self.engaged or self._flag_active()

    def enter(self) -> bool:
        with self._cond:
            if self.engaged or self._flag_active():
                return False
            self.active += 1
            return True

    def exit(self) -> None:
        with self._cond:
            self.active = max(0, self.active - 1)
            self._cond.notify_all()

    def engage(self, reason: str, drain_timeout: float = 30.0) -> bool:
        """Stop new requests and wait for the running ones. False (and re-opened) if they do not finish in time."""
        with self._cond:
            self.engaged, self.reason = True, reason
            if self.flag_path:
                try:
                    with open(self.flag_path, "w") as fh:
                        fh.write(f"{os.getpid()} {reason}\n")
                except OSError:
                    pass
            drained = self._cond.wait_for(lambda: self.active == 0, timeout=drain_timeout)
            if not drained:
                self._release_locked()
            return drained

    def _release_locked(self):
        self.engaged, self.reason = False, ""
        if self.flag_path:
            try:
                os.remove(self.flag_path)
            except OSError:
                pass

    def release(self) -> None:
        with self._cond:
            self._release_locked()
            self._cond.notify_all()


GATE = MaintenanceGate()
ALLOWED_DURING_MAINTENANCE = {"static", "healthz", "readyz", "backup_routes.status"}


def install_gate(app, backup_dir: str | None = None) -> None:
    """Register the gate as the FIRST before_request hook (so nothing touches the database while it is engaged)."""
    from flask import g, jsonify, make_response, request
    if getattr(app, "_maintenance_gate_installed", False):
        return
    app._maintenance_gate_installed = True
    if backup_dir:
        GATE.flag_path = os.path.join(backup_dir, ".maintenance")

    def _before():
        if GATE.enter():
            g._gate_counted = True
            return None
        if request.endpoint in ALLOWED_DURING_MAINTENANCE:
            return None
        message = "The system is being restored from a backup and will be back in a minute. Nothing you did was lost."
        if request.path.startswith("/api/") or "application/json" in (request.headers.get("Accept") or ""):
            resp = make_response(jsonify({"error": "maintenance", "message": message}), 503)
        else:
            resp = make_response(f"<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=15><title>Maintenance</title>"
                                 f"<body style='font-family:sans-serif;max-width:32em;margin:4em auto'><h2>Back in a minute</h2><p>{message}</p></body>", 503)
        resp.headers["Retry-After"] = "20"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    def _teardown(_exc):
        if g.pop("_gate_counted", False):
            GATE.exit()

    app.before_request_funcs.setdefault(None, []).insert(0, _before)
    app.teardown_request_funcs.setdefault(None, []).append(_teardown)


# ------------------------------------------------------------------------------------------------ validation
def code_schema() -> tuple[int, set[str]]:
    """(highest schema version, names of all migration steps) this build of the application knows."""
    import db
    return len(db.MIGRATIONS) + len(db.STEPS), {name for name, _ in db.STEPS}


def schema_problems(report: dict, code_version: int, code_steps: set[str]) -> list[str]:
    problems = []
    version = report.get("schema_version")
    if isinstance(version, int) and version > code_version:
        problems.append(f"the backup has schema version {version}, newer than this application understands ({code_version}); "
                        "deploy the newer application version first")
    unknown = sorted(set(report.get("schema_steps") or []) - code_steps)
    if unknown:
        problems.append("the backup was made by a newer application version (unknown migration steps: " + ", ".join(unknown[:4]) + ")")
    return problems


def live_page_size(live_path: str) -> int | None:
    if not os.path.isfile(live_path):
        return None
    c = sqlite3.connect(live_path, timeout=30)
    try:
        return c.execute("PRAGMA page_size").fetchone()[0]
    finally:
        c.close()


def validate_for_restore(path: str, *, config: bs.BackupConfig, expected_sha256: str | None, expected_size: int | None,
                         require_checksum: bool = True, schema: tuple[int, set[str]] | None = None) -> dict:
    """Everything that must be true BEFORE production data is replaced. Returns the report; raises BackupError if not."""
    report = inspect_backup(path, required_tables=config.required_tables, min_bytes=config.min_backup_bytes,
                            expected_size=expected_size, expected_sha256=expected_sha256)
    problems = list(report["problems"])
    report["checksum_verified"] = bool(expected_sha256)
    if require_checksum and not expected_sha256:
        problems.append("no recorded SHA-256 checksum exists for this backup, so it cannot be proven intact")
    if not problems:
        version, steps = schema or code_schema()
        problems += schema_problems(report, version, steps)
        live_ps = live_page_size(config.db_path)
        if live_ps and report.get("page_size") and live_ps != report["page_size"]:
            problems.append(f"page size differs from the live database ({report['page_size']} vs {live_ps}); an in-place restore is not possible")
    report["problems"] = problems
    if problems:
        raise bs.BackupVerificationError(problems)
    return report


# ------------------------------------------------------------------------------------------------ apply / rollback
def apply_in_place(src_path: str, live_path: str, *, busy_s: float = 30.0, want_wal: bool = True) -> None:
    """Make ``live_path`` identical to ``src_path`` using SQLite's backup API (one atomic step, destination locked)."""
    was_wal = False
    if os.path.exists(live_path):
        probe = sqlite3.connect(live_path, timeout=busy_s)
        try:
            was_wal = str(probe.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        finally:
            probe.close()
    src = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=busy_s)
    try:
        dst = sqlite3.connect(live_path, timeout=busy_s)
        try:
            src.backup(dst)
            if want_wal and (was_wal or not os.path.exists(live_path + "-wal")):
                if str(dst.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal":
                    dst.execute("PRAGMA journal_mode=WAL")
            try:
                dst.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
        finally:
            dst.close()
    finally:
        src.close()


def verify_live(live_path: str, expected_counts: Mapping[str, int] | None, required_tables) -> list[str]:
    problems = []
    conn = sqlite3.connect(live_path, timeout=30)
    try:
        verdict = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        if verdict != "ok":
            problems.append(f"integrity_check: {verdict[:200]}")
            return problems
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        problems += [f"missing table {t}" for t in required_tables if t not in tables]
        for t, expected in (expected_counts or {}).items():
            if t in tables:
                actual = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                if actual != expected:
                    problems.append(f"{t}: {actual} rows after restore, expected {expected}")
        if str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() != "wal" and os.environ.get("SQLITE_WAL", "1") != "0":
            conn.execute("PRAGMA journal_mode=WAL")
    except sqlite3.Error as exc:
        problems.append(f"live database could not be read ({exc})")
    finally:
        conn.close()
    return problems


def _migrate_if_needed(live_path: str) -> None:
    import db
    if os.path.abspath(live_path) != os.path.abspath(db.DB_PATH):
        return
    conn = db._sqlite_connect(track=False)
    try:
        if db._migration_work_needed(conn):
            db._run_migrations_with_lock(conn)
            conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------------------------------------------ staging
def stage_backup(manager: bs.BackupManager, name: str, source: str) -> tuple[str, str | None, int | None, bool]:
    """Return (path_to_validate, expected_sha256, expected_size, is_temporary_copy)."""
    if source == "local":
        path = manager.path(name)
        if not os.path.isfile(path):
            raise BackupError("stage", "that backup file is not on the server disk")
        m = bs.read_json(manager.manifest_path(name), {}) or {}
        return path, m.get("sha256"), m.get("size_bytes"), False
    if source != "r2" or not manager.store:
        raise BackupError("stage", "R2 is not configured, so that backup cannot be fetched")
    staging = os.path.join(manager.cfg.backup_dir, "staging")
    os.makedirs(staging, exist_ok=True)
    dest = os.path.join(staging, name)
    partial = dest + ".partial"
    try:
        head = manager.store.head(name)
        meta = {str(k).lower(): v for k, v in (head.get("Metadata") or {}).items()}
        expected_sha = meta.get("sha256")
        expected_size = head.get("ContentLength")
        if not expected_sha:
            remote_manifest = manager.store.get_manifest(name) or {}
            expected_sha = remote_manifest.get("sha256")
        free = shutil.disk_usage(staging).free
        if expected_size and free < expected_size * 3 + manager.cfg.min_free_bytes:
            raise BackupError("stage", "not enough free disk space to download that backup and keep a safety copy")
        manager.store.download(name, partial)
        os.replace(partial, dest)
    except BackupError:
        raise
    except Exception as exc:
        raise BackupError("stage", redact(f"could not fetch the backup from R2: {type(exc).__name__}: {exc}")) from exc
    finally:
        try:
            os.remove(partial)
        except OSError:
            pass
    return dest, expected_sha, expected_size, True


# ------------------------------------------------------------------------------------------------ the restore
def restore_backup(manager: bs.BackupManager, name: str, source: str = "local", *, actor: str | None = None, gate: MaintenanceGate = GATE,
                   drain_timeout: float = 30.0, require_checksum: bool = True, hooks: Mapping[str, Callable[[], None]] | None = None,
                   migrate: bool = True, schema: tuple[int, set[str]] | None = None) -> dict:
    """Restore ``name``. Never raises: returns {'ok', 'stage', 'message', 'rolled_back', 'safety_backup', ...}.
    ``hooks`` exists only so tests can inject a failure ('after_apply', 'after_migrate') and exercise the rollback."""
    hooks = hooks or {}
    cfg = manager.cfg
    out: dict[str, Any] = {"ok": False, "stage": "start", "message": "", "rolled_back": False, "safety_backup": None, "name": name,
                           "source": source, "actor": actor}
    if not bs.NAME_RE.match(name):
        out.update(stage="validate", message="not a valid backup name")
        return out
    try:
        lock = manager.operation().__enter__()
    except BackupBusy as exc:
        out.update(stage="busy", message=exc.message)
        return out
    began = manager.clock()
    staged_tmp: str | None = None
    engaged = False
    try:
        manager.status.set_current("restore", name=name, step="validating")
        LOGGER.warning("restore requested name=%s source=%s by=%s", name, source, actor)

        out["stage"] = "stage"
        path, sha, size, is_tmp = stage_backup(manager, name, source)
        staged_tmp = path if is_tmp else None

        out["stage"] = "validate"
        report = validate_for_restore(path, config=cfg, expected_sha256=sha, expected_size=size, require_checksum=require_checksum, schema=schema)
        out["validated"] = {k: report.get(k) for k in ("size_bytes", "sha256", "integrity", "table_count", "schema_version", "counts")}

        had_live = os.path.isfile(cfg.db_path)
        safety, safety_report = None, {}
        if had_live:
            out["stage"] = "safety_backup"
            manager.status.set_current("restore", name=name, step="safety backup")
            safety = manager.snapshot("pre-restore")
            out["safety_backup"] = safety["name"]
            LOGGER.warning("safety backup taken before restore: %s", safety["name"])
            if manager.store:
                try:
                    manager.upload(safety)
                except BackupError as exc:                        # local copy exists and is verified; a failed upload is not fatal here
                    LOGGER.warning("safety backup was not uploaded: %s", exc.message)
            safety_report = inspect_backup(manager.path(safety["name"]), required_tables=cfg.required_tables, min_bytes=cfg.min_backup_bytes)
        else:
            LOGGER.warning("there is no live database (fresh disk?): restoring without a safety backup, nothing can be lost")

        out["stage"] = "maintenance"
        manager.status.set_current("restore", name=name, step="applying")
        if not gate.engage(f"restoring {name}", drain_timeout):
            raise BackupError("maintenance", "the site is still busy with requests, so the restore was not started. Nothing was changed; try again shortly.")
        engaged = True

        out["stage"] = "apply"
        try:
            apply_in_place(path, cfg.db_path)
            if hooks.get("after_apply"):
                hooks["after_apply"]()
            out["stage"] = "migrate"
            if migrate:
                _migrate_if_needed(cfg.db_path)
            if hooks.get("after_migrate"):
                hooks["after_migrate"]()
            out["stage"] = "verify"
            problems = verify_live(cfg.db_path, report.get("counts"), cfg.required_tables)
            if problems:
                raise BackupError("verify", "; ".join(problems))
        except Exception as exc:
            failure = exc.message if isinstance(exc, BackupError) else redact(f"{type(exc).__name__}: {exc}")
            LOGGER.error("restore FAILED at %s (%s); rolling back to %s", out["stage"], failure, safety["name"] if safety else "nothing (no previous database)")
            out.update(message=f"The restore failed at the '{out['stage']}' step ({failure}).")
            if safety is None:                                    # nothing existed before: leave nothing half-made behind
                for ext in ("", "-wal", "-shm"):
                    try:
                        os.remove(cfg.db_path + ext)
                    except OSError:
                        pass
                out.update(stage="failed_clean")
                out["message"] += " No database was created."
                return out
            try:
                apply_in_place(manager.path(safety["name"]), cfg.db_path)
                back = verify_live(cfg.db_path, safety_report.get("counts"), cfg.required_tables)
                if back:
                    raise BackupError("rollback", "; ".join(back))
                out.update(rolled_back=True, stage="rolled_back")
                out["message"] += " Your previous data was put back automatically and checked."
                LOGGER.warning("rollback complete; live database verified")
                gate.release()
                engaged = False
            except Exception as rb:
                out.update(stage="rollback_failed")
                out["message"] += (" The automatic rollback ALSO failed; the site stays closed for changes. "
                                   f"Your data is safe in {safety['name']} (backups/sqlite).")
                LOGGER.critical("ROLLBACK FAILED (%s). Safety backup: %s. Site left in maintenance mode.", redact(rb), safety["name"])
            return out
        out.update(ok=True, stage="done", message="Database restored and verified. A safety copy of the previous data was kept.")
        LOGGER.warning("restore complete name=%s; live database verified", name)
        return out
    except BackupError as exc:
        # out["stage"] already names the step that was running (stage / validate / safety_backup / maintenance)
        prefix = "This backup failed validation and was NOT restored: " if out["stage"] == "validate" else ""
        out.update(ok=False, message=prefix + exc.message)
        LOGGER.error("restore refused/failed stage=%s: %s", out["stage"], exc.message)
        return out
    except Exception as exc:
        out.update(ok=False, message=redact(f"{type(exc).__name__}: {exc}"))
        LOGGER.error("restore failed unexpectedly at %s: %s", out["stage"], out["message"])
        return out
    finally:
        if engaged and out["stage"] != "rollback_failed":
            gate.release()
        if staged_tmp:
            try:
                os.remove(staged_tmp)
            except OSError:
                pass
        entry = {"ok": out["ok"], "name": name, "kind": "restore", "stage": out["stage"], "message": out["message"], "rolled_back": out["rolled_back"],
                 "safety_backup": out["safety_backup"], "started_at": bs.iso(began), "finished_at": bs.iso(manager.clock()), "actor": actor}
        manager.status.record_run(entry)
        manager.status.update(current=None, last_restore=entry)
        lock.__exit__(None, None, None)
