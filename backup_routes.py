"""Super-Admin backup dashboard routes.

Backups hold EVERY school's data (one shared database), so everything here is platform/Super-Admin only: a school admin can
neither see, download nor restore a backup. Restoring needs the admin's password again plus the typed word RESTORE.
"""
from __future__ import annotations

import os
import threading
import time
from functools import wraps

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.security import check_password_hash

import backup_restore as br
import backup_scheduler as sched
import backup_service as bs
from backup_service import LOGGER, redact

backup_bp = Blueprint("backup_routes", __name__)

CONFIRM_WORD = "RESTORE"
_FAIL_WINDOW_S, _FAIL_MAX = 15 * 60, 5
_failures: dict[int, list[float]] = {}
_failures_lock = threading.Lock()


def _platform_only(fn):
    @wraps(fn)
    def wrapped(*a, **kw):
        if not session.get("platform_admin_id"):
            return redirect(url_for("platform_login"))
        return fn(*a, **kw)
    return wrapped


def _audit(action: str, details: str) -> None:
    try:
        from db import get_db, log_audit
        conn = get_db()
        try:
            log_audit(conn, "platform_admin", session.get("platform_admin_name"), action, details=redact(details)[:500])
        finally:
            conn.close()
    except Exception as exc:                                   # an audit problem must not block the operation
        LOGGER.warning("audit entry could not be written: %s", redact(exc))


def size_label(n) -> str:
    if n is None:
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def when_label(dt) -> str:
    return dt.strftime("%d %b %Y, %H:%M:%S UTC") if dt else "-"


def _parse_iso(value):
    import datetime as dt
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def _scheduler_info(manager, status: dict) -> dict:
    enabled, reason = sched.scheduler_enabled()
    s = status.get("scheduler") or {}
    if not enabled:
        return {"state": "disabled", "text": f"Not running ({reason})", "ok": False}
    pid, last = s.get("pid"), _parse_iso(s.get("last_check"))
    fresh = last and (bs.utcnow() - last).total_seconds() < 5 * 60
    alive = True
    if isinstance(pid, int) and pid != os.getpid():
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
        except PermissionError:
            pass
    if s.get("state") == "active" and fresh and alive:
        nxt = _parse_iso(s.get("next_run_at"))
        due = nxt and nxt <= bs.utcnow()
        return {"state": "active", "ok": True, "text": f"Active. Daily at {s.get('daily_at', '02:00 UTC')}. "
                f"{'A backup is due now.' if due else 'Next backup: ' + when_label(nxt)}"}
    return {"state": "starting", "ok": False, "text": "Not reporting yet. It starts a minute or so after the app boots; if this stays, check the logs."}


def dashboard_context() -> dict:
    manager = bs.get_manager()
    status = manager.status.read()
    cat = manager.catalogue()
    items = []
    for e in cat["items"]:
        up = e["upload_status"]
        if e["kind"] == "pre-restore":
            label, tone = "Safety copy (before a restore)", "muted"
        elif e["status"] == "remote_only":
            label, tone = "In R2 only", "ok"
        elif up == "confirmed":
            label, tone = "Verified, stored in R2", "ok"
        elif up == "not_configured":
            label, tone = "Verified, server disk only", "warn"
        elif up == "failed":
            label, tone = "Verified locally, R2 upload FAILED", "bad"
        else:
            label, tone = "Verified locally, upload pending", "warn"
        items.append({**e, "size_label": size_label(e.get("size")), "when": when_label(e.get("created_at")), "status_label": label, "tone": tone,
                      "sha_short": (e.get("sha256") or "")[:12], "restorable": True,
                      "source": "local" if e["local"] else "r2", "where": " + ".join(w for w, on in (("server disk", e["local"]), ("R2", e["remote"])) if on)})
    free = None
    try:
        import shutil
        free = shutil.disk_usage(manager.cfg.backup_dir).free
    except OSError:
        pass
    runs = [{**r, "when": when_label(_parse_iso(r.get("finished_at")))} for r in manager.status.runs(15)]
    return {
        "backups": items, "remote_error": cat["remote_error"] or (f"R2 is configured but cannot be used: {manager.store_error}" if manager.store_error else None), "remote_configured": cat["remote_configured"],
        "bucket": manager.cfg.r2.bucket if manager.cfg.r2 else None, "prefix": manager.cfg.r2.prefix if manager.cfg.r2 else None,
        "daily_keep": manager.cfg.daily_keep, "monthly_keep": manager.cfg.monthly_keep, "local_keep": manager.cfg.local_keep,
        "current": manager.current(), "last_success": status.get("last_success"), "last_failure": status.get("last_failure"),
        "last_restore": status.get("last_restore"), "scheduler": _scheduler_info(manager, status), "runs": runs,
        "free_label": size_label(free), "confirm_word": CONFIRM_WORD,
        "last_success_when": when_label(_parse_iso((status.get("last_success") or {}).get("finished_at"))),
        "last_failure_when": when_label(_parse_iso((status.get("last_failure") or {}).get("finished_at"))),
    }


def start_manual_backup() -> bool:
    manager = bs.get_manager()
    started = manager.start_background("manual", actor=session.get("platform_admin_name"))
    _audit("database_backup_started" if started else "database_backup_skipped", "Manual backup requested" if started else "A backup was already running")
    return started


# ------------------------------------------------------------------------------------------------ routes
@backup_bp.route("/platform/backups/status")
@_platform_only
def status():
    manager = bs.get_manager()
    data = manager.status.read()
    return jsonify({"current": manager.current(), "last_success": data.get("last_success"), "last_failure": data.get("last_failure"),
                    "last_restore": data.get("last_restore"), "maintenance": br.GATE.is_engaged()})


@backup_bp.route("/platform/backups/file/<name>")
@_platform_only
def download(name):
    manager = bs.get_manager()
    if not bs.NAME_RE.match(name) or os.path.basename(name) != name or not os.path.isfile(manager.path(name)):
        abort(404)
    _audit("database_backup_downloaded", f"Downloaded {name}")
    return send_from_directory(manager.cfg.backup_dir, name, as_attachment=True)


@backup_bp.route("/platform/backups/restore/<name>")
@_platform_only
def restore_confirm(name):
    manager = bs.get_manager()
    if not bs.NAME_RE.match(name):
        abort(404)
    source = "local" if os.path.isfile(manager.path(name)) else "r2"
    if source == "r2" and not any(e["name"] == name for e in manager.remote_entries()[0]):
        abort(404)
    preview = None
    if source == "local":
        m = bs.read_json(manager.manifest_path(name), {}) or {}
        try:
            report = br.validate_for_restore(manager.path(name), config=manager.cfg, expected_sha256=m.get("sha256"), expected_size=m.get("size_bytes"))
            preview = {"ok": True, "counts": report.get("counts", {}), "tables": report.get("table_count"), "sha": report.get("sha256", "")[:16]}
        except bs.BackupError as exc:
            preview = {"ok": False, "problems": getattr(exc, "problems", [exc.message])}
    return render_template("platform_backup_restore.html", name=name, source=source, when=when_label(bs.parse_name(name)), preview=preview,
                           confirm_word=CONFIRM_WORD, kind=bs.kind_of_name(name))


def _too_many_failures(admin_id: int) -> bool:
    now = time.time()
    with _failures_lock:
        recent = [t for t in _failures.get(admin_id, []) if now - t < _FAIL_WINDOW_S]
        _failures[admin_id] = recent
        return len(recent) >= _FAIL_MAX


def _note_failure(admin_id: int) -> None:
    with _failures_lock:
        _failures.setdefault(admin_id, []).append(time.time())


def _restore_worker(manager, name, source, actor):
    result = br.restore_backup(manager, name, source, actor=actor)
    try:
        from db import get_db, log_audit
        conn = get_db()
        try:
            action = "database_restored" if result["ok"] else ("database_restore_rolled_back" if result["rolled_back"] else "database_restore_failed")
            log_audit(conn, "platform_admin", actor, action, details=redact(f"{name}: {result['message']} (safety backup: {result.get('safety_backup')})")[:500])
        finally:
            conn.close()
    except Exception as exc:
        LOGGER.warning("restore result could not be written to the audit log: %s", redact(exc))


@backup_bp.route("/platform/backups/restore", methods=["POST"])
@_platform_only
def restore_run():
    from db import get_db
    name = request.form.get("name", "")
    source = request.form.get("source", "local")
    admin_id = session["platform_admin_id"]
    back = redirect(url_for("backup_routes.restore_confirm", name=name)) if bs.NAME_RE.match(name) else redirect(url_for("platform_backups"))
    if source not in ("local", "r2") or not bs.NAME_RE.match(name):
        flash("That backup could not be found.", "error")
        return redirect(url_for("platform_backups"))
    if _too_many_failures(admin_id):
        _audit("database_restore_locked_out", "Too many failed confirmations")
        flash("Too many failed confirmations. Try again in 15 minutes.", "error")
        return back
    conn = get_db()
    try:
        admin = conn.execute("SELECT password_hash FROM platform_admins WHERE id=?", (admin_id,)).fetchone()
    finally:
        conn.close()
    typed_ok = request.form.get("confirm_word", "").strip() == CONFIRM_WORD and request.form.get("understand") == "1"
    pw_ok = bool(admin and admin["password_hash"] and check_password_hash(admin["password_hash"], request.form.get("password", "")))
    if not (typed_ok and pw_ok):
        _note_failure(admin_id)
        _audit("database_restore_refused", f"Confirmation failed for {name}")
        flash("Restore not started: type RESTORE, tick the box and enter your own password correctly.", "error")
        return back
    manager = bs.get_manager()
    if manager.busy():
        flash("A backup or restore is already running. Wait for it to finish.", "error")
        return redirect(url_for("platform_backups"))
    actor = session.get("platform_admin_name")
    _audit("database_restore_started", f"Restore of {name} from {source} confirmed")
    threading.Thread(target=_restore_worker, args=(manager, name, source, actor), name="sh-restore", daemon=True).start()
    flash("Restore started. The site pauses writes for a few seconds while it is applied; this page shows the result.", "success")
    return redirect(url_for("platform_backups"))


@backup_bp.route("/platform/backups/test-r2", methods=["POST"])
@_platform_only
def test_r2():
    manager = bs.get_manager()
    if not manager.store:
        flash("R2 is not configured. Set the BACKUP_R2_* environment variables (see the deployment notes).", "error")
    else:
        try:
            manager.store.list()
            flash("R2 connection works: the backup bucket can be read.", "success")
        except Exception as exc:
            flash("R2 connection failed: " + redact(f"{type(exc).__name__}: {exc}")[:250], "error")
    return redirect(url_for("platform_backups"))
