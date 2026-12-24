from flask import (
    Flask, render_template, request, redirect, url_for, session, flash,
    send_file, send_from_directory, g, jsonify, make_response, got_request_exception,
)
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename
from werkzeug.middleware.proxy_fix import ProxyFix
from functools import wraps
import gzip
import os
import csv_import as csvi
import serial_numbers
import perf_monitor
import pdf_batches
import signature_render
import sqlite3
import io
import csv as csv_module
import secrets
import time
from urllib.parse import urlencode
import re
import threading
import hmac
import hashlib
from collections import defaultdict, deque

import v63_core
from db_compat import days_between_iso_dates, insert_execute, table_exists as _compat_table_exists, table_columns as _compat_table_columns, database_verdict
from db import (
    get_db, init_db, grade_for, get_school, INSTANCE_DIR, table_exists, ensure_school_v61_defaults, generate_school_id, get_result_display, RESULT_BOOL_SETTINGS, RESULT_TEMPLATES,
    FONT_SCALE_FACTORS, PAGE_ORIENTATIONS, FONT_SCALE_CHOICES,
    PAPER_SIZES, PAPER_SIZE_CHOICES, CUSTOM_MM_MIN, CUSTOM_MM_MAX, paper_dims_mm,
    POSITION_LABELS, FULL_ACCESS_POSITIONS, SCHOOL_MANAGER_ROLES, form_teacher_class_ids,
    can_view_all_results, can_view_class_results, student_full_name,
    seed_school_defaults, upsert_enrollment, log_audit,
    get_visible_notifications, get_unread_notification_count,
    recompute_attendance, attendance_percentage, grading_problems, grading_affected_scores, record_grading_config_change, grade_band_problems, parse_arms,
    term_sequence_next, next_term_resumes_info, resolve_next_term_resumes,
    generate_teacher_comment, generate_principal_comment,
    CLASS_CATEGORIES, MATERIAL_KINDS, format_dmy, STAFF_ATTENDANCE_STATUSES,
    PDF_FONT_CHOICES, WEB_FONTS, generate_activation_code, current_activation_code_status,
    verify_activation_code,
    generate_signup_code, verify_signup_code,
    TIMEZONE_CHOICES, RESULT_HEADER_LAYOUTS,
)
import contextlib
import contextvars
import datetime
import zoneinfo
import json
from pdf_utils import build_broadsheet_pdf, build_result_pdf, build_class_results_pdf, build_cumulative_result_pdf, build_generic_table_pdf
import html_pdf
import pdf_utils as _pdf_utils

_reportlab_result_pdf = build_result_pdf
_reportlab_class_pdf = build_class_results_pdf


def _html_sheets(data_list, term):
    """The exact HTML the print view renders for each student (same template, same CSS)."""
    docs = []
    for data in data_list:
        docs.append(render_template("result_print.html", term=term, student_full_name=student_full_name, pdf_url="", back_url="",
                                    autoprint=False, **data))
    return docs


def _cumulative_html_sheet(data, academic_session, selected_term, rs):
    """V85: the exact HTML the cumulative print view renders -- same template, same CSS, same
    Fit-to-Page/orientation JS as the regular result's print view, so Preview = Print = PDF holds
    for cumulative results too."""
    return render_template(
        "cumulative_result_print.html", academic_session=academic_session, selected_term=selected_term,
        student_full_name=student_full_name, rs=rs, pdf_url="", back_url="", autoprint=False, **data
    )


def build_cumulative_result_pdf_html(data, academic_session, selected_term, rs):
    """Preview = Print = PDF for the cumulative result (V85): the PDF is the cumulative print page,
    printed by Chromium -- same mechanism as build_result_pdf for the regular result. Falls back to
    the older reportlab-style builder (imported as build_cumulative_result_pdf from pdf_utils) only
    if no Chromium is installed on the host."""
    _live_scale_override({"rs": rs})
    pdfs = html_pdf.render_documents(app, _session_for_pdf(), [_cumulative_html_sheet(data, academic_session, selected_term, rs)])
    if pdfs:
        return io.BytesIO(pdfs[0])
    _c = get_db()
    try:
        school = get_school(_c, current_school_id())
    finally:
        _c.close()
    return build_cumulative_result_pdf(
        data, academic_session, school_name=school["name"] if school else None,
        student_full_name=student_full_name, font_choice=school["pdf_font"] if school else "Helvetica",
        accent_color=rs.get("accent") or "#0b2a6f", rs=rs,
    )


def _session_for_pdf():
    return {k: v for k, v in session.items() if not str(k).startswith("_")}


def _live_scale_override(data):
    """The print page's on-screen Decrease(-)/Increase(+)/Reset font control (V77) is a
    per-viewer, client-side zoom — it doesn't touch the saved Result Display Settings. A
    download started from that page carries the chosen level as ?scale=, so the PDF (built by
    printing this same HTML) matches what was on screen instead of silently reverting to the
    school's saved default. Ignored outside a request (e.g. a bulk/background PDF build) or
    when the value is missing/invalid; clamped to the same 0.8-1.4 range the on-screen control
    itself enforces, so a hand-edited URL can't shrink text unreadably or blow past the page."""
    try:
        scale = request.args.get("scale", type=float)
    except RuntimeError:
        scale = None  # no active request context (e.g. a scheduled/background PDF build)
    if not scale:
        return
    scale = max(0.8, min(1.4, scale))
    rs = data.get("rs")
    if rs is not None:
        rs["font_scale_factor"] = (rs.get("font_scale_factor") or 1.0) * scale


def build_result_pdf(data, term, **kw):
    """Preview = Print = PDF: the PDF is the print page, printed by Chromium. Falls back to the old builder only if
    no Chromium is installed on the host."""
    _live_scale_override(data)
    pdfs = html_pdf.render_documents(app, _session_for_pdf(), _html_sheets([data], term))
    if pdfs:
        return io.BytesIO(pdfs[0])
    return _reportlab_result_pdf(data, term, **kw)


_reportlab_broadsheet_pdf = build_broadsheet_pdf


def build_broadsheet_pdf(class_row, term, subjects, rows, **kw):
    """Broadsheet PDF = the landscape print page printed by Chromium (repeating header rows, scaled to the page width)."""
    try:
        _c = get_db()
        try:
            rs = result_sheet_settings(_c, current_school_id())
        finally:
            _c.close()
        html = render_template("broadsheet_print.html", subjects=subjects, rows=rows, class_row=class_row, term=term, rs=rs,
                               student_full_name=student_full_name, autoprint=False, pdf_url="", back_url="")
        pdfs = html_pdf.render_documents(app, _session_for_pdf(), [html])
        if pdfs:
            return io.BytesIO(pdfs[0])
    except Exception:
        app.logger.exception("Broadsheet HTML->PDF failed; using the fallback builder")
    return _reportlab_broadsheet_pdf(class_row, term, subjects, rows, **kw)


def build_class_results_pdf(data_list, term, **kw):
    if pdf_batches.use_simple_renderer(len(data_list)):          # large class on a small instance: no browser needed
        return _reportlab_class_pdf(list(data_list), term, **kw)
    job = request.environ.get(PDF_RENDER_MARK) or {}             # set when the background worker is rendering
    session_copy = _session_for_pdf()
    out = pdf_batches.render(data_list, html_for=lambda batch: _html_sheets(batch, term),
                             render_documents=lambda docs: html_pdf.render_documents(app, session_copy, docs),
                             parts_dir=job.get("parts_dir"), job_id=job.get("job_id"), progress=job.get("progress"))
    if out:
        return out
    return _reportlab_class_pdf(list(data_list), term, **kw)


def pdf_response(buf, download_name):
    """V78: 'Print' (on a result/broadsheet print page) now opens this same PDF instead of asking the
    PHONE's own browser to print the live HTML -- a phone's native print pipeline doesn't reliably
    apply this app's colors/backgrounds or the one-page auto-shrink, so what printed could look
    nothing like the Download PDF (plain borders, no colors, spilling onto a second page), even
    though the HTML and CSS were identical in both cases; printing the PDF itself (already rendered
    once, by Chromium, with colors forced on) can't drift from Download, because it IS Download.
    That request carries ?inline=1 so the browser opens the PDF to view/print from, rather than
    saving it to Downloads the way a normal "Download PDF" click still does."""
    inline = request.args.get("inline") == "1"
    return send_file(buf, mimetype="application/pdf", as_attachment=not inline, download_name=download_name)


# ---------- background PDF generation (queue in pdf_jobs.py, dedicated process in pdf_worker.py) ----------
import pdf_jobs as _pdf_jobs
import pdf_worker as _pdf_worker
_pdf_runtime = {}
PDF_RENDER_MARK = "schoolhub.pdf_render"        # WSGI environ key set only by render_pdf_job(); no HTTP header can create it


def _pdf_job_runtime():
    """Lazily create the job store and the in-process consumer (used only when no dedicated worker is running)."""
    if not _pdf_runtime:
        store = _pdf_worker.make_store(INSTANCE_DIR)
        _pdf_runtime["store"] = store
        _pdf_runtime["local"] = _pdf_jobs.LocalConsumer(store, lambda job: render_pdf_job(job))
    return _pdf_runtime["store"], _pdf_runtime["local"]


def _wake_pdf_consumer():
    """External mode: pdf_worker.py polls the queue. If it has not checked in for a minute, render here instead of never."""
    store, local = _pdf_job_runtime()
    if os.environ.get("PDF_JOB_MODE") == "external":
        try:
            if time.time() - os.path.getmtime(_pdf_worker.heartbeat_path(store)) < 60:
                return
        except OSError:
            pass
        app.logger.warning("the dedicated PDF worker is not responding; rendering in the web process")
    local.kick()


def _pdf_session_copy():
    return {k: v for k, v in session.items() if k not in ("_flashes", "_csrf_token")}


def pdf_background_wanted(student_count=None):
    """True when this download should be queued: asked for with ?background=1, or a class large enough to tie up a web worker."""
    if PDF_RENDER_MARK in request.environ:
        return False                             # this IS the worker rendering it
    if request.args.get("background") == "1":
        return True
    minimum = _pdf_jobs._int_env(os.environ, "PDF_AUTO_BACKGROUND_MIN_STUDENTS", 15, 0, 1000)
    return bool(student_count is not None and minimum and student_count >= minimum and request.headers.get("X-SH-Prepare") != "1")


def enqueue_pdf_job(kind, filename, back_url=None, simple=False):
    """Queue the current download URL and send the browser to the status page. Call only after the permission checks."""
    store, _local = _pdf_job_runtime()
    args = {k: v for k, v in request.args.items() if k not in ("background", "inline")}
    path = request.path + ("?" + urlencode(sorted(args.items())) if args else "")
    try:
        job = store.create(kind=kind, school_id=current_school_id(), user_id=session.get("user_id"), filename=filename,
                           path=path, session=_pdf_session_copy())
    except _pdf_jobs.TooManyJobs as exc:
        flash(f"{exc} Please wait for one to finish, then try again.", "error")
        return redirect(back_url or request.referrer or url_for("dashboard"))
    _wake_pdf_consumer()
    page_args = {"job_id": job["id"], **({"back": back_url} if back_url else {}), **({"simple": 1} if simple else {})}
    return redirect(url_for("pdf_job_page", **page_args))


def render_pdf_job(job):
    """Produce a queued PDF by replaying the normal download request with the requester's session, so login, tenant,
    class-access and download-permission checks all run again at render time and the output is the normal download."""
    store, _local = _pdf_job_runtime()
    holder = {"job_id": job["id"], "parts_dir": store.dir,
              "progress": lambda done, total: store.update(job["id"], progress={"done": done, "total": total})}
    client = app.test_client()
    base = "https://localhost"                   # the session cookie is Secure in production
    with client.session_transaction(base_url=base) as s:
        s.update(job["session"] or {})
    response = client.get(job["path"], base_url=base, environ_overrides={PDF_RENDER_MARK: holder})
    data = response.get_data()
    if response.status_code == 200 and response.mimetype == "application/pdf":
        return data
    raise RuntimeError(holder.get("error") or "The document could not be prepared. Your access may have changed, "
                                              "or the class data is no longer available.")


def _remember_pdf_error(sender, exception, **_extra):
    holder = request.environ.get(PDF_RENDER_MARK)
    if holder is not None:
        holder["error"] = f"{type(exception).__name__}: {str(exception)[:250]}"


from email_utils import send_email, send_platform_email
from reports import build_csv, build_xlsx
from security_audit import run_security_audit
from ai.provider import generate as ai_provider_generate, configured as ai_provider_configured
from ai.result_analysis import analyze_student, compare as compare_analysis
from ai.comments import teacher_comment as ai_teacher_comment, principal_comment as ai_principal_comment
from ai.tutor import local_tutor_answer

ALLOWED_LOGO_EXTENSIONS = {"png", "jpg", "jpeg", "gif"}

# Learning Materials: extension -> the broad type shown to teachers/students.
# Anything not in this map (e.g. a full video file) should be linked via
# external_url instead of uploaded — see MATERIALS_DIR below.
MATERIAL_EXTENSIONS = {
    "pdf": "PDF", "doc": "Word", "docx": "Word", "ppt": "PowerPoint", "pptx": "PowerPoint",
    "jpg": "Image", "jpeg": "Image", "png": "Image", "gif": "Image",
}
MATERIALS_DIR = os.path.join(INSTANCE_DIR, "materials")
STUDENT_PHOTOS_DIR = os.path.join(INSTANCE_DIR, "student_photos")
STAFF_PHOTOS_DIR = os.path.join(INSTANCE_DIR, "staff_photos")
SIGNATURES_DIR = os.path.join(INSTANCE_DIR, "signatures")
STAFF_DOCUMENTS_DIR = os.path.join(INSTANCE_DIR, "staff_documents")
PARENT_PHOTOS_DIR = os.path.join(INSTANCE_DIR, "parent_photos")
CUSTOM_FILES_DIR = os.path.join(INSTANCE_DIR, "custom_field_files")
STAFF_DOCUMENT_EXTENSIONS = {"pdf","doc","docx","jpg","jpeg","png"}

# V149: every uploaded file goes through ONE storage object. STORAGE_BACKEND=local (default) keeps the
# folders above; STORAGE_BACKEND=r2 stores the same files in a private Cloudflare R2 bucket. The database
# keeps only file names, so switching backend needs no schema change.
import file_storage as fs
from file_storage import access as fs_access, http as fs_http, validation as fs_valid
from file_storage import (NS_CUSTOM_FILES, NS_LOGOS, NS_MATERIALS, NS_PARENT_PHOTOS, NS_SIGNATURES,
                          NS_STAFF_DOCUMENTS, NS_STAFF_PHOTOS, NS_STUDENT_PHOTOS)
STORAGE = fs.init({
    NS_LOGOS: INSTANCE_DIR, NS_STUDENT_PHOTOS: STUDENT_PHOTOS_DIR, NS_STAFF_PHOTOS: STAFF_PHOTOS_DIR,
    NS_PARENT_PHOTOS: PARENT_PHOTOS_DIR, NS_SIGNATURES: SIGNATURES_DIR, NS_STAFF_DOCUMENTS: STAFF_DOCUMENTS_DIR,
    NS_MATERIALS: MATERIALS_DIR, NS_CUSTOM_FILES: CUSTOM_FILES_DIR,
})

app = Flask(__name__)
got_request_exception.connect(lambda sender, exception, **_extra: _remember_pdf_error(sender, exception), app, weak=False)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024  # hard request ceiling; individual upload limits are enforced below


def _storage_delete(namespace, filename):
    """Best-effort removal. A storage hiccup must not break the request; the orphan is only logged."""
    if not filename:
        return
    try:
        STORAGE.delete(namespace, filename)
    except fs.StorageError as exc:
        app.logger.warning("Could not delete stored file %s/%s: %s", namespace, filename, exc)


def _storage_put(namespace, filename, data, content_type=None):
    """Store bytes; returns an error message for the user (or None on success)."""
    try:
        STORAGE.put(namespace, filename, data, content_type)
        return None
    except fs.StorageError as exc:
        app.logger.error("File storage write failed for %s/%s: %s", namespace, filename, exc)
        return "The file could not be saved right now because file storage is unavailable. Please try again."


def _stored_path(namespace, filename):
    """A readable path for PDF/print code (real file locally, short-lived copy for R2) or None."""
    return fs_access.path_for(STORAGE, namespace, filename) if filename else None

perf_monitor.init(app)          # registered first, so its timer covers the other request hooks

# Trust one reverse-proxy hop for the real client IP (X-Forwarded-For),
# since PythonAnywhere — and most hosts — put the app behind a proxy.
# Without this, every visitor would appear to share the proxy's own IP,
# which would make the rate limiter below block everyone at once instead
# of just whoever is actually hammering a route.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)


class _PrepareLeavesSessionAlone:
    """The silent offline download (service worker header X-SH-Prepare) walks every link of every page, including pages this person may not open
    (other teachers' timetables, admin screens). Those refusals flash a message and redirect; because the flash lives in the session cookie, the message
    then showed up on whatever page the person opened next - and the crawl's many parallel responses, each carrying its own older copy of the session,
    could overwrite the real one and change the form security token ("That page was open too long"). A request that carries the header therefore never
    gets to set the session cookie: it reads the session, renders, and changes nothing."""

    def __init__(self, wsgi):
        self.wsgi = wsgi

    def __call__(self, environ, start_response):
        if environ.get("HTTP_X_SH_PREPARE") != "1":
            return self.wsgi(environ, start_response)
        name = (app.config.get("SESSION_COOKIE_NAME") or "session") + "="

        def quiet(status, headers, exc_info=None):
            return start_response(status, [(k, v) for k, v in headers if not (k.lower() == "set-cookie" and v.startswith(name))], exc_info)
        return self.wsgi(environ, quiet)


app.wsgi_app = _PrepareLeavesSessionAlone(app.wsgi_app)

# Cookie hardening. SameSite=Lax is safe for this app everywhere. "Secure"
# (send the cookie only over HTTPS) is opt-in so a plain-http local test still
# works: set SESSION_COOKIE_SECURE=1 on any real HTTPS deployment.
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_HTTPONLY"] = True
# Railway/production should set SESSION_COOKIE_SECURE=1 because the public
# application is served over HTTPS. Keep an explicit opt-out for local HTTP
# development so the development server remains usable.
if os.environ.get("SESSION_COOKIE_SECURE") == "1" or os.environ.get("FLASK_ENV") == "production":
    app.config["SESSION_COOKIE_SECURE"] = True


def _get_or_create_secret_key():
    key_path = os.path.join(INSTANCE_DIR, "secret_key.txt")
    os.makedirs(os.path.dirname(key_path), exist_ok=True)
    if not os.path.exists(key_path):
        with open(key_path, "w") as f:
            f.write(secrets.token_hex(32))
    with open(key_path) as f:
        return f.read().strip()


app.secret_key = os.environ.get("SECRET_KEY") or _get_or_create_secret_key()

# Keep staff signed in across a working week (session.permanent is set at login).
# The school server is always required: there is no offline mode.
app.config["PERMANENT_SESSION_LIFETIME"] = datetime.timedelta(days=30)

# Make sure the database exists and is migrated, whether this file is run
# directly (python app.py) or imported by a production server (e.g. the
# WSGI file on PythonAnywhere, or gunicorn).
import db_failover
init_db()
from billing_finalization import billing_finalization_bp
app.register_blueprint(billing_finalization_bp)

# Verified SQLite backups, R2 off-site copies, safe restore (Super Admin only). The maintenance gate is registered as the
# FIRST before_request hook so nothing touches the database while a restore is being applied; the scheduler starts once per
# deployment (see backup_scheduler.py) and is off in development unless BACKUP_SCHEDULER=1.
import backup_restore as _backup_restore
import backup_scheduler as _backup_scheduler
import backup_service as _backup_service
from backup_routes import backup_bp
app.register_blueprint(backup_bp)
_backup_restore.install_gate(app, os.path.join(INSTANCE_DIR, "backups", "sqlite"))
_backup_scheduler.maybe_start()


# ---------- CSRF protection ----------
# Every form in this app posts data with a browser session cookie, which is
# exactly what CSRF exploits — a malicious page elsewhere can make the
# browser submit a form to us using the person's own logged-in cookie. A
# random per-session token, embedded as a hidden field in every POST form
# and checked against the session on every state-changing request, means a
# request that didn't originate from a page we actually rendered is
# rejected, since an attacker's page has no way to know that token.

CSRF_UNSAFE_METHODS = ("POST", "PUT", "PATCH", "DELETE")


def get_csrf_token():
    if "_csrf_token" not in session:
        session["_csrf_token"] = secrets.token_hex(32)
    return session["_csrf_token"]


app.jinja_env.globals["csrf_token"] = get_csrf_token
app.jinja_env.globals["ROLE_CATALOG"] = ROLE_CATALOG if "ROLE_CATALOG" in globals() else {}


@app.before_request
def _check_csrf():
    if request.method not in CSRF_UNSAFE_METHODS:
        return None
    if request.path.startswith("/api/"):
        # JSON endpoints authenticate with the session cookie, so they must carry the
        # CSRF token in a header (a cross-site page cannot set custom headers).
        if "user_id" in session or "student_id" in session or "platform_admin_id" in session or "parent_id" in session:
            submitted = request.headers.get("X-CSRF-Token", "")
            expected = session.get("_csrf_token", "")
            if expected and secrets.compare_digest(submitted, expected):
                return None
        return jsonify({"error": "csrf_check_failed"}), 403
    submitted = request.form.get("csrf_token", "")
    expected = session.get("_csrf_token", "")
    if not expected or not secrets.compare_digest(submitted, expected):
        reason = ("no session token (session expired or cookies blocked)" if not expected
                  else "form sent no token (template bug)" if not submitted else "token mismatch (page open across a re-login)")
        app.logger.warning("CSRF check failed: %s %s user=%s school=%s reason=%s", request.method, request.path,
                           session.get("user_id") or session.get("student_id") or session.get("platform_admin_id"), session.get("school_id"), reason)
        if not expected:
            flash("Your session timed out — please sign in again.", "error")
        else:
            flash("That page was open too long or changed — please try again.", "error")
        return redirect(request.referrer or "/")
    return None


app.jinja_env.filters["dmy"] = format_dmy


# ---------- production security headers ----------
# Keep this deliberately conservative: the application contains existing
# inline scripts/styles, so a restrictive CSP would need a full nonce/hash
# migration first. These headers add browser-side protections without
# changing the application's rendering behaviour.
@app.after_request
def _security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    if request.is_secure or os.environ.get("SESSION_COOKIE_SECURE") == "1" or os.environ.get("FLASK_ENV") == "production":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return response


# ---------- gzip for text responses (slow mobile links) ----------
_COMPRESSIBLE = ("text/html", "text/css", "text/plain", "text/csv", "application/json", "application/javascript", "text/javascript", "image/svg+xml", "application/manifest+json")

@app.after_request
def _gzip_response(response):
    if (request.method != "GET" or response.status_code != 200 or response.mimetype not in _COMPRESSIBLE
            or "gzip" not in request.accept_encodings or "Content-Encoding" in response.headers
            or "Range" in request.headers or (response.is_streamed and request.endpoint != "static")
            or (response.content_length or 0) > 3 * 1024 * 1024):
        return response
    response.direct_passthrough = False
    data = response.get_data()
    if len(data) < 800:
        return response
    response.set_data(gzip.compress(data, compresslevel=5))
    response.headers["Content-Encoding"] = "gzip"
    response.vary.add("Accept-Encoding")
    etag, _weak = response.get_etag()
    if etag:
        response.set_etag(etag, weak=True)
    return response


# ---------- strict per-file upload limits ----------
UPLOAD_LIMITS = {"passport": 500 * 1024, "signature": 500 * 1024, "staff_document": 1 * 1024 * 1024, "learning_material": 1 * 1024 * 1024}

def _file_size_bytes(file_storage):
    if not file_storage or not getattr(file_storage, "filename", ""):
        return 0
    try:
        pos = file_storage.stream.tell(); file_storage.stream.seek(0, os.SEEK_END); size = file_storage.stream.tell(); file_storage.stream.seek(pos); return int(size)
    except Exception:
        return 0

def _verify_image(file_storage, limit, label):
    """Server-side check that an upload really is an image of acceptable size (not just a file name)."""
    import profile_core
    data, _ext, err = profile_core.read_image_upload(file_storage, limit, label)
    try:
        file_storage.stream.seek(0)
    except Exception:
        pass
    return err

def _reject_oversize(file_storage, kind):
    limit = UPLOAD_LIMITS[kind]; size = _file_size_bytes(file_storage)
    if size > limit:
        label = {"passport":"Passport image", "signature":"Signature", "staff_document":"Staff document", "learning_material":"Learning material"}[kind]
        return f"{label} must not exceed {'500 KB' if limit == 500 * 1024 else '1 MB'}."
    return None

# ---------- safe production error responses ----------
@app.errorhandler(413)
def _payload_too_large(_error):
    return "Uploaded file is too large. Maximum size is 20 MB.", 413


@app.errorhandler(500)
def _internal_server_error(_error):
    # Do not expose stack traces, SQL details, filesystem paths, or secrets
    # to end users. Flask still logs the underlying exception server-side.
    return "An internal server error occurred. Please try again.", 500


import sqlite_ops


@app.errorhandler(sqlite3.OperationalError)
def _database_busy(error):
    """SQLite 'database is locked' that survived busy_timeout and the retry wrapper: answer 503 + Retry-After instead of
    a 500.  The offline sync client treats 5xx as 'retry later', so queued changes are kept and replayed.  Any other
    OperationalError is re-raised unchanged (it is a real fault and still becomes the generic 500)."""
    if not sqlite_ops.is_lock_error(error):
        raise error
    app.logger.warning("database busy on %s %s: %s", request.method, request.path, error)
    message = "The system is busy saving other changes. Please try again in a moment."
    wants_json = request.path.startswith("/api/") or request.is_json or request.accept_mimetypes.best == "application/json"
    response = jsonify({"ok": False, "busy": True, "retry": True, "error": message}) if wants_json else app.make_response((message, 503))
    response.status_code = 503
    response.headers["Retry-After"] = "3"
    return response


# ---------- Role & permission helpers ----------
ROLE_CATALOG = {
    # Legacy label "Form Teacher" is normalized to the single current "Class Teacher / Form Teacher" role.
    "School Admin": ["view","create","edit","delete","approve","verify","finalize","lock","publish","import","export","manage_users","manage_branding","manage_attendance","manage_reports"],
    "Sub-Admin": ["view","create","edit","delete","approve","verify","publish","import","export","manage_users","manage_attendance","manage_reports"],
    "Class Teacher / Form Teacher": ["view","create","edit","import","export","manage_attendance"],
    "Subject Teacher": ["view","create","edit","import"],
    "Discipline Master": ["view","create","edit","export","manage_attendance"],
    "Guidance/Counselor": ["view","create","edit"],
    "Librarian": ["view","create","edit","delete","export"],
    "Labour Master": ["view","create","edit","export","manage_attendance"],
    "Non-Teaching Staff": ["view","manage_attendance"],
    # Legacy/approved administrative roles remain available for existing accounts.
    "Principal": ["view","create","edit","approve","verify","finalize","lock","publish","import","export","manage_users","manage_branding","manage_attendance","manage_reports"],
    "Head Teacher": ["view","create","edit","approve","verify","finalize","publish","import","export","manage_users","manage_branding","manage_attendance","manage_reports"],
    "Vice Principal": ["view","create","edit","approve","verify","finalize","publish","export","manage_attendance","manage_reports"],
    "Deputy Head": ["view","create","edit","approve","verify","publish","export"],
    "HOD": ["view","create","edit","approve","verify","export"],
    "Examination/Result Officer": ["view","create","edit","verify","finalize","lock","publish","import","export"],
    "ICT Officer": ["view","create","edit","import","export"],
    "Finance/Bursar": ["view","create","edit","export"],
    "Teacher": ["view","create","edit","import"],
    "Other Staff": ["view"],
    # Standardised role names (V60). Default-deny: each role starts with only the permissions below.
    "Vice Principal / Deputy Principal": ["view","create","edit","approve","verify","finalize","publish","export","manage_attendance","manage_reports"],
    "HOD / Head of Department": ["view","create","edit","approve","verify","export"],
    "Examination Officer": ["view","create","edit","verify","finalize","lock","publish","import","export"],
    "Guidance/Counselling Officer": ["view","create","edit"],
    "Bursar / Accountant": ["view","create","edit","export"],
    "Registrar / Admissions Officer": ["view","create","edit","import","export"],
    "Attendance Officer": ["view","manage_attendance","export"],
    "ICT / System Support Officer": ["view"],
    "Front Desk / Reception Officer": ["view","create"],
}

# Legacy role names stay valid for existing accounts, but new assignments use the standardised names.
LEGACY_ROLE_ALIASES = {
    "Vice Principal": "Vice Principal / Deputy Principal", "Deputy Head": "Vice Principal / Deputy Principal",
    "HOD": "HOD / Head of Department", "Examination/Result Officer": "Examination Officer",
    "Guidance/Counselor": "Guidance/Counselling Officer", "Finance/Bursar": "Bursar / Accountant",
    "ICT Officer": "ICT / System Support Officer",
}

app.jinja_env.globals["ROLE_CATALOG"] = ROLE_CATALOG


def assignable_roles():
    # School Admin is an administrative account created at signup/activation, never an ordinary staff role.
    return sorted(r for r in ROLE_CATALOG if r not in LEGACY_ROLE_ALIASES and r != "School Admin")

SCHOOL_LEVELS = ("All","Nursery","Primary","Secondary")

def canonical_rbac_role(value):
    """Return the single current class/form teacher role name. Historical
    databases may still contain the old labels; they are read compatibly but
    are never exposed as separate assignable roles."""
    if value in ("Form Teacher", "Class Teacher"):
        return "Class Teacher / Form Teacher"
    return value


def active_role_assignments(conn, user_id, school_id):
    today = datetime.date.today().isoformat()
    return conn.execute("""
        SELECT ra.*, u.name AS user_name, s.name AS school_name
        FROM role_assignments ra
        JOIN users u ON u.id=ra.user_id
        JOIN schools s ON s.id=ra.school_id
        WHERE ra.user_id=? AND ra.school_id=?
          AND ra.status='active'
          AND (ra.start_date IS NULL OR ra.start_date<=?)
          AND (ra.end_date IS NULL OR ra.end_date>=?)
        ORDER BY ra.id DESC
    """, (user_id, school_id, today, today)).fetchall()

def user_has_permission(conn, user_id, school_id, permission, school_level=None, class_id=None, subject_id=None):
    rows = active_role_assignments(conn, user_id, school_id)
    matched=[]
    for ra in rows:
        if school_level and ra["school_level"] not in ("All", school_level): continue
        if class_id and ra["class_id"] and int(ra["class_id"]) != int(class_id): continue
        if subject_id and ra["subject_id"] and int(ra["subject_id"]) != int(subject_id): continue
        matched.append(ra)
    # Explicit DENY always overrides ALLOW.
    for ra in matched:
        if conn.execute("SELECT 1 FROM role_assignment_permissions WHERE assignment_id=? AND permission=? AND granted=0 LIMIT 1",(ra["id"],permission)).fetchone(): return False
    for ra in matched:
        if conn.execute("SELECT 1 FROM role_assignment_permissions WHERE assignment_id=? AND permission=? AND granted=1 LIMIT 1",(ra["id"],permission)).fetchone(): return True
    if permission == "view" and session.get("role") in ("admin","sub_admin","teacher"): return True
    return session.get("role") == "admin"

def role_scope_label(row):
    parts = [row["school_level"]]
    if row["department"]: parts.append(row["department"])
    if row["class_id"]: parts.append(f"class #{row['class_id']}")
    if row["class_arm"]: parts.append(f"arm {row['class_arm']}")
    if row["subject_id"]: parts.append(f"subject #{row['subject_id']}")
    return " · ".join(parts)



# ---------- Scoped authorization helpers ----------
def can_access_scope(user_id, school_id, permission, school_level=None, department=None, class_id=None, class_arm=None, subject_id=None):
    """Server-side scope check; tenant/client IDs are never trusted."""
    conn=get_db()
    if school_id != current_school_id() and session.get("role") != "admin": conn.close(); return False
    assignments=active_role_assignments(conn,user_id,school_id)
    # Staff may hold several roles at once. Their permissions are the COMBINATION of every active role, but scope still
    # comes from real records: score entry needs the actual subject + class assignment, class-level access needs the
    # class they are Form Teacher of (or a subject they teach in it). No role name widens that on its own.
    roles = {canonical_rbac_role(a["role"]) for a in assignments}
    if session.get("rbac_role"):
        roles.add(canonical_rbac_role(session.get("rbac_role")))
    rbac_role = canonical_rbac_role(session.get("rbac_role"))
    if session.get("role") == "teacher":
        if subject_id is not None:
            if class_id is None:
                conn.close(); return False
            assigned = conn.execute(
                "SELECT 1 FROM class_subjects cs JOIN classes c ON c.id=cs.class_id JOIN subjects s ON s.id=cs.subject_id "
                "WHERE cs.class_id=? AND cs.subject_id=? AND cs.teacher_id=? AND c.school_id=? AND s.school_id=? LIMIT 1",
                (class_id, subject_id, user_id, school_id, school_id),
            ).fetchone()
            if not assigned:
                conn.close(); return False
        elif rbac_role == "Class Teacher / Form Teacher" or "Class Teacher / Form Teacher" in roles:
            allowed_classes = set(form_teacher_class_ids(conn, user_id))
            teaches_any = conn.execute("SELECT 1 FROM class_subjects WHERE teacher_id=? LIMIT 1", (user_id,)).fetchone()
            # Class-wide access (results, broadsheet, register) belongs to the class this person is Form Teacher of; being
            # a subject teacher elsewhere never opens another class (subject-level access is checked above).
            if class_id is not None and int(class_id) not in allowed_classes:
                conn.close(); return False
            if class_id is None and not allowed_classes and not teaches_any:
                conn.close(); return False
    for a in assignments:
        if school_level and a["school_level"] not in ("All",school_level): continue
        if department and a["department"] and a["department"] != department: continue
        if class_id and a["class_id"] and int(a["class_id"]) != int(class_id): continue
        if class_arm and a["class_arm"] and a["class_arm"] != class_arm: continue
        if subject_id and a["subject_id"] and int(a["subject_id"]) != int(subject_id): continue
        if conn.execute("SELECT 1 FROM role_assignment_permissions WHERE assignment_id=? AND permission=? AND granted=0 LIMIT 1",(a["id"],permission)).fetchone(): conn.close(); return False
    if session.get("role") in ("admin", "sub_admin") and not assignments: conn.close(); return True
    for a in assignments:
        if school_level and a["school_level"] not in ("All",school_level): continue
        if department and a["department"] and a["department"] != department: continue
        if class_id and a["class_id"] and int(a["class_id"]) != int(class_id): continue
        if class_arm and a["class_arm"] and a["class_arm"] != class_arm: continue
        if subject_id and a["subject_id"] and int(a["subject_id"]) != int(subject_id): continue
        if conn.execute("SELECT 1 FROM role_assignment_permissions WHERE assignment_id=? AND permission=? AND granted=1 LIMIT 1",(a["id"],permission)).fetchone(): conn.close(); return True
    conn.close(); return False

def require_scoped_permission(permission, school_level=None, department=None, class_id=None, class_arm=None, subject_id=None):
    uid=session.get("user_id"); sid=current_school_id()
    return bool(uid and sid and can_access_scope(uid,sid,permission,school_level,department,class_id,class_arm,subject_id))

@app.route("/api/health")
def api_health():
    """Public, tiny health check: the server answering and the database answering are reported separately."""
    database = "ok"
    try:
        conn = get_db()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception:
        database = "error"
    resp = jsonify(ok=True, database=database)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/healthz")
def healthz():
    """Cheap liveness probe for hosts like Railway (no login, no data)."""
    conn = get_db()
    conn.execute("SELECT 1").fetchone()
    conn.close()
    body = {"status": "ok"}
    fb = db_failover.status()
    if fb["backend"]:                              # PostgreSQL is configured but unusable: serving from SQLite
        body.update(database="sqlite-fallback", reason=fb["reason_code"], since=fb["since"],
                    writes_during_fallback=fb["writes_during_fallback"])
    resp = jsonify(body)
    resp.headers["Cache-Control"] = "no-store"     # the connectivity monitor needs a LIVE answer
    return resp


@app.route("/readyz")
def readyz():
    """Readiness probe: verifies that the configured SQLite database is usable."""
    try:
        conn = get_db()
        verdict = database_verdict(conn)
        conn.close()
        if verdict != "ok":
            return jsonify({"status": "not_ready", "database": "integrity_check_failed"}), 503
        import persistent_storage, db as _db_mod
        _storage = persistent_storage.status(INSTANCE_DIR, _db_mod.DB_PATH)
        try:
            _bk = _backup_service.read_json(os.path.join(INSTANCE_DIR, "backups", "sqlite", "status.json"), {}) or {}
            _storage["backup"] = {"last_success_at": (_bk.get("last_success") or {}).get("finished_at"),
                                  "last_failure_at": (_bk.get("last_failure") or {}).get("finished_at")}
        except Exception:
            pass
        resp = jsonify({"status": "ready", "database": "ok", "storage": _storage})
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception:
        # Do not expose database paths or SQL details to unauthenticated probes.
        return jsonify({"status": "not_ready", "database": "unavailable"}), 503


# ---------- rate limiting ----------
# In-memory sliding-window counter per (route, client IP). This is a
# single-process store — fine for the size of deployment this app targets
# (one PythonAnywhere web worker), but it resets if the process restarts
# and isn't shared across multiple workers. That trade-off is consistent
# with the rest of the app's approach (e.g. the secret key is a local
# file, not an external service) — if this ever runs behind several
# worker processes, this should move to a shared store like Redis instead.

_rate_limit_lock = threading.Lock()
_rate_limit_store = defaultdict(deque)


def _is_rate_limited(key, max_attempts, window_seconds):
    now = time.time()
    with _rate_limit_lock:
        bucket = _rate_limit_store[key]
        while bucket and now - bucket[0] > window_seconds:
            bucket.popleft()
        if len(bucket) >= max_attempts:
            return True
        bucket.append(now)
        return False


RATE_LIMIT_DISABLED = os.environ.get("RATE_LIMIT_DISABLED") == "1"   # load-testing only; never set in production


def rate_limit(max_attempts, window_seconds, per_field=None, ip_max_attempts=None):
    """Caps how many POSTs can be made to the decorated route within a trailing time window -- every submission
    counts, not just failed ones. GET requests are never limited. On rejection, redirects back to the same page
    with a flash message.

    V102 (multi-school scale): the cap used to be per IP address only. Many people share one IP (a school's
    Wi-Fi, a mobile carrier's gateway), so ten logins from a school locked everybody there out for five minutes.
    With `per_field` (e.g. "username") the strict cap now applies to that IP + that username -- brute-forcing one
    account is still blocked -- while the IP as a whole gets the much larger `ip_max_attempts` ceiling."""
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if request.method == "POST" and not RATE_LIMIT_DISABLED:
                ip = request.remote_addr
                if per_field:
                    who = (request.form.get(per_field) or "").strip().lower()[:80]
                    limited = _is_rate_limited(f"{request.endpoint}:{ip}:{who}", max_attempts, window_seconds)
                    if not limited and ip_max_attempts:
                        limited = _is_rate_limited(f"{request.endpoint}:{ip}", ip_max_attempts, window_seconds)
                else:
                    limited = _is_rate_limited(f"{request.endpoint}:{ip}", max_attempts, window_seconds)
                if limited:
                    flash("Too many attempts from this connection. Please wait a few minutes and try again.", "error")
                    return redirect(request.path)
            return f(*args, **kwargs)
        return wrapped
    return decorator


# ---------- custom subdomains ----------
# A school's chosen subdomain (e.g. "greenwood") only means something once
# the *hosting* is set up to route greenwood.<your-domain> to this same
# Flask app — a database column can't make DNS point anywhere. BASE_DOMAIN
# is the one thing the app needs told about that setup: the domain schools'
# subdomains sit under. Leave it unset and this feature quietly does
# nothing (every visitor just sees the normal, unbranded login page).
BASE_DOMAIN = os.environ.get("BASE_DOMAIN", "").strip().lower().rstrip(".")

RESERVED_SUBDOMAINS = {"www", "app", "api", "admin", "mail", "portal", "static", "assets"}


def _resolve_subdomain_from_host():
    if not BASE_DOMAIN:
        return None
    host = request.host.split(":")[0].lower()
    suffix = "." + BASE_DOMAIN
    if not host.endswith(suffix):
        return None
    label = host[: -len(suffix)]
    if not label or "." in label:  # only a single subdomain label, not a deeper one
        return None
    return label


@app.before_request
def _load_portal_school():
    g.portal_school = None
    label = None if request.path == "/api/health" else _resolve_subdomain_from_host()
    if label and label not in RESERVED_SUBDOMAINS:
        conn = get_db()
        g.portal_school = conn.execute("SELECT * FROM schools WHERE subdomain=?", (label,)).fetchone()
        conn.close()


def _public_auth_school(conn=None):
    """Resolve the school used for public authentication branding.

    The browser may supply a School ID/Tenant ID or a school-issued signup
    code only as a selector. The actual branding record is always loaded from
    the server-side schools table. A hostname/subdomain takes precedence.
    Once authenticated, the session's school_id is the authoritative source.
    """
    if g.get("portal_school") is not None:
        return g.portal_school
    own_conn = conn is None
    conn = conn or get_db()
    try:
        sid = session.get("school_id")
        if sid:
            school = conn.execute("SELECT * FROM schools WHERE id=?", (sid,)).fetchone()
            if school:
                return school

        school_code = (request.values.get("school_code") or "").strip()
        if school_code:
            return conn.execute(
                "SELECT * FROM schools WHERE LOWER(school_code)=LOWER(?) OR LOWER(tenant_id)=LOWER(?) OR LOWER(school_id_public)=LOWER(?) LIMIT 1",
                (school_code, school_code, school_code),
            ).fetchone()

        signup_code = (request.values.get("signup_code") or "").strip()
        if signup_code and _table_exists_safe(conn, "signup_codes"):
            row = conn.execute(
                "SELECT sc.school_id FROM signup_codes sc JOIN schools s ON s.id=sc.school_id "
                "WHERE sc.code=? AND sc.status='active' AND s.activation_status='active' "
                "AND (sc.expires_at IS NULL OR sc.expires_at>CURRENT_TIMESTAMP) "
                "AND COALESCE(sc.usage_count,0)<COALESCE(sc.max_usage,1) LIMIT 1",
                (signup_code,),
            ).fetchone()
            if row:
                return conn.execute("SELECT * FROM schools WHERE id=?", (row["school_id"],)).fetchone()

        recovery_user_id = session.get("recovery_user_id") or session.get("recovery_verified_user_id")
        if recovery_user_id and _table_exists_safe(conn, "users"):
            row = conn.execute("SELECT school_id FROM users WHERE id=?", (recovery_user_id,)).fetchone()
            if row:
                return conn.execute("SELECT * FROM schools WHERE id=?", (row["school_id"],)).fetchone()

        username = (request.values.get("username") or "").strip()
        if username and _table_exists_safe(conn, "users"):
            row = conn.execute("SELECT school_id FROM users WHERE username=? LIMIT 1", (username,)).fetchone()
            if row:
                return conn.execute("SELECT * FROM schools WHERE id=?", (row["school_id"],)).fetchone()
        # The unified /login form (V81) also accepts a student's username/admission/register no,
        # or a parent's username, in this same "username" field -- so a failed sign-in attempt by
        # a student or parent (re-rendering this same page) needs the branding lookup to recognize
        # those identifiers too, not just staff usernames, or the page would silently revert to the
        # generic unbranded look on a retry.
        if username and _table_exists_safe(conn, "students"):
            row = conn.execute(
                "SELECT c.school_id FROM students st JOIN classes c ON c.id=st.class_id "
                "WHERE LOWER(st.username)=LOWER(?) OR LOWER(TRIM(st.admission_no))=LOWER(?) "
                "OR LOWER(TRIM(COALESCE(st.register_no,'')))=LOWER(?) LIMIT 1",
                (username, username, username),
            ).fetchone()
            if row:
                return conn.execute("SELECT * FROM schools WHERE id=?", (row["school_id"],)).fetchone()
        if username and _table_exists_safe(conn, "parent_accounts"):
            row = conn.execute("SELECT school_id FROM parent_accounts WHERE LOWER(username)=LOWER(?) LIMIT 1", (username,)).fetchone()
            if row:
                return conn.execute("SELECT * FROM schools WHERE id=?", (row["school_id"],)).fetchone()
        return None
    finally:
        if own_conn:
            conn.close()


def _auth_branding_payload(school):
    if not school:
        return {
            "school_name": "My School Hub", "logo_url": None, "branding": False,
            "opacity": 0.0, "position": "center", "background_style": "plain",
            "show_name": True,
        }
    logo = school["logo_filename"] if "logo_filename" in school.keys() else None
    enabled = bool(school["auth_branding_enabled"] if "auth_branding_enabled" in school.keys() else 1)
    active = str(school["activation_status"] or "").lower() == "active"
    branding = bool(enabled and active and logo)
    return {
        "school_id": school["id"],
        "school_name": school["name"],
        "logo_url": url_for("portal_logo", school_id=school["id"]) if branding else None,
        "branding": branding,
        "opacity": float(school["auth_logo_opacity"] if "auth_logo_opacity" in school.keys() and school["auth_logo_opacity"] is not None else 0.10),
        "position": school["auth_logo_position"] if "auth_logo_position" in school.keys() else "center",
        "background_style": school["auth_background_style"] if "auth_background_style" in school.keys() else "watermark",
        "show_name": bool(school["auth_show_school_name"] if "auth_show_school_name" in school.keys() else 1),
    }


@app.route("/auth/branding")
def auth_branding():
    conn = get_db()
    school = _public_auth_school(conn)
    payload = _auth_branding_payload(school)
    conn.close()
    return jsonify(payload)


def _school_bg(school):
    if not school:
        return None
    k = school.keys()
    if "bg_mode" not in k:
        return None
    return branding_backgrounds.build(school["bg_mode"], school["bg_preset"], school["bg_color1"], school["bg_color2"], school["bg_angle"])


@app.context_processor
def inject_custom_background():
    """V107: custom background for the dashboards (signed-in school) and - only if 'Apply Custom Background to Authentication Pages' is ON -
    for the sign-in / sign-up screens of the tenant being visited. Built by branding_backgrounds.py from validated values only."""
    dash = auth = None
    try:
        if session.get("school_id"):
            conn = get_db()
            dash = _school_bg(get_school(conn, session["school_id"]))
            conn.close()
        else:
            school = _public_auth_school()
            if school and "bg_apply_auth" in school.keys() and school["bg_apply_auth"]:
                auth = _school_bg(school)
    except Exception:
        pass
    return dict(custom_bg=dash, auth_custom_bg=auth)


@app.context_processor
def inject_portal_school():
    return dict(portal_school=g.get("portal_school"))


@app.context_processor
def inject_auth_branding():
    # Keep public auth pages school-aware without making school branding global.
    try:
        school = _public_auth_school()
        payload = _auth_branding_payload(school)
        return dict(
            auth_school=school,
            auth_school_name=payload.get("school_name"),
            auth_logo_url=payload.get("logo_url"),
            auth_branding=payload.get("branding", False),
            auth_logo_opacity=payload.get("opacity", 0.0),
            auth_logo_position=payload.get("position", "center"),
            auth_background_style=payload.get("background_style", "plain"),
            auth_show_school_name=payload.get("show_name", True),
        )
    except Exception:
        return dict(auth_school=None, auth_school_name="My School Hub", auth_logo_url=None,
                    auth_branding=False, auth_logo_opacity=0.0, auth_logo_position="center",
                    auth_background_style="plain", auth_show_school_name=True)


def _ended_session_response(message):
    """Redirect to sign-in with a message - except for a device's own session probe (/api/sync/session), which gets a plain JSON answer
    ("this session ended") so the device can end that person's offline access instead of choking on a sign-in page."""
    if request.path == "/api/sync/session":
        resp = jsonify({"authenticated": False, "ended": True, "fingerprint": "", "username": "", "role": None, "school_id": None,
                        "csrf": get_csrf_token(), "offline_window_days": int(app.config.get("OFFLINE_WINDOW_DAYS", 7)),
                        "offline_idle_minutes": int(app.config.get("OFFLINE_IDLE_LOCK_MINUTES", 0))})
        resp.headers["Cache-Control"] = "no-store"
        return resp
    flash(message, "error")
    return redirect(url_for("login"))


@app.before_request
def _check_force_logout():
    school_id = session.get("school_id")
    login_time = session.get("login_time")
    if school_id and login_time and ("user_id" in session or "student_id" in session):
        conn = get_db()
        row = conn.execute("SELECT force_logout_at FROM schools WHERE id=?", (school_id,)).fetchone()
        conn.close()
        if row and row["force_logout_at"] and login_time <= row["force_logout_at"]:
            session.clear()
            return _ended_session_response("You've been signed out by your school administrator. Please log in again.")
    return None


@app.route("/portal-logo/<int:school_id>")
def portal_logo(school_id):
    """Publicly serves a school's logo so its subdomain's login page can
    show it before anyone has signed in — a school's own logo isn't
    sensitive, so this is intentionally not session-gated."""
    conn = get_db()
    school = get_school(conn, school_id)
    conn.close()
    if (not school or not school["logo_filename"] or
        str(school["activation_status"] or "").lower() != "active" or
        bool(school["is_archived"] if "is_archived" in school.keys() else 0)):
        return "", 404
    response = fs_http.serve(STORAGE, NS_LOGOS, school["logo_filename"])
    response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


# ---------- helpers ----------

def _table_exists_safe(conn, name):
    return _compat_table_exists(conn, name)

def parent_login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if "parent_id" not in session:
            return redirect(url_for("login"))
        conn = get_db()
        parent = conn.execute("SELECT * FROM parent_accounts WHERE id=? AND school_id=?", (session["parent_id"], session.get("school_id"))).fetchone()
        conn.close()
        if not parent or not parent["is_active"]:
            session.clear(); flash("This parent account is no longer active.", "error"); return redirect(url_for("login"))
        return f(*args, **kwargs)
    return wrapped

def parent_child(conn, parent_id, student_id):
    return conn.execute(
        "SELECT s.*, c.name AS class_name, c.school_id FROM parent_students ps "
        "JOIN students s ON s.id=ps.student_id JOIN classes c ON c.id=s.class_id "
        "WHERE ps.parent_id=? AND ps.school_id=? AND ps.status='verified' AND s.id=? AND s.is_active=1",
        (parent_id, current_school_id(), student_id),
    ).fetchone()

def parent_children(conn, parent_id):
    return conn.execute(
        "SELECT s.*, c.name AS class_name FROM parent_students ps "
        "JOIN students s ON s.id=ps.student_id JOIN classes c ON c.id=s.class_id "
        "WHERE ps.parent_id=? AND ps.school_id=? AND ps.status='verified' AND s.is_active=1 ORDER BY s.first_name, s.last_name",
        (parent_id, current_school_id()),
    ).fetchall()

def login_required(*roles):
    def decorator(f):
        @wraps(f)
        def wrapped(*args, **kwargs):
            if "user_id" not in session:
                return redirect(url_for("login"))
            # A session must not outlive its account: if an admin deactivated
            # or deleted this user since they logged in, end it now.
            _conn = get_db()
            _u = _conn.execute("SELECT is_active,school_id,tenant_id FROM users WHERE id=?",(session["user_id"],)).fetchone()
            _school=_conn.execute("SELECT id,tenant_id,activation_status,is_suspended,is_archived FROM schools WHERE id=?",(session.get("school_id"),)).fetchone()
            tenant_ok=bool(_u and _school and _u["school_id"]==_school["id"] and _u["tenant_id"]==_school["tenant_id"] and session.get("tenant_id")==_school["tenant_id"])
            _conn.close()
            if _u is None or not _u["is_active"]:
                session.clear()
                flash("This account is no longer active. Contact your school admin.", "error")
                return redirect(url_for("login"))
            if not tenant_ok: session.clear(); flash("Your tenant session is invalid. Please sign in again.","error"); return redirect(url_for("login"))
            if not _school or _school["activation_status"]!="active" or _school["is_suspended"] or _school["is_archived"]: session.clear(); flash("This school is not currently available.","error"); return redirect(url_for("login"))
            if roles and session.get("role") not in roles:
                flash("You don't have access to that page.", "error")
                return redirect(url_for("dashboard"))
            return f(*args, **kwargs)
        return wrapped
    return decorator


def current_school_id():
    return session.get("school_id")

def current_tenant_id():
    return session.get("tenant_id")


def request_id():
    rid = request.headers.get("X-Request-ID") or session.get("request_id") or secrets.token_hex(12)
    session["request_id"] = rid
    return rid

def security_event(conn, event_name, decision="allowed", details=None, resource_type=None, resource_id=None, school_id=None, tenant_id=None):
    """Append a structured security event without exposing secrets."""
    conn.execute("INSERT INTO security_events(event_name,actor_user_id,actor_role,actor_name,school_id,tenant_id,resource_type,resource_id,decision,details,request_id) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (event_name, session.get("user_id"), session.get("role"), session.get("name"), school_id or session.get("school_id"), tenant_id or session.get("tenant_id"), resource_type, resource_id, decision, (details or "")[:1000], request_id()))

def audit_status_change(conn, entity_type, entity_id, status_type, previous_status, new_status, reason=""):
    conn.execute("INSERT INTO status_history(entity_type,entity_id,status_type,previous_status,new_status,changed_by,reason,school_id,tenant_id,request_id) VALUES(?,?,?,?,?,?,?,?,?,?)",
                 (entity_type,entity_id,status_type,previous_status,new_status,session.get("user_id"),reason,current_school_id(),current_tenant_id(),request_id()))

def validate_password_policy(password, username=None):
    errors=[]
    if not password or len(password)<8 or len(password)>128: errors.append("Password must be 8–128 characters.")
    if password and not re.search(r"[A-Z]", password): errors.append("Password must contain an uppercase letter.")
    if password and not re.search(r"[a-z]", password): errors.append("Password must contain a lowercase letter.")
    if password and not re.search(r"\d", password): errors.append("Password must contain a number.")
    if password and not re.search(r"[^A-Za-z0-9]", password): errors.append("Password must contain a special character.")
    if username and password and username.lower() in password.lower(): errors.append("Password must not contain your username.")
    return errors

def _security_audit_event(conn, action, details, school_id=None):
    try: log_audit(conn, session.get("role", "system"), session.get("name", "System"), action, details=details, school_id=school_id)
    except Exception: pass


def current_term(conn):
    return conn.execute(
        "SELECT terms.*, sessions.name as session_name FROM terms "
        "JOIN sessions ON sessions.id = terms.session_id "
        "WHERE terms.is_active=1 AND sessions.school_id=? LIMIT 1",
        (current_school_id(),),
    ).fetchone()


def resolve_term(conn, requested_term_id=None):
    """Returns the requested term (if it belongs to this school) or the
    currently active term otherwise — used so broadsheets/results can show
    a past term's data, not just whatever's active right now."""
    if requested_term_id:
        term = conn.execute(
            "SELECT terms.*, sessions.name as session_name FROM terms "
            "JOIN sessions ON sessions.id = terms.session_id "
            "WHERE terms.id=? AND sessions.school_id=?",
            (requested_term_id, current_school_id()),
        ).fetchone()
        if term:
            return term
    return current_term(conn)


def resolve_session(conn, requested_session_id=None):
    """Same idea as resolve_term, but for a whole academic session — used
    by the cumulative/annual result, which spans every term in a session
    rather than just one."""
    if requested_session_id:
        s = conn.execute(
            "SELECT * FROM sessions WHERE id=? AND school_id=?",
            (requested_session_id, current_school_id()),
        ).fetchone()
        if s:
            return s
    return conn.execute(
        "SELECT * FROM sessions WHERE school_id=? AND is_active=1 LIMIT 1", (current_school_id(),)
    ).fetchone()


# Terms are always named "1st Term" / "2nd Term" / "3rd Term" from the
# fixed dropdown on Setup → Terms, so cumulative results can order them
# chronologically by name — any other name (very old/custom data) just
# sorts after these three, in creation order.
_TERM_ORDER = {"1st Term": 1, "2nd Term": 2, "3rd Term": 3}


def term_sort_key(t):
    return (_TERM_ORDER.get(t["name"], 99), t["id"])


def terms_for_session(conn, session_id):
    rows = conn.execute("SELECT * FROM terms WHERE session_id=?", (session_id,)).fetchall()
    return sorted(rows, key=term_sort_key)


def student_class_for_session(conn, student_id, session_id):
    """Which class this student was in during a given session — mirrors
    student_class_for_term, but keyed directly by session."""
    row = conn.execute(
        "SELECT class_id FROM enrollments WHERE student_id=? AND session_id=?",
        (student_id, session_id),
    ).fetchone()
    if row:
        return row["class_id"]
    current = conn.execute("SELECT class_id FROM students WHERE id=?", (student_id,)).fetchone()
    return current["class_id"] if current else None


def all_terms_for_school(conn):
    return conn.execute(
        "SELECT terms.*, sessions.name as session_name FROM terms "
        "JOIN sessions ON sessions.id = terms.session_id "
        "WHERE sessions.school_id=? ORDER BY sessions.id DESC, terms.id DESC",
        (current_school_id(),),
    ).fetchall()


def student_class_for_term(conn, student_id, term_id):
    """Which class this student was actually in during the given term's
    session — falls back to their current class if no enrollment record
    exists for that session (e.g. very old data predating this feature)."""
    row = conn.execute(
        "SELECT e.class_id FROM enrollments e JOIN terms t ON t.session_id = e.session_id "
        "WHERE e.student_id=? AND t.id=?", (student_id, term_id),
    ).fetchone()
    if row:
        return row["class_id"]
    current = conn.execute("SELECT class_id FROM students WHERE id=?", (student_id,)).fetchone()
    return current["class_id"] if current else None


def result_class_published(conn, school_id, class_id, term_id):
    """Whether THIS SPECIFIC class's result has actually been published for this term —
    never just whether some other class in the same term happens to be published.
    terms.is_published is a legacy, term-wide "at least one class published" signal kept
    only for old summary screens (see v63_core.sync_term_flag); every route that lets a
    student/parent view, print, download or email an actual result must gate on this
    per-class answer instead, or a result could leak the moment ANY class in the school
    gets published, regardless of whether that student's own class has been approved yet."""
    if not class_id:
        return False
    return v63_core.is_published(conn, school_id, class_id, term_id)


def get_grading_config(conn):
    return conn.execute(
        "SELECT * FROM grading_config WHERE school_id=? LIMIT 1", (current_school_id(),)
    ).fetchone()


def compute_total(ca1, ca2, exam, ca3=0):
    return round((ca1 or 0) + (ca2 or 0) + (ca3 or 0) + (exam or 0), 2)


def ca3_enabled(config):
    """CA3 is optional: a school switches it on by giving it a maximum above 0.
    Every existing school keeps it off (ca3_max = 0) until an admin opts in."""
    try:
        return bool(config and (config["ca3_max"] or 0) > 0)
    except (KeyError, IndexError):
        return False


class ScoreChangeError(ValueError):
    """Raised when a score write is refused (cross-school reference, missing reason, ...)."""


def _actor_role_label():
    if session.get("rbac_role"):
        return session["rbac_role"]
    pos = session.get("position")
    if pos and pos in POSITION_LABELS:
        return POSITION_LABELS[pos]
    return (session.get("role") or "user").replace("_", " ").title()


def save_score(conn, student_id, subject_id, term_id, ca1, ca2, ca3, exam, user_id, reason=None, source="score_entry"):
    """The one place an online score row is written (form save and CSV import both come through here).
    Every real change is written to the append-only score_audit log in the SAME transaction as the score,
    so a score can never change without a history row (and vice versa)."""
    ctx = conn.execute(
        "SELECT st.first_name, st.last_name, st.other_names, st.admission_no, st.class_id, c.name AS class_name, c.school_id, "
        "sc.tenant_id, sub.name AS subject_name, t.name AS term_name, t.session_id, se.name AS session_name, t.is_published "
        "FROM students st JOIN classes c ON c.id=st.class_id JOIN schools sc ON sc.id=c.school_id "
        "JOIN subjects sub ON sub.id=? AND sub.school_id=c.school_id "
        "JOIN terms t ON t.id=? JOIN sessions se ON se.id=t.session_id AND se.school_id=c.school_id "
        "WHERE st.id=?", (subject_id, term_id, student_id)).fetchone()
    if not ctx or ctx["school_id"] != current_school_id():
        raise ScoreChangeError("That student, subject or term does not belong to your school.")
    # Defense in depth: even if a screen or API forgot to check, only the assigned subject teacher can write (see score_write_denial).
    _denied = score_write_denial(conn, ctx["class_id"], subject_id, user_id)
    if _denied:
        raise ScoreChangeError(_denied)
    lock_state = v63_core.publication_status(conn, ctx["school_id"], ctx["class_id"], term_id)
    if lock_state in v63_core.LOCKED_STATES:
        raise ScoreChangeError(
            f"Scores are locked: this class's result is '{v63_core.STATE_LABELS[lock_state]}'. "
            "A published result must be reopened (with a reason) and pass approval again before scores can change.")
    existing = conn.execute(
        "SELECT * FROM scores WHERE student_id=? AND subject_id=? AND term_id=?",
        (student_id, subject_id, term_id),
    ).fetchone()
    old_vals = (existing["ca1"], existing["ca2"], existing["ca3"], existing["exam"]) if existing else (None, None, None, None)
    changed = (existing is None and any((ca1, ca2, ca3, exam))) or (
        existing is not None and (existing["ca1"] != ca1 or existing["ca2"] != ca2 or (existing["ca3"] or 0) != ca3 or existing["exam"] != exam))
    reason = (reason or "").strip()[:300] or None
    # "reopened" is the one state that means this class's result WAS published and has since been
    # unlocked for correction — that's the case that needs a mandatory reason for the audit trail.
    # (ctx["is_published"], the legacy term-wide flag, would be wrong here: it can still read True
    # off some OTHER class in the same term, or already read False the moment this was the only
    # published class and got reopened — either way it doesn't describe THIS class's own history.)
    if changed and lock_state == "reopened" and not reason:
        raise ScoreChangeError("This class's result was published and is now reopened. Enter a reason for the score change.")
    if changed:
        old_total = compute_total(old_vals[0], old_vals[1], old_vals[3], old_vals[2]) if existing else None
        new_total = compute_total(ca1, ca2, exam, ca3)
        conn.execute(
            "INSERT INTO score_history (student_id, subject_id, term_id, old_ca1, old_ca2, old_ca3, old_exam, "
            "new_ca1, new_ca2, new_ca3, new_exam, changed_by, tenant_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (student_id, subject_id, term_id, *(old_vals[0], old_vals[1], old_vals[2], old_vals[3]), ca1, ca2, ca3, exam, user_id, ctx["tenant_id"]),
        )
        full_name = " ".join(x for x in (ctx["last_name"], ctx["first_name"], ctx["other_names"]) if x)
        conn.execute(
            "INSERT INTO score_audit(school_id,tenant_id,student_id,student_name,admission_no,subject_id,subject_name,class_id,class_name,"
            "session_id,session_name,term_id,term_name,old_ca1,old_ca2,old_ca3,old_exam,old_total,new_ca1,new_ca2,new_ca3,new_exam,new_total,"
            "difference,changed_by,changed_by_name,changed_by_role,result_status,reason,source,action,class_arm,roles_held,server_timestamp) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ctx["school_id"], ctx["tenant_id"], student_id, full_name, ctx["admission_no"], subject_id, ctx["subject_name"],
             ctx["class_id"], ctx["class_name"], ctx["session_id"], ctx["session_name"], term_id, ctx["term_name"],
             old_vals[0], old_vals[1], old_vals[2], old_vals[3], old_total, ca1, ca2, ca3, exam, new_total,
             round(new_total - (old_total or 0), 2), user_id, session.get("name"), _actor_role_label(),
             # This class's own workflow state at the moment of the change (Draft/Submitted/Under Review/
             # Returned/Approved/Published/Reopened) — not the term-wide "some class is published" flag,
             # which could otherwise mislabel a change to a still-unpublished class as "Published" just
             # because a different class in the same term had already gone through approval.
             v63_core.STATE_LABELS[lock_state], reason, source,
             ("entered" if existing is None else ("cleared" if all(v is None for v in (ca1, ca2, ca3, exam)) else
              ("changed_after_return" if v63_core.publication_status(conn, ctx["school_id"], ctx["class_id"], term_id) in ("returned", "reopened") else "edited"))),
             (conn.execute("SELECT arm FROM classes WHERE id=?", (ctx["class_id"],)).fetchone() or {"arm": None})["arm"] if "arm" in _compat_table_columns(conn, "classes") else None,
             ", ".join(sorted({a["role"] for a in active_role_assignments(conn, user_id, ctx["school_id"])})) or None,
             v63_core.server_stamp()),
        )
    conn.execute(
        "INSERT INTO scores (student_id, subject_id, term_id, ca1, ca2, ca3, exam) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(student_id, subject_id, term_id) DO UPDATE SET "
        "ca1=excluded.ca1, ca2=excluded.ca2, ca3=excluded.ca3, exam=excluded.exam",
        (student_id, subject_id, term_id, ca1, ca2, ca3, exam),
    )


def score_range_errors(config, ca1, ca2, ca3, exam):
    errs = []
    for label, value, limit in (("CA1", ca1, config["ca1_max"]), ("CA2", ca2, config["ca2_max"]),
                                ("CA3", ca3, config["ca3_max"] or 0), ("Exam", exam, config["exam_max"])):
        if value < 0 or value > limit:
            errs.append(f"{label} {value:g} is outside 0–{limit:g}")
    return errs


def class_in_school(conn, class_id):
    return conn.execute(
        "SELECT * FROM classes WHERE id=? AND school_id=?", (class_id, current_school_id())
    ).fetchone()


def subject_in_school(conn, subject_id):
    return conn.execute(
        "SELECT * FROM subjects WHERE id=? AND school_id=?", (subject_id, current_school_id())
    ).fetchone()


def student_in_school(conn, student_id):
    row = conn.execute(
        "SELECT s.* FROM students s JOIN classes c ON c.id=s.class_id "
        "WHERE s.id=? AND c.school_id=?", (student_id, current_school_id())
    ).fetchone()
    return row


def teacher_in_school(conn, teacher_id):
    return conn.execute(
        "SELECT * FROM users WHERE id=? AND school_id=? AND role='teacher'",
        (teacher_id, current_school_id()),
    ).fetchone()


def require_class_result_access(conn, class_id, permission="view"):
    """Authorize a class using the authenticated user's scoped assignment first,
    then retain the legacy form-teacher/result rule for older accounts."""
    class_row = class_in_school(conn, class_id)
    if not class_row:
        flash("That class doesn't exist.", "error")
        return redirect(url_for("dashboard"))
    # Subject Teachers are deliberately excluded from full-result/broadsheet access.
    if session.get("role") == "teacher" and (session.get("rbac_role") or "") == "Subject Teacher":
        flash("Subject Teachers can access only their assigned subject scores.", "error")
        return redirect(url_for("dashboard"))
    level = class_row["level"] if "level" in class_row.keys() else None
    if session.get("role") == "teacher" and (session.get("rbac_role") or "") in ("", "Teacher"):
        # The default Teacher role carries no class-wide result permission: only the class's own Form Teacher (or senior
        # staff by position) may see its results/broadsheet.
        if can_view_class_results(conn, session.get("role"), session.get("position"), session.get("user_id"), class_id):
            return None
        flash("You don't have access to view results for this class.", "error")
        return redirect(url_for("dashboard"))
    if can_access_scope(session.get("user_id"), current_school_id(), permission,
                        school_level=level, class_id=class_id):
        return None
    if not can_view_class_results(conn, session.get("role"), session.get("position"), session.get("user_id"), class_id):
        flash(
            "You don't have access to view results for this class. Only the principal, "
            "vice principal, exam officer, and this class's form teacher can view its results.",
            "error",
        )
        return redirect(url_for("dashboard"))
    return None


def get_accessible_class_ids(conn, role, position, user_id):
    if can_view_all_results(role, position):
        return "all"
    return form_teacher_class_ids(conn, user_id)


# ---------- senior staff, score permissions, and "my classes" ----------
# RBAC role names that give school-wide OVERSIGHT (view everything, never write other people's scores).
SENIOR_RBAC_ROLES = {"Principal", "Head Teacher", "Vice Principal", "Vice Principal / Deputy Principal", "Deputy Head",
                     "Examination Officer", "Examination/Result Officer"}
# ...and the ones whose dashboards also show the staff-statistics card (oversight + the Registrar who keeps the school's records).
STAFF_STATS_RBAC_ROLES = SENIOR_RBAC_ROLES | {"Registrar / Admissions Officer"}


def _held_roles(conn):
    """Position + every active RBAC role of the signed-in staff member, read fresh from the database (never from a stale session)."""
    held = set()
    uid, sid_ = session.get("user_id"), current_school_id()
    if not uid or not sid_:
        return held, None
    u = conn.execute("SELECT position, rbac_role FROM users WHERE id=? AND school_id=?", (uid, sid_)).fetchone()
    position = u["position"] if u else None
    if u and u["rbac_role"]:
        held.add(canonical_rbac_role(u["rbac_role"]))
    for a in active_role_assignments(conn, uid, sid_):
        held.add(canonical_rbac_role(a["role"]))
    return held, position


def is_senior_staff(conn):
    """School Admin / Sub-Admin, or a Principal / Vice Principal / Exam Officer (by position or by RBAC role). These people OVERSEE the
    school: they may view scores for every class and subject, but they get no write access from that alone (see score_write_denial)."""
    role = session.get("role")
    if role in SCHOOL_MANAGER_ROLES:
        return True
    if role != "teacher":
        return False
    held, position = _held_roles(conn)
    return position in FULL_ACCESS_POSITIONS or bool(held & SENIOR_RBAC_ROLES)


def shows_staff_stats(conn):
    """Which dashboards carry the Total Staff card: admins, senior staff (Principal / VP / Exam Officer) and the Registrar."""
    if is_senior_staff(conn):
        return True
    if session.get("role") != "teacher":
        return False
    held, _ = _held_roles(conn)
    return bool(held & STAFF_STATS_RBAC_ROLES)


# ---------- result downloads (V154) ----------
# WHO may download / print student results, broadsheets and result reports:
#   * the School Admin, the Principal and the Vice Principal (by position or RBAC role), always;
#   * other KEY OFFICE HOLDERS (Sub-Admin, Exam Officer, HOD, Registrar, Bursar ...) only when the School Admin has explicitly ticked
#     "Download / print results" for them on /admin/result-permissions (stored as the 'result.download' grant, no new table);
#   * never a teacher who holds only teaching roles (Teacher / Subject Teacher / Class Teacher), even if a grant exists for them.
# Teachers keep everything else: entering scores, viewing their results, the on-screen broadsheet. Students and parents use their own
# endpoints (student_result_pdf ... / parent_result_pdf ...) and are not affected.
RESULT_DOWNLOAD_PERMISSION = "result.download"
DOWNLOAD_LEADERSHIP_POSITIONS = {"principal", "vice_principal"}
DOWNLOAD_LEADERSHIP_ROLES = {"Principal", "Vice Principal", "Vice Principal / Deputy Principal", "Deputy Head"}
TEACHING_ONLY_ROLES = {"Teacher", "Subject Teacher", "Class Teacher / Form Teacher"}
# Every staff route that sends or prints a result sheet, broadsheet or result report. Enforced centrally in _guard_result_downloads().
RESULT_DOWNLOAD_ENDPOINTS = frozenset({
    "broadsheet_pdf", "broadsheet_print", "result_pdf", "result_print", "cumulative_result_pdf", "cumulative_result_print",
    "class_results_pdf", "pdf_job_page", "pdf_job_status", "pdf_job_download", "pdf_job_retry",
    "report_broadsheet", "report_subject_performance", "report_student_history",
})


def user_roles_and_position(conn, user_id, school_id):
    """(set of canonical RBAC roles, position) of ANY staff member of a school, read fresh from the database."""
    held = set()
    u = conn.execute("SELECT position, rbac_role FROM users WHERE id=? AND school_id=?", (user_id, school_id)).fetchone()
    if not u:
        return held, None
    if u["rbac_role"]:
        held.add(canonical_rbac_role(u["rbac_role"]))
    for a in active_role_assignments(conn, user_id, school_id):
        held.add(canonical_rbac_role(a["role"]))
    return held, u["position"]


def user_can_download_results(conn, user_id, school_id, role):
    """The single rule behind every result download/print. ``role`` is the account's login role ('admin', 'sub_admin', 'teacher' ...)."""
    if not user_id or not school_id:
        return False
    if role == "admin":
        return True
    held, position = user_roles_and_position(conn, user_id, school_id)
    if position in DOWNLOAD_LEADERSHIP_POSITIONS or (held & DOWNLOAD_LEADERSHIP_ROLES):
        return True
    if role == "teacher" and position not in FULL_ACCESS_POSITIONS and held <= TEACHING_ONLY_ROLES:
        return False                                   # a plain teacher: no grant can unlock this
    return v63_core.has_workflow_permission(conn, user_id, RESULT_DOWNLOAD_PERMISSION)


def result_downloads_allowed():
    """Can the SIGNED-IN staff member download / print results? Cached for the request; also exposed to templates (hide the buttons)."""
    if "user_id" not in session:
        return False
    cached = getattr(g, "_result_downloads_ok", None)
    if cached is None:
        conn = get_db()
        try:
            cached = bool(user_can_download_results(conn, session.get("user_id"), current_school_id(), session.get("role")))
        finally:
            conn.close()
        g._result_downloads_ok = cached
    return cached


app.jinja_env.globals["result_downloads_allowed"] = result_downloads_allowed
DOWNLOAD_DENIED_MESSAGE = ("Downloading and printing results, broadsheets and result reports is limited to the School Admin, the Principal, "
                           "the Vice Principal and staff the School Admin has authorised. You can still enter and view results.")


@app.before_request
def _guard_result_downloads():
    """Backend enforcement: a hidden button is not security, so every download/print route is checked here before its view runs."""
    if request.endpoint not in RESULT_DOWNLOAD_ENDPOINTS or "user_id" not in session:
        return None                                     # not a result download, or no staff session (login_required deals with that)
    if result_downloads_allowed():
        return None
    app.logger.warning("result download blocked: user=%s role=%s school=%s endpoint=%s", session.get("user_id"), session.get("role"),
                       session.get("school_id"), request.endpoint)
    wants_json = request.path.startswith("/api/") or request.is_json or request.accept_mimetypes.best == "application/json"
    if wants_json:
        resp = jsonify({"ok": False, "error": "download_not_permitted", "message": DOWNLOAD_DENIED_MESSAGE})
    else:
        resp = make_response(render_template("result_download_denied.html", message=DOWNLOAD_DENIED_MESSAGE))
    resp.status_code = 403
    resp.headers["X-Download-Policy"] = "denied"          # lets support/tests tell this block from a view's own 403
    resp.headers["Cache-Control"] = "no-store"
    return resp


def _approved_conflict_override(conn, class_id, subject_id):
    """The ONE exception to "only the assigned teacher writes": a School Admin / Sub-Admin approving "apply the offline version" of an
    open score conflict. offline_sync._apply_score replays the saved entry through the real score route inside an internal client whose
    (server-signed, never browser-supplied) session carries `_conflict_approval` = the conflict id. It is honoured only when that conflict
    is still open, belongs to this school, is a score conflict, and names exactly this class, subject and student, so it can never be
    used to write anything else. Result locks, score ranges and the audit trail still apply to the replay."""
    cid = session.get("_conflict_approval")
    if not cid or session.get("role") not in ("admin", "sub_admin"):
        return False
    row = conn.execute("SELECT kind, client_payload FROM sync_conflicts WHERE id=? AND school_id=? AND resolved=0",
                       (cid, current_school_id())).fetchone()
    if not row or row["kind"] != "score":
        return False
    try:
        pl = json.loads(row["client_payload"] or "{}")
        want_student = (pl.get("body") or {}).get("student_id")
        got_student = (request.get_json(silent=True) or {}).get("student_id")
        return (int(pl.get("class_id")) == int(class_id) and int(pl.get("subject_id")) == int(subject_id)
                and want_student is not None and int(want_student) == int(got_student))
    except (TypeError, ValueError):
        return False


def score_write_denial(conn, class_id, subject_id, user_id=None):
    """THE rule for who may write a score; returns None when the person may, otherwise a short reason.

    A score can be entered, changed or cleared only by the person ASSIGNED to that subject in that class (class_subjects.teacher_id) and
    only while their RBAC scope allows editing it. Holding the Admin, Sub-Admin, Principal, Vice Principal or Exam Officer role does NOT
    by itself grant this: those roles are view-only on scores unless the person has also been explicitly assigned the subject, and then
    only for that subject and class. Teachers therefore can never touch another teacher's scores. The check also fixes the tenant: the
    class, the subject and the person must all belong to the current school.
    Every score write path (form, JSON row API, CSV import, save_score itself) calls this, so it holds even if a screen is bypassed.
    Result locks / approval states are separate and still enforced by the callers (v63_core.publication_status)."""
    uid = user_id if user_id is not None else session.get("user_id")
    school = current_school_id()
    cs = conn.execute(
        "SELECT cs.teacher_id, c.school_id AS class_school, c.level AS class_level, s.school_id AS subject_school "
        "FROM class_subjects cs JOIN classes c ON c.id=cs.class_id JOIN subjects s ON s.id=cs.subject_id "
        "WHERE cs.class_id=? AND cs.subject_id=?", (class_id, subject_id)).fetchone()
    if not cs or cs["class_school"] != school or cs["subject_school"] != school:
        return "This subject is not assigned to this class."
    if (not uid or cs["teacher_id"] != uid) and not _approved_conflict_override(conn, class_id, subject_id):
        return ("Only the teacher assigned to this subject and class can enter or change its scores. "
                "Administrators and senior staff can view scores but cannot edit them unless they are assigned the subject.")
    if not can_access_scope(uid, school, "edit", school_level=cs["class_level"], class_id=class_id, subject_id=subject_id):
        return "You do not have permission to enter scores for this class and subject."
    return None


def teacher_assigned_classes(conn, school_id, user_id):
    """Every class assigned to this staff member RIGHT NOW (read live, so a change by the admin shows on the next page view):
    classes they are Form Teacher of, and classes where they are the assigned subject teacher (with those subjects).
    Scoped to the school; returned in school order (SS1 Science 1 ... SS3 Commercial)."""
    out = {}
    for c in conn.execute("SELECT id, name, category FROM classes WHERE school_id=? AND form_teacher_id=?", (school_id, user_id)).fetchall():
        out[c["id"]] = {"id": c["id"], "name": c["name"], "category": c["category"], "is_form": True, "subjects": []}
    for r in conn.execute(
            "SELECT c.id, c.name, c.category, s.id AS subject_id, s.name AS subject_name FROM class_subjects cs "
            "JOIN classes c ON c.id=cs.class_id JOIN subjects s ON s.id=cs.subject_id "
            "WHERE cs.teacher_id=? AND c.school_id=? AND s.school_id=? ORDER BY s.name", (user_id, school_id, school_id)).fetchall():
        e = out.setdefault(r["id"], {"id": r["id"], "name": r["name"], "category": r["category"], "is_form": False, "subjects": []})
        e["subjects"].append({"id": r["subject_id"], "name": r["subject_name"]})
    return sorted(out.values(), key=lambda e: class_sort_key(e["name"]))


def require_cumulative_enabled(conn):
    """Returns None if this school has Cumulative Result turned on, or a
    redirect response otherwise."""
    school = get_school(conn, current_school_id())
    if not school or not school["cumulative_enabled"]:
        flash("Cumulative/Annual results are turned off for this school. Enable it under Result Display Settings.", "error")
        return redirect(url_for("dashboard"))
    return None


# ---------- PWA: manifest & service worker (served at root scope) ----------

@app.route("/service-worker.js")
def service_worker():
    """Offline-capable worker (V113): caches the app shell and the pages a signed-in user has opened, and shows
    a friendly offline page otherwise. Writes made offline are queued by the page scripts, not by this worker."""
    # V151: the worker's cache version is a hash of the static files themselves, so ANY changed CSS/JS/icon gives a new worker (and a fresh,
    # separately named cache) without anybody remembering to bump a number. The browser also re-checks the engine file the worker imports.
    src = open(os.path.join(app.static_folder, "service-worker.js"), encoding="utf-8").read()
    resp = make_response(src.replace("__SH_BUILD__", _static_build_id()))
    resp.mimetype = "application/javascript"
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-store"
    return resp


_STATIC_BUILD = {"at": 0.0, "id": "dev"}


def _static_build_id():
    """Short content hash of every file under /static (about 1 MB: cheap). Recomputed at most every 5 minutes."""
    import hashlib as _hl, time as _t
    if _t.time() - _STATIC_BUILD["at"] < 300 and _STATIC_BUILD["id"] != "dev":
        return _STATIC_BUILD["id"]
    h = _hl.sha256()
    root = app.static_folder or ""
    for base, _dirs, files in sorted(os.walk(root)):
        for name in sorted(files):
            full = os.path.join(base, name)
            try:
                h.update(os.path.relpath(full, root).replace(os.sep, "/").encode())
                with open(full, "rb") as fh:
                    h.update(fh.read())
            except OSError:
                continue
    _STATIC_BUILD.update(at=_t.time(), id="b" + h.hexdigest()[:10])
    return _STATIC_BUILD["id"]


@app.route("/manifest.json")
def manifest():
    return send_from_directory("static", "manifest.json", mimetype="application/manifest+json")


@app.route("/school-logo")
def school_logo():
    if "school_id" not in session:
        return "", 404
    conn = get_db()
    school = get_school(conn, session["school_id"])
    conn.close()
    if not school or not school["logo_filename"]:
        return "", 404
    return fs_http.serve(STORAGE, NS_LOGOS, school["logo_filename"])


@app.context_processor
def inject_time_greeting():
    """Server-side greeting in the school's timezone; the browser then refines it to the user's own local time."""
    import zoneinfo
    tz = None
    try:
        if session.get("school_id"):
            conn = get_db()
            try:
                row = conn.execute("SELECT timezone FROM schools WHERE id=?", (session["school_id"],)).fetchone()
            finally:
                conn.close()
            tz = zoneinfo.ZoneInfo(row["timezone"]) if row and row["timezone"] else None
    except Exception:
        tz = None
    hour = (datetime.datetime.now(tz) if tz else datetime.datetime.now()).hour
    return {"time_greeting": greeting_for_hour(hour)}


@app.context_processor
def inject_me_avatar():
    """The signed-in user's passport (if any) for the dashboard header; clicking it opens their profile."""
    try:
        if session.get("student_id") and session.get("role") == "student":
            conn = get_db()
            try:
                r = conn.execute("SELECT first_name, last_name, photo_filename FROM students WHERE id=? AND school_id=?", (session["student_id"], session.get("school_id"))).fetchone()
            finally:
                conn.close()
            if r:
                return {"me_avatar": {"name": r["first_name"] or "Student", "initial": (r["first_name"] or "S")[0].upper(),
                                      "photo_url": url_for("student_self_photo") if r["photo_filename"] else None,
                                      "profile_url": url_for("student_self_profile")}}
        elif session.get("user_id") and session.get("school_id"):
            conn = get_db()
            try:
                r = conn.execute("SELECT name, photo_filename FROM users WHERE id=? AND school_id=?", (session["user_id"], session.get("school_id"))).fetchone()
            finally:
                conn.close()
            if r:
                return {"me_avatar": {"name": r["name"], "initial": (r["name"] or "U")[0].upper(),
                                      "photo_url": url_for("staff_photo", user_id=session["user_id"]) if r["photo_filename"] else None,
                                      "profile_url": url_for("staff_profile", user_id=session["user_id"])}}
    except Exception:
        app.logger.exception("Could not build the header avatar")
    return {}


def _hex_tuple(value, default="#1f6feb"):
    v = (value or "").strip().lstrip("#")
    if len(v) == 3:
        v = "".join(ch * 2 for ch in v)
    if not re.fullmatch(r"[0-9a-fA-F]{6}", v):
        v = default.lstrip("#")
    return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))


def hex_rgb(value):
    """V106: '#1f6feb' -> '31,111,235' so Bootstrap's rgba(var(--bs-primary-rgb), .x) follows the school's brand colour."""
    return ",".join(str(n) for n in _hex_tuple(value))


def contrast_ink(value):
    """V106: readable text colour (white or near-black) for any brand colour, by WCAG relative luminance."""
    def lin(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (lin(n) for n in _hex_tuple(value))
    return "#ffffff" if (0.2126 * r + 0.7152 * g + 0.0722 * b) < 0.4 else "#111827"


app.jinja_env.filters["hex_rgb"] = hex_rgb
app.jinja_env.filters["contrast_ink"] = contrast_ink


import branding_backgrounds
import role_charts
from greeting import first_name, greeting_for_hour, part_of_day   # V154: one greeting rule for server + tests
from class_order import class_sort_key, sort_classes, level_label   # one school-order for every chart and table
from passport_fit import save_passport, fit_passport, fit_logo   # V107: passport photographs
from identity_rules import GENDER_CODES, GENDER_LABELS, normalise_gender, parse_dob, identity_errors   # V107: the one DOB + Gender rule


app.jinja_env.globals["today_iso"] = lambda: datetime.date.today().isoformat()

WELCOME_COPY = {
    "platform": ("Welcome, Super Administrator!", "Here is an overview of all registered schools on the platform."),
    "admin": ("Welcome, Administrator!", "Here is an overview of your school system."),
    "teacher": ("Welcome, Teacher!", "Here is an overview of your classes, students and academic activities."),
    "accountant": ("Welcome, Accountant!", "Here is an overview of school fees, payments and financial activities."),
    "registrar": ("Welcome, Registrar!", "Here is an overview of student admissions and registration activities."),
    "student": ("Welcome, {name}!", "Here is an overview of your academic activities and progress."),
    "parent": ("Welcome, {name}!", "Here is an overview of your children's academic activities and progress."),
    "staff": ("Welcome, {name}!", "Here is an overview of your assigned duties and activities."),
}


def welcome_header_data(kind, name="", hint=""):
    """V107: the data behind the shared dashboard welcome header. The heading and description come from the role (never from user input);
    the clock uses the SCHOOL's timezone (the platform owner's uses Africa/Lagos) and the server's real UTC time as its anchor."""
    heading, desc = WELCOME_COPY.get(kind, WELCOME_COPY["staff"])
    tzname = "Africa/Lagos"
    if kind != "platform":
        try:
            conn = get_db()
            row = conn.execute("SELECT timezone FROM schools WHERE id=?", (current_school_id(),)).fetchone()
            conn.close()
            if row and row["timezone"]:
                tzname = row["timezone"]
        except Exception:
            pass
    try:
        now = datetime.datetime.now(datetime.timezone.utc).astimezone(zoneinfo.ZoneInfo(tzname))
    except Exception:
        tzname = "Africa/Lagos"
        now = datetime.datetime.now(datetime.timezone.utc).astimezone(zoneinfo.ZoneInfo(tzname))
    # V154: the greeting names the SIGNED-IN person (first name, titles skipped), never a hard-coded role or name. A student's own first name
    # arrives as ``hint``; the Super Admin's name lives under its own session key.
    who = hint if kind == "student" else ((session.get("platform_admin_name") if kind == "platform" else name) or hint)
    first = first_name(who)
    return {"kind": kind, "heading": heading.format(name=(name or "").strip() or "there"), "description": desc, "tz": tzname,
            "first_name": first, "greeting": greeting_for_hour(now.hour),
            "utc_ms": int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000),
            "date": f"{now.strftime('%A')}, {now.day} {now.strftime('%B %Y')}", "time": now.strftime("%I:%M %p").lstrip("0")}


app.jinja_env.globals["welcome_header_data"] = welcome_header_data

FONT_SCALES = (90, 100, 115, 130, 150)     # the A- / A+ steps (percent of the default text size)


def current_actor():
    """V107: who is signed in, as (kind, id) - staff/admin, student or parent - or None."""
    if session.get("user_id"):
        return ("user", session["user_id"])
    if session.get("student_id"):
        return ("student", session["student_id"])
    if session.get("parent_id"):
        return ("parent", session["parent_id"])
    if session.get("platform_admin_id"):                 # V155: the Super Admin's theme / text size now follow the person across devices too
        return ("platform", session["platform_admin_id"])
    return None


def get_ui_pref():
    actor = current_actor()
    pref = {"theme": None, "font_scale": 100}
    if not actor:
        return pref
    try:
        conn = get_db()
        row = conn.execute("SELECT theme, font_scale FROM ui_preferences WHERE kind=? AND actor_id=?", actor).fetchone()
        conn.close()
        if row:
            pref["theme"] = row["theme"] if row["theme"] in ("light", "dark") else None
            pref["font_scale"] = row["font_scale"] if row["font_scale"] in FONT_SCALES else 100
    except Exception:
        pass
    return pref


@app.context_processor
def inject_ui_pref():
    return {"ui_pref": get_ui_pref(), "font_scales": FONT_SCALES}


def identity_gaps(conn, school_id):
    """V107: records still missing a Date of Birth or a Gender (from before both became compulsory). Only THIS school's records;
    nothing is guessed - the school completes them through /admin/data-completion."""
    def gap(dob, gender):
        return (not (dob or "").strip()) or normalise_gender(gender) is None
    out = {"student": [], "staff": [], "parent": []}
    for r in conn.execute("SELECT s.id, s.first_name, s.last_name, s.admission_no, c.name AS class_name, s.date_of_birth, s.gender FROM students s "
                          "JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.is_active=1 AND COALESCE(s.is_deleted,0)=0 ORDER BY c.name, s.last_name", (school_id,)).fetchall():
        if gap(r["date_of_birth"], r["gender"]):
            out["student"].append({"id": r["id"], "name": f"{r['last_name']} {r['first_name']}", "ref": f"{r['admission_no']} · {r['class_name']}", "dob": r["date_of_birth"], "gender": r["gender"]})
    for r in conn.execute("SELECT id, name, username, role, date_of_birth, gender FROM users WHERE school_id=? AND COALESCE(is_deleted,0)=0 AND COALESCE(is_active,1)=1 ORDER BY name", (school_id,)).fetchall():
        if gap(r["date_of_birth"], r["gender"]):
            out["staff"].append({"id": r["id"], "name": r["name"], "ref": f"{r['username']} · {r['role']}", "dob": r["date_of_birth"], "gender": r["gender"]})
    for r in conn.execute("SELECT id, name, username, date_of_birth, gender FROM parent_accounts WHERE school_id=? AND COALESCE(is_active,1)=1 ORDER BY name", (school_id,)).fetchall():
        if gap(r["date_of_birth"], r["gender"]):
            out["parent"].append({"id": r["id"], "name": r["name"], "ref": r["username"] or "", "dob": r["date_of_birth"], "gender": r["gender"]})
    return out


def _identity_gap_count():
    conn = get_db()
    try:
        return sum(len(v) for v in identity_gaps(conn, current_school_id()).values())
    finally:
        conn.close()


@app.route("/admin/data-completion")
@login_required("admin", "sub_admin")
def admin_data_completion():
    conn = get_db()
    gaps = identity_gaps(conn, current_school_id())
    conn.close()
    return render_template("admin_data_completion.html", gaps=gaps, total=sum(len(v) for v in gaps.values()))


@app.route("/admin/data-completion/save", methods=["POST"])
@login_required("admin", "sub_admin")
def admin_data_completion_save():
    kind = request.form.get("kind")
    rid = request.form.get("id", type=int)
    min_age = {"student": 1, "staff": 14, "parent": 15}.get(kind)
    if min_age is None or not rid:
        flash("Unknown record.", "error")
        return redirect(url_for("admin_data_completion"))
    dob, gender, errs = identity_errors(request.form, min_age=min_age)
    if errs:
        for e in errs:
            flash(e, "error")
        return redirect(url_for("admin_data_completion"))
    conn = get_db()
    school_id = current_school_id()
    if kind == "student":
        cur = conn.execute("UPDATE students SET date_of_birth=?, gender=?, profile_updated_at=CURRENT_TIMESTAMP WHERE id=? AND class_id IN (SELECT id FROM classes WHERE school_id=?)", (dob, gender, rid, school_id))
    elif kind == "staff":
        cur = conn.execute("UPDATE users SET date_of_birth=?, gender=? WHERE id=? AND school_id=?", (dob, gender, rid, school_id))
    else:
        cur = conn.execute("UPDATE parent_accounts SET date_of_birth=?, gender=? WHERE id=? AND school_id=?", (dob, gender, rid, school_id))
    conn.commit(); conn.close()
    flash("Saved." if cur.rowcount else "That record was not found in your school.", "success" if cur.rowcount else "error")
    return redirect(url_for("admin_data_completion"))


@app.route("/api/preferences", methods=["GET", "POST"])
def api_preferences():
    """V107: read / save the signed-in person's theme and text size (any role). CSRF-protected like every /api/ POST."""
    actor = current_actor()
    if not actor:
        return jsonify({"ok": False, "error": "Sign in first."}), 401
    if request.method == "GET":
        return jsonify({"ok": True, **get_ui_pref()})
    body = request.get_json(silent=True) or {}
    cur = get_ui_pref()
    theme = body.get("theme", cur["theme"])
    scale = body.get("font_scale", cur["font_scale"])
    if theme not in ("light", "dark", None):
        return jsonify({"ok": False, "error": "Theme must be light or dark."}), 400
    if scale not in FONT_SCALES:
        return jsonify({"ok": False, "error": f"Text size must be one of {list(FONT_SCALES)}."}), 400
    conn = get_db()
    conn.execute("INSERT INTO ui_preferences (kind, actor_id, school_id, theme, font_scale, updated_at) VALUES (?,?,?,?,?,CURRENT_TIMESTAMP) "
                 "ON CONFLICT(kind, actor_id) DO UPDATE SET theme=excluded.theme, font_scale=excluded.font_scale, updated_at=CURRENT_TIMESTAMP",
                 (actor[0], actor[1], session.get("school_id"), theme, scale))
    conn.commit(); conn.close()
    return jsonify({"ok": True, "theme": theme, "font_scale": scale})


@app.context_processor
def inject_school_settings():
    if "school_id" in session:
        conn = get_db()
        school = get_school(conn, session["school_id"])
        conn.close()
        if school:
            logo_url = url_for("school_logo") if school["logo_filename"] else None
            font = WEB_FONTS.get(school["web_font"] or "system", WEB_FONTS["system"])
            return dict(
                school_name=school["name"], school_logo_url=logo_url,
                school_logo_align=school["logo_align"],
                school_name_align=school["name_align"] or "center",
                cumulative_enabled=bool(school["cumulative_enabled"]),
                web_font_css=font["css"], web_font_google=font["google"],
                school_timezone=school["timezone"] or "Africa/Lagos",
                school_date_format=school["date_format"] or "dmy",
                result_accent_color=school["result_accent_color"] or "#0b2a6f",
                result_header_layout=school["result_header_layout"] or "logo-left",
                theme_preset=school["theme_preset"] or "default",
                dashboard_primary_color=school["dashboard_primary_color"] or "#1f6feb",
                dashboard_secondary_color=school["dashboard_secondary_color"] or "#0b3b75",
                dashboard_accent_color=school["dashboard_accent_color"] or "#7c4dff",
                dashboard_sidebar_style=school["dashboard_sidebar_style"] or "dark",
                dashboard_header_style=school["dashboard_header_style"] or "solid",
                school_tagline=school["school_tagline"] or "Better Data. Brighter Futures.",
                school_address=(school["school_address"] or ""),
            )
    return dict(school_name="School Result System", school_logo_url=None, school_logo_align="center",
                school_name_align="center",
                cumulative_enabled=False, web_font_css=WEB_FONTS["system"]["css"], web_font_google=None,
                school_timezone="Africa/Lagos", school_date_format="dmy",
                result_accent_color="#0b2a6f", result_header_layout="logo-left",
                theme_preset="default", dashboard_primary_color="#1f6feb",
                dashboard_secondary_color="#0b3b75", dashboard_accent_color="#7c4dff",
                dashboard_sidebar_style="dark", dashboard_header_style="solid",
                school_tagline="Better Data. Brighter Futures.", school_address="")


@app.context_processor
def inject_unread_notifications():
    count = 0
    if "user_id" in session:
        conn = get_db()
        row = conn.execute("SELECT last_notification_seen_id FROM users WHERE id=?", (session["user_id"],)).fetchone()
        count = get_unread_notification_count(conn, row["last_notification_seen_id"] if row else 0, session.get("role"), session.get("school_id"), user_id=session.get("user_id"))
        conn.close()
    elif "student_id" in session:
        conn = get_db()
        row = conn.execute("SELECT last_notification_seen_id FROM students WHERE id=?", (session["student_id"],)).fetchone()
        count = get_unread_notification_count(conn, row["last_notification_seen_id"] if row else 0, "student", session.get("school_id"))
        conn.close()
    elif "parent_id" in session:
        conn = get_db()
        row = conn.execute("SELECT last_notification_seen_id FROM parent_accounts WHERE id=?", (session["parent_id"],)).fetchone()
        count = get_unread_notification_count(conn, row["last_notification_seen_id"] if row else 0, "parent", session.get("school_id"))
        conn.close()
    return dict(unread_notifications=count)


def _iso_utc(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S") if dt else None


def subscription_state(school, now=None):
    """Return effective subscription state without mutating the database."""
    now = now or datetime.datetime.utcnow()
    status = (school["subscription_status"] if "subscription_status" in school.keys() else "legacy") or "legacy"
    if status == "legacy":
        return {"status": "legacy", "active": True, "label": "Legacy / Existing", "days_left": None}
    if status in ("suspended", "cancelled"):
        return {"status": status, "active": False, "label": status.title(), "days_left": None}
    end_key = "trial_ends_at" if status == "trial" else "subscription_ends_at"
    end_raw = school[end_key] if end_key in school.keys() else None
    end = None
    if end_raw:
        try:
            end = datetime.datetime.fromisoformat(end_raw.replace("Z", ""))
        except ValueError:
            end = None
    grace_raw = school["grace_ends_at"] if "grace_ends_at" in school.keys() else None
    grace = None
    if grace_raw:
        try:
            grace = datetime.datetime.fromisoformat(grace_raw.replace("Z", ""))
        except ValueError:
            grace = None
    if end and now > end:
        if grace and now <= grace:
            days = max(0, (grace.date() - now.date()).days)
            return {"status": "grace", "active": True, "label": "Grace period", "days_left": days}
        return {"status": "expired", "active": False, "label": "Expired", "days_left": 0}
    days = max(0, (end.date() - now.date()).days) if end else None
    return {"status": status, "active": True, "label": status.replace("_", " ").title(), "days_left": days}



def subscription_plan_for_school(conn, school):
    code = (school["subscription_plan"] if "subscription_plan" in school.keys() else "legacy") or "legacy"
    return conn.execute("SELECT * FROM subscription_plans WHERE code=? AND is_active=1", (code,)).fetchone()

def school_plan_usage(conn, school_id):
    students = conn.execute("SELECT COUNT(*) AS n FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=? AND st.is_active=1", (school_id,)).fetchone()["n"]
    teachers = conn.execute("SELECT COUNT(*) AS n FROM users WHERE school_id=? AND role='teacher' AND COALESCE(is_active,1)=1", (school_id,)).fetchone()["n"]
    return {"students": students, "teachers": teachers}

def plan_limit_state(plan, usage):
    out = {}
    for key, col in (("students", "max_students"), ("teachers", "max_teachers")):
        limit = plan[col] if plan else None
        used = usage[key]
        out[key] = {"used": used, "limit": limit, "percent": round((used / limit) * 100, 1) if limit else 0, "exceeded": bool(limit and used >= limit)}
    return out

def subscription_login_allowed(school):
    return subscription_state(school)["active"]


def plan_limit_check(conn, school_id, resource, additional=1):
    """Check whether a school may create additional records under its plan.
    Legacy schools remain unlimited. Existing records are never deleted or
    modified when a limit is reached.
    """
    school = get_school(conn, school_id)
    if not school:
        return False, "School not found.", None
    state = subscription_state(school)
    if not state["active"]:
        return False, f"This school's {state['label'].lower()} does not allow new records. Contact the platform administrator.", state
    plan = subscription_plan_for_school(conn, school)
    if not plan or resource not in ("students", "teachers"):
        return True, None, state
    usage = school_plan_usage(conn, school_id)
    limit = plan[f"max_{resource}"] if f"max_{resource}" in plan.keys() else None
    used = usage[resource]
    if limit is not None and used + additional > limit:
        return False, f"{resource.title()} limit reached ({used}/{limit}) on the {plan['name']} plan. Contact the platform administrator to upgrade or extend the plan.", state
    return True, None, state


def plan_usage_alerts(conn, school_id):
    """Return non-blocking usage warnings for the School Admin dashboard."""
    school = get_school(conn, school_id)
    if not school:
        return []
    plan = subscription_plan_for_school(conn, school)
    if not plan:
        return []
    usage = school_plan_usage(conn, school_id)
    alerts = []
    for resource in ("students", "teachers"):
        limit = plan[f"max_{resource}"] if f"max_{resource}" in plan.keys() else None
        used = usage[resource]
        if not limit:
            continue
        pct = (used / limit) * 100
        if used >= limit:
            alerts.append({"resource": resource.title(), "level": "danger", "used": used, "limit": limit, "percent": 100})
        elif pct >= 80:
            alerts.append({"resource": resource.title(), "level": "warning", "used": used, "limit": limit, "percent": round(pct)})
    state = subscription_state(school)
    if state["status"] in ("trial", "active", "grace") and state["days_left"] is not None and state["days_left"] <= 14:
        alerts.append({"resource": "Subscription", "level": "warning", "used": state["days_left"], "limit": None, "percent": None})
    return alerts


# ---------- auth ----------

@app.route("/", methods=["GET"])
def index():
    if "parent_id" in session:
        return redirect(url_for("parent_dashboard"))
    return redirect(url_for("dashboard") if "user_id" in session else url_for("login"))


@app.route("/admin/login")
def admin_login(): return redirect(url_for("login"))
@app.route("/staff/login")
def staff_login(): return redirect(url_for("login"))
@app.route("/parent/login")
def parent_login(): return redirect(url_for("login"))

@app.route("/login", methods=["GET", "POST"])
@rate_limit(max_attempts=10, window_seconds=300, per_field="username", ip_max_attempts=600)
def login():
    if request.method == "POST":
        identifier = request.form["username"].strip()
        password = request.form["password"]
        requested_school_code = request.form.get("school_code", "").strip()
        class_code_raw = request.form.get("class_code", "")  # V81: first-time student login only
        conn = get_db()
        parent = conn.execute(
            "SELECT * FROM parent_accounts WHERE (username=? OR (email IS NOT NULL AND LOWER(email)=LOWER(?)) OR (phone IS NOT NULL AND phone=?))",
            (identifier, identifier, identifier),
        ).fetchone() if _table_exists_safe(conn, "parent_accounts") else None
        if not parent:
            # V84: an unmatched identifier used to skip straight to the next lookup with no hash
            # computed at all, while a matched-but-wrong-password identifier always computes one --
            # a timing side-channel an attacker could use to enumerate valid logins. Student login
            # already defends against this with the same dummy-hash trick (see _DUMMY_PASSWORD_HASH
            # below); this brings the staff/parent branch up to the same standard.
            check_password_hash(_DUMMY_PASSWORD_HASH, password or "x")
        if parent and check_password_hash(parent["password_hash"], password):
            school = get_school(conn, parent["school_id"])
            if not parent["is_active"] or ("account_status" in parent.keys() and parent["account_status"] != "active"):
                conn.close()
                flash("This parent account has been deactivated. Contact the school administrator.", "error")
                return render_template("login.html")
            if requested_school_code and school and requested_school_code.lower() not in {str(school["school_code"] or "").lower(), str(school["tenant_id"] or "").lower()}:
                conn.close(); flash("That School ID / Tenant ID does not match this account.", "error"); return render_template("login.html")
            verified_count = conn.execute("SELECT COUNT(*) AS n FROM parent_students WHERE parent_id=? AND school_id=? AND status='verified'", (parent["id"], parent["school_id"])).fetchone()["n"]
            conn.close()
            if school and school["activation_status"] != "active":
                flash("This school hasn't been activated yet.", "error"); return render_template("login.html")
            if school and school["is_archived"]:
                flash("This school's account has been archived.", "error"); return render_template("login.html")
            if school and school["is_suspended"]:
                flash("This school's account has been suspended.", "error"); return render_template("login.html")
            if school and not subscription_login_allowed(school):
                flash("This school's subscription or trial has expired.", "error"); return render_template("login.html")
            if g.portal_school and (not school or school["id"] != g.portal_school["id"]):
                flash(f"That account isn't registered under {g.portal_school['name']}'s portal.", "error"); return render_template("login.html")
            # Parent may sign in before a child is verified; student data remains inaccessible until a verified link exists.
            session.clear(); session.permanent=True
            session["parent_id"] = parent["id"]; session["name"] = parent["name"]; session["role"] = "parent"
            session["school_id"] = parent["school_id"]; session["tenant_id"] = school["tenant_id"] if school and "tenant_id" in school.keys() else None
            session["school_code"] = school["school_code"] if school and "school_code" in school.keys() else None
            session["login_time"] = datetime.datetime.utcnow().isoformat(timespec="seconds")
            session["account_status"] = "active"
            session["permissions"] = []
            session["scope"] = "school"
            return redirect(url_for("parent_dashboard"))
        cands = conn.execute(
            "SELECT * FROM users WHERE LOWER(username)=LOWER(?) "
            "OR (email IS NOT NULL AND LOWER(email)=LOWER(?)) "
            "OR (phone IS NOT NULL AND phone=?)",
            (identifier, identifier, identifier),
        ).fetchall()
        if not cands:
            check_password_hash(_DUMMY_PASSWORD_HASH, password or "x")  # V84: same timing fix as above
        # An exact-case username match wins; otherwise the first candidate whose password verifies.
        cands = sorted(cands, key=lambda u: 0 if u["username"] == identifier else 1)
        user = next((u for u in cands if u["password_hash"] and check_password_hash(u["password_hash"], password)), cands[0] if cands else None)
        if user and check_password_hash(user["password_hash"], password):
            if not user["is_active"]:
                conn.close()
                flash("This account has been deactivated. Contact your school admin.", "error")
                return render_template("login.html")
            school = get_school(conn, user["school_id"])
            if requested_school_code and school and requested_school_code.lower() not in {str(school["school_code"] or "").lower(), str(school["tenant_id"] or "").lower()}:
                conn.close()
                flash("That School ID / Tenant ID does not match this account.", "error")
                return render_template("login.html")
            conn.close()
            if school and school["activation_status"] != "active":
                flash("This school hasn't been activated yet. Enter your activation code on the Activate School page.", "error")
                return render_template("login.html")
            if school and school["is_archived"]:
                flash("This school's account has been archived. Contact the platform administrator.", "error")
                return render_template("login.html")
            if school and school["is_suspended"]:
                flash("This school's account has been suspended. Contact the platform administrator.", "error")
                return render_template("login.html")
            if school and not subscription_login_allowed(school):
                flash("This school's subscription or trial has expired. Contact the platform administrator.", "error")
                return render_template("login.html")
            if g.portal_school and (not school or school["id"] != g.portal_school["id"]):
                flash(f"That account isn't registered under {g.portal_school['name']}'s portal.", "error")
                return render_template("login.html")
            session.permanent = True
            session["user_id"] = user["id"]
            session["name"] = user["name"]
            session["role"] = user["role"]
            session["position"] = user["position"]
            session["rbac_role"] = user["rbac_role"] if "rbac_role" in user.keys() else None
            session["school_id"] = user["school_id"]
            session["tenant_id"] = school["tenant_id"] if school and "tenant_id" in school.keys() else None
            session["school_code"] = school["school_code"] if school and "school_code" in school.keys() else None
            session["login_time"] = datetime.datetime.utcnow().isoformat(timespec="seconds")
            if user["role"] == "admin" and "first_login_required" in user.keys() and user["first_login_required"]:
                return redirect(url_for("admin_first_login"))
            if user["role"] == "teacher" and "first_login_required" in user.keys() and user["first_login_required"]:
                return redirect(url_for("staff_onboarding"))
            return redirect(url_for("dashboard"))
        # V81: not a parent or staff account match -- try a student account, then a platform
        # admin account, on this SAME connection, before giving the same generic failure. One
        # unified form for every role (the ninth spec's Phase 4), instead of the separate
        # /student/login and /platform/login pages this project used to have.
        outcome = _try_student_login(conn, identifier, password, class_code_raw, requested_school_code)
        if outcome is not None:
            conn.close()
            return outcome
        outcome = _try_platform_login(conn, identifier, password)
        if outcome is not None:
            conn.close()
            return outcome
        conn.close()
        flash("Invalid username/email/phone or password.", "error")
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/account/password", methods=["GET", "POST"])
@login_required()
def change_password():
    if request.method == "POST":
        current = request.form["current_password"]
        new = request.form["new_password"]
        confirm = request.form["confirm_password"]
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE id=? AND school_id=? AND tenant_id=?", (session["user_id"], current_school_id(), current_tenant_id())).fetchone()
        if not check_password_hash(user["password_hash"], current):
            flash("Your current password is incorrect.", "error")
        elif len(new) < 6:
            flash("New password must be at least 6 characters.", "error")
        elif new != confirm:
            flash("New password and confirmation don't match.", "error")
        else:
            conn.execute(
                "UPDATE users SET password_hash=? WHERE id=?",
                (generate_password_hash(new), session["user_id"]),
            )
            conn.commit()
            conn.close()
            flash("Password updated.", "success")
            return redirect(url_for("dashboard"))
        conn.close()
    return render_template("change_password.html")


SECURITY_QUESTIONS = [
    "What was the name of your first school?",
    "What is your mother's maiden name?",
    "What is the name of your favorite teacher?",
    "What was the name of your first pet?",
    "What town were you born in?",
]

POSITION_CHOICES = [
    ("principal", "Principal"),
    ("vice_principal", "Vice Principal"),
    ("exam_officer", "Exam Officer"),
    ("form_teacher", "Class Teacher / Form Teacher"),
    ("subject_teacher", "Subject Teacher"),
]


@app.route("/register-school", methods=["GET", "POST"])
@rate_limit(max_attempts=5, window_seconds=3600)
def register_school():
    if request.method=="POST":
        school_name=request.form.get("school_name","").strip(); email=request.form.get("registered_email","").strip(); phone=request.form.get("registered_phone","").strip(); admin_name=request.form.get("admin_name","").strip(); username=request.form.get("admin_username","").strip()
        errors=[]
        if not school_name: errors.append("School name is required.")
        if not email or "@" not in email: errors.append("Enter a valid school email address.")
        if not admin_name: errors.append("Administrator name is required.")
        if len(username)<4 or len(username)>30 or not re.fullmatch(r"[A-Za-z0-9_.]+",username): errors.append("Username must be 4–30 characters using letters, numbers, underscore or period.")
        if errors:
            for e in errors: flash(e,"error")
            return render_template("register_school.html")
        conn=get_db()
        try:
            tenant="TEN-"+secrets.token_hex(6).upper()
            while conn.execute("SELECT 1 FROM schools WHERE tenant_id=?",(tenant,)).fetchone(): tenant="TEN-"+secrets.token_hex(6).upper()
            code=generate_school_id(conn,school_name)
            sid=insert_execute(conn, "INSERT INTO schools(name,registered_email,registered_phone,activation_status,tenant_id,school_code) VALUES(?,?,?,?,?,?)",(school_name,email,phone or None,"pending",tenant,code)).lastrowid
            conn.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,first_login_required) VALUES(?,?,?,?,?,'admin',1)",(sid,tenant,admin_name,username,generate_password_hash(secrets.token_urlsafe(24))))
            conn.execute("INSERT INTO platform_activation_requests(school_id,status) VALUES (?, 'pending')",(sid,))
            conn.execute("INSERT INTO platform_notifications(title,message,school_id) VALUES (?,?,?)",("New school activation request",f"{school_name} registered. School ID: {code}. Tenant ID: {tenant}. Email: {email}. Phone: {phone or 'Not provided'}.",sid))
            seed_school_defaults(conn,sid); _security_audit_event(conn,"school_activation_request",f"Requested school activation for {school_name}",sid); conn.commit(); conn.close(); flash("School registration submitted. Your school is pending activation. You will be notified when an authorized reviewer approves it and sends the activation code.","success"); return redirect(url_for("activate_school"))
        except sqlite3.IntegrityError:
            conn.rollback(); conn.close(); flash("That administrator username is already in use.","error")
    return render_template("register_school.html")


@app.route("/register", methods=["GET", "POST"])
@rate_limit(max_attempts=5, window_seconds=3600)
def register():
    """Staff Signup. School and role are derived from the secure signup code."""
    conn=get_db()
    if request.method=="POST":
        username=request.form.get("username","").strip(); code=request.form.get("signup_code","").strip()
        first=request.form.get("first_name","").strip(); last=request.form.get("surname","").strip(); other=request.form.get("other_names","").strip()
        password=request.form.get("password",""); confirm=request.form.get("confirm_password","")
        staff_id_val=" ".join(request.form.get("staff_id","").split())[:40]      # V104: required at staff registration
        errors=[]
        if not staff_id_val: errors.append("Staff / Employee ID is required.")
        if not re.fullmatch(r"[A-Za-z0-9_.]{4,30}",username): errors.append("Username must be 4–30 characters using letters, numbers, underscore or period.")
        if len(first)<2 or len(first)>50 or not re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ' -]+",first): errors.append("First name is required.")
        if len(last)<2 or len(last)>50 or not re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ' -]+",last): errors.append("Surname is required.")
        if other and len(other)>100: errors.append("Other names must not exceed 100 characters.")
        _dob, _gen, _ierrs = identity_errors(request.form, min_age=14); errors += _ierrs
        errors += validate_password_policy(password,username)
        if password!=confirm: errors.append("Password and confirmation don't match.")
        row,msg=verify_signup_code(conn,code,"staff",consume=False)
        if not row: errors.append(msg)
        elif conn.execute("SELECT 1 FROM users WHERE LOWER(username)=LOWER(?)",(username,)).fetchone(): errors.append("This username is already in use.")
        elif staff_id_val and conn.execute("SELECT 1 FROM users WHERE school_id=? AND LOWER(staff_id)=LOWER(?)",(row["school_id"],staff_id_val)).fetchone(): errors.append(f"Staff / Employee ID '{staff_id_val}' is already registered in this school.")
        if errors:
            for e in errors: flash(e,"error")
            conn.close(); return render_template("register.html")
        try:
            full=" ".join(x for x in (first,last,other) if x)
            cur=insert_execute(conn, "INSERT INTO users(school_id,tenant_id,name,first_name,surname,other_names,username,password_hash,role,first_login_required,account_status,signup_status,activation_status) VALUES(?,?,?,?,?,?,?, ?,'teacher',1,'active','approved','active')",(row["school_id"],row["tenant_id"],full,first,last,other or None,username,generate_password_hash(password)))
            uid=cur.lastrowid
            conn.execute("UPDATE users SET staff_id=?, date_of_birth=?, gender=? WHERE id=?",(staff_id_val,_dob,_gen,uid))
            apply_active_role(conn, uid, row["school_id"], "Teacher", None, "System (staff signup)", reason="Initial role on staff signup", action="role_assigned_on_signup")
            conn.execute("INSERT INTO signups(user_id,signup_type,signup_status,verified_at,approved_at,school_id,tenant_id,request_id) VALUES(?,?,?,?,?,?,?,?)",(uid,"staff","approved",datetime.datetime.utcnow().isoformat(),datetime.datetime.utcnow().isoformat(),row["school_id"],row["tenant_id"],request_id()))
            verify_signup_code(conn,code,"staff",school_id=row["school_id"],consume=True)
            security_event(conn,"STAFF_SIGNUP_COMPLETED",details="Staff account created using school-issued signup code",resource_type="user",resource_id=uid,school_id=row["school_id"],tenant_id=row["tenant_id"])
            conn.execute("INSERT INTO notifications(sender_label,school_id,target_role,title,message) VALUES (?,?,?,?,?)",("System",row["school_id"],"admin","New staff signup",f"{full} created a staff account and completed signup."))
            conn.commit(); conn.close(); flash("Staff account created. Complete your staff profile after signing in.","success"); return redirect(url_for("login"))
        except sqlite3.IntegrityError:
            conn.rollback(); conn.close(); flash("We could not complete your registration. Please try again.","error")
    conn.close(); return render_template("register.html")

@app.route("/register/parent", methods=["GET","POST"])
@rate_limit(max_attempts=5, window_seconds=3600)
def register_parent():
    """Create a parent account; child linking is a separate verified action."""
    conn=get_db()
    if request.method=="POST":
        first=request.form.get("first_name","").strip(); last=request.form.get("surname","").strip(); phone=request.form.get("phone","").strip(); email=request.form.get("email","").strip() or None; username=request.form.get("username","").strip() or None; school_code=request.form.get("school_code","").strip()
        password=request.form.get("password",""); confirm=request.form.get("confirm_password","")
        errors=[]
        if len(first)<2: errors.append("First name is required.")
        if len(last)<2: errors.append("Surname is required.")
        if not phone: errors.append("Phone is required.")
        if not email and not username: errors.append("Email or username is required.")
        if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email): errors.append("Enter a valid email address.")
        ident=username or email or "parent"
        _dob, _gen, _ierrs = identity_errors(request.form, min_age=15); errors += _ierrs
        errors += validate_password_policy(password,ident)
        if password!=confirm: errors.append("Password and confirmation don't match.")
        if email and conn.execute("SELECT 1 FROM parent_accounts WHERE LOWER(email)=LOWER(?)",(email,)).fetchone(): errors.append("This email is already in use.")
        if username and conn.execute("SELECT 1 FROM parent_accounts WHERE LOWER(username)=LOWER(?)",(username,)).fetchone(): errors.append("This username is already in use.")
        if errors:
            for e in errors: flash(e,"error")
            conn.close(); return render_template("register_parent.html")
        # Parent signup is intentionally school-neutral until a verified child link establishes school scope.
        school_id = None; tenant_id = None
        if g.portal_school:
            school_id=g.portal_school["id"]; tenant_id=g.portal_school["tenant_id"]
        elif school_code:
            school = conn.execute("SELECT id,tenant_id,activation_status,is_suspended,is_archived FROM schools WHERE LOWER(school_code)=LOWER(?) OR LOWER(tenant_id)=LOWER(?)",(school_code,school_code)).fetchone()
            if school and school["activation_status"]=="active" and not school["is_suspended"] and not school["is_archived"]:
                school_id=school["id"]; tenant_id=school["tenant_id"]
            else:
                errors.append("Enter a valid active School ID or Tenant ID.")
        else:
            errors.append("School ID or Tenant ID is required for parent signup.")
        if errors:
            for e in errors: flash(e,"error")
            conn.close(); return render_template("register_parent.html")
        try:
            ident=username or email
            cur=insert_execute(conn, "INSERT INTO parent_accounts(school_id,tenant_id,name,username,email,phone,password_hash,is_active,account_status,signup_status) VALUES(?,?,?,?,?,?,?,1,'active','pending')",(school_id,tenant_id,f"{first} {last}",ident,email,phone,generate_password_hash(password)))
            conn.execute("UPDATE parent_accounts SET date_of_birth=?, gender=? WHERE id=?",(_dob,_gen,cur.lastrowid))
            conn.execute("INSERT INTO notifications(sender_label,school_id,target_role,title,message) VALUES (?,?,?,?,?)",("System",school_id,"admin","New parent signup",f"{first} {last} submitted a parent signup request."))
            pid=cur.lastrowid
            conn.execute("INSERT INTO signups(user_id,signup_type,signup_status,school_id,tenant_id,request_id,notes) VALUES(NULL,'parent','pending',?,?,?,?)",(school_id,tenant_id,request_id(),f"Parent account {pid} awaiting child verification"))
            security_event(conn,"PARENT_ACCOUNT_CREATED",details="Parent account created; no child data exposed until verified link exists",resource_type="parent",resource_id=pid,school_id=school_id,tenant_id=tenant_id)
            conn.commit(); conn.close(); flash("Parent account created. Please verify and link your child before accessing student information.","success"); return redirect(url_for("parent_login"))
        except Exception as exc:
            conn.rollback(); conn.close(); flash(str(exc) if str(exc).startswith("Please") else "We could not complete your registration. Please try again.","error")
    conn.close(); return render_template("register_parent.html")


@app.route("/signup/school", methods=["GET","POST"])
def signup_school_alias(): return register_school()

@app.route("/signup/staff", methods=["GET","POST"])
def signup_staff_alias(): return register()


@app.route("/signup/parent", methods=["GET","POST"])
def signup_parent_alias(): return register_parent()

@app.route("/recover", methods=["GET", "POST"])
@rate_limit(max_attempts=5, window_seconds=600)
def recover():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        conn.close()
        if not user or not user["security_question"]:
            flash("We couldn't find a recoverable account with that username. Ask your admin for help resetting it.", "error")
            return redirect(url_for("recover"))
        session["recovery_user_id"] = user["id"]
        return redirect(url_for("recover_answer"))
    return render_template("recover.html")


@app.route("/recover/answer", methods=["GET", "POST"])
@rate_limit(max_attempts=5, window_seconds=600)
def recover_answer():
    user_id = session.get("recovery_user_id")
    if not user_id:
        return redirect(url_for("recover"))
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()

    if request.method == "POST":
        answer = request.form.get("security_answer", "").strip().lower()
        if user and check_password_hash(user["security_answer_hash"], answer):
            session["recovery_verified_user_id"] = user_id
            conn.close()
            return redirect(url_for("recover_reset"))
        conn.close()
        flash("That answer doesn't match. Please try again.", "error")
        return redirect(url_for("recover_answer"))

    conn.close()
    if not user:
        return redirect(url_for("recover"))
    return render_template("recover_answer.html", question=user["security_question"])


@app.route("/recover/reset", methods=["GET", "POST"])
@rate_limit(max_attempts=5, window_seconds=600)
def recover_reset():
    user_id = session.get("recovery_verified_user_id")
    if not user_id:
        return redirect(url_for("recover"))

    if request.method == "POST":
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        if len(new) < 6:
            flash("New password must be at least 6 characters.", "error")
        elif new != confirm:
            flash("New password and confirmation don't match.", "error")
        else:
            conn = get_db()
            conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new), user_id))
            conn.commit()
            conn.close()
            session.pop("recovery_user_id", None)
            session.pop("recovery_verified_user_id", None)
            flash("Password reset. You can now log in with your new password.", "success")
            return redirect(url_for("login"))
    return render_template("recover_reset.html")


# ---------- email-based account recovery (9th requirements document, Phase 5) ----------
# Covers both staff (users) and parent accounts via a single, email-address-driven flow -- the
# older /recover flow above only ever covered staff (it needs a username plus a security question
# that only staff accounts have), and is left in place unchanged as a fallback for a staff member
# who has no email on file. A reset link is single-use and expires in PASSWORD_RESET_TOKEN_MINUTES.
# The same generic confirmation is shown whether or not the email matched anything, so this can't be
# used to probe which email addresses have accounts (the same anti-enumeration principle the student
# login already follows with its constant-time dummy password check).

PASSWORD_RESET_TOKEN_MINUTES = 30
ACCOUNT_RECOVERY_GENERIC_MESSAGE = (
    "If an account is associated with that email address, we've sent instructions to it. "
    "The link will work for the next 30 minutes."
)


def _hash_reset_token(raw_token):
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _issue_reset_token(conn, account_type, account_id):
    """Creates a new single-use reset token for the given account, invalidating any earlier
    unused tokens for that same account first (so only the most recently requested link works).
    Returns the raw token -- only its hash is ever stored."""
    now = datetime.datetime.utcnow()
    conn.execute(
        "UPDATE password_reset_tokens SET used_at=? WHERE account_type=? AND account_id=? AND used_at IS NULL",
        (now.isoformat(timespec="seconds"), account_type, account_id),
    )
    raw_token = secrets.token_urlsafe(32)
    expires_at = (now + datetime.timedelta(minutes=PASSWORD_RESET_TOKEN_MINUTES)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO password_reset_tokens (account_type, account_id, token_hash, expires_at) VALUES (?, ?, ?, ?)",
        (account_type, account_id, _hash_reset_token(raw_token), expires_at),
    )
    return raw_token


def _lookup_reset_token(conn, raw_token):
    """Returns the matching, still-valid (unused, unexpired) token row, or None."""
    if not raw_token:
        return None
    now_iso = datetime.datetime.utcnow().isoformat(timespec="seconds")
    return conn.execute(
        "SELECT * FROM password_reset_tokens WHERE token_hash=? AND used_at IS NULL AND expires_at>?",
        (_hash_reset_token(raw_token), now_iso),
    ).fetchone()


@app.route("/account-recovery", methods=["GET", "POST"])
@rate_limit(max_attempts=5, window_seconds=600)
def account_recovery():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if not email:
            flash("Please enter your email address.", "error")
            return redirect(url_for("account_recovery"))

        conn = get_db()
        staff_matches = conn.execute(
            "SELECT * FROM users WHERE email IS NOT NULL AND email<>'' AND LOWER(email)=?", (email,)
        ).fetchall()
        parent_matches = (
            conn.execute(
                "SELECT * FROM parent_accounts WHERE email IS NOT NULL AND email<>'' AND LOWER(email)=? AND is_active=1",
                (email,),
            ).fetchall()
            if _table_exists_safe(conn, "parent_accounts")
            else []
        )

        sent_any = False
        for row in staff_matches:
            school = get_school(conn, row["school_id"])
            if not school:
                continue
            raw_token = _issue_reset_token(conn, "staff", row["id"])
            conn.commit()
            reset_url = url_for("account_recovery_reset", token=raw_token, _external=True)
            ok, _msg = send_email(
                school, row["email"],
                f"Reset your {school['name'] or 'My School Hub'} login",
                f"Hello {row['name']},\n\n"
                f"Your username is: {row['username']}\n\n"
                f"To set a new password, open this link within {PASSWORD_RESET_TOKEN_MINUTES} minutes "
                f"(it can only be used once):\n{reset_url}\n\n"
                "If you didn't request this, you can safely ignore this email -- your password will "
                "not change unless you open the link above and choose a new one.",
            )
            sent_any = sent_any or ok
        for row in parent_matches:
            school = get_school(conn, row["school_id"])
            if not school:
                continue
            raw_token = _issue_reset_token(conn, "parent", row["id"])
            conn.commit()
            reset_url = url_for("account_recovery_reset", token=raw_token, _external=True)
            ok, _msg = send_email(
                school, row["email"],
                f"Reset your {school['name'] or 'My School Hub'} parent login",
                f"Hello {row['name']},\n\n"
                f"Your username for your {school['name'] or 'school'} parent account is: {row['username']}\n\n"
                f"To set a new password, open this link within {PASSWORD_RESET_TOKEN_MINUTES} minutes "
                f"(it can only be used once):\n{reset_url}\n\n"
                "If you didn't request this, you can safely ignore this email -- your password will "
                "not change unless you open the link above and choose a new one.\n\n"
                "(If you have parent accounts at more than one school using this same email address, "
                "you'll receive a separate message like this one for each school.)",
            )
            sent_any = sent_any or ok
        if (staff_matches or parent_matches) and not sent_any:
            # Matched an account, but every match's school has no email sending set up yet.
            # Still show the generic message to the visitor (never reveal which emails match),
            # but leave a trail an admin can find.
            try:
                security_event(conn, "ACCOUNT_RECOVERY_EMAIL_UNDELIVERABLE", "blocked",
                                f"matched_accounts={len(staff_matches) + len(parent_matches)} but no school had email sending configured")
                conn.commit()
            except Exception:
                pass
        conn.close()
        flash(ACCOUNT_RECOVERY_GENERIC_MESSAGE, "success")
        return redirect(url_for("login"))
    return render_template("account_recovery.html")


@app.route("/account-recovery/reset/<token>", methods=["GET", "POST"])
@rate_limit(max_attempts=5, window_seconds=600)
def account_recovery_reset(token):
    conn = get_db()
    token_row = _lookup_reset_token(conn, token)
    if not token_row:
        conn.close()
        flash("This recovery link is invalid or has expired. Please request a new one.", "error")
        return redirect(url_for("account_recovery"))

    if request.method == "POST":
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        if len(new) < 6:
            conn.close()
            flash("New password must be at least 6 characters.", "error")
            return render_template("account_recovery_reset.html", token=token)
        if new != confirm:
            conn.close()
            flash("New password and confirmation don't match.", "error")
            return render_template("account_recovery_reset.html", token=token)

        table = "users" if token_row["account_type"] == "staff" else "parent_accounts"
        conn.execute(f"UPDATE {table} SET password_hash=? WHERE id=?", (generate_password_hash(new), token_row["account_id"]))
        conn.execute("UPDATE password_reset_tokens SET used_at=? WHERE id=?",
                     (datetime.datetime.utcnow().isoformat(timespec="seconds"), token_row["id"]))
        conn.commit()
        conn.close()
        flash("Password reset. You can now log in with your new password.", "success")
        return redirect(url_for("login"))

    conn.close()
    return render_template("account_recovery_reset.html", token=token)


# ---------- dashboard ----------

def student_gender_stats(conn, where_sql, params):
    """Active-student gender breakdown for rows matching where_sql (against the
    students s / classes c join). Total comes from an independent query so it
    always reconciles as total = boys + girls + unspecified, per the V88 dashboard
    spec's reconciliation rule, even if a gender value other than 'M'/'F' or NULL
    is ever present. Callers must scope where_sql to a single school (directly or
    via class_id) to respect tenant isolation."""
    total = conn.execute(
        f"SELECT COUNT(*) c FROM students s JOIN classes c ON c.id=s.class_id "
        f"WHERE s.is_active=1 AND {where_sql}", params
    ).fetchone()["c"]
    rows = conn.execute(
        f"SELECT s.gender, COUNT(*) c FROM students s JOIN classes c ON c.id=s.class_id "
        f"WHERE s.is_active=1 AND s.gender IN ('M','F') AND {where_sql} GROUP BY s.gender",
        params
    ).fetchall()
    boys = girls = 0
    for r in rows:
        if r["gender"] == "M":
            boys = r["c"]
        elif r["gender"] == "F":
            girls = r["c"]
    return {"total": total, "boys": boys, "girls": girls, "unspecified": total - boys - girls}


def gender_panel_data(stats):
    """V106: ONE normaliser behind the shared Gender Distribution panel (templates/partials/gender_panel.html) that the School
    Administration dashboard introduced and every other dashboard now inherits. Accepts the dict student_gender_stats() returns
    (boys / girls / unspecified / total) or one that already uses male / female. Percentages are of the TOTAL so
    male% + female% + unspecified% always reconciles to 100. `arcs` are the donut segments (stroke-dasharray values)."""
    import math
    stats = stats or {}
    male = int(stats.get("male", stats.get("boys", 0)) or 0)
    female = int(stats.get("female", stats.get("girls", 0)) or 0)
    other = int(stats.get("unspecified", 0) or 0)
    total = int(stats.get("total", 0) or 0) or (male + female + other)
    other = max(other, total - male - female)
    pct = lambda n: round(n * 100.0 / total, 1) if total else 0.0
    circ = round(2 * math.pi * 56, 2)
    arcs, start = [], 0.0
    for key, n in (("male", male), ("female", female), ("other", other)):
        length = (n / total * circ) if total else 0.0
        if n:
            arcs.append({"key": key, "len": round(length, 2), "gap": round(circ - length, 2), "offset": round(-start, 2)})
        start += length
    return {"total": total, "male": male, "female": female, "unspecified": other, "male_pct": pct(male), "female_pct": pct(female),
            "unspecified_pct": pct(other), "has_data": bool(male or female), "arcs": arcs, "circ": circ}


app.jinja_env.globals["gender_panel_data"] = gender_panel_data


def _fail_grade(conn, school_id):
    """The grade code for the lowest-scoring band in this school's grade scale (the band that
    covers 0) -- whatever a school calls it, this is its "did not pass" grade, so dashboard
    pass/fail statistics follow the same grading config already used on every result sheet
    instead of a separately configured, possibly-inconsistent pass mark."""
    row = conn.execute(
        "SELECT grade FROM grade_scale WHERE school_id=? ORDER BY min_score ASC LIMIT 1", (school_id,)
    ).fetchone()
    return row["grade"] if row else None


def class_term_result_stats(conn, school_id, class_id, term_id):
    """Per-class, per-term academic performance summary for dashboard analytics. Reuses the
    same subject-score totalling (compute_total) and the same "Overall Grade" classification
    (grade_for on the student's average, exactly as build_broadsheet_data/the result sheet
    already do) rather than inventing a separate pass-mark concept. A student with no subject
    scores recorded this term is counted in `not_assessed`, never silently as a fail; only
    students who have at least one score contribute to passed/failed/avg_score."""
    subject_ids = [r["id"] for r in conn.execute(
        "SELECT s.id FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id WHERE cs.class_id=?",
        (class_id,)
    ).fetchall()]
    term_row = conn.execute("SELECT session_id FROM terms WHERE id=?", (term_id,)).fetchone()
    session_id = term_row["session_id"] if term_row else None
    students = conn.execute(
        "SELECT s.id FROM students s LEFT JOIN enrollments e ON e.student_id=s.id AND e.session_id=? "
        "WHERE COALESCE(e.class_id, s.class_id)=? AND s.is_active=1", (session_id, class_id)
    ).fetchall()
    fail_grade = _fail_grade(conn, school_id)

    assessed = passed = failed = 0
    score_sum = 0.0
    for st in students:
        total = 0.0
        count = 0
        for subj_id in subject_ids:
            sc = conn.execute(
                "SELECT ca1,ca2,ca3,exam FROM scores WHERE student_id=? AND subject_id=? AND term_id=?",
                (st["id"], subj_id, term_id)
            ).fetchone()
            if sc:
                total += compute_total(sc["ca1"], sc["ca2"], sc["exam"], sc["ca3"])
                count += 1
        if count == 0:
            continue
        assessed += 1
        average = total / count
        score_sum += average
        grade, _ = grade_for(average, conn, school_id)
        if fail_grade is not None and grade == fail_grade:
            failed += 1
        else:
            passed += 1

    pub = conn.execute(
        "SELECT status FROM result_publication WHERE class_id=? AND term_id=?", (class_id, term_id)
    ).fetchone()
    return {
        "total_students": len(students), "assessed": assessed, "not_assessed": len(students) - assessed,
        "passed": passed, "failed": failed,
        "pass_rate": round(passed / assessed * 100, 1) if assessed else None,
        "fail_rate": round(failed / assessed * 100, 1) if assessed else None,
        "avg_score": round(score_sum / assessed, 1) if assessed else None,
        "published": bool(pub and pub["status"] == "published"),
        "publication_status": pub["status"] if pub else "not_started",
    }


def school_term_result_stats(conn, school_id, term_id):
    """School-wide roll-up of class_term_result_stats for every class, for one term."""
    classes = conn.execute("SELECT id FROM classes WHERE school_id=?", (school_id,)).fetchall()
    assessed = passed = failed = 0
    score_sum = 0.0
    for c in classes:
        st = class_term_result_stats(conn, school_id, c["id"], term_id)
        assessed += st["assessed"]
        passed += st["passed"]
        failed += st["failed"]
        if st["avg_score"] is not None:
            score_sum += st["avg_score"] * st["assessed"]
    return {
        "assessed": assessed, "passed": passed, "failed": failed,
        "pass_rate": round(passed / assessed * 100, 1) if assessed else None,
        "fail_rate": round(failed / assessed * 100, 1) if assessed else None,
        "avg_score": round(score_sum / assessed, 1) if assessed else None,
    }


def school_performance_trend(conn, school_id, session_id, upto_term_id=None):
    """Termly School Result Performance Trend across one academic session, in chronological
    term order. Scoped to a single session deliberately -- a true multi-year trend needs its
    own look at how much historical session data schools actually keep, flagged separately
    rather than guessed at here. Stops at upto_term_id (normally the current term) so future,
    not-yet-reached terms in the same session never show up as a false zero."""
    terms = terms_for_session(conn, session_id)
    trend = []
    for t in terms:
        stats = school_term_result_stats(conn, school_id, t["id"])
        trend.append({"term": t, **stats})
        if upto_term_id and t["id"] == upto_term_id:
            break
    return trend


def ranked_class_performance(conn, school_id, term_id):
    """Every class with at least one assessed student this term, ranked by average score
    (ties broken by pass rate) -- feeds both High-Performing Classes and Classes Needing
    Improvement. Classes with zero assessed students are left out entirely rather than
    flagged, per "Do not flag classes when there is insufficient data." Each row also carries
    the previous term's average (same session) so the panels can show a real trend arrow
    instead of a guessed one."""
    classes = conn.execute("SELECT id, name FROM classes WHERE school_id=?", (school_id,)).fetchall()
    term_row = conn.execute("SELECT session_id FROM terms WHERE id=?", (term_id,)).fetchone()
    session_terms = terms_for_session(conn, term_row["session_id"]) if term_row else []
    prev_term_id = None
    for i, t in enumerate(session_terms):
        if t["id"] == term_id and i > 0:
            prev_term_id = session_terms[i - 1]["id"]

    rows = []
    for c in classes:
        stats = class_term_result_stats(conn, school_id, c["id"], term_id)
        if not stats["assessed"]:
            continue
        prev_avg = None
        if prev_term_id:
            prev_stats = class_term_result_stats(conn, school_id, c["id"], prev_term_id)
            prev_avg = prev_stats["avg_score"]
        trend_dir = None
        if prev_avg is not None and stats["avg_score"] is not None:
            trend_dir = "up" if stats["avg_score"] > prev_avg else ("down" if stats["avg_score"] < prev_avg else "flat")
        rows.append({"class": c, **stats, "prev_avg_score": prev_avg, "trend": trend_dir})

    rows.sort(key=lambda r: (r["avg_score"], r["pass_rate"] or 0), reverse=True)
    return rows


ACTIVITY_LABELS = {
    "student_registered": "Student registered",
    "student_status_changed": "Student status changed",
    "student_profile_updated": "Student profile updated",
    "parent_registered": "Parent account created",
    "parent_link_changed": "Parent-child link updated",
    "form_teacher_assigned": "Form teacher assigned",
    "subject_teacher_assigned": "Subject teacher assigned",
    "material_upload": "Learning material uploaded",
}

ACTIVITY_TYPES = ["people", "attendance", "scores", "publication", "timetable", "other"]


def recent_activities(conn, school_id, limit=20, class_ids=None, type_filter=None):
    """Merges real recorded events from the app's several existing (mostly append-only) audit
    tables into one newest-first activity feed. Never invents an event -- only rows another
    part of the app actually wrote are shown, so a quiet school correctly shows an empty feed
    rather than filler. `class_ids=None` means school-wide (Admin); a list restricts the feed
    to just those classes (Teacher/Staff) using only the sources that actually record a
    class_id -- school-wide-only sources (timetable, staff/parent signups) are left out of a
    class-scoped feed entirely rather than shown unscoped to someone who shouldn't see them."""
    if class_ids is not None and not class_ids:
        return []
    class_filter_sql = f" AND class_id IN ({','.join('?' * len(class_ids))})" if class_ids is not None else ""
    class_filter_args = tuple(class_ids) if class_ids is not None else ()
    class_names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM classes WHERE school_id=?", (school_id,)).fetchall()}
    items = []

    def add(ts, actor, atype, desc):
        if ts and desc:
            items.append({"ts": ts, "actor": actor or "—", "type": atype, "description": desc})

    if type_filter in (None, "people"):
        for row in conn.execute(
            f"SELECT created_at, actor_name, actor_type, action, details FROM audit_log "
            f"WHERE school_id=?{class_filter_sql} ORDER BY id DESC LIMIT ?",
            (school_id, *class_filter_args, limit),
        ).fetchall():
            label = ACTIVITY_LABELS.get(row["action"], (row["action"] or "Activity").replace("_", " ").capitalize())
            atype = "people" if ("student" in row["action"] or "parent" in row["action"]) else (
                "other" if "material" in row["action"] else "other")
            if atype == "other" and type_filter == "people":
                continue
            add(row["created_at"], row["actor_name"] or row["actor_type"], atype,
                f"{label} — {row['details']}" if row["details"] else label)

    if type_filter in (None, "attendance"):
        for row in conn.execute(
            f"SELECT server_timestamp, recorder_name, action, subject_type, status, previous_status, correction_reason "
            f"FROM attendance_audit WHERE school_id=?{class_filter_sql} ORDER BY id DESC LIMIT ?",
            (school_id, *class_filter_args, limit),
        ).fetchall():
            if row["action"] == "correct":
                desc = f"Attendance corrected ({row['subject_type']}): {row['previous_status'] or '—'} → {row['status']}"
                if row["correction_reason"]:
                    desc += f" — {row['correction_reason']}"
            elif row["action"] in ("check_in", "check_out"):
                desc = f"Staff {row['action'].replace('_', ' ')}: {row['status']}"
            else:
                desc = f"Attendance recorded ({row['subject_type']}): {row['status']}"
            add(row["server_timestamp"], row["recorder_name"], "attendance", desc)

    if type_filter in (None, "scores"):
        for row in conn.execute(
            f"SELECT changed_at, changed_by_name, student_name, subject_name, action, class_name FROM score_audit "
            f"WHERE school_id=?{class_filter_sql} ORDER BY id DESC LIMIT ?",
            (school_id, *class_filter_args, limit),
        ).fetchall():
            verb = {"entered": "entered", "cleared": "cleared", "changed_after_return": "corrected after return",
                    "edited": "edited"}.get(row["action"], "updated")
            add(row["changed_at"], row["changed_by_name"], "scores",
                f"Score {verb}: {row['student_name']} — {row['subject_name']} ({row['class_name']})")

    if type_filter in (None, "publication"):
        for row in conn.execute(
            f"SELECT server_timestamp, actor_name, previous_status, new_status, class_id FROM result_publication_audit "
            f"WHERE school_id=?{class_filter_sql} ORDER BY id DESC LIMIT ?",
            (school_id, *class_filter_args, limit),
        ).fetchall():
            cname = class_names.get(row["class_id"], "a class")
            add(row["server_timestamp"], row["actor_name"], "publication",
                f"{cname}: result {row['previous_status'] or 'started'} → {row['new_status']}")

    if class_ids is None:
        # School-wide-only sources: timetable workflow has no per-class scope, and only a small
        # allowlist of security events is surfaced here (registrations) -- not every login or
        # access-control check that table also records.
        if type_filter in (None, "timetable"):
            for row in conn.execute(
                "SELECT ta.created_at, u.name actor_name, ta.action, ta.previous_status, ta.new_status "
                "FROM timetable_audit_v2 ta LEFT JOIN users u ON u.id=ta.user_id WHERE ta.school_id=? ORDER BY ta.id DESC LIMIT ?",
                (school_id, limit),
            ).fetchall():
                add(row["created_at"], row["actor_name"], "timetable",
                    f"Timetable {row['action']}: {row['previous_status'] or 'started'} → {row['new_status'] or row['action']}")
        if type_filter in (None, "people"):
            for row in conn.execute(
                "SELECT se.created_at, u.name staff_name FROM security_events se LEFT JOIN users u ON u.id=se.resource_id "
                "WHERE se.school_id=? AND se.event_name='STAFF_SIGNUP_COMPLETED' ORDER BY se.id DESC LIMIT ?",
                (school_id, limit),
            ).fetchall():
                add(row["created_at"], row["staff_name"], "people", "Staff account registered")
            for row in conn.execute(
                "SELECT se.created_at, p.name parent_name FROM security_events se LEFT JOIN parent_accounts p ON p.id=se.resource_id "
                "WHERE se.school_id=? AND se.event_name='PARENT_ACCOUNT_CREATED' ORDER BY se.id DESC LIMIT ?",
                (school_id, limit),
            ).fetchall():
                add(row["created_at"], row["parent_name"], "people", "Parent account registered (self-signup)")

    items.sort(key=lambda x: x["ts"] or "", reverse=True)
    return items[:limit]


def student_term_scores(conn, school_id, student_id, class_id, term_id):
    """Per-subject scores+grades and the overall average for one student in one term,
    reusing the same compute_total/grade_for the result sheet uses. Only subjects the
    student was actually assessed in count toward the average."""
    subjects = conn.execute(
        "SELECT s.id, s.name FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id WHERE cs.class_id=? ORDER BY s.name",
        (class_id,)
    ).fetchall()
    rows = []
    total = 0.0
    count = 0
    for subj in subjects:
        sc = conn.execute(
            "SELECT ca1,ca2,ca3,exam FROM scores WHERE student_id=? AND subject_id=? AND term_id=?",
            (student_id, subj["id"], term_id)
        ).fetchone()
        if sc:
            t = compute_total(sc["ca1"], sc["ca2"], sc["exam"], sc["ca3"])
            grade, _ = grade_for(t, conn, school_id)
            rows.append({"subject": subj["name"], "subject_id": subj["id"], "total": t, "grade": grade})
            total += t
            count += 1
        else:
            rows.append({"subject": subj["name"], "subject_id": subj["id"], "total": None, "grade": None})
    average = round(total / count, 1) if count else None
    return {"subjects": rows, "average": average, "assessed": count}


def student_academic_performance(conn, school_id, student_id, published_terms):
    """Academic Performance data for a student/parent: a termly trend across PUBLISHED terms
    only -- an unpublished term never appears here, even to the student themselves -- each
    term's class average for a permitted comparison (an aggregate, never another student's
    individual record), and subject-by-subject movement between the two most recent published
    terms (improving vs needing attention)."""
    terms_sorted = sorted(published_terms, key=lambda t: (t["session_id"], term_sort_key(t)))
    trend = []
    for t in terms_sorted:
        class_id = student_class_for_term(conn, student_id, t["id"])
        if not class_id:
            continue
        perf = student_term_scores(conn, school_id, student_id, class_id, t["id"])
        class_avg = class_term_result_stats(conn, school_id, class_id, t["id"])["avg_score"]
        trend.append({"term": t, "average": perf["average"], "class_average": class_avg, "subjects": perf["subjects"]})

    subject_progress = []
    if len(trend) >= 2:
        latest, prev = trend[-1], trend[-2]
        prev_by_id = {s["subject_id"]: s for s in prev["subjects"]}
        for s in latest["subjects"]:
            p = prev_by_id.get(s["subject_id"])
            if s["total"] is None or not p or p["total"] is None:
                continue
            subject_progress.append({
                "subject": s["subject"], "latest": s["total"], "previous": p["total"],
                "delta": round(s["total"] - p["total"], 1),
            })
        subject_progress.sort(key=lambda r: r["delta"])
    return {
        "trend": trend,
        "improving": [r for r in subject_progress if r["delta"] > 0][-3:][::-1],
        "needs_attention": [r for r in subject_progress if r["delta"] <= 0][:3],
    }


def student_attendance_stats(conn, student_id, term_id=None):
    """Attendance rate for one student -- present+late counted as attended, absent/excused
    are not. Scoped to one term when given, otherwise every term on record."""
    where = "student_id=?"
    args = [student_id]
    if term_id:
        where += " AND term_id=?"
        args.append(term_id)
    rows = conn.execute(f"SELECT COALESCE(detail_status, status) st FROM attendance_records WHERE {where}", args).fetchall()
    counts = {"present": 0, "absent": 0, "late": 0, "excused": 0}
    for r in rows:
        counts[r["st"]] = counts.get(r["st"], 0) + 1
    total = sum(counts.values())
    rate = round((counts["present"] + counts["late"]) / total * 100, 1) if total else None
    return {"counts": counts, "total": total, "rate": rate}


def student_recent_activities(conn, school_id, student, limit=10):
    """A student/parent-facing activity feed -- deliberately NOT the staff recent_activities()
    feed, which would leak a classmate's own score changes to this student's family. Only
    events about this one student, or their whole class for things every student in it shares
    (a published result, a new learning material), are included."""
    items = []

    def add(ts, atype, desc):
        if ts and desc:
            items.append({"ts": ts, "type": atype, "description": desc})

    for row in conn.execute(
        "SELECT rpa.server_timestamp, t.name term_name FROM result_publication_audit rpa "
        "JOIN terms t ON t.id=rpa.term_id WHERE rpa.school_id=? AND rpa.class_id=? AND rpa.new_status='published' "
        "ORDER BY rpa.id DESC LIMIT ?", (school_id, student["class_id"], limit)
    ).fetchall():
        add(row["server_timestamp"], "results", f"Result published for {row['term_name']}")

    for row in conn.execute(
        "SELECT server_timestamp, status, previous_status, action FROM attendance_audit "
        "WHERE school_id=? AND subject_type='student' AND subject_id=? ORDER BY id DESC LIMIT ?",
        (school_id, student["id"], limit)
    ).fetchall():
        if row["action"] == "correct":
            add(row["server_timestamp"], "attendance", f"Attendance corrected: {row['previous_status'] or '—'} → {row['status']}")
        else:
            add(row["server_timestamp"], "attendance", f"Attendance recorded: {row['status']}")

    for row in conn.execute(
        "SELECT uploaded_at, title, kind FROM materials WHERE school_id=? AND class_id=? ORDER BY id DESC LIMIT ?",
        (school_id, student["class_id"], limit)
    ).fetchall():
        add(row["uploaded_at"], "materials", f"New {row['kind'].lower()}: {row['title']}")

    for row in get_visible_notifications(conn, "student", school_id, limit=limit):
        add(row["created_at"], "announcement", row["title"])

    items.sort(key=lambda x: x["ts"] or "", reverse=True)
    return items[:limit]


def enrolment_by_class(conn, school_id, class_ids=None):
    """Active-student headcount per class, split by gender, for the "Enrolment by Class" grouped bar chart.

    Rows come back in SCHOOL ORDER (class_order.class_sort_key: level, then Science / Art / Commercial, then arm), not alphabetical.
    boys + girls == total ALWAYS (total is defined as that sum, so the chart can never show a Total that disagrees with its two
    bars). Students whose gender is not recorded cannot be placed in either bar; they are reported in `unspecified` (and the
    all-student headcount in `count`) so the page can say so instead of silently hiding them. One grouped query, not one per class.
    class_ids optionally restricts this to a staff member's own accessible classes, rather than the whole school."""
    classes = conn.execute("SELECT id, name FROM classes WHERE school_id=?", (school_id,)).fetchall()
    if class_ids is not None:
        allowed = set(class_ids)
        classes = [c for c in classes if c["id"] in allowed]
    tally = {}
    for r in conn.execute(
            "SELECT s.class_id AS cid, UPPER(TRIM(COALESCE(s.gender,''))) AS g, COUNT(*) AS n FROM students s "
            "JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.is_active=1 AND COALESCE(s.is_deleted,0)=0 "
            "GROUP BY s.class_id, UPPER(TRIM(COALESCE(s.gender,'')))", (school_id,)).fetchall():
        tally.setdefault(r["cid"], {})[r["g"]] = r["n"]
    out = []
    for c in sort_classes(classes):
        t = tally.get(c["id"], {})
        boys = t.get("M", 0) + t.get("MALE", 0)
        girls = t.get("F", 0) + t.get("FEMALE", 0)
        everyone = sum(t.values())
        out.append({"class_id": c["id"], "class_name": c["name"], "boys": boys, "girls": girls, "total": boys + girls,
                    "unspecified": everyone - boys - girls, "count": everyone})
    return out


def _level_groups(rows):
    """Consecutive classes that share a level (SS1, SS2, SS3 ...) as chart bands, each with its head-count (boys + girls). Empty when
    the bands would add nothing (a single level, or every class its own level) so small schools get a clean chart."""
    out = []
    for i, r in enumerate(rows):
        lv = level_label(r["class_name"])
        if out and out[-1]["label"] == lv:
            out[-1]["end"] = i
            out[-1]["_n"] += r["total"]
        else:
            out.append({"label": lv, "start": i, "end": i, "_n": r["total"]})
    if len(out) < 2 or len(out) == len(rows):
        return []
    for g in out:
        g["sub"] = f"{g.pop('_n'):,} students"
    return out


def enrolment_chart_payload(rows):
    """The JSON the grouped Enrolment-by-Class chart draws (client: ShCharts.grouped). Built ONLY from enrolment_by_class() rows."""
    return {
        "labels": [r["class_name"] for r in rows],
        "series": [{"name": "Boys", "values": [r["boys"] for r in rows]},
                   {"name": "Girls", "values": [r["girls"] for r in rows]},
                   {"name": "Total", "values": [r["total"] for r in rows]}],
        "unspecified": sum(r["unspecified"] for r in rows),
        "groups": _level_groups(rows),
        "label": "Enrolment by class: boys, girls and total",
        "empty": "No students enrolled yet.",
    }


def _attendance_day_buckets(conn, where_sql, params, days=7):
    """Daily attendance-rate buckets -- present+late counted as attended, the same convention
    student_attendance_stats already uses -- for the most recent `days` calendar days that have
    at least one recorded day (V96: replaced the old weekly/8-week view with a last-week daily
    one, per Austin's request). Each bucket carries both the raw ISO date (for a tooltip/title)
    and a short display label ("Mon 26") that's what the chart actually shows on its x-axis."""
    rows = conn.execute(
        f"SELECT date, COALESCE(detail_status, status) st "
        f"FROM attendance_records WHERE {where_sql}", params
    ).fetchall()
    buckets = {}
    for r in rows:
        if not r["date"]:
            continue
        b = buckets.setdefault(r["date"], {"present": 0, "total": 0})
        b["total"] += 1
        if r["st"] in ("present", "late"):
            b["present"] += 1
    days_sorted = sorted(buckets.keys())[-days:]
    out = []
    for d in days_sorted:
        try:
            label = datetime.datetime.strptime(d, "%Y-%m-%d").strftime("%a %d")
        except ValueError:
            label = d
        out.append({
            "date": d,
            "label": label,
            "rate": round(buckets[d]["present"] / buckets[d]["total"] * 100, 1) if buckets[d]["total"] else None,
        })
    return out


def school_attendance_trend(conn, school_id, class_ids=None, days=7):
    """School- (or, with class_ids, a staff member's own accessible classes') daily
    attendance-rate trend over the last week, for an 'Attendance Trend' chart. class_ids=None
    means every class."""
    if class_ids is not None:
        if not class_ids:
            return []
        where = f"class_id IN ({','.join('?' * len(class_ids))})"
        params = list(class_ids)
    else:
        where = "class_id IN (SELECT id FROM classes WHERE school_id=?)"
        params = [school_id]
    return _attendance_day_buckets(conn, where, params, days)


def student_attendance_trend(conn, student_id, days=7):
    """One student's own daily attendance-rate trend over the last week, for the Student/Parent
    dashboards."""
    return _attendance_day_buckets(conn, "student_id=?", (student_id,), days)


def all_classes_performance(conn, school_id, term_id, class_ids=None):
    """Average score + pass rate for EVERY class (ordered by name), for a 'Student Performance
    by Class' chart -- unlike ranked_class_performance (which deliberately drops a class with
    zero assessed students so it's never unfairly flagged), this is for a chart that should show
    every class's bar, with a genuine gap/zero where there's simply no data yet rather than
    silently omitting that class from the picture."""
    classes = conn.execute("SELECT id, name FROM classes WHERE school_id=?", (school_id,)).fetchall()
    if class_ids is not None:
        allowed = set(class_ids)
        classes = [c for c in classes if c["id"] in allowed]
    out = []
    for c in sort_classes(classes):
        stats = class_term_result_stats(conn, school_id, c["id"], term_id)
        out.append({"class_name": c["name"], "avg_score": stats["avg_score"], "pass_rate": stats["pass_rate"]})
    return out


def top_performing_students(conn, school_id, term_id, limit=5, class_ids=None):
    """Every actively-assessed student this term, ranked by their own overall average across
    whatever subjects they have scores in this term (the same compute_total/grade_for
    convention class_term_result_stats already uses for a class), highest first. class_ids
    optionally restricts this to a staff member's own accessible classes rather than the whole
    school. A student with no scores recorded this term is left out entirely, never shown as 0%.
    Only subjects actually assigned to the student's class count (as before). One joined query instead of one per student x subject."""
    params = [term_id, school_id]
    scope = ""
    if class_ids is not None:
        if not class_ids:
            return []
        scope = f" AND c.id IN ({','.join('?' * len(class_ids))})"
        params += list(class_ids)
    acc = {}
    for r in conn.execute(
            "SELECT st.id AS sid, st.first_name, st.last_name, st.other_names, st.admission_no, st.class_id, st.gender, c.name AS class_name, "
            "sc.ca1, sc.ca2, sc.ca3, sc.exam FROM students st JOIN classes c ON c.id=st.class_id "
            "JOIN class_subjects cs ON cs.class_id=c.id "
            "JOIN scores sc ON sc.student_id=st.id AND sc.subject_id=cs.subject_id AND sc.term_id=? "
            "WHERE c.school_id=? AND st.is_active=1" + scope, params).fetchall():
        e = acc.setdefault(r["sid"], {"row": r, "total": 0.0, "n": 0})
        e["total"] += compute_total(r["ca1"], r["ca2"], r["exam"], r["ca3"])
        e["n"] += 1
    rows = [{"student": e["row"], "class_name": e["row"]["class_name"], "average": round(e["total"] / e["n"], 1)} for e in acc.values() if e["n"]]
    rows.sort(key=lambda r: r["average"], reverse=True)
    return rows[:limit]


def staff_statistics(conn, school_id):
    """ONE definition of "staff" for every dashboard, so the Admin, Principal, Vice Principal, Registrar and Super Admin figures always agree.

    Staff = people who sign in to THIS school as staff (the `users` table: admin, sub-admin, teachers and every other staff role) whose
    account is active (is_active, not deleted, account status active/blank). Parents and students are separate tables and never counted.
    Gender comes from the staff profile; people with no gender recorded are reported as `unspecified` rather than being guessed or
    hidden, so male + female + unspecified == total always holds. Scoped to the one school (tenant isolation)."""
    male = female = total = 0
    for r in conn.execute(
            "SELECT gender FROM users WHERE school_id=? AND COALESCE(is_active,1)=1 AND COALESCE(is_deleted,0)=0 "
            "AND COALESCE(account_status,'active') IN ('active','') AND role IN ('admin','sub_admin','teacher')", (school_id,)).fetchall():
        total += 1
        g = (r["gender"] or "").strip().lower()
        if g in ("m", "male"):
            male += 1
        elif g in ("f", "female"):
            female += 1
    pct = lambda n: round(n * 100.0 / total, 1) if total else 0.0
    return {"total": total, "male": male, "female": female, "unspecified": total - male - female,
            "male_pct": pct(male), "female_pct": pct(female)}


@app.route("/admin/analytics")
@login_required("admin", "sub_admin")
def admin_analytics():
    """V105: the analytics that used to sit on the admin dashboard (result performance trend, high/low performing classes,
    attendance trend, enrolment by class, top students, plan usage) now live here, so nothing was lost when the dashboard
    was rebuilt to the approved design."""
    conn = get_db()
    term = current_term(conn)
    school_id = current_school_id()
    stats = {
        "students": conn.execute(
            "SELECT COUNT(*) c FROM students s JOIN classes c ON c.id=s.class_id "
            "WHERE c.school_id=? AND s.is_active=1", (school_id,)
        ).fetchone()["c"],
        "classes": conn.execute("SELECT COUNT(*) c FROM classes WHERE school_id=?", (school_id,)).fetchone()["c"],
        "teachers": conn.execute(
            "SELECT COUNT(*) c FROM users WHERE role='teacher' AND school_id=?", (school_id,)
        ).fetchone()["c"],
        "subjects": conn.execute("SELECT COUNT(*) c FROM subjects WHERE school_id=?", (school_id,)).fetchone()["c"],
    }
    gender_stats = student_gender_stats(conn, "c.school_id=?", (school_id,))
    performance_trend = school_performance_trend(conn, school_id, term["session_id"], term["id"]) if term else []
    ranked_classes = ranked_class_performance(conn, school_id, term["id"]) if term else []
    school_avg_this_term = school_term_result_stats(conn, school_id, term["id"])["avg_score"] if term else None
    # High-Performing: at/above the school's own average this term (capped at 3, best first).
    # Classes Needing Improvement: only a class that trips a real, named threshold -- below
    # the school average, a sub-50% pass rate, or a declining trend from last term -- never
    # just "whatever's left over", so a school with only one or two classes is never forced
    # to have something flagged. Capped at 3, worst first.
    high_classes = [
        r for r in ranked_classes
        if school_avg_this_term is not None and r["avg_score"] is not None and r["avg_score"] >= school_avg_this_term
    ][:3]
    _high_ids = {r["class"]["id"] for r in high_classes}
    low_classes = []
    for r in ranked_classes:
        if r["class"]["id"] in _high_ids:
            continue
        reasons = []
        if r["avg_score"] is not None and school_avg_this_term is not None and r["avg_score"] < school_avg_this_term:
            reasons.append("Average score below the school average")
        if r["pass_rate"] is not None and r["pass_rate"] < 50:
            reasons.append("Pass rate below 50%")
        if r["trend"] == "down":
            reasons.append("Declining from the previous term")
        if reasons:
            low_classes.append({**r, "reasons": reasons})
    low_classes.sort(key=lambda r: (r["avg_score"], r["pass_rate"] or 0))
    low_classes = low_classes[:3]
    activities = recent_activities(conn, school_id, limit=8)
    alerts = plan_usage_alerts(conn, school_id)
    school = get_school(conn, school_id)
    plan = subscription_plan_for_school(conn, school)
    # Dashboard analytics charts (Chart.js, rendered client-side from this JSON): class
    # performance bars, gender donut, weekly attendance line, enrolment bars, and a Top
    # Performing Students table -- all school-wide, matching Admin's full visibility.
    enrolment = enrolment_by_class(conn, school_id)
    attendance_trend = school_attendance_trend(conn, school_id)
    top_students = top_performing_students(conn, school_id, term["id"]) if term else []
    class_performance_chart = all_classes_performance(conn, school_id, term["id"]) if term else []
    _all_ids = [r["id"] for r in conn.execute("SELECT id FROM classes WHERE school_id=?", (school_id,)).fetchall()]
    role_chart_specs = role_charts.teaching_specs(conn, school_id, term, _all_ids, class_term_result_stats, compute_total)
    conn.close()
    return render_template(
        "admin_analytics.html", role_charts=role_chart_specs, filter_cfg=dashboard_filter_cfg(term), term=term, stats=stats, gender_stats=gender_stats, plan=plan, plan_alerts=alerts,
        performance_trend=performance_trend, high_classes=high_classes, low_classes=low_classes,
        activities=activities, ranked_classes=ranked_classes, enrolment=enrolment,
        attendance_trend=attendance_trend, top_students=top_students,
        class_performance_chart=class_performance_chart, student_full_name=student_full_name,
    )


def _trend_chart_geometry(trend):
    """SVG geometry for the Enrolment Trend line chart (students + staff over the last terms). No JS / CDN needed."""
    W, H, L, R, T, B = 520, 230, 48, 18, 34, 34
    vals = [max(t["students"], t["staff"]) for t in trend] or [0]
    vmax = max(vals) or 1
    step = next((st for st in (5, 10, 25, 50, 100, 250, 500, 1000, 2500, 5000, 10000) if vmax / st <= 5), 10000)
    ymax = -(-vmax // step) * step
    ymax = max(ymax, step)
    ph, pw = H - T - B, W - L - R
    def y(v): return round(T + (1 - v / ymax) * ph, 1)
    n = len(trend)
    def x(i): return round(L + pw / 2, 1) if n == 1 else round(L + 40 + i * (pw - 80) / (n - 1), 1)
    pts_s = [{"x": x(i), "y": y(t["students"]), "v": t["students"], "label": t["label"]} for i, t in enumerate(trend)]
    pts_f = [{"x": x(i), "y": y(t["staff"]), "v": t["staff"]} for i, t in enumerate(trend)]
    ticks = [{"y": y(v), "v": v} for v in range(0, ymax + 1, step)]
    line = lambda pts: " ".join(f"{p['x']},{p['y']}" for p in pts)
    area = f"{pts_s[0]['x']},{H - B} " + line(pts_s) + f" {pts_s[-1]['x']},{H - B}"
    return {"W": W, "H": H, "L": L, "R": R, "T": T, "B": B, "ticks": ticks, "students": pts_s, "staff": pts_f,
            "line_s": line(pts_s), "line_f": line(pts_f), "area": area}


def admin_dashboard_overview(conn, school_id, term):
    """V105: every number on the School Administration dashboard (all scoped to ONE school). Pure reads."""
    def pct(n, d):
        return round(n * 100.0 / d, 1) if d else 0.0
    gs = student_gender_stats(conn, "c.school_id=?", (school_id,)) or {}
    st_total = gs.get("total", 0) or 0
    st_m, st_f = gs.get("boys", 0) or 0, gs.get("girls", 0) or 0
    staff = staff_statistics(conn, school_id)
    sf_total, sf_m, sf_f = staff["total"], staff["male"], staff["female"]
    classes = conn.execute("SELECT COUNT(*) FROM classes WHERE school_id=?", (school_id,)).fetchone()[0]
    subjects = conn.execute("SELECT COUNT(*) FROM subjects WHERE school_id=?", (school_id,)).fetchone()[0]
    try:
        parents = conn.execute("SELECT COUNT(*) FROM parent_accounts WHERE school_id=?", (school_id,)).fetchone()[0]
    except Exception:
        parents = 0
    # school fees: latest summary row (no fees screen yet -> zeros until figures exist)
    fee = conn.execute("SELECT expected_amount, collected_amount FROM school_fee_summary WHERE school_id=? ORDER BY id DESC LIMIT 1", (school_id,)).fetchone()
    expected, collected = (fee["expected_amount"], fee["collected_amount"]) if fee else (0.0, 0.0)
    # result compilation: a student's result is compiled when EVERY subject assigned to their class has a score this term
    compiled = 0
    if term:
        rows = conn.execute(
            "SELECT s.id, "
            "(SELECT COUNT(*) FROM class_subjects cs WHERE cs.class_id=s.class_id) AS need, "
            "(SELECT COUNT(*) FROM scores sc JOIN class_subjects cs2 ON cs2.subject_id=sc.subject_id AND cs2.class_id=s.class_id "
            " WHERE sc.student_id=s.id AND sc.term_id=?) AS have "
            "FROM students s JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.is_active=1", (term["id"], school_id)).fetchall()
        compiled = sum(1 for r in rows if r["need"] and r["have"] >= r["need"])
    comp_pct = round(compiled * 100.0 / st_total) if st_total else 0
    # enrolment trend: last four terms (students enrolled in that term's session; staff who existed by then)
    trend = []
    try:
        terms_all = sorted(only_activated_terms(conn, [t for t in all_terms_for_school(conn)], term["id"] if term else None), key=lambda t: (t["session_id"], t["id"]))
        for t in terms_all[-4:]:
            sess_students = conn.execute("SELECT COUNT(*) FROM enrollments e JOIN classes c ON c.id=e.class_id WHERE e.session_id=? AND c.school_id=?",
                                         (t["session_id"], school_id)).fetchone()[0]
            if term and t["id"] == term["id"] and not sess_students:
                sess_students = st_total
            stamp = None
            try:
                stamp = conn.execute("SELECT activated_at FROM terms WHERE id=?", (t["id"],)).fetchone()[0]
            except Exception:
                pass
            staff_then = conn.execute("SELECT COUNT(*) FROM users WHERE school_id=? AND COALESCE(is_active,1)=1 AND (created_at IS NULL OR created_at<=COALESCE(?, '9999'))", (school_id, stamp)).fetchone()[0]
            trend.append({"label": t["name"], "students": sess_students, "staff": staff_then})
    except Exception:
        trend = []
    if not trend:
        trend = [{"label": (term["name"] if term else "Now"), "students": st_total, "staff": sf_total}]
    return {
        "students": {"total": st_total, "male": st_m, "female": st_f, "male_pct": pct(st_m, st_total), "female_pct": pct(st_f, st_total)},
        "staff": staff,
        "classes": classes, "subjects": subjects, "parents": parents,
        "fees": {"expected": expected, "collected": collected, "pct": pct(collected, expected)},
        "compilation": {"compiled": compiled, "total": st_total, "pct": comp_pct},
        "trend": trend, "chart": _trend_chart_geometry(trend),
    }


def _att_rate(attended, total):
    return round(attended * 100.0 / total, 1) if total else None


def _core_today_date(conn, school_id):
    import v63_core as _c
    return _c.school_now(conn, school_id).date()


def _attendance_series(conn, school_id, today, class_ids=None, groups=("students", "staff")):
    """V112: selectable attendance series shared by the admin AND teacher dashboards.
    attendance[group][range] -> {labels, values, note}; range: this_week|last_week|last_month|last_year. class_ids limits STUDENT attendance
    to those classes (a teacher sees only their own classes); staff attendance is school-wide (admin only)."""
    import calendar as _cal
    D = datetime.date
    # ---- raw per-day tallies ------------------------------------------------------------------------------------------------
    def tally(sql, params):
        out = {}
        for r in conn.execute(sql, params).fetchall():
            if not r["d"]:
                continue
            b = out.setdefault(r["d"], [0, 0]); b[1] += 1
            if (r["st"] or "").strip().lower() in ("present", "late"):
                b[0] += 1
        return out
    raw = {
        "students": (tally("SELECT date AS d, COALESCE(detail_status, status) AS st FROM attendance_records "
                           "WHERE COALESCE(is_deleted,0)=0 AND class_id IN (SELECT id FROM classes WHERE school_id=?)", (school_id,)) if class_ids is None else
                     (tally("SELECT date AS d, COALESCE(detail_status, status) AS st FROM attendance_records WHERE COALESCE(is_deleted,0)=0 AND class_id IN (%s)" % ",".join("?" * len(class_ids)), tuple(class_ids)) if class_ids else {})),
        "staff": tally("SELECT date AS d, COALESCE(status,'') AS st FROM staff_attendance WHERE COALESCE(is_deleted,0)=0 AND school_id=?", (school_id,)) if "staff" in groups else {},
    }
    def span(group, start, end):
        a = t = 0
        d = start
        while d <= end:
            x = raw[group].get(d.isoformat())
            if x: a += x[0]; t += x[1]
            d += datetime.timedelta(days=1)
        return _att_rate(a, t)
    mon = today - datetime.timedelta(days=today.weekday())
    lw = mon - datetime.timedelta(days=7)
    lm_end = today.replace(day=1) - datetime.timedelta(days=1); lm_start = lm_end.replace(day=1)
    ly = today.year - 1
    att = {}
    for g in groups:
        day_names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
        tw = [span(g, mon + datetime.timedelta(days=i), mon + datetime.timedelta(days=i)) if mon + datetime.timedelta(days=i) <= today else None for i in range(7)]
        lwv = [span(g, lw + datetime.timedelta(days=i), lw + datetime.timedelta(days=i)) for i in range(7)]
        weeks, labels, d = [], [], lm_start
        while d <= lm_end:
            e = min(d + datetime.timedelta(days=6), lm_end); labels.append(f"{d.day}–{e.day}"); weeks.append(span(g, d, e)); d = e + datetime.timedelta(days=1)
        months = [span(g, D(ly, m, 1), D(ly, m, _cal.monthrange(ly, m)[1])) for m in range(1, 13)]
        att[g] = {
            "this_week": {"labels": day_names, "values": tw, "note": f"{mon.strftime('%d %b')} – {(mon + datetime.timedelta(days=6)).strftime('%d %b %Y')}"},
            "last_week": {"labels": day_names, "values": lwv, "note": f"{lw.strftime('%d %b')} – {(lw + datetime.timedelta(days=6)).strftime('%d %b %Y')}"},
            "last_month": {"labels": labels, "values": weeks, "note": lm_start.strftime("%B %Y") + " (by week)"},
            "last_year": {"labels": [_cal.month_abbr[m] for m in range(1, 13)], "values": months, "note": f"{ly} (by month)"},
        }
    return att


def admin_dashboard_charts(conn, school_id, term, today):
    """V112: data for the admin dashboard's selectable charts (all school-scoped, real rows only; empty periods are None = a gap in the line).
      attendance[group][range] -> {labels, values, note}   group: students|staff   range: this_week|last_week|last_month|last_year
      enrol[mode]              -> {labels, values}          mode: term|year
      levels                   -> [{label, count, boys, girls}]  active students per class level.
      classes                  -> grouped-bar payload (Boys / Girls / Total per class, in school order) for "Enrolment by Class"."""
    att = _attendance_series(conn, school_id, today)
    # ---- enrolment by term / by year ------------------------------------------------------------------------------------------
    st_total = conn.execute("SELECT COUNT(*) FROM students s JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.is_active=1", (school_id,)).fetchone()[0]
    cur_sess = term["session_id"] if term else None
    sess_rows = conn.execute("SELECT id, name FROM sessions WHERE school_id=? AND COALESCE(is_deleted,0)=0 ORDER BY id", (school_id,)).fetchall()
    def sess_count(sid):
        n = conn.execute("SELECT COUNT(DISTINCT e.student_id) FROM enrollments e JOIN classes c ON c.id=e.class_id WHERE e.session_id=? AND c.school_id=? AND COALESCE(e.is_deleted,0)=0", (sid, school_id)).fetchone()[0]
        return n if n or sid != cur_sess else st_total
    by_year = {"labels": [r["name"] for r in sess_rows][-8:], "values": [sess_count(r["id"]) for r in sess_rows][-8:]}
    t_labels, t_vals = [], []
    try:
        names = {r["id"]: r["name"] for r in sess_rows}
        terms_all = sorted(only_activated_terms(conn, [t for t in all_terms_for_school(conn)], term["id"] if term else None), key=lambda t: (t["session_id"], t["id"]))
        for t in terms_all[-12:]:
            t_labels.append(f"{t['name']} · {names.get(t['session_id'], '')}".strip(" ·")); t_vals.append(sess_count(t["session_id"]))
    except Exception:
        pass
    if not t_labels:
        t_labels, t_vals = [(term["name"] if term else "Now")], [st_total]
    if not by_year["labels"]:
        by_year = {"labels": ["Now"], "values": [st_total]}
    # ---- enrolment by class level ---------------------------------------------------------------------------------------------
    lv = {}
    for r in conn.execute("SELECT COALESCE(NULLIF(TRIM(c.level),''), c.name) AS lvl, s.gender FROM students s JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.is_active=1", (school_id,)).fetchall():
        e = lv.setdefault(r["lvl"], {"count": 0, "boys": 0, "girls": 0}); e["count"] += 1
        g = (r["gender"] or "").strip().lower()[:1]
        if g == "m": e["boys"] += 1
        elif g == "f": e["girls"] += 1
    import re as _re
    def nat(k):
        return [int(x) if x.isdigit() else x.lower() for x in _re.split(r"(\d+)", k)]
    levels = [{"label": k, **v} for k, v in sorted(lv.items(), key=lambda kv: nat(kv[0]))]
    classes = enrolment_chart_payload(enrolment_by_class(conn, school_id))
    return {"attendance": att, "enrol": {"term": {"labels": t_labels, "values": t_vals}, "year": by_year}, "levels": levels, "classes": classes}


def admin_dashboard_extras(conn, school_id, term, ov):
    """v112: the extra figures the v106 dashboard shows (class levels, parent links, grade distribution, pass overview,
    top students, enrolment bars). Everything is computed from existing tables with the SAME grading logic the result
    sheets use (compute_total + grade_for); nothing is invented, and empty data yields empty/zero values."""
    import re as _re, math as _m
    x = {}
    # classes by level (JSS 12 · SSS 16 style)
    counts = {}
    for r in conn.execute("SELECT name, level FROM classes WHERE school_id=?", (school_id,)).fetchall():
        key = (r["level"] or r["name"] or "").strip()
        mm = _re.match(r"[A-Za-z]+", key)
        key = (mm.group(0).upper() if mm else key.upper()) or "OTHER"
        counts[key] = counts.get(key, 0) + 1
    x["class_levels"] = " · ".join(f"{k} {v}" for k, v in sorted(counts.items()))
    x["assignments"] = conn.execute("SELECT COUNT(*) FROM class_subjects cs JOIN classes c ON c.id=cs.class_id WHERE c.school_id=?", (school_id,)).fetchone()[0]
    try:
        x["parents_linked"] = conn.execute("SELECT COUNT(DISTINCT parent_id) FROM parent_students WHERE school_id=? AND status='verified'", (school_id,)).fetchone()[0]
        x["parents_pending"] = conn.execute("SELECT COUNT(*) FROM parent_students WHERE school_id=? AND status='pending'", (school_id,)).fetchone()[0]
    except Exception:
        x["parents_linked"] = x["parents_pending"] = 0
    # per-student term average (same totalling as the broadsheet) -> grade distribution, pass overview, top students
    scale = [r["grade"] for r in conn.execute("SELECT grade FROM grade_scale WHERE school_id=? ORDER BY min_score DESC", (school_id,)).fetchall()]
    dist = {g: 0 for g in scale}
    fail = _fail_grade(conn, school_id)
    top, assessed = [], 0
    if term:
        rows = conn.execute(
            "SELECT s.id, s.first_name, s.last_name, c.name AS class_name, "
            "AVG(COALESCE(sc.ca1,0)+COALESCE(sc.ca2,0)+COALESCE(sc.ca3,0)+COALESCE(sc.exam,0)) AS avg_total "
            "FROM students s JOIN classes c ON c.id=s.class_id "
            "JOIN class_subjects cs ON cs.class_id=c.id "
            "JOIN scores sc ON sc.student_id=s.id AND sc.subject_id=cs.subject_id AND sc.term_id=? "
            "WHERE c.school_id=? AND s.is_active=1 GROUP BY s.id", (term["id"], school_id)).fetchall()
        for r in rows:
            avg = float(r["avg_total"] or 0)
            g, _ = grade_for(avg, conn, school_id)
            assessed += 1
            dist[g] = dist.get(g, 0) + 1
            top.append({"name": f"{r['last_name']} {r['first_name']}".strip(), "class": r["class_name"], "avg": round(avg, 1)})
        top.sort(key=lambda t: -t["avg"])
    def _pct(n):
        return round(n * 100.0 / assessed) if assessed else 0
    x["assessed"] = assessed
    x["grades"] = [{"grade": g, "n": n, "pct": _pct(n), "cls": "g-" + g.lower() if g.lower() in "abcdf" and len(g) == 1 else "g-c"} for g, n in dist.items() if g != "-"]
    failed = dist.get(fail, 0) if fail else 0
    monitor_g = scale[-2] if len(scale) >= 3 else None
    passed = assessed - failed
    x["pass"] = {"rate": _pct(passed), "fail": _pct(failed), "fail_grade": fail, "monitor": _pct(dist.get(monitor_g, 0)) if monitor_g else 0,
                 "monitor_grade": monitor_g, "range": (f"{scale[0]}–{[g for g in scale if g != fail][-1]}" if scale and [g for g in scale if g != fail] else "")}
    x["top"] = top[:5]
    # Classes needing improvement: assessed classes whose average is below 50% or where 30%+ of assessed students fail (same grading logic as the result sheets)
    weak = []
    if term:
        for c in conn.execute("SELECT id, name FROM classes WHERE school_id=? ORDER BY name", (school_id,)).fetchall():
            try:
                st = class_term_result_stats(conn, school_id, c["id"], term["id"])
            except Exception:
                continue
            if not st or not st.get("assessed"):
                continue
            fail_share = (st["failed"] or 0) * 100.0 / st["assessed"]
            avg_ = st.get("avg_score")
            if (avg_ is not None and avg_ < 50) or fail_share >= 30:
                weak.append({"id": c["id"], "name": c["name"], "avg": avg_, "failed": st["failed"] or 0, "assessed": st["assessed"], "pass_rate": round(100 - fail_share)})
        weak.sort(key=lambda w: (w["avg"] if w["avg"] is not None else 0))
    x["weak_classes"] = weak[:5]
    # enrolment bars (SVG geometry; axis 0..nice max, 5 grid lines like v106)
    trend = (ov or {}).get("trend") or []
    vals = [t["students"] for t in trend]
    mx = max(vals + [1]); step = 10 ** max(0, len(str(int(mx))) - 2)
    top_axis = int(_m.ceil(mx / (step * 4.0)) * step * 4) or 4
    n = len(trend); fills = ["#1a6fe8", "#3b82f6", "#2563eb", "#1d4ed8", "#0a2a6b"]
    x0 = 55 + max(0, (5 - n)) * 30
    bars = []
    for i, t in enumerate(trend):
        h = round(120.0 * t["students"] / top_axis, 1) if top_axis else 0
        bars.append({"x": x0 + i * 60, "cx": x0 + i * 60 + 18, "y": round(140 - h, 1), "h": h, "v": t["students"], "label": t["label"],
                     "fill": fills[-1] if i == n - 1 else fills[i % 4]})
    x["bars"] = bars
    x["ticks"] = [{"y": 20 + 30 * k, "label": int(top_axis * (4 - k) / 4)} for k in range(5)]
    return x


def _svg_bars(items, vmax, base_y, height, x0, step, width, y_top):
    """Pure geometry for the v106 SVG bar charts: items = [(label, value)]; returns dicts with x, cx, y, h, v, label."""
    out = []
    for i, (label, v) in enumerate(items):
        v = max(0.0, min(float(v or 0), vmax)); h = round(height * v / vmax, 1)
        out.append({"x": x0 + i * step, "cx": x0 + i * step + width / 2, "y": round(base_y - h, 1), "h": h, "v": round(v, 1) if v % 1 else int(v), "label": label})
    return out


def teacher_my_classes(conn, school_id, term, assignments):
    """V112: v106 'My Classes' table rows for a staff member's subject assignments: students, scores entered (done/total), average, links. Real rows only."""
    rows = []
    for a in assignments or []:
        n = conn.execute("SELECT COUNT(*) FROM students WHERE class_id=? AND school_id=? AND is_active=1", (a["class_id"], school_id)).fetchone()[0]
        done, tot_sum = 0, 0.0
        if term:
            for r in conn.execute("SELECT sc.ca1, sc.ca2, sc.ca3, sc.exam FROM scores sc JOIN students s ON s.id=sc.student_id AND s.class_id=? AND s.is_active=1 "
                                  "WHERE sc.subject_id=? AND sc.term_id=?", (a["class_id"], a["subject_id"], term["id"])).fetchall():
                done += 1; tot_sum += float(compute_total(r["ca1"], r["ca2"], r["exam"], r["ca3"]) or 0)
        rows.append({"class_id": a["class_id"], "subject_id": a["subject_id"], "class_name": a["class_name"], "subject_name": a["subject_name"],
                     "students": n, "done": done, "avg": round(tot_sum / done, 1) if done else None})
    return rows


@app.route("/teaching-workspace")
@login_required()
def teaching_workspace():
    """V112: 'My Teaching Workspace' -- the subject assignments (Enter scores / Roster / attendance) that used to sit on the dashboard.
    The dashboard's Score Entry tile opens this page."""
    conn = get_db(); school_id = current_school_id(); term = current_term(conn)
    assignments = conn.execute(
        "SELECT cs.*, c.name AS class_name, s.name AS subject_name FROM class_subjects cs JOIN classes c ON c.id=cs.class_id JOIN subjects s ON s.id=cs.subject_id "
        "WHERE cs.teacher_id=? AND c.school_id=? ORDER BY c.name, s.name", (session["user_id"], school_id)).fetchall()
    rows = teacher_my_classes(conn, school_id, term, assignments)
    conn.close()
    return render_template("teaching_workspace.html", rows=rows, term=term)


def teacher_dashboard_extras(conn, school_id, term, class_ids, assignments, class_gender, chart, attendance, user_id):
    """v112: figures for the v106 teacher dashboard -- ALL scoped to the classes this staff member can see, real DB data only:
    KPI numbers, Subject Performance, Pass/Fail distribution, Grade Distribution, chart geometry, the 7 Quick Access tiles."""
    x = {"students": sum((g["total"] if g else 0) for g in (class_gender or {}).values()), "scores_pending": 0}
    palette = ["#1a6fe8", "#3b82f6", "#60a5fa", "#2563eb", "#1d4ed8", "#0a2a6b"]
    # scores still to enter for this term (assigned class+subject x active students without a score row)
    if term:
        for a in assignments or []:
            x["scores_pending"] += conn.execute(
                "SELECT COUNT(*) FROM students s WHERE s.class_id=? AND s.is_active=1 AND NOT EXISTS "
                "(SELECT 1 FROM scores sc WHERE sc.student_id=s.id AND sc.subject_id=? AND sc.term_id=?)",
                (a["class_id"], a["subject_id"], term["id"])).fetchone()[0]
    # class performance bars (avg %)
    cb = [(c["class_name"], c["avg_score"] or 0) for c in (chart or [])]
    step = max(60, min(100, 340 // max(1, len(cb)))); x0 = 80 + max(0, (340 - step * len(cb))) // 2 if cb else 80
    x["class_bars"] = [dict(b, fill=palette[i % len(palette)]) for i, b in enumerate(_svg_bars(cb, 100, 160, 140, x0, step, 44, 20))]
    # attendance bars (40-100% axis so the differences are visible)
    ab = [(a["label"], a["rate"] if a["rate"] is not None else 0) for a in (attendance or [])]
    stp = max(36, min(45, 240 // max(1, len(ab))))
    bars = []
    for i, (lab, v) in enumerate(ab):
        v = max(40.0, min(100.0, float(v))); h = round(90.0 * (v - 40) / 60.0, 1)
        bars.append({"x": 40 + i * stp, "cx": 40 + i * stp + 14, "y": round(105 - h, 1), "h": h, "v": int(round(v)) if ab[i][1] else 0, "label": lab,
                     "fill": "#27c25a" if v >= 90 else "#ffae1a" if v >= 80 else "#ef4444"})
    x["att_bars"] = bars
    x["att_labels"] = [a["label"] for a in (attendance or [])]
    x["att_values"] = [a["rate"] if a["rate"] is not None else None for a in (attendance or [])]
    # score-level analytics for the visible classes
    try:
        _today = _core_today_date(conn, school_id)
    except Exception:
        _today = datetime.date.today()
    x["attendance"] = _attendance_series(conn, school_id, _today, class_ids=list(class_ids or []), groups=("students",))
    sp, dist, per_student = {}, {}, {}
    _stu = {}
    fail = _fail_grade(conn, school_id)
    scale = [r["grade"] for r in conn.execute("SELECT grade FROM grade_scale WHERE school_id=? ORDER BY min_score DESC", (school_id,)).fetchall()]
    dist = {g: 0 for g in scale}
    if term and class_ids:
        ph = ",".join("?" * len(class_ids))
        rows = conn.execute(
            "SELECT sc.student_id, s.first_name, s.last_name, cl.name AS class_name, sub.name AS subject, sc.ca1, sc.ca2, sc.ca3, sc.exam FROM scores sc "
            "JOIN students s ON s.id=sc.student_id AND s.is_active=1 JOIN classes cl ON cl.id=s.class_id "
            "JOIN class_subjects cs ON cs.class_id=s.class_id AND cs.subject_id=sc.subject_id "
            "JOIN subjects sub ON sub.id=sc.subject_id "
            f"WHERE sc.term_id=? AND s.class_id IN ({ph}) AND s.school_id=?", (term["id"], *class_ids, school_id)).fetchall()
        for r in rows:
            tot = float(compute_total(r["ca1"], r["ca2"], r["exam"], r["ca3"]) or 0)
            e = sp.setdefault(r["subject"], {"sum": 0.0, "n": 0, "pass": 0}); e["sum"] += tot; e["n"] += 1
            g, _ = grade_for(tot, conn, school_id)
            if not fail or g != fail: e["pass"] += 1
            ps = per_student.setdefault(r["student_id"], [0.0, 0]); ps[0] += tot; ps[1] += 1
            _s = _stu.setdefault(r["student_id"], {"name": f"{r['last_name']} {r['first_name']}".strip(), "class": r["class_name"], "subs": {}}); _s["subs"][r["subject"]] = tot
        for tot, n in per_student.values():
            g, _ = grade_for(tot / n, conn, school_id); dist[g] = dist.get(g, 0) + 1
    subj = sorted(({"name": k, "avg": round(v["sum"] / v["n"], 1), "pass": round(v["pass"] * 100.0 / v["n"]), "n": v["n"]} for k, v in sp.items()), key=lambda d: -d["avg"])
    x["subjects"] = subj
    n_assessed = len(per_student)
    x["grades"] = [{"grade": g, "pct": round(c * 100.0 / n_assessed) if n_assessed else 0, "cls": "g-" + g.lower() if len(g) == 1 and g.lower() in "abcdf" else "g-c"} for g, c in dist.items() if g != "-"]
    x["n_assessed"] = n_assessed
    # Students needing improvement: overall average below 50% or in the failing grade; lists their weakest subject (real scores only)
    needs = []
    for sid, (tot, n) in per_student.items():
        avg_ = tot / n
        g, _ = grade_for(avg_, conn, school_id)
        if avg_ < 50 or (fail and g == fail):
            subs_ = _stu[sid]["subs"]; weakest = min(subs_.items(), key=lambda kv: kv[1]) if subs_ else (None, None)
            needs.append({"name": _stu[sid]["name"], "class": _stu[sid]["class"], "avg": round(avg_, 1), "grade": g, "weak_subject": weakest[0], "weak_score": round(weakest[1], 1) if weakest[1] is not None else None})
    needs.sort(key=lambda d: d["avg"])
    x["needs_improvement"] = needs[:5]
    return x


@app.route("/dashboard")
@login_required()
def dashboard():
    # One UI: staff work in the app (/app), which reads and writes the copy of the
    # school's data on the device and syncs it automatically — the same screens
    # whether the connection is up or down. The server-rendered dashboard below is
    # kept only as a fallback: /dashboard?classic=1
    conn = get_db()
    term = current_term(conn)
    school_id = current_school_id()
    if session["role"] in ("admin", "sub_admin"):
        # V105: the School Administration dashboard follows the approved design (stat cards, gender distribution, result
        # compilation progress, enrolment trend, quick access, recent activities, announcements). The old Academic workspace /
        # School operations / Quick actions blocks and the chart-heavy analytics were removed from this page.
        import v63_core as _core
        ov = admin_dashboard_overview(conn, school_id, term)
        x = admin_dashboard_extras(conn, school_id, term, ov)
        try:
            _today = _core.school_now(conn, school_id).date()
        except Exception:
            _today = datetime.date.today()
        charts = admin_dashboard_charts(conn, school_id, term, _today)
        activities = recent_activities(conn, school_id, limit=4)
        school = get_school(conn, school_id)
        pending_reviews = conn.execute("SELECT COUNT(*) FROM result_publication WHERE school_id=? AND status IN ('submitted','under_review')", (school_id,)).fetchone()[0]
        try:
            now_local = _core.school_now(conn, school_id)
        except Exception:
            now_local = datetime.datetime.now()
        alerts = plan_usage_alerts(conn, school_id)
        conn.close()
        return render_template(
            "admin_dashboard.html", identity_gap_count=_identity_gap_count(), term=term, ov=ov, x=x, charts=charts, activities=activities, school=school, pending_reviews=pending_reviews,
            now_local=now_local, plan_alerts=alerts,
            school_local_ms=int(now_local.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000) if now_local else 0,
        )
    else:
        assignments = conn.execute(
            "SELECT cs.*, c.name as class_name, s.name as subject_name FROM class_subjects cs "
            "JOIN classes c ON c.id=cs.class_id JOIN subjects s ON s.id=cs.subject_id "
            "WHERE cs.teacher_id=? AND c.school_id=?", (session["user_id"], school_id)
        ).fetchall()
        accessible = get_accessible_class_ids(conn, session.get("role"), session.get("position"), session["user_id"])
        if accessible == "all":
            result_classes = conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name", (school_id,)).fetchall()
        elif accessible:
            placeholders = ",".join("?" * len(accessible))
            result_classes = conn.execute(
                f"SELECT * FROM classes WHERE id IN ({placeholders}) AND school_id=? ORDER BY name",
                tuple(accessible) + (school_id,),
            ).fetchall()
        else:
            result_classes = []
        is_form_teacher = bool(form_teacher_class_ids(conn, session["user_id"]))
        # Per-assigned-class gender/enrolment counts. c.id=? AND c.school_id=? keeps
        # this scoped to the current tenant even though result_classes was already
        # filtered to this school above (defense in depth).
        class_gender = {
            c["id"]: student_gender_stats(conn, "c.id=? AND c.school_id=?", (c["id"], school_id))
            for c in result_classes
        }
        # Pass/fail + average-score stats for the current term, and a termly trend within the
        # current session, for every class this staff member can see results for.
        class_performance = {}
        class_trend = {}
        if term:
            session_terms = terms_for_session(conn, term["session_id"])
            for c in result_classes:
                class_performance[c["id"]] = class_term_result_stats(conn, school_id, c["id"], term["id"])
                trend = []
                for t in session_terms:
                    trend.append({"term": t, **class_term_result_stats(conn, school_id, c["id"], t["id"])})
                    if t["id"] == term["id"]:
                        break
                class_trend[c["id"]] = trend
        # Recent activities restricted to classes this staff member can actually see --
        # never the whole school's feed, and never fabricated when there's simply nothing
        # recorded yet.
        activities = recent_activities(conn, school_id, limit=8, class_ids=[c["id"] for c in result_classes])
        # Same dashboard analytics charts as Admin, but scoped to only the classes this staff
        # member can actually see -- never the whole school's figures.
        _class_ids = [c["id"] for c in result_classes]
        enrolment = enrolment_by_class(conn, school_id, class_ids=_class_ids)
        attendance_trend = school_attendance_trend(conn, school_id, class_ids=_class_ids)
        top_students = top_performing_students(conn, school_id, term["id"], class_ids=_class_ids) if term else []
        class_performance_chart = all_classes_performance(conn, school_id, term["id"], class_ids=_class_ids) if term else []
        role_chart_specs = role_charts.teaching_specs(conn, school_id, term, _class_ids, class_term_result_stats, compute_total)
        gender_stats = student_gender_stats(conn, "c.id IN ({})".format(",".join("?" * len(_class_ids)) or "NULL"), tuple(_class_ids)) if _class_ids else {"total": 0, "boys": 0, "girls": 0, "unspecified": 0}
        tx = teacher_dashboard_extras(conn, school_id, term, _class_ids, assignments, class_gender, class_performance_chart, attendance_trend, session["user_id"])
        _perf = [p for p in class_performance.values() if p]
        tx["pass_fail"] = {k: sum((p.get(k) or 0) for p in _perf) for k in ("passed", "failed", "not_assessed")}
        # Quick Access tiles (Score Entry, My Classes, then the rest, in this order). Every target page still enforces its own permissions.
        _ft = list(form_teacher_class_ids(conn, session["user_id"]) or [])
        try:
            import v63_core as _core
            now_local = _core.school_now(conn, school_id)
        except Exception:
            now_local = datetime.datetime.now()
        try:
            _core_today = _core.school_today(conn, school_id)
        except Exception:
            _core_today = datetime.date.today().isoformat()
        tx["my_classes"] = teacher_my_classes(conn, school_id, term, assignments)
        _senior = is_senior_staff(conn)
        _mine = teacher_assigned_classes(conn, school_id, session["user_id"])
        staff_stats = staff_statistics(conn, school_id) if shows_staff_stats(conn) else None
        enrol_rows = enrolment_by_class(conn, school_id, class_ids=_class_ids)
        enrol_payload = enrolment_chart_payload(enrol_rows)
        tx["tiles"] = [
            {"label": "Score Entry", "icon": "✏️", "badge": tx["scores_pending"] or "",
             "url": url_for("score_overview") if _senior else url_for("teaching_workspace")},
            {"label": "My Classes", "icon": "🏫", "badge": "", "state": (f"{len(_mine)} class{'es' if len(_mine) != 1 else ''}" if _mine else "None assigned"),
             "url": url_for("my_class")},
            {"label": "Take Class Attendance", "icon": "✅", "badge": "", "state": (("Today — Taken" if conn.execute("SELECT 1 FROM attendance_records WHERE class_id=? AND date=? LIMIT 1", (_ft[0], _core_today)).fetchone() else "Today — Not Taken") if (_ft and term) else ""), "url": url_for("roll_call", class_id=_ft[0]) if _ft else url_for("student_attendance_hub")},
            {"label": "Submit Results for Review", "icon": "📤", "badge": "", "url": url_for("result_workflow")},
            {"label": "Show Results", "icon": "📋", "badge": "", "url": url_for("classes_list")},
            {"label": "View Timetable", "icon": "🗓️", "badge": "", "url": url_for("timetable_hub")},
            {"label": "My Profile", "icon": "🙂", "badge": "", "url": url_for("my_profile")},
            {"label": "Learning Materials", "icon": "📘", "badge": "", "url": url_for("materials")},
        ]
        conn.close()
        return render_template(
            "teacher_dashboard.html", tx=tx, now_local=now_local,
            school_local_ms=int(now_local.replace(tzinfo=datetime.timezone.utc).timestamp() * 1000) if now_local else 0, filter_cfg=dashboard_filter_cfg(term), role_charts=role_chart_specs, term=term, assignments=assignments,
            position_label=POSITION_LABELS.get(session.get("position")),
            result_classes=result_classes, is_form_teacher=is_form_teacher,
            class_gender=class_gender, class_performance=class_performance, class_trend=class_trend,
            activities=activities, enrolment=enrolment, attendance_trend=attendance_trend,
            top_students=top_students, class_performance_chart=class_performance_chart,
            gender_stats=gender_stats, student_full_name=student_full_name, staff_stats=staff_stats, enrol_payload=enrol_payload,
        )


app.jinja_env.globals.setdefault("student_full_name", student_full_name)


def _dashboard_visible_classes(conn, school_id):
    """The classes this signed-in staff member may see on a dashboard (admins: all; others: their accessible classes)."""
    if session.get("role") in ("admin", "sub_admin"):
        return conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name", (school_id,)).fetchall()
    accessible = get_accessible_class_ids(conn, session.get("role"), session.get("position"), session["user_id"])
    if accessible == "all":
        return conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name", (school_id,)).fetchall()
    if not accessible:
        return []
    ph = ",".join("?" * len(accessible))
    return conn.execute(f"SELECT * FROM classes WHERE id IN ({ph}) AND school_id=? ORDER BY name", tuple(accessible) + (school_id,)).fetchall()


def dashboard_filter_cfg(selected_term):
    """V106: what the React term / class filter needs to draw its two selects (this school's terms, this user's visible classes)."""
    conn = get_db()
    school_id = current_school_id()
    terms = only_activated_terms(conn, all_terms_for_school(conn), keep_term_id=selected_term["id"] if selected_term else None)
    classes = _dashboard_visible_classes(conn, school_id)
    cfg = {
        "url": url_for("api_dashboard_analytics"),
        "terms": [{"id": t["id"], "label": f"{t['session_name']} - {t['name']}"} for t in terms],
        "classes": [{"id": c["id"], "name": c["name"]} for c in classes],
        "term_id": selected_term["id"] if selected_term else None,
        "all_label": "All classes" if session.get("role") in ("admin", "sub_admin") else "All my classes",
    }
    conn.close()
    return cfg


@app.route("/api/dashboard/analytics")
@login_required()
def api_dashboard_analytics():
    """V106: JSON behind the React term / class filter on the Chart.js dashboards. Same helpers and the same scoping as the
    server-rendered dashboards (school from the session; a class outside this user's visible classes is refused), so a filter
    can never show anything the dashboard itself would not. The gender panel and the top-students table come back as the
    SAME server-rendered markup the page uses, so they cannot drift."""
    conn = get_db()
    school_id = current_school_id()
    visible = _dashboard_visible_classes(conn, school_id)
    visible_ids = [c["id"] for c in visible]
    class_arg = (request.args.get("class_id") or "").strip()
    if class_arg in ("", "all"):
        class_ids, scope = visible_ids, "All classes" if session.get("role") in ("admin", "sub_admin") else "Your classes"
    else:
        if not class_arg.isdigit() or int(class_arg) not in visible_ids:
            conn.close()
            return jsonify({"ok": False, "error": "That class is not available to you."}), 403
        class_ids = [int(class_arg)]
        scope = next(c["name"] for c in visible if c["id"] == int(class_arg))
    term_arg = (request.args.get("term_id") or "").strip()
    if term_arg.isdigit():
        term = next((t for t in all_terms_for_school(conn) if t["id"] == int(term_arg)), None)   # only THIS school's terms
        if not term:
            conn.close()
            return jsonify({"ok": False, "error": "That term was not found."}), 404
    else:
        _ct = current_term(conn)
        term = next((t for t in all_terms_for_school(conn) if _ct and t["id"] == _ct["id"]), None)
    if class_ids:
        ph = ",".join("?" * len(class_ids))
        gender = student_gender_stats(conn, f"c.id IN ({ph})", tuple(class_ids))
        enrolment = enrolment_by_class(conn, school_id, class_ids=class_ids)
        attendance = school_attendance_trend(conn, school_id, class_ids=class_ids)
        top = top_performing_students(conn, school_id, term["id"], class_ids=class_ids) if term else []
        perf = all_classes_performance(conn, school_id, term["id"], class_ids=class_ids) if term else []
    else:
        gender, enrolment, attendance, top, perf = {"total": 0, "boys": 0, "girls": 0, "unspecified": 0}, [], [], [], []
    role_chart_specs = role_charts.teaching_specs(conn, school_id, term, class_ids, class_term_result_stats, compute_total)
    conn.close()
    from partials_bridge import render_dashboard_slots
    return jsonify({
        "ok": True,
        "term": {"id": term["id"], "label": f"{term['session_name']} - {term['name']}"} if term else None,
        "scope": scope,
        "charts": {
            "classLabels": [r["class_name"] for r in perf], "classAvg": [r["avg_score"] for r in perf], "classPass": [r["pass_rate"] for r in perf],
            "genderBoys": (gender or {}).get("boys", 0), "genderGirls": (gender or {}).get("girls", 0),
            "attendanceLabels": [r["label"] for r in attendance], "attendanceRate": [r["rate"] for r in attendance],
            "enrolmentLabels": [r["class_name"] for r in enrolment], "enrolmentCount": [r["total"] for r in enrolment],
            "enrolmentBoys": [r["boys"] for r in enrolment], "enrolmentGirls": [r["girls"] for r in enrolment],
        },
        "role_charts": role_chart_specs,
        **render_dashboard_slots(gender, top, scope),
    })


@app.route("/activities")
@login_required()
def view_all_activities():
    """Full, paginated, filterable Recent Activities feed. Admins/Sub-Admins see the whole
    school; every other role sees only the classes they already have access to via
    get_accessible_class_ids -- the same scoping the dashboard panel itself uses, so this page
    can never show someone a class they couldn't already see."""
    conn = get_db()
    school_id = current_school_id()
    type_filter = request.args.get("type") or None
    if type_filter not in (None, *ACTIVITY_TYPES):
        type_filter = None
    try:
        page = max(1, int(request.args.get("page", 1)))
    except (TypeError, ValueError):
        page = 1
    page_size = 25

    class_ids = None
    if session["role"] not in ("admin", "sub_admin"):
        accessible = get_accessible_class_ids(conn, session.get("role"), session.get("position"), session["user_id"])
        if accessible == "all":
            class_ids = [r["id"] for r in conn.execute("SELECT id FROM classes WHERE school_id=?", (school_id,)).fetchall()]
        else:
            class_ids = list(accessible or [])

    # Pull a generous pool (not literally "all time") so pagination has something to page
    # through without re-querying every one of the underlying audit tables per page.
    pool = recent_activities(conn, school_id, limit=500, class_ids=class_ids, type_filter=type_filter)
    conn.close()
    total = len(pool)
    start = (page - 1) * page_size
    page_items = pool[start:start + page_size]
    has_next = start + page_size < total
    return render_template(
        "activities_list.html", activities=page_items, type_filter=type_filter, types=ACTIVITY_TYPES,
        page=page, has_next=has_next, has_prev=page > 1, total=total,
    )


@app.route("/api/subscription-status")
@login_required("admin", "sub_admin")
def api_subscription_status():
    """Small non-sensitive subscription payload for the admin UI."""
    conn = get_db()
    school_id = current_school_id()
    school = get_school(conn, school_id)
    plan = subscription_plan_for_school(conn, school) if school else None
    usage = school_plan_usage(conn, school_id) if school else {"students": 0, "teachers": 0}
    state = subscription_state(school) if school else {"status": "unknown", "active": False, "label": "Unknown", "days_left": None}
    alerts = plan_usage_alerts(conn, school_id) if school else []
    limits = plan_limit_state(plan, usage) if plan else {}
    conn.close()
    return {"ok": True, "state": state, "plan": {"name": plan["name"], "code": plan["code"]} if plan else None, "usage": usage, "limits": limits, "alerts": alerts}


# ---------- admin: school profile ----------

@app.route("/admin/school", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_school():
    conn = get_db()
    school_id = current_school_id()
    if request.method == "POST":
        name = request.form.get("school_name", "").strip()
        registered_email = request.form.get("registered_email", "").strip() or None
        registered_phone = request.form.get("registered_phone", "").strip() or None
        school_address = request.form.get("school_address", "").strip()[:300] or None
        timezone = request.form.get("timezone", "Africa/Lagos").strip() or "Africa/Lagos"
        if timezone not in TIMEZONE_CHOICES:
            timezone = "Africa/Lagos"
        date_format = request.form.get("date_format", "dmy")
        if date_format not in ("dmy", "mdy", "ymd"):
            date_format = "dmy"
        web_font = request.form.get("web_font", "system")
        if web_font not in WEB_FONTS:
            web_font = "system"
        if not name:
            flash("School name cannot be empty.", "error")
        else:
            conn.execute(
                "UPDATE schools SET name=?, registered_email=?, registered_phone=?, school_address=?, school_tagline=?, timezone=?, date_format=?, "
                "web_font=? WHERE id=?",
                (name, registered_email, registered_phone, school_address, (request.form.get("school_tagline") or "").strip()[:120] or None, timezone, date_format, web_font, school_id),
            )
            conn.commit()
            flash("School profile updated.", "success")

        file = request.files.get("logo")
        if file and file.filename:
            ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
            if ext not in ALLOWED_LOGO_EXTENSIONS:
                flash("Logo must be a PNG, JPG, or GIF image.", "error")
            else:
                old = get_school(conn, school_id)
                try:
                    logo_png = fit_logo(file.read())     # V111: upright, trimmed, resized PNG so it renders the same on every screen and on paper
                except Exception:
                    logo_png = None
                if logo_png is None:
                    flash("That file could not be read as an image. Upload a PNG, JPG or GIF logo.", "error")
                else:
                    new_filename = f"school_logo_{school_id}.png"
                    store_error = _storage_put(NS_LOGOS, new_filename, logo_png, "image/png")
                    if store_error:
                        flash(store_error, "error")
                    else:
                        conn.execute("UPDATE schools SET logo_filename=? WHERE id=?", (new_filename, school_id))
                        conn.commit()
                        if old and old["logo_filename"] and old["logo_filename"] != new_filename:
                            _storage_delete(NS_LOGOS, old["logo_filename"])      # new file is safe first, then the old one goes
                        flash("Logo updated.", "success")

    settings = get_school(conn, school_id)
    conn.close()
    return render_template("admin_school.html", settings=settings, web_fonts=WEB_FONTS, pdf_fonts=PDF_FONT_CHOICES,
                            base_domain=BASE_DOMAIN, timezones=TIMEZONE_CHOICES, header_layouts=RESULT_HEADER_LAYOUTS)


@app.route("/admin/school/subdomain", methods=["POST"])
@login_required("admin", "sub_admin")
def set_school_subdomain():
    conn = get_db()
    school_id = current_school_id()
    raw = request.form.get("subdomain", "").strip().lower()
    if not raw:
        conn.execute("UPDATE schools SET subdomain=NULL WHERE id=?", (school_id,))
        conn.commit()
        conn.close()
        flash("Custom subdomain removed.", "success")
        return redirect(url_for("admin_school"))

    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{1,28}[a-z0-9])?", raw):
        conn.close()
        flash("Subdomain must be 3-30 characters: lowercase letters, digits and hyphens only, and can't start or end with a hyphen.", "error")
        return redirect(url_for("admin_school"))
    if raw in RESERVED_SUBDOMAINS:
        conn.close()
        flash(f"'{raw}' is reserved and can't be used as a subdomain.", "error")
        return redirect(url_for("admin_school"))

    taken = conn.execute("SELECT id FROM schools WHERE subdomain=? AND id!=?", (raw, school_id)).fetchone()
    if taken:
        conn.close()
        flash(f"'{raw}' is already taken by another school. Please choose a different subdomain.", "error")
        return redirect(url_for("admin_school"))

    conn.execute("UPDATE schools SET subdomain=? WHERE id=?", (raw, school_id))
    conn.commit()
    conn.close()
    flash(f"Subdomain set to '{raw}'.", "success")
    return redirect(url_for("admin_school"))


@app.route("/admin/school/remove_logo", methods=["POST"])
@login_required("admin", "sub_admin")
def remove_school_logo():
    conn = get_db()
    school_id = current_school_id()
    settings = get_school(conn, school_id)
    if settings and settings["logo_filename"]:
        conn.execute("UPDATE schools SET logo_filename=NULL WHERE id=?", (school_id,))
        conn.commit()
        _storage_delete(NS_LOGOS, settings["logo_filename"])
        flash("Logo removed.", "success")
    conn.close()
    return redirect(url_for("admin_school"))


@app.route("/admin/school/signup_code", methods=["POST"])
@login_required("admin", "sub_admin")
def set_staff_signup_code():
    code = request.form.get("staff_signup_code", "").strip()
    conn = get_db()
    conn.execute("UPDATE schools SET staff_signup_code=? WHERE id=?", (code or None, current_school_id()))
    conn.commit()
    conn.close()
    if code:
        flash(f"Staff registration is now enabled with the code: {code}", "success")
    else:
        flash("Staff registration has been turned off.", "success")
    return redirect(url_for("admin_school"))


@app.route("/admin/email", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_email():
    conn = get_db()
    school_id = current_school_id()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "save":
            conn.execute(
                "UPDATE schools SET smtp_host=?, smtp_port=?, smtp_username=?, smtp_password=?, "
                "smtp_use_tls=?, smtp_from_email=?, smtp_from_name=? WHERE id=?",
                (
                    request.form.get("smtp_host", "").strip() or None,
                    int(request.form["smtp_port"]) if request.form.get("smtp_port") else None,
                    request.form.get("smtp_username", "").strip() or None,
                    request.form.get("smtp_password", "").strip() or None,
                    1 if request.form.get("smtp_use_tls") else 0,
                    request.form.get("smtp_from_email", "").strip() or None,
                    request.form.get("smtp_from_name", "").strip() or None,
                    school_id,
                ),
            )
            conn.commit()
            flash("Email settings saved.", "success")
        elif action == "test":
            test_to = request.form.get("test_email", "").strip()
            school = get_school(conn, school_id)
            if test_to:
                ok, msg = send_email(school, test_to, "Test email from your School Result System",
                                      "If you're reading this, your email settings are working correctly.")
                flash(msg, "success" if ok else "error")
    settings = get_school(conn, school_id)
    conn.close()
    return render_template("admin_email.html", settings=settings)


# ---------- settings hub ----------

@app.route("/admin/school/result-preview")
@login_required("admin", "sub_admin")
def result_design_preview():
    return redirect(url_for("result_display_settings") + "#preview")


@app.route("/settings")
@login_required()
def settings_hub():
    conn = get_db()
    me = conn.execute("SELECT username, email, phone FROM users WHERE id=?", (session["user_id"],)).fetchone()
    conn.close()
    return render_template("settings_hub.html", me=me)


@app.route("/account/username", methods=["POST"])
@login_required()
def update_my_username():
    new_username = request.form.get("new_username", "").strip()
    current_password = request.form.get("current_password", "")

    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (session["user_id"],)).fetchone()

    if not check_password_hash(user["password_hash"], current_password):
        conn.close()
        flash("Your current password is incorrect.", "error")
        return redirect(url_for("settings_hub"))
    if len(new_username) < 3:
        conn.close()
        flash("Username must be at least 3 characters.", "error")
        return redirect(url_for("settings_hub"))
    if " " in new_username:
        conn.close()
        flash("Username can't contain spaces.", "error")
        return redirect(url_for("settings_hub"))
    if new_username == user["username"]:
        conn.close()
        flash("That's already your username.", "error")
        return redirect(url_for("settings_hub"))
    if conn.execute("SELECT 1 FROM users WHERE username=? AND id!=?", (new_username, session["user_id"])).fetchone():
        conn.close()
        flash("That username is already taken — please choose another.", "error")
        return redirect(url_for("settings_hub"))

    old_username = user["username"]
    conn.execute("UPDATE users SET username=? WHERE id=?", (new_username, session["user_id"]))
    log_audit(conn, "user", user["name"], "username_changed",
              details=f"'{old_username}' -> '{new_username}'", school_id=user["school_id"] if "school_id" in user.keys() else None)
    conn.commit()
    conn.close()
    flash("Username updated. Use your new username next time you log in.", "success")
    return redirect(url_for("settings_hub"))


@app.route("/account/contact", methods=["POST"])
@login_required()
def update_my_contact():
    conn = get_db()
    email = request.form.get("email", "").strip() or None
    phone = request.form.get("phone", "").strip() or None
    if email and conn.execute("SELECT 1 FROM users WHERE LOWER(email)=LOWER(?) AND id!=?", (email, session["user_id"])).fetchone():
        conn.close()
        flash("That email is already in use by another account.", "error")
        return redirect(url_for("settings_hub"))
    if phone and conn.execute("SELECT 1 FROM users WHERE phone=? AND id!=?", (phone, session["user_id"])).fetchone():
        conn.close()
        flash("That phone number is already in use by another account.", "error")
        return redirect(url_for("settings_hub"))
    conn.execute("UPDATE users SET email=?, phone=? WHERE id=?", (email, phone, session["user_id"]))
    conn.commit()
    conn.close()
    flash("Contact info updated.", "success")
    return redirect(url_for("settings_hub"))


# ---------- staff profile, photo & digital signature ----------

@app.route("/my-profile")
@login_required()
def my_profile():
    return redirect(url_for("staff_profile", user_id=session["user_id"]))


@app.route("/staff/<int:user_id>")
@login_required()
def staff_profile(user_id):
    conn = get_db()
    school_id = current_school_id()
    staff = conn.execute("SELECT * FROM users WHERE id=? AND school_id=? AND tenant_id=?", (user_id, school_id, current_tenant_id())).fetchone()
    if not staff:
        conn.close()
        flash("Staff member not found.", "error")
        return redirect(url_for("dashboard"))
    is_self = user_id == session["user_id"]
    can_manage = session["role"] in ("admin", "sub_admin")
    if not is_self and not can_manage:
        conn.close()
        flash("You don't have access to that profile.", "error")
        return redirect(url_for("dashboard"))

    subjects_taught = conn.execute(
        "SELECT DISTINCT s.name FROM class_subjects cs JOIN subjects s ON s.id=cs.subject_id "
        "WHERE cs.teacher_id=? ORDER BY s.name", (user_id,)
    ).fetchall()
    classes_taught = conn.execute(
        "SELECT DISTINCT c.name FROM class_subjects cs JOIN classes c ON c.id=cs.class_id "
        "WHERE cs.teacher_id=? ORDER BY c.name", (user_id,)
    ).fetchall()
    form_classes = conn.execute(
        "SELECT name FROM classes WHERE form_teacher_id=? AND school_id=? ORDER BY name", (user_id, school_id)
    ).fetchall()
    recent_attendance = conn.execute(
        "SELECT * FROM staff_attendance WHERE user_id=? AND school_id=? ORDER BY date DESC, id DESC LIMIT 20", (user_id, school_id)
    ).fetchall()
    documents = conn.execute("SELECT * FROM staff_documents WHERE user_id=? AND school_id=? AND tenant_id=? ORDER BY uploaded_at DESC", (user_id, school_id, current_tenant_id())).fetchall() if _compat_table_exists(conn, "staff_documents") else []
    conn.close()
    return render_template(
        "staff_profile.html", staff=staff, is_self=is_self, can_manage=can_manage,
        subjects_taught=subjects_taught, classes_taught=classes_taught, form_classes=form_classes,
        recent_attendance=recent_attendance, documents=documents, position_labels=POSITION_LABELS,
    )


@app.route("/staff/<int:user_id>/photo")
@login_required()
def staff_photo(user_id):
    conn = get_db()
    staff = conn.execute("SELECT photo_filename, school_id FROM users WHERE id=?", (user_id,)).fetchone()
    conn.close()
    if not staff or staff["school_id"] != current_school_id() or not staff["photo_filename"]:
        return "", 404
    return fs_http.serve(STORAGE, NS_STAFF_PHOTOS, staff["photo_filename"])


@app.route("/staff/<int:user_id>/signature")
def staff_signature(user_id):
    # Used as an <img src> straight from result pages (viewed by staff AND
    # by logged-in students/parents), so this accepts either session kind —
    # same rule school_logo() already uses — rather than @login_required(),
    # which only recognises staff sessions.
    if "school_id" not in session:
        return "", 404
    conn = get_db()
    staff = conn.execute("SELECT signature_filename, school_id FROM users WHERE id=?", (user_id,)).fetchone()
    conn.close()
    if not staff or staff["school_id"] != session["school_id"] or not staff["signature_filename"]:
        return "", 404
    return fs_http.serve(STORAGE, NS_SIGNATURES, staff["signature_filename"])


@app.route("/account/photo/upload", methods=["POST"])
@login_required()
def upload_my_photo():
    conn = get_db()
    user_id = session["user_id"]
    file = request.files.get("photo")
    if not file or not file.filename:
        conn.close()
        flash("Please choose an image file to upload.", "error")
        return redirect(url_for("staff_profile", user_id=user_id))
    size_error = _reject_oversize(file, "passport") or _verify_image(file, 500 * 1024, "Passport photograph")
    if size_error:
        conn.close(); flash(size_error, "error"); return redirect(url_for("staff_profile", user_id=user_id))
    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in ALLOWED_LOGO_EXTENSIONS:
        conn.close()
        flash("Photo must be a PNG, JPG, or GIF image.", "error")
        return redirect(url_for("staff_profile", user_id=user_id))
    old = conn.execute("SELECT photo_filename FROM users WHERE id=?", (user_id,)).fetchone()
    new_filename = f"staff_{user_id}.jpg"
    try:
        file.stream.seek(0)
        photo_bytes = fit_passport(file.read())      # V107: one 4:5 passport frame for everyone
    except Exception:
        conn.close(); flash("That file could not be read as an image.", "error"); return redirect(url_for("staff_profile", user_id=user_id))
    store_error = _storage_put(NS_STAFF_PHOTOS, new_filename, photo_bytes, "image/jpeg")
    if store_error:
        conn.close(); flash(store_error, "error"); return redirect(url_for("staff_profile", user_id=user_id))
    conn.execute("UPDATE users SET photo_filename=? WHERE id=?", (new_filename, user_id))
    conn.commit()
    conn.close()
    if old and old["photo_filename"] and old["photo_filename"] != new_filename:
        _storage_delete(NS_STAFF_PHOTOS, old["photo_filename"])
    flash("Photo updated.", "success")
    return redirect(url_for("staff_profile", user_id=user_id))


@app.route("/account/signature/upload", methods=["POST"])
@login_required()
def upload_my_signature():
    conn = get_db()
    user_id = session["user_id"]
    file = request.files.get("signature")
    if not file or not file.filename:
        conn.close()
        flash("Please choose an image file to upload.", "error")
        return redirect(url_for("staff_profile", user_id=user_id))
    size_error = _reject_oversize(file, "signature") or _verify_image(file, 500 * 1024, "Signature")
    if size_error:
        conn.close(); flash(size_error, "error"); return redirect(url_for("staff_profile", user_id=user_id))
    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in ALLOWED_LOGO_EXTENSIONS:
        conn.close()
        flash("Signature must be a PNG, JPG, or GIF image (ideally a transparent PNG).", "error")
        return redirect(url_for("staff_profile", user_id=user_id))
    old = conn.execute("SELECT signature_filename FROM users WHERE id=?", (user_id,)).fetchone()
    new_filename = f"sig_{user_id}.{ext}"
    file.stream.seek(0)
    store_error = _storage_put(NS_SIGNATURES, new_filename, file.read(), fs_valid.content_type_for_extension(ext))
    if store_error:
        conn.close(); flash(store_error, "error"); return redirect(url_for("staff_profile", user_id=user_id))
    # Uploading a fresh signature doesn't silently turn it on — the person
    # may want to review it first, so `use_digital_signature` is left as-is
    # and toggled explicitly below.
    conn.execute("UPDATE users SET signature_filename=? WHERE id=?", (new_filename, user_id))
    conn.commit()
    conn.close()
    if old and old["signature_filename"] and old["signature_filename"] != new_filename:
        _storage_delete(NS_SIGNATURES, old["signature_filename"])
    flash("Signature uploaded. Turn it on below to have it stamped on results automatically.", "success")
    return redirect(url_for("staff_profile", user_id=user_id))


@app.route("/account/signature/toggle", methods=["POST"])
@login_required()
def toggle_my_signature():
    conn = get_db()
    user_id = session["user_id"]
    use_it = 1 if request.form.get("use_digital_signature") else 0
    row = conn.execute("SELECT signature_filename FROM users WHERE id=?", (user_id,)).fetchone()
    if use_it and (not row or not row["signature_filename"]):
        conn.close()
        flash("Upload a signature image before turning this on.", "error")
        return redirect(url_for("staff_profile", user_id=user_id))
    conn.execute("UPDATE users SET use_digital_signature=? WHERE id=?", (use_it, user_id))
    conn.commit()
    conn.close()
    flash("Digital signature " + ("enabled." if use_it else "disabled — results will show a blank line for a manual signature."), "success")
    return redirect(url_for("staff_profile", user_id=user_id))


@app.route("/account/signature/remove", methods=["POST"])
@login_required()
def remove_my_signature():
    conn = get_db()
    user_id = session["user_id"]
    row = conn.execute("SELECT signature_filename FROM users WHERE id=?", (user_id,)).fetchone()
    if row and row["signature_filename"]:
        conn.execute("UPDATE users SET signature_filename=NULL, use_digital_signature=0 WHERE id=?", (user_id,))
        conn.commit()
        _storage_delete(NS_SIGNATURES, row["signature_filename"])
        flash("Signature removed.", "success")
    conn.close()
    return redirect(url_for("staff_profile", user_id=user_id))


@app.route("/account/staff-document/upload", methods=["POST"])
@login_required()
def upload_staff_document():
    uid=session["user_id"]; conn=get_db(); staff=conn.execute("SELECT id FROM users WHERE id=? AND school_id=? AND tenant_id=?",(uid,current_school_id(),current_tenant_id())).fetchone()
    file=request.files.get("document")
    if not staff or not file or not file.filename:
        conn.close(); flash("Please choose a staff document to upload.","error"); return redirect(url_for("staff_profile",user_id=uid))
    size=_file_size_bytes(file)
    if size>UPLOAD_LIMITS["staff_document"]:
        conn.close(); flash("Staff document must not exceed 1 MB.","error"); return redirect(url_for("staff_profile",user_id=uid))
    ext=file.filename.rsplit(".",1)[-1].lower() if "." in file.filename else ""
    if ext not in STAFF_DOCUMENT_EXTENSIONS:
        conn.close(); flash("Staff document must be PDF, Word or an image file (JPG, PNG).","error"); return redirect(url_for("staff_profile",user_id=uid))
    file.stream.seek(0); data=file.read()
    if not fs_valid.signature_matches(ext,data):
        conn.close(); flash("The file's content does not match its type. Upload a genuine PDF, Word or image file.","error"); return redirect(url_for("staff_profile",user_id=uid))
    stored=f"{secrets.token_hex(12)}.{ext}"; key=f"{current_school_id()}/{uid}/{stored}"; ctype=fs_valid.content_type_for_extension(ext)
    store_error=_storage_put(NS_STAFF_DOCUMENTS,key,data,ctype)
    if store_error:
        conn.close(); flash(store_error,"error"); return redirect(url_for("staff_profile",user_id=uid))
    try:
        conn.execute("INSERT INTO staff_documents(school_id,tenant_id,user_id,original_filename,stored_filename,mime_type,size_bytes) VALUES(?,?,?,?,?,?,?)",(current_school_id(),current_tenant_id(),uid,secure_filename(file.filename),stored,ctype,len(data)))
        conn.commit()
    except Exception:
        conn.rollback(); conn.close(); _storage_delete(NS_STAFF_DOCUMENTS,key); raise
    conn.close(); flash("Staff document uploaded successfully.","success"); return redirect(url_for("staff_profile",user_id=uid))

@app.route("/staff-document/<int:document_id>")
@login_required()
def staff_document(document_id):
    conn=get_db(); doc=conn.execute("SELECT * FROM staff_documents WHERE id=? AND school_id=? AND tenant_id=?",(document_id,current_school_id(),current_tenant_id())).fetchone()
    if not doc:
        conn.close(); return "",404
    allowed=doc["user_id"]==session.get("user_id") or session.get("role") in ("admin","sub_admin")
    if not allowed:
        conn.close(); return "",403
    key=f"{doc['school_id']}/{doc['user_id']}/{doc['stored_filename']}"
    conn.close()
    return fs_http.serve(STORAGE,NS_STAFF_DOCUMENTS,key,download_name=doc["original_filename"],as_attachment=request.args.get("download")=="1")

@app.route("/staff-document/<int:document_id>/delete",methods=["POST"])
@login_required()
def delete_staff_document(document_id):
    conn=get_db(); doc=conn.execute("SELECT * FROM staff_documents WHERE id=? AND school_id=? AND tenant_id=?",(document_id,current_school_id(),current_tenant_id())).fetchone()
    if not doc:
        conn.close(); flash("Document not found.","error"); return redirect(url_for("staff_profile",user_id=session.get("user_id")))
    if doc["user_id"]!=session.get("user_id") and session.get("role") not in ("admin","sub_admin"):
        conn.close(); flash("You are not authorized to remove that document.","error"); return redirect(url_for("staff_profile",user_id=session.get("user_id")))
    key=f"{doc['school_id']}/{doc['user_id']}/{doc['stored_filename']}"
    conn.execute("DELETE FROM staff_documents WHERE id=?",(document_id,)); conn.commit(); conn.close(); _storage_delete(NS_STAFF_DOCUMENTS,key); flash("Staff document removed.","success"); return redirect(url_for("staff_profile",user_id=session.get("user_id")))

# ---------- notifications (staff) ----------

@app.route("/notifications")
@login_required()
def notifications_inbox():
    conn = get_db()
    _prev = conn.execute("SELECT last_notification_seen_id FROM users WHERE id=?", (session["user_id"],)).fetchone()
    seen_before = (_prev["last_notification_seen_id"] if _prev else 0) or 0
    notifications = get_visible_notifications(conn, session.get("role"), session.get("school_id"), user_id=session.get("user_id"))
    if notifications:
        conn.execute("UPDATE users SET last_notification_seen_id=? WHERE id=?", (notifications[0]["id"], session["user_id"]))
        conn.commit()
    conn.close()
    return render_template("notifications_inbox.html", notifications=notifications, seen_before=seen_before)


@app.route("/notifications/compose", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def notifications_compose():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        message = request.form.get("message", "").strip()
        target_role = request.form.get("target_role", "all")
        if target_role not in ("all", "teacher", "student", "parent"):
            target_role = "all"
        if not title or not message:
            flash("Please fill in both a title and a message.", "error")
        else:
            conn = get_db()
            conn.execute(
                "INSERT INTO notifications (sender_label, school_id, target_role, title, message) VALUES (?,?,?,?,?)",
                (f"Admin: {session['name']}", current_school_id(), target_role, title, message),
            )
            conn.commit()
            conn.close()
            flash("Notification sent.", "success")
            return redirect(url_for("notifications_inbox"))
    return render_template("notifications_compose.html")


@app.route("/settings/delete_account", methods=["POST"])
@login_required("admin")
def delete_account():
    password = request.form.get("password", "")
    confirm_text = request.form.get("confirm_text", "").strip().upper()
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (session["user_id"],)).fetchone()

    if not check_password_hash(user["password_hash"], password):
        conn.close()
        flash("Your password was incorrect. Account not deleted.", "error")
        return redirect(url_for("settings_hub"))
    if confirm_text != "DELETE":
        conn.close()
        flash("You must type DELETE exactly to confirm. Account not deleted.", "error")
        return redirect(url_for("settings_hub"))

    school_id = current_school_id()
    class_ids = [r["id"] for r in conn.execute("SELECT id FROM classes WHERE school_id=?", (school_id,)).fetchall()]
    if class_ids:
        placeholders = ",".join("?" * len(class_ids))
        student_ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM students WHERE class_id IN ({placeholders})", class_ids
        ).fetchall()]
        if student_ids:
            sp = ",".join("?" * len(student_ids))
            conn.execute(f"DELETE FROM student_skill_ratings WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM student_term_info WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM score_history WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM scores WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM enrollments WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM students WHERE id IN ({sp})", student_ids)
        conn.execute(f"DELETE FROM class_subjects WHERE class_id IN ({placeholders})", class_ids)
        conn.execute(f"DELETE FROM classes WHERE id IN ({placeholders})", class_ids)
    conn.execute("DELETE FROM subjects WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM skill_traits WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM grade_scale WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM grading_config WHERE school_id=?", (school_id,))
    term_ids = [r["id"] for r in conn.execute(
        "SELECT terms.id FROM terms JOIN sessions ON sessions.id=terms.session_id WHERE sessions.school_id=?",
        (school_id,),
    ).fetchall()]
    if term_ids:
        tp = ",".join("?" * len(term_ids))
        conn.execute(f"DELETE FROM terms WHERE id IN ({tp})", term_ids)
    conn.execute("DELETE FROM sessions WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM users WHERE school_id=?", (school_id,))
    school = get_school(conn, school_id)
    school_name = school["name"] if school else "Unknown"
    if school and school["logo_filename"]:
        _storage_delete(NS_LOGOS, school["logo_filename"])
    conn.execute("DELETE FROM schools WHERE id=?", (school_id,))
    log_audit(conn, "admin", user["name"], "self_delete_account",
              details=f"School admin permanently deleted their own school '{school_name}'", school_id=None)
    conn.commit()
    conn.close()
    session.clear()
    flash("Your school's account and all its data have been permanently deleted.", "success")
    return redirect(url_for("login"))


def school_readiness_checks(conn, school_id):
    """Return the authoritative pre-live readiness checks for one tenant."""
    school = get_school(conn, school_id)
    if not school:
        return [], False
    def count(sql, params=(school_id,)):
        # Setup must remain readable even when an older/partially migrated
        # production database is missing an optional readiness table.  Treat
        # that check as incomplete instead of allowing the whole setup page to
        # crash with a generic 500 error.
        try:
            row = conn.execute(sql, params).fetchone()
            return int(row["n"] or 0) if row else 0
        except Exception:
            return 0
    classes = count("SELECT COUNT(*) AS n FROM classes WHERE school_id=?")
    subjects = count("SELECT COUNT(*) AS n FROM subjects WHERE school_id=?")
    teachers = count("SELECT COUNT(*) AS n FROM users WHERE school_id=? AND role='teacher' AND COALESCE(is_active,1)=1")
    students = count("SELECT COUNT(*) AS n FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=?")
    sessions = count("SELECT COUNT(*) AS n FROM sessions WHERE school_id=?")
    terms = count("SELECT COUNT(*) AS n FROM terms t JOIN sessions s ON s.id=t.session_id WHERE s.school_id=?")
    class_subjects = count("SELECT COUNT(*) AS n FROM class_subjects cs JOIN classes c ON c.id=cs.class_id WHERE c.school_id=?")
    active_roles = count("SELECT COUNT(*) AS n FROM role_assignments WHERE school_id=? AND status='active'") if table_exists(conn, "role_assignments") else 0
    active_admins = count("SELECT COUNT(*) AS n FROM users WHERE school_id=? AND role='admin' AND COALESCE(is_active,1)=1")
    grade_bands = count("SELECT COUNT(*) AS n FROM grade_scale WHERE school_id=?")
    checks = [
        ("profile", bool((school["name"] or "").strip())),
        ("identity", bool((school["school_code"] or "").strip()) and bool((school["tenant_id"] or "").strip())),
        ("activation", (school["activation_status"] if "activation_status" in school.keys() else "active") == "active" and not bool(school["is_archived"] if "is_archived" in school.keys() else 0)),
        ("sessions", sessions > 0),
        ("terms", terms > 0),
        ("classes", classes > 0),
        ("subjects", subjects > 0),
        ("class_subjects", class_subjects > 0),
        ("teachers", teachers > 0),
        ("roles", active_roles > 0),
        ("students", students > 0),
        ("admin", active_admins > 0),
        ("grading", grade_bands > 0),
    ]
    return checks, all(done for _, done in checks)


@app.route("/staff/onboarding", methods=["GET","POST"])
@login_required("teacher")
def staff_onboarding():
    conn=get_db(); uid=session["user_id"]; user=conn.execute("SELECT * FROM users WHERE id=? AND school_id=? AND tenant_id=?",(uid,current_school_id(),current_tenant_id())).fetchone()
    if not user: conn.close(); session.clear(); return redirect(url_for("login"))
    if request.method=="POST":
        first=request.form.get("first_name","").strip(); last=request.form.get("surname","").strip(); other=request.form.get("other_names","").strip()
        _dob, _gen, _ierrs = identity_errors(request.form, min_age=14)
        if not first or not last: flash("First name and surname are required.","error")
        elif _ierrs:
            for _e in _ierrs: flash(_e,"error")
        else:
            vals={"name":" ".join(x for x in (first,last,other) if x),"first_name":first,"surname":last,"other_names":other or None,"email":request.form.get("email","").strip() or None,"phone":request.form.get("phone","").strip() or None,"first_login_required":0,"first_login_completed_at":datetime.datetime.utcnow().isoformat(timespec="seconds")}
            for col in ("address","qualifications"):
                if col in user.keys(): vals[col]=request.form.get(col,"").strip() or None
            vals["date_of_birth"]=_dob; vals["gender"]=_gen
            conn.execute(f"UPDATE users SET {', '.join(k+'=?' for k in vals)} WHERE id=?",list(vals.values())+[uid]); conn.commit(); conn.close(); flash("Staff profile saved.","success"); return redirect(url_for("dashboard"))
    conn.close(); return render_template("staff_onboarding.html",user=user)


@app.route("/admin/first-login", methods=["GET", "POST"])
@login_required("admin")
def admin_first_login():
    """First-login orientation for newly provisioned School Admins.

    This is deliberately a short gate before the existing non-destructive
    setup wizard. Existing schools are not forced through it.
    """
    conn = get_db()
    school_id = current_school_id()
    school = get_school(conn, school_id)
    user = conn.execute("SELECT * FROM users WHERE id=?", (session.get("user_id"),)).fetchone()
    if not school or not user:
        conn.close()
        session.clear()
        return redirect(url_for("login"))
    if not user["first_login_required"]:
        conn.close()
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        now = datetime.datetime.utcnow().isoformat(timespec="seconds")
        conn.execute("UPDATE users SET first_login_required=0, first_login_completed_at=? WHERE id=?", (now, user["id"]))
        conn.execute("UPDATE schools SET onboarding_started_at=COALESCE(onboarding_started_at, ?) WHERE id=?", (now, school_id))
        log_audit(conn, "admin", user["name"], "first_login_onboarding_started",
                  details=f"First-login onboarding started for '{school['name']}'", school_id=school_id)
        conn.commit(); conn.close()
        return redirect(url_for("admin_setup_wizard"))
    conn.close()
    return render_template("admin_first_login.html", school=school, user=user)


@app.route("/admin/setup-wizard", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_setup_wizard():
    """Authoritative school setup checklist and explicit live-readiness gate."""
    conn = get_db()
    school_id = current_school_id()
    school = get_school(conn, school_id)
    if not school:
        conn.close()
        flash("Your school could not be found.", "error")
        return redirect(url_for("login"))

    if request.method == "GET" and auto_activate_school(conn, school_id):
        school = get_school(conn, school_id)       # setup is at 100%: the school was just activated automatically
        flash("Setup is 100% complete — your school is now LIVE / ACTIVE.", "success")
    checks, ready = school_readiness_checks(conn, school_id)
    labels = {
        "profile":"School profile", "identity":"School/Tenant identity", "activation":"School activation",
        "sessions":"Academic session", "terms":"Academic term", "classes":"Classes and arms",
        "subjects":"Subjects", "class_subjects":"Class-subject assignments", "teachers":"Active teachers",
        "roles":"Roles and scopes", "students":"Students", "admin":"Active school administrator",
        "grading":"Grading configuration",
    }
    descriptions = {
        "profile":"School identity and contact details are configured.",
        "identity":"Permanent School ID and Tenant ID are present.",
        "activation":"The school is active and not archived.",
        "sessions":"At least one academic session exists.", "terms":"At least one academic term exists.",
        "classes":"At least one class/arm exists.", "subjects":"At least one subject exists.",
        "class_subjects":"At least one subject is assigned to a class.",
        "teachers":"At least one active teacher account exists.",
        "roles":"At least one active role assignment exists.",
        "students":"At least one student is enrolled.",
        "admin":"At least one active school administrator exists.",
        "grading":"At least one grading band exists.",
    }
    urls = {
        "profile":url_for("admin_school"), "identity":url_for("admin_school"), "activation":url_for("admin_school"),
        "sessions":url_for("admin_terms"), "terms":url_for("admin_terms"), "classes":url_for("admin_classes"),
        "subjects":url_for("admin_subjects"), "class_subjects":url_for("admin_class_subjects"),
        "teachers":url_for("admin_teachers"), "roles":url_for("admin_roles"), "students":url_for("admin_students"),
        "admin":url_for("admin_subadmins"), "grading":url_for("admin_grading"),
    }
    if request.method == "POST":
        if session.get("role") != "admin":
            conn.close(); flash("Only the School Admin can mark a school ready for live data.", "error")
            return redirect(url_for("admin_setup_wizard"))
        if not ready:
            conn.close(); flash("Complete every required readiness check before marking the school READY FOR LIVE DATA.", "error")
            return redirect(url_for("admin_setup_wizard"))
        now = datetime.datetime.utcnow().isoformat(timespec="seconds")
        conn.execute("UPDATE schools SET readiness_status='ready', ready_at=?, ready_by=?, readiness_version=1 WHERE id=?",
                     (now, session.get("user_id"), school_id))
        log_audit(conn, "admin", session.get("user_name") or "School Admin", "school_marked_ready",
                  details="School passed the required pre-live readiness checks.", school_id=school_id)
        conn.commit(); conn.close()
        flash("School marked READY FOR LIVE DATA. Future result publication now requires this readiness state.", "success")
        return redirect(url_for("admin_setup_wizard"))

    items=[]
    for key, done in checks:
        items.append({"key":key,"label":labels[key],"description":descriptions[key],"done":done,"url":urls[key]})
    completed=sum(1 for x in items if x["done"]); total=len(items); percent=round(completed*100/total) if total else 0
    status = (school["readiness_status"] if "readiness_status" in school.keys() else None) or "pending"
    # The wizard template displays these counters.  Supplying them explicitly
    # avoids undefined template state and keeps the page useful on older data.
    def count(sql, params=(school_id,)):
        row = conn.execute(sql, params).fetchone()
        return row["n"] if row else 0

    stats = {
        "classes": count("SELECT COUNT(*) AS n FROM classes WHERE school_id=?"),
        "subjects": count("SELECT COUNT(*) AS n FROM subjects WHERE school_id=?"),
        "teachers": count("SELECT COUNT(*) AS n FROM users WHERE school_id=? AND role='teacher' AND COALESCE(is_active,1)=1"),
        "students": count("SELECT COUNT(*) AS n FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=?"),
    }
    conn.close()
    return render_template("admin_setup_wizard.html", school=school, checks=items, completed=completed, total=total,
                           percent=percent, ready=ready, readiness_status=status, stats=stats)


# ---------- admin: setup ----------

@app.route("/admin/classes", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_classes():
    conn = get_db()
    school_id = current_school_id()
    if request.method == "POST" and not require_scoped_permission("create"):
        flash("You do not have permission to create classes in your assigned scope.", "error")
        return redirect(url_for("admin_classes"))
    if request.method == "GET" and not require_scoped_permission("view"):
        flash("You do not have permission to view classes in your assigned scope.", "error")
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        name = request.form["name"].strip()
        category = request.form.get("category", "").strip() or None
        if category and category not in CLASS_CATEGORIES:
            category = None
        arms = parse_arms(request.form.get("arms", ""))
        if name and arms:
            # "JSS 1" + arms "A, B, C" -> three classes: "JSS 1 A", "JSS 1 B", "JSS 1 C"
            added, existed = [], []
            for arm in arms:
                full = f"{name} {arm}"
                try:
                    conn.execute("INSERT INTO classes (school_id, name, category, level, arm) VALUES (?,?,?,?,?)",
                                 (school_id, full, category, name, arm))
                    added.append(full)
                except Exception:
                    existed.append(full)
            conn.commit()
            if added:
                flash("Added: " + ", ".join(added) + ".", "success")
            if existed:
                flash("Already existed: " + ", ".join(existed) + ".", "error")
        elif name:
            try:
                conn.execute("INSERT INTO classes (school_id, name, category) VALUES (?,?,?)", (school_id, name, category))
                conn.commit()
                flash(f"Class '{name}' added.", "success")
            except sqlite3.IntegrityError:
                conn.rollback()
                flash("That class already exists.", "error")
    classes = conn.execute(
        "SELECT c.*, u.name as teacher_name, "
        "(SELECT COUNT(*) FROM students s WHERE s.class_id=c.id AND s.is_active=1) AS student_count, "
        "(SELECT COUNT(*) FROM class_subjects cs WHERE cs.class_id=c.id) AS subject_count "
        "FROM classes c LEFT JOIN users u ON u.id=c.form_teacher_id "
        "WHERE c.school_id=? ORDER BY c.name", (school_id,)
    ).fetchall()
    teachers = conn.execute("SELECT * FROM users WHERE role='teacher' AND school_id=? ORDER BY name", (school_id,)).fetchall()
    conn.close()
    return render_template("admin_classes.html", classes=classes, teachers=teachers, categories=CLASS_CATEGORIES)


@app.route("/admin/classes/<int:class_id>/set_category", methods=["POST"])
@login_required("admin", "sub_admin")
def set_class_category(class_id):
    if not require_scoped_permission("edit", class_id=class_id):
        flash("You do not have permission to edit this class.", "error")
        return redirect(url_for("admin_classes"))
    conn = get_db()
    class_row = class_in_school(conn, class_id)
    if not class_row:
        conn.close()
        flash("That class doesn't exist.", "error")
        return redirect(url_for("admin_classes"))
    category = request.form.get("category", "").strip() or None
    if category and category not in CLASS_CATEGORIES:
        conn.close()
        flash("Not a recognized category.", "error")
        return redirect(url_for("admin_classes"))
    conn.execute("UPDATE classes SET category=? WHERE id=?", (category, class_id))
    conn.commit()
    conn.close()
    flash(f"Category for '{class_row['name']}' updated.", "success")
    return redirect(url_for("admin_classes"))


@app.route("/admin/classes/<int:class_id>/set_form_teacher", methods=["POST"])
@login_required("admin", "sub_admin")
def set_form_teacher(class_id):
    if not require_scoped_permission("edit", class_id=class_id):
        flash("You do not have permission to edit this class.", "error")
        return redirect(url_for("admin_classes"))
    conn = get_db()
    if not class_in_school(conn, class_id):
        conn.close()
        flash("Class not found.", "error")
        return redirect(url_for("admin_classes"))
    teacher_id = request.form.get("teacher_id") or None
    if teacher_id and not teacher_in_school(conn, teacher_id):
        conn.close()
        flash("That teacher was not found.", "error")
        return redirect(url_for("admin_classes"))
    conn.execute("UPDATE classes SET form_teacher_id=? WHERE id=?", (teacher_id, class_id))
    conn.commit()
    teacher_name = conn.execute("SELECT name FROM users WHERE id=?", (teacher_id,)).fetchone()["name"] if teacher_id else None
    class_name = conn.execute("SELECT name FROM classes WHERE id=?", (class_id,)).fetchone()["name"]
    log_audit(conn, session["role"], session.get("name"), "form_teacher_assigned",
              f"{class_name}: form teacher set to {teacher_name or '(none)'}", school_id=current_school_id(), class_id=class_id)
    conn.close()
    flash("Form teacher updated.", "success")
    return redirect(url_for("admin_classes"))


@app.route("/admin/classes/<int:class_id>/delete", methods=["POST"])
@login_required("admin", "sub_admin")
def delete_class(class_id):
    if not require_scoped_permission("delete", class_id=class_id):
        flash("You do not have permission to delete this class.", "error")
        return redirect(url_for("admin_classes"))
    conn = get_db()
    if not class_in_school(conn, class_id):
        conn.close()
        flash("Class not found.", "error")
        return redirect(url_for("admin_classes"))
    student_count = conn.execute(
        "SELECT COUNT(*) c FROM students WHERE class_id=?", (class_id,)
    ).fetchone()["c"]
    if student_count > 0:
        conn.close()
        flash(f"Can't delete this class — it still has {student_count} student(s) in it. Remove or reassign them first.", "error")
        return redirect(url_for("admin_classes"))
    conn.execute("DELETE FROM class_subjects WHERE class_id=?", (class_id,))
    conn.execute("DELETE FROM classes WHERE id=?", (class_id,))
    conn.commit()
    conn.close()
    flash("Class deleted.", "success")
    return redirect(url_for("admin_classes"))


@app.route("/admin/subjects", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_subjects():
    conn = get_db()
    school_id = current_school_id()
    if request.method == "POST" and not require_scoped_permission("create"):
        conn.close()
        flash("You do not have permission to create subjects in your assigned scope.", "error")
        return redirect(url_for("admin_subjects"))
    if request.method == "GET" and not require_scoped_permission("view"):
        conn.close()
        flash("You do not have permission to view subjects in your assigned scope.", "error")
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        name = request.form["name"].strip()
        if name:
            try:
                conn.execute("INSERT INTO subjects (school_id, name) VALUES (?,?)", (school_id, name))
                conn.commit()
                flash(f"Subject '{name}' added.", "success")
            except sqlite3.IntegrityError:
                conn.rollback()
                flash("That subject already exists.", "error")
    subjects = conn.execute(
        "SELECT sub.*, (SELECT COUNT(DISTINCT cs.teacher_id) FROM class_subjects cs WHERE cs.subject_id=sub.id AND cs.teacher_id IS NOT NULL) AS teacher_count, "
        "(SELECT COUNT(*) FROM class_subjects cs WHERE cs.subject_id=sub.id) AS class_count FROM subjects sub WHERE sub.school_id=? ORDER BY sub.name", (school_id,)).fetchall()
    conn.close()
    return render_template("admin_subjects.html", subjects=subjects)


@app.route("/admin/subjects/<int:subject_id>/delete", methods=["POST"])
@login_required("admin", "sub_admin")
def delete_subject(subject_id):
    if not require_scoped_permission("delete", subject_id=subject_id):
        flash("You do not have permission to delete this subject.", "error")
        return redirect(url_for("admin_subjects"))
    conn = get_db()
    if not subject_in_school(conn, subject_id):
        conn.close()
        flash("Subject not found.", "error")
        return redirect(url_for("admin_subjects"))
    usage = conn.execute(
        "SELECT COUNT(*) c FROM class_subjects WHERE subject_id=?", (subject_id,)
    ).fetchone()["c"]
    if usage > 0:
        conn.close()
        flash("Can't delete this subject — it's still assigned to one or more classes. Unassign it first.", "error")
        return redirect(url_for("admin_subjects"))
    conn.execute("DELETE FROM subjects WHERE id=?", (subject_id,))
    conn.commit()
    conn.close()
    flash("Subject deleted.", "success")
    return redirect(url_for("admin_subjects"))


@app.route("/admin/class_subjects", methods=["GET", "POST"])
@app.route("/academics/assign-subjects", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_class_subjects():
    conn = get_db()
    school_id = current_school_id()
    if request.method == "POST":
        try:
            class_id = int(request.form.get("class_id"))
            subject_id = int(request.form.get("subject_id"))
        except (TypeError, ValueError):
            class_id = subject_id = None
        teacher_id = request.form.get("teacher_id", type=int)
        if not class_id or not subject_id:
            conn.close(); flash("Please select both a class/arm and subject.", "error")
            return redirect(url_for("admin_class_subjects"))
        class_row = conn.execute("SELECT * FROM classes WHERE id=? AND school_id=?", (class_id, school_id)).fetchone()
        subject_row = conn.execute("SELECT * FROM subjects WHERE id=? AND school_id=?", (subject_id, school_id)).fetchone()
        if not class_row or not subject_row:
            conn.close(); flash("The selected class/arm or subject does not belong to this school.", "error")
            return redirect(url_for("admin_class_subjects"))
        if not require_scoped_permission("create", class_id=class_id, subject_id=subject_id):
            conn.close(); flash("You do not have permission to assign subjects in this scope.", "error")
            return redirect(url_for("admin_class_subjects"))
        if teacher_id:
            teacher = conn.execute("SELECT id FROM users WHERE id=? AND school_id=? AND role='teacher' AND COALESCE(is_active,1)=1", (teacher_id, school_id)).fetchone()
            if not teacher:
                conn.close(); flash("That teacher was not found in this school.", "error")
                return redirect(url_for("admin_class_subjects"))
        try:
            conn.execute("INSERT INTO class_subjects (class_id, subject_id, teacher_id) VALUES (?,?,?)", (class_id, subject_id, teacher_id))
            conn.commit()
            flash("Subject assigned to class/arm successfully.", "success")
        except sqlite3.IntegrityError:
            conn.rollback()
            existing = conn.execute("SELECT id, teacher_id FROM class_subjects WHERE class_id=? AND subject_id=?", (class_id, subject_id)).fetchone()
            if existing and teacher_id and not existing["teacher_id"]:
                conn.execute("UPDATE class_subjects SET teacher_id=? WHERE id=?", (teacher_id, existing["id"]))
                conn.commit(); flash("Subject was already assigned; the teacher assignment was updated.", "success")
            else:
                flash("That subject is already assigned to this class/arm. Use the assignment list to change its teacher.", "error")
    elif not require_scoped_permission("view"):
        conn.close(); flash("You do not have permission to view class-subject assignments.", "error")
        return redirect(url_for("dashboard"))
    classes = conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY level, name, arm", (school_id,)).fetchall()
    subjects = conn.execute("SELECT * FROM subjects WHERE school_id=? ORDER BY name", (school_id,)).fetchall()
    teachers = conn.execute("SELECT * FROM users WHERE role='teacher' AND school_id=? AND COALESCE(is_active,1)=1 ORDER BY name", (school_id,)).fetchall()
    assignments = conn.execute(
        "SELECT cs.*, c.name as class_name, c.arm as class_arm, s.name as subject_name, u.name as teacher_name "
        "FROM class_subjects cs JOIN classes c ON c.id=cs.class_id JOIN subjects s ON s.id=cs.subject_id "
        "LEFT JOIN users u ON u.id=cs.teacher_id WHERE c.school_id=? AND s.school_id=? ORDER BY c.level, c.name, c.arm, s.name",
        (school_id, school_id),
    ).fetchall()
    conn.close()
    return render_template("admin_class_subjects.html", classes=classes, subjects=subjects, teachers=teachers, assignments=assignments)


@app.route("/admin/class_subjects/<int:cs_id>/assign_teacher", methods=["POST"])
@login_required("admin", "sub_admin")
def assign_teacher(cs_id):
    conn = get_db()
    cs_scope = conn.execute("SELECT * FROM class_subjects WHERE id=? AND class_id IN (SELECT id FROM classes WHERE school_id=?)", (cs_id, current_school_id())).fetchone()
    if not cs_scope or not require_scoped_permission("edit", class_id=cs_scope["class_id"], subject_id=cs_scope["subject_id"]):
        conn.close()
        flash("You do not have permission to edit this class-subject assignment.", "error")
        return redirect(url_for("admin_class_subjects"))
    teacher_id = request.form.get("teacher_id") or None
    if teacher_id and not teacher_in_school(conn, teacher_id):
        conn.close()
        flash("That teacher was not found.", "error")
        return redirect(url_for("admin_class_subjects"))
    conn.execute(
        "UPDATE class_subjects SET teacher_id=? WHERE id=? AND class_id IN (SELECT id FROM classes WHERE school_id=?)",
        (teacher_id, cs_id, current_school_id()),
    )
    conn.commit()
    detail_row = conn.execute(
        "SELECT c.name class_name, s.name subject_name FROM class_subjects cs "
        "JOIN classes c ON c.id=cs.class_id JOIN subjects s ON s.id=cs.subject_id WHERE cs.id=?", (cs_id,)
    ).fetchone()
    teacher_name = conn.execute("SELECT name FROM users WHERE id=?", (teacher_id,)).fetchone()["name"] if teacher_id else None
    if detail_row:
        log_audit(conn, session["role"], session.get("name"), "subject_teacher_assigned",
                  f"{detail_row['class_name']} / {detail_row['subject_name']}: teacher set to {teacher_name or '(none)'}",
                  school_id=current_school_id(), class_id=cs_scope["class_id"])
    conn.close()
    flash("Teacher assigned.", "success")
    return redirect(url_for("admin_class_subjects"))


@app.route("/admin/class_subjects/<int:cs_id>/delete", methods=["POST"])
@login_required("admin", "sub_admin")
def delete_class_subject(cs_id):
    conn = get_db()
    cs_scope = conn.execute("SELECT * FROM class_subjects WHERE id=? AND class_id IN (SELECT id FROM classes WHERE school_id=?)", (cs_id, current_school_id())).fetchone()
    if not cs_scope or not require_scoped_permission("delete", class_id=cs_scope["class_id"], subject_id=cs_scope["subject_id"]):
        conn.close()
        flash("You do not have permission to delete this class-subject assignment.", "error")
        return redirect(url_for("admin_class_subjects"))
    conn.execute(
        "DELETE FROM class_subjects WHERE id=? AND class_id IN (SELECT id FROM classes WHERE school_id=?)",
        (cs_id, current_school_id()),
    )
    conn.commit()
    conn.close()
    flash("Assignment removed.", "success")
    return redirect(url_for("admin_class_subjects"))


@app.route("/admin/signup-codes",methods=["GET","POST"])
@login_required("admin","sub_admin","teacher")
def signup_codes():
    conn=get_db(); sid=current_school_id(); role=session.get("role")
    if request.method=="POST":
        typ=request.form.get("code_type"); class_id=request.form.get("class_id") or None; student_id=request.form.get("student_id") or None; allowed=typ in ("staff","student","parent_link")
        if typ in ("staff","parent_link") and role not in ("admin","sub_admin"): allowed=False
        if typ=="student" and role=="teacher" and (not class_id or int(class_id) not in form_teacher_class_ids(conn,session["user_id"])): allowed=False
        if not allowed: flash("You don't have permission to create that code.","error")
        else:
            try:
                code,expires=generate_signup_code(conn,typ,sid,session.get("user_id"),int(class_id) if class_id else None,int(student_id) if student_id else None,max_usage=int(request.form.get("max_usage",1) or 1)); conn.commit(); flash(f"Secure code created: {code} (expires {format_dmy(expires)}).","success")
            except Exception: conn.rollback(); flash("Could not create the signup code.","error")
    codes=conn.execute("SELECT sc.*,c.name class_name,s.first_name,s.last_name FROM signup_codes sc LEFT JOIN classes c ON c.id=sc.class_id LEFT JOIN students s ON s.id=sc.student_id WHERE sc.school_id=? ORDER BY sc.id DESC",(sid,)).fetchall(); classes=conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name",(sid,)).fetchall(); students=conn.execute("SELECT st.id,st.first_name,st.last_name,c.name class_name FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=? AND st.is_active=1 ORDER BY c.name,st.last_name",(sid,)).fetchall(); conn.close(); return render_template("admin_signup_codes.html",codes=codes,classes=classes,students=students)

@app.route("/admin/signup-codes/<int:code_id>/revoke",methods=["POST"])
@login_required("admin","sub_admin","teacher")
def revoke_signup_code(code_id):
    conn=get_db(); row=conn.execute("SELECT * FROM signup_codes WHERE id=? AND school_id=?",(code_id,current_school_id())).fetchone()
    if not row: conn.close(); flash("Signup code not found.","error"); return redirect(url_for("signup_codes"))
    if session.get("role") not in ("admin","sub_admin") and row["class_id"] not in form_teacher_class_ids(conn,session["user_id"]): conn.close(); flash("You don't have permission to revoke this code.","error"); return redirect(url_for("signup_codes"))
    conn.execute("UPDATE signup_codes SET status='revoked',revoked_at=CURRENT_TIMESTAMP,revoked_by=? WHERE id=?",(session.get("user_id"),code_id)); conn.commit(); conn.close(); flash("Signup code revoked.","success"); return redirect(url_for("signup_codes"))

@app.route("/admin/students", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_students():
    conn=get_db(); school_id=current_school_id()
    if request.method=="POST":
        try: class_id=int(request.form.get("class_id"))
        except (TypeError,ValueError): class_id=None
        if not class_id or not class_in_school(conn,class_id):
            conn.close(); flash("Please select a valid class/arm.","error"); return redirect(url_for("admin_students"))
        if not require_scoped_permission("create",class_id=class_id):
            conn.close(); flash("You do not have permission to create students in this class scope.","error"); return redirect(url_for("admin_students"))
        allowed,message,_=plan_limit_check(conn,school_id,"students",1)
        if not allowed:
            conn.close(); flash(message,"error"); return redirect(url_for("admin_students"))
        admission=request.form.get("admission_no","").strip(); first=request.form.get("first_name","").strip(); last=request.form.get("last_name","").strip(); errors=[]
        if not admission: errors.append("Admission No. / Register No. is required.")
        if not first: errors.append("First name is required.")
        if not last: errors.append("Last name is required.")
        _dob, _gen, _ierrs = identity_errors(request.form, min_age=1); errors += _ierrs
        if conn.execute("SELECT 1 FROM students s WHERE s.class_id=? AND LOWER(TRIM(s.admission_no))=LOWER(TRIM(?))",(class_id,admission)).fetchone(): errors.append("That Admission No. / Register No. is already used by another student in this class. (The same number may be used in a different class.)")
        if errors:
            for e in errors: flash(e,"error")
        else:
            try:
                school = conn.execute("SELECT id, tenant_id FROM schools WHERE id=?", (school_id,)).fetchone()
                if not school or not school["tenant_id"]:
                    raise ValueError("School tenant information is incomplete. Please complete School Setup before adding students.")
                # Every class/arm and student write is resolved from the
                # authenticated tenant; no client-supplied tenant is trusted.
                class_row = conn.execute("SELECT id, school_id, tenant_id FROM classes WHERE id=? AND school_id=?", (class_id, school_id)).fetchone()
                if not class_row or class_row["tenant_id"] not in (None, school["tenant_id"]):
                    raise ValueError("The selected class/arm does not belong to the current school.")
                parent_email = request.form.get("parent_email", "").strip() or None
                if parent_email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", parent_email):
                    raise ValueError("Parent/Guardian email address is not valid.")
                status = request.form.get("status", "Active")
                if status not in ("Active","Graduated","Transferred","Withdrawn","Suspended"):
                    status = "Active"
                tenant = school["tenant_id"]
                cur = insert_execute(conn, 
                    "INSERT INTO students (school_id,tenant_id,admission_no,first_name,last_name,other_names,gender,class_id,date_of_birth,religion,parent_name,parent_address,parent_email,parent_phone,parent_relationship,status,phone) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (school_id,tenant,admission,first,last,request.form.get("other_names","").strip() or None,
                     _gen,class_id,_dob,
                     request.form.get("religion","").strip() or None,request.form.get("parent_name","").strip() or None,
                     request.form.get("parent_address","").strip() or None,parent_email,
                     request.form.get("parent_phone","").strip() or None,request.form.get("parent_relationship","").strip() or None,
                     status,request.form.get("phone","").strip() or None),
                )
                student_id = cur.lastrowid
                upsert_enrollment(conn, student_id, class_id)
                # Optional passport upload (validated server-side).
                photo = request.files.get("photo")
                if photo and photo.filename:
                    size_error = _reject_oversize(photo, "passport") or _verify_image(photo, 500 * 1024, "Passport photograph")
                    if size_error:
                        raise ValueError(size_error)
                    ext = photo.filename.rsplit(".", 1)[-1].lower() if "." in photo.filename else ""
                    if ext not in ALLOWED_LOGO_EXTENSIONS:
                        raise ValueError("Passport photo must be a PNG, JPG, or GIF image.")
                    filename = f"student_{student_id}.{ext}"
                    photo.stream.seek(0)
                    store_error = _storage_put(NS_STUDENT_PHOTOS, filename, photo.read(), fs_valid.content_type_for_extension(ext))
                    if store_error:
                        raise ValueError(store_error)
                    conn.execute("UPDATE students SET photo_filename=? WHERE id=? AND school_id=?", (filename, student_id, school_id))
                conn.commit()
                log_audit(conn, session["role"], session.get("name"), "student_registered",
                          f"{first} {last} ({admission}) registered, status: {status}", school_id=school_id, class_id=class_id)
                flash(f"Student '{first} {last}' added successfully.","success")
            except ValueError as exc:
                conn.rollback()
                flash(str(exc),"error")
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                app.logger.warning("Student creation rejected by database constraint: %s", exc)
                message = "That Admission No. / Register No. is already used by another student in this school." if "admission" in str(exc).lower() or "unique" in str(exc).lower() else "Student data conflicts with an existing record. Please check the admission/register number and class."
                flash(message,"error")
            except Exception:
                conn.rollback()
                app.logger.exception("Student creation failed")
                message = "Student could not be saved because the submitted data could not be processed. Check the required fields and try again."
                flash(message,"error")
    elif not require_scoped_permission("view"):
        conn.close(); flash("You do not have permission to view students.","error"); return redirect(url_for("dashboard"))
    classes=conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name",(school_id,)).fetchall(); class_filter=request.args.get("class_id",type=int)
    if class_filter: students=conn.execute("SELECT s.*,c.name class_name FROM students s JOIN classes c ON c.id=s.class_id WHERE s.class_id=? AND c.school_id=? AND s.is_active=1 ORDER BY s.last_name",(class_filter,school_id)).fetchall()
    else: students=conn.execute("SELECT s.*,c.name class_name FROM students s JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.is_active=1 ORDER BY c.name,s.last_name",(school_id,)).fetchall()
    # V112 (v106 "New This Term" card): students admitted since the current term started (falls back to the last 90 days if the term has no start date)
    _t = current_term(conn)
    _start = (_t["start_date"] if _t and _t["start_date"] else (datetime.date.today() - datetime.timedelta(days=90)).isoformat())
    new_this_term = conn.execute(
        "SELECT COUNT(*) FROM students s JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.is_active=1 AND s.date_of_admission IS NOT NULL AND s.date_of_admission>=?",
        (school_id, str(_start)[:10])).fetchone()[0]
    conn.close(); return render_template("admin_students.html",classes=classes,students=students,class_filter=class_filter,student_full_name=student_full_name,new_this_term=new_this_term)


@app.route("/admin/students/<int:student_id>/delete", methods=["POST"])
@login_required("admin", "sub_admin")
def delete_student(student_id):
    conn = get_db()
    student_scope = conn.execute("SELECT class_id FROM students WHERE id=? AND school_id=?", (student_id, current_school_id())).fetchone()
    if not student_scope or not require_scoped_permission("delete", class_id=student_scope["class_id"]):
        conn.close()
        flash("You do not have permission to delete this student.", "error")
        return redirect(url_for("admin_students"))
    if not student_in_school(conn, student_id):
        conn.close()
        flash("Student not found.", "error")
        return redirect(url_for("admin_students"))
    conn.execute("DELETE FROM student_skill_ratings WHERE student_id=?", (student_id,))
    conn.execute("DELETE FROM student_term_info WHERE student_id=?", (student_id,))
    conn.execute("DELETE FROM score_history WHERE student_id=?", (student_id,))
    conn.execute("DELETE FROM scores WHERE student_id=?", (student_id,))
    conn.execute("DELETE FROM enrollments WHERE student_id=?", (student_id,))
    conn.execute("DELETE FROM students WHERE id=?", (student_id,))
    conn.commit()
    conn.close()
    flash("Student and their records deleted.", "success")
    return redirect(url_for("admin_students"))


@app.route("/students/<int:student_id>/parent")
@login_required()
def parent_profile(student_id):
    conn = get_db()
    student = student_in_school(conn, student_id)
    if not student:
        conn.close()
        flash("Student not found.", "error")
        return redirect(url_for("dashboard"))
    if session["role"] not in ("admin", "sub_admin") and student["class_id"] not in form_teacher_class_ids(conn, session["user_id"]):
        conn.close()
        flash("You don't have access to view this parent's profile.", "error")
        return redirect(url_for("dashboard"))
    if not student["parent_phone"] and not student["parent_email"]:
        conn.close()
        flash("No parent/guardian contact info has been recorded for this student yet.", "error")
        return redirect(url_for("student_profile", student_id=student_id))

    school_id = current_school_id()
    # A "parent profile" isn't its own login/account in this system yet —
    # it's assembled from the parent_* contact fields shared across every
    # student record that has the same guardian, matched by phone (or email
    # when no phone was given).
    if student["parent_phone"]:
        siblings = conn.execute(
            "SELECT s.*, c.name as class_name FROM students s JOIN classes c ON c.id=s.class_id "
            "WHERE c.school_id=? AND s.parent_phone=? AND s.is_active=1 ORDER BY s.first_name",
            (school_id, student["parent_phone"]),
        ).fetchall()
    else:
        siblings = conn.execute(
            "SELECT s.*, c.name as class_name FROM students s JOIN classes c ON c.id=s.class_id "
            "WHERE c.school_id=? AND s.parent_email=? AND s.is_active=1 ORDER BY s.first_name",
            (school_id, student["parent_email"]),
        ).fetchall()
    conn.close()
    return render_template(
        "parent_profile.html", student=student, siblings=siblings, student_full_name=student_full_name,
    )


@app.route("/admin/parents")
@login_required("admin", "sub_admin")
def admin_parents():
    conn = get_db()
    school_id = current_school_id()
    rows = conn.execute(
        "SELECT s.id, s.parent_name, s.parent_phone, s.parent_email, s.parent_relationship "
        "FROM students s JOIN classes c ON c.id=s.class_id "
        "WHERE c.school_id=? AND s.is_active=1 AND (s.parent_phone IS NOT NULL OR s.parent_email IS NOT NULL) "
        "ORDER BY s.parent_name", (school_id,)
    ).fetchall()
    # Group by the same key parent_profile() uses (phone, falling back to email),
    # and attach the dedicated portal account when one exists.
    seen = {}
    guardians = []
    for r in rows:
        key = r["parent_phone"] or r["parent_email"] or (r["parent_name"] or f"student-{r['id']}")
        _kid = conn.execute("SELECT s.first_name, s.last_name, c.name AS class_name FROM students s JOIN classes c ON c.id=s.class_id WHERE s.id=?", (r["id"],)).fetchone()
        _label = f"{_kid['first_name']} ({_kid['class_name']})" if _kid else ""
        if key in seen:
            seen[key]["children"].append(_label); continue
        seen[key] = {"children": [_label]}
        account = conn.execute("SELECT id,username,is_active,photo_filename FROM parent_accounts WHERE school_id=? AND ((phone IS NOT NULL AND phone=?) OR (email IS NOT NULL AND LOWER(email)=LOWER(?))) LIMIT 1", (school_id,r["parent_phone"],r["parent_email"])).fetchone()
        guardians.append(dict(r, account=account, children=seen[key]["children"]))
    conn.close()
    return render_template("admin_parents.html", guardians=guardians)



@app.route("/admin/parents/create", methods=["POST"])
@login_required("admin", "sub_admin")
def admin_parent_create():
    conn = get_db(); school_id = current_school_id()
    student_id = request.form.get("student_id", type=int)
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    name = request.form.get("name", "").strip()
    email = request.form.get("email", "").strip() or None
    phone = request.form.get("phone", "").strip() or None
    student = conn.execute("SELECT s.*, c.school_id FROM students s JOIN classes c ON c.id=s.class_id WHERE s.id=? AND c.school_id=? AND s.is_active=1", (student_id, school_id)).fetchone()
    if not student:
        conn.close(); flash("Student/guardian record not found.", "error"); return redirect(url_for("admin_parents"))
    name = name or student["parent_name"] or "Parent"
    username = username or ((phone or email or f"parent{student_id}").replace(" ", "").replace("+", ""))
    if not password or len(password) < 6:
        conn.close(); flash("Parent password must be at least 6 characters.", "error"); return redirect(url_for("admin_parents"))
    existing = conn.execute("SELECT id FROM parent_accounts WHERE school_id=? AND username=?", (school_id, username)).fetchone()
    if existing:
        conn.close(); flash("That parent username already exists in this school.", "error"); return redirect(url_for("admin_parents"))
    cur = insert_execute(conn, "INSERT INTO parent_accounts (school_id,tenant_id,name,username,email,phone,password_hash,account_status,signup_status) VALUES (?,?,?,?,?,?,?,'active','approved')", (school_id,current_tenant_id(),name,username,email,phone,generate_password_hash(password)))
    parent_id = cur.lastrowid
    # Link all active children that share this guardian's phone/email/name, without crossing tenants.
    if phone or email:
        rows = conn.execute("SELECT s.id FROM students s JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.is_active=1 AND ((? IS NOT NULL AND s.parent_phone=?) OR (? IS NOT NULL AND LOWER(s.parent_email)=LOWER(?)))", (school_id, phone, phone, email, email)).fetchall()
    else:
        rows = [(student_id,)]
    if not rows: rows = [(student_id,)]
    for r in rows:
        conn.execute("INSERT OR IGNORE INTO parent_students(parent_id,student_id,school_id,tenant_id,status) VALUES (?,?,?,? ,'verified')", (parent_id, r[0], school_id, current_tenant_id()))
    conn.commit()
    log_audit(conn, session["role"], session.get("name"), "parent_registered",
              f"{name} (parent portal account) created and linked to {len(rows)} student(s)", school_id=school_id)
    conn.close()
    flash(f"Parent portal account created for {name}. Username: {username}", "success")
    return redirect(url_for("admin_parents"))

@app.route("/admin/parents/<int:parent_id>/reset", methods=["POST"])
@login_required("admin", "sub_admin")
def admin_parent_reset(parent_id):
    password = request.form.get("password", "")
    if len(password) < 6:
        flash("Password must be at least 6 characters.", "error"); return redirect(url_for("admin_parents"))
    conn = get_db(); row = conn.execute("SELECT id,name FROM parent_accounts WHERE id=? AND school_id=?", (parent_id,current_school_id())).fetchone()
    if not row:
        conn.close(); flash("Parent account not found.", "error"); return redirect(url_for("admin_parents"))
    conn.execute("UPDATE parent_accounts SET password_hash=? WHERE id=?", (generate_password_hash(password), parent_id)); conn.commit(); conn.close()
    flash(f"Password reset for {row['name']}.", "success"); return redirect(url_for("admin_parents"))

@app.route("/admin/parents/<int:parent_id>/toggle", methods=["POST"])
@login_required("admin", "sub_admin")
def admin_parent_toggle(parent_id):
    conn=get_db(); row=conn.execute("SELECT id,is_active,name FROM parent_accounts WHERE id=? AND school_id=?", (parent_id,current_school_id())).fetchone()
    if not row:
        conn.close(); flash("Parent account not found.","error"); return redirect(url_for("admin_parents"))
    conn.execute("UPDATE parent_accounts SET is_active=? WHERE id=?", (0 if row["is_active"] else 1,parent_id)); conn.commit(); conn.close()
    flash(f"Parent account {'activated' if not row['is_active'] else 'deactivated'}.","success"); return redirect(url_for("admin_parents"))

@app.route("/admin/parents/links")
@login_required("admin","sub_admin")
def admin_parent_links():
    conn=get_db(); rows=conn.execute("SELECT ps.*,p.name parent_name,p.username,s.first_name,s.last_name,c.name class_name FROM parent_students ps JOIN parent_accounts p ON p.id=ps.parent_id JOIN students s ON s.id=ps.student_id JOIN classes c ON c.id=s.class_id WHERE ps.school_id=? ORDER BY ps.status,p.name",(current_school_id(),)).fetchall(); conn.close(); return render_template("admin_parent_links.html",links=rows)

@app.route("/admin/parents/links/<int:link_id>/<action>",methods=["POST"])
@login_required("admin","sub_admin")
def admin_parent_link_action(link_id,action):
    if action not in ("verify","reject","suspend","revoke"): flash("Invalid relationship action.","error"); return redirect(url_for("admin_parent_links"))
    conn=get_db(); row=conn.execute("SELECT * FROM parent_students WHERE id=? AND school_id=?",(link_id,current_school_id())).fetchone()
    if not row: conn.close(); flash("Parent-child relationship not found.","error"); return redirect(url_for("admin_parent_links"))
    status={"verify":"verified","reject":"rejected","suspend":"suspended","revoke":"revoked"}[action]; conn.execute("UPDATE parent_students SET status=?,verified_at=CASE WHEN ?='verified' THEN CURRENT_TIMESTAMP ELSE verified_at END,verified_by=CASE WHEN ?='verified' THEN ? ELSE verified_by END,revoked_at=CASE WHEN ? IN ('revoke','suspend') THEN CURRENT_TIMESTAMP ELSE revoked_at END WHERE id=?",(status,status,status,session.get("user_id"),status,link_id)); _security_audit_event(conn,"parent_link_changed",f"Parent-child link {link_id}: {status}",current_school_id()); conn.commit(); conn.close(); flash(f"Parent-child relationship {status}.","success"); return redirect(url_for("admin_parent_links"))

@app.route("/parent/link-child",methods=["GET","POST"])
@parent_login_required
def parent_link_child():
    conn=get_db(); pid=session["parent_id"]
    if request.method=="POST":
        code=request.form.get("link_code","").strip(); row,msg=verify_signup_code(conn,code,"parent_link",school_id=current_school_id(),consume=False)
        if not row: flash(msg,"error")
        else:
            ex=conn.execute("SELECT id,status FROM parent_students WHERE parent_id=? AND student_id=? AND school_id=?",(pid,row["student_id"],current_school_id())).fetchone()
            if ex and ex["status"] in ("verified","pending"): flash("This student is already linked to your account.","info")
            else:
                conn.execute("INSERT INTO parent_students(parent_id,student_id,school_id,tenant_id,status) VALUES(?,?,?,?, 'pending') ON CONFLICT(parent_id,student_id) DO UPDATE SET status='pending',revoked_at=NULL",(pid,row["student_id"],current_school_id(),current_tenant_id())); conn.execute("INSERT INTO notifications(sender_label,school_id,target_role,title,message) VALUES (?,?,?,?,?)",("System",current_school_id(),"admin","Parent-child linking request","A parent submitted a child-linking request that requires school verification.")); verify_signup_code(conn,code,"parent_link",school_id=current_school_id(),student_id=row["student_id"],consume=True); conn.commit(); flash("Child link submitted for school verification.","success")
    conn.close(); return render_template("parent_link_child.html")

@app.route("/parent/children/<int:student_id>/remove",methods=["POST"])
@parent_login_required
def parent_remove_child(student_id):
    conn=get_db(); row=conn.execute("SELECT id FROM parent_students WHERE parent_id=? AND student_id=? AND school_id=?",(session["parent_id"],student_id,current_school_id())).fetchone()
    if not row: conn.close(); flash("This child is not linked to your account.","error"); return redirect(url_for("parent_children_page"))
    conn.execute("UPDATE parent_students SET status='revoked',revoked_at=CURRENT_TIMESTAMP WHERE id=?",(row["id"],)); conn.commit(); conn.close(); flash("Child relationship removed. Student records were preserved.","success"); return redirect(url_for("parent_children_page"))

@app.route("/parent/ai-consent/<int:student_id>",methods=["GET","POST"])
@parent_login_required
def parent_ai_consent(student_id):
    conn=get_db(); child=parent_child(conn,session["parent_id"],student_id)
    if not child:
        conn.close(); flash("You do not have access to this student.","error"); return redirect(url_for("parent_children_page"))
    settings=_ai_settings(conn,current_school_id())
    if request.method=="POST":
        action=request.form.get("action")
        if action in ("granted","withdrawn"):
            try:
                parent_row=conn.execute("SELECT name FROM parent_accounts WHERE id=?",(session["parent_id"],)).fetchone()
                pname=parent_row["name"] if parent_row and "name" in parent_row.keys() else "Parent"
                record_ai_consent(conn,current_school_id(),student_id,action,pname if action=="granted" else None,"Parent" if action=="granted" else None,"","parent_guardian",session["parent_id"],pname,settings["privacy_notice_version"])
                conn.execute("INSERT INTO parent_consent_events(school_id,parent_id,student_id,action,policy_version) VALUES (?,?,?,?,?)",(current_school_id(),session["parent_id"],student_id,action,settings["privacy_notice_version"]))
                conn.commit(); flash("AI consent updated.","success")
            except Exception:
                conn.rollback(); app.logger.exception("Parent AI consent could not be saved"); flash("The consent could not be saved. Please try again.","error")
    row=conn.execute("SELECT status,policy_version,granted_at,withdrawn_at FROM student_ai_consent WHERE student_id=? AND school_id=?",(student_id,current_school_id())).fetchone(); conn.close()
    return render_template("parent_ai_consent.html",child=child,consent=row,policy_version=settings["privacy_notice_version"])

@app.route("/parent/logout")
def parent_logout():
    session.clear(); return redirect(url_for("login"))

@app.route("/parent/dashboard")
@parent_login_required
def parent_dashboard():
    conn=get_db(); children=parent_children(conn,session["parent_id"])
    cards=[]
    for child in children:
        term=current_term(conn)
        analysis=None
        if term:
            try:
                analysis_rows=conn.execute("SELECT sc.ca1,sc.ca2,sc.exam,sc.ca3,sub.name subject_name FROM scores sc JOIN subjects sub ON sub.id=sc.subject_id WHERE sc.student_id=? AND sc.term_id=?",(child["id"],term["id"])).fetchall()
                analysis=analyze_student(analysis_rows)
            except Exception: analysis=None
        cards.append({"student":child,"analysis":analysis})
    # Several children: show the SELECTED child only (default = first). Only children linked to this parent can be selected.
    _ids={c["id"] for c in children}; _sel=request.args.get("child",type=int)
    _sel=_sel if _sel in _ids else (children[0]["id"] if children else None)
    cards=[c for c in cards if c["student"]["id"]==_sel]
    # Academic Performance / Attendance / Recent Activities for the selected child only --
    # same published-results gate and the same per-student helpers the Student Dashboard uses,
    # so a parent and their child are never shown different figures for the same child.
    school_id = current_school_id()
    performance = attendance = activities = attendance_trend = None
    if cards:
        selected_child = cards[0]["student"]
        child_published_terms = conn.execute(
            "SELECT t.*, s.name session_name FROM terms t JOIN sessions s ON s.id=t.session_id "
            "WHERE s.school_id=? AND t.is_published=1 AND EXISTS (SELECT 1 FROM result_publication rp "
            "WHERE rp.school_id=s.school_id AND rp.term_id=t.id AND rp.status='published' "
            "AND rp.class_id=COALESCE((SELECT e.class_id FROM enrollments e WHERE e.student_id=? AND e.session_id=t.session_id),"
            "(SELECT class_id FROM students WHERE id=?)))",
            (school_id, selected_child["id"], selected_child["id"]),
        ).fetchall()
        performance = student_academic_performance(conn, school_id, selected_child["id"], child_published_terms)
        attendance = student_attendance_stats(conn, selected_child["id"])
        attendance_trend = student_attendance_trend(conn, selected_child["id"])
        activities = student_recent_activities(conn, school_id, selected_child)
    # V112 (v106 dashboard): a card per linked child (latest published average + class position), and the selected child's current subjects with grade/remark.
    summaries, subject_rows, term_now = [], [], None
    try:
        term_now = current_term(conn)
    except Exception:
        pass
    for ch in children:
        item = {"id": ch["id"], "first_name": ch["first_name"], "last_name": ch["last_name"], "class_name": ch["class_name"], "avg": None, "position": None, "size": None, "selected": ch["id"] == _sel}
        try:
            _pt = conn.execute(
                "SELECT t.id FROM terms t JOIN sessions s ON s.id=t.session_id WHERE s.school_id=? AND t.is_published=1 AND EXISTS (SELECT 1 FROM result_publication rp WHERE rp.school_id=s.school_id AND rp.term_id=t.id AND rp.status='published' "
                "AND rp.class_id=COALESCE((SELECT e.class_id FROM enrollments e WHERE e.student_id=? AND e.session_id=t.session_id),(SELECT class_id FROM students WHERE id=?))) ORDER BY t.id DESC LIMIT 1",
                (school_id, ch["id"], ch["id"])).fetchone()
            if _pt:
                _rd = build_result_data(conn, ch["id"], _pt["id"]); item["position"] = _rd.get("position_text"); item["size"] = _rd.get("class_size")
                _pf = student_academic_performance(conn, school_id, ch["id"], conn.execute("SELECT t.*, s.name session_name FROM terms t JOIN sessions s ON s.id=t.session_id WHERE t.id=?", (_pt["id"],)).fetchall())
                item["avg"] = _pf["trend"][-1]["average"] if _pf.get("trend") else None
        except Exception:
            pass
        summaries.append(item)
    if performance and performance.get("trend") and performance["trend"][-1].get("subjects"):
        for sj in performance["trend"][-1]["subjects"]:
            tot = sj["total"]
            if tot is None:   # not scored yet: show a dash, never crash
                subject_rows.append({"subject": sj["subject"], "total": "—", "grade": "-", "remark": "-", "cls": "badge-gray"}); continue
            g, rm = grade_for(float(tot), conn, school_id)
            subject_rows.append({"subject": sj["subject"], "total": tot, "grade": g, "remark": rm,
                                 "cls": "badge-green" if tot >= 70 else "badge-blue" if tot >= 55 else "badge-orange" if tot >= 40 else "badge-red"})
    conn.close()
    return render_template(
        "parent_dashboard.html", children=children, cards=cards, summaries=summaries, subject_rows=subject_rows, term_now=term_now, selected_id=_sel,
        performance=performance, attendance=attendance, attendance_trend=attendance_trend, activities=activities,
    )

@app.route("/parent/children")
@parent_login_required
def parent_children_page():
    conn=get_db(); children=parent_children(conn,session["parent_id"]); conn.close()
    return render_template("parent_children.html",children=children)

@app.route("/parent/children/<int:student_id>")
@parent_login_required
def parent_child_detail(student_id):
    conn=get_db(); child=parent_child(conn,session["parent_id"],student_id)
    if not child:
        conn.close(); flash("You do not have access to this student.","error"); return redirect(url_for("parent_children_page"))
    terms=conn.execute("SELECT t.*, s.name session_name FROM terms t JOIN sessions s ON s.id=t.session_id WHERE s.school_id=? AND t.is_published=1 AND EXISTS (SELECT 1 FROM result_publication rp WHERE rp.school_id=s.school_id AND rp.term_id=t.id AND rp.status='published' AND rp.class_id=COALESCE((SELECT e.class_id FROM enrollments e WHERE e.student_id=? AND e.session_id=t.session_id),(SELECT class_id FROM students WHERE id=?))) ORDER BY s.id DESC,t.id DESC",(current_school_id(),student_id,student_id)).fetchall()
    teachers=conn.execute("SELECT DISTINCT u.id,u.name,u.email,u.phone FROM users u JOIN class_subjects cs ON cs.teacher_id=u.id WHERE cs.class_id=? AND u.school_id=? AND u.role='teacher' AND COALESCE(u.is_active,1)=1 UNION SELECT u.id,u.name,u.email,u.phone FROM users u JOIN classes c ON c.form_teacher_id=u.id WHERE c.id=? AND u.school_id=? AND u.role='teacher'",(child["class_id"],current_school_id(),child["class_id"],current_school_id())).fetchall()
    conn.close(); return render_template("parent_child_detail.html",child=child,terms=terms,teachers=teachers)

@app.route("/parent/children/<int:student_id>/result/<int:term_id>")
@parent_login_required
def parent_result(student_id,term_id):
    conn=get_db(); child=parent_child(conn,session["parent_id"],student_id)
    term=conn.execute("SELECT t.*,s.name session_name FROM terms t JOIN sessions s ON s.id=t.session_id WHERE t.id=? AND s.school_id=?",(term_id,current_school_id())).fetchone()
    cls_for_term = student_class_for_term(conn, student_id, term_id) if child and term else None
    if not child or not term or not result_class_published(conn, current_school_id(), cls_for_term, term_id):
        conn.close(); flash("That published result is not available.","error"); return redirect(url_for("parent_children_page"))
    data=build_result_data(conn,student_id,term_id); conn.close()
    return render_template("parent_result.html",child=child,term=term,student_full_name=student_full_name,**data)

@app.route("/parent/children/<int:student_id>/result/<int:term_id>/pdf")
@parent_login_required
def parent_result_pdf(student_id,term_id):
    conn=get_db(); child=parent_child(conn,session["parent_id"],student_id)
    term=conn.execute("SELECT t.*,s.name session_name FROM terms t JOIN sessions s ON s.id=t.session_id WHERE t.id=? AND s.school_id=?",(term_id,current_school_id())).fetchone()
    cls_for_term = student_class_for_term(conn, student_id, term_id) if child and term else None
    if not child or not term or not result_class_published(conn, current_school_id(), cls_for_term, term_id):
        conn.close(); flash("That published result is not available.","error"); return redirect(url_for("parent_children_page"))
    data=build_result_data(conn,student_id,term_id); school=get_school(conn,current_school_id()); logo_path=_stored_path(NS_LOGOS,school["logo_filename"]) if school else None
    conn.close(); buf=build_result_pdf(data,term,school_name=school["name"],logo_path=logo_path,student_full_name=student_full_name,font_choice=school["pdf_font"],accent_color=school["result_accent_color"] or "#0b2a6f",name_align=school["name_align"])
    return pdf_response(buf,f"result_{child['admission_no']}_{term['name']}.pdf".replace(" ","_").replace("/","-"))

@app.route("/parent/children/<int:student_id>/attendance")
@parent_login_required
def parent_attendance(student_id):
    conn=get_db(); child=parent_child(conn,session["parent_id"],student_id)
    if not child: conn.close(); flash("You do not have access to this student.","error"); return redirect(url_for("parent_children_page"))
    rows=conn.execute("SELECT t.id,t.name,t.is_published, COUNT(ar.id) days_opened, SUM(CASE WHEN ar.status='present' THEN 1 ELSE 0 END) present, SUM(CASE WHEN ar.status='absent' THEN 1 ELSE 0 END) absent FROM terms t JOIN sessions se ON se.id=t.session_id LEFT JOIN attendance_records ar ON ar.term_id=t.id AND ar.student_id=? WHERE se.school_id=? GROUP BY t.id ORDER BY se.id DESC,t.id DESC",(student_id,current_school_id())).fetchall()
    conn.close(); return render_template("parent_attendance.html",child=child,rows=rows)

@app.route("/parent/children/<int:student_id>/timetable")
@parent_login_required
def parent_timetable(student_id):
    conn=get_db(); child=parent_child(conn,session["parent_id"],student_id)
    if not child: conn.close(); flash("You do not have access to this student.","error"); return redirect(url_for("parent_children_page"))
    school_id=current_school_id(); school=conn.execute("SELECT COALESCE(tenant_id,CAST(id AS TEXT)) tenant_id FROM schools WHERE id=?",(school_id,)).fetchone(); tenant=school["tenant_id"] if school else str(school_id)
    version=conn.execute("SELECT * FROM timetable_versions_v2 WHERE school_id=? AND tenant_id=? AND status='PUBLISHED' ORDER BY id DESC LIMIT 1",(school_id,tenant)).fetchone()
    entries=[]
    if version:
        entries=conn.execute("SELECT te.*,ss.slot_name,ss.start_time,ss.end_time,s.name subject_name,u.name teacher_name,r.room_name,sd.day_name,sd.day_order FROM timetable_entries_v2 te JOIN schedule_slots ss ON ss.id=te.slot_id JOIN school_days_v2 sd ON sd.id=te.day_id JOIN subjects s ON s.id=te.subject_id LEFT JOIN users u ON u.id=te.teacher_id LEFT JOIN timetable_rooms_v2 r ON r.id=te.room_id WHERE te.timetable_version_id=? AND te.class_id=? AND te.school_id=? AND te.tenant_id=? ORDER BY sd.day_order,ss.slot_number",(version["id"],child["class_id"],school_id,tenant)).fetchall()
    conn.close(); return render_template("parent_timetable.html",child=child,entries=entries,version=version)

@app.route("/parent/notifications")
@parent_login_required
def parent_notifications():
    conn=get_db(); row=conn.execute("SELECT last_notification_seen_id FROM parent_accounts WHERE id=?",(session["parent_id"],)).fetchone(); seen_before=(row["last_notification_seen_id"] if row else 0) or 0; notifications=get_visible_notifications(conn,"parent",current_school_id(),100)
    if notifications: conn.execute("UPDATE parent_accounts SET last_notification_seen_id=? WHERE id=?",(notifications[0]["id"],session["parent_id"])); conn.commit()
    conn.close(); return render_template("parent_notifications.html",notifications=notifications,seen_before=seen_before)

@app.route("/parent/messages/<int:student_id>/<int:teacher_id>",methods=["GET","POST"])
@parent_login_required
def parent_message_thread(student_id,teacher_id):
    conn=get_db(); child=parent_child(conn,session["parent_id"],student_id)
    teacher=conn.execute("SELECT u.* FROM users u WHERE u.id=? AND u.school_id=? AND u.role='teacher' AND COALESCE(u.is_active,1)=1 AND (EXISTS(SELECT 1 FROM class_subjects cs WHERE cs.teacher_id=u.id AND cs.class_id=?) OR EXISTS(SELECT 1 FROM classes c WHERE c.form_teacher_id=u.id AND c.id=?))",(teacher_id,current_school_id(),child["class_id"] if child else -1,child["class_id"] if child else -1)).fetchone() if child else None
    if not child or not teacher:
        conn.close(); flash("That teacher is not authorized for this child.","error"); return redirect(url_for("parent_children_page"))
    if request.method=="POST":
        body=request.form.get("body","").strip()
        if not body or len(body)>4000: flash("Message must contain 1–4000 characters.","error")
        else:
            conn.execute("INSERT INTO parent_teacher_messages(school_id,parent_id,teacher_id,student_id,body,sender_type) VALUES (?,?,?,?,?,'parent')",(current_school_id(),session["parent_id"],teacher_id,student_id,body))
            conn.execute("INSERT INTO notifications(sender_label,school_id,target_role,title,message) VALUES (?,?,?,?,?)",(session.get("name","Parent"),current_school_id(),"teacher","New parent message",f"A parent sent you a message about {student_full_name(child)}."))
            conn.commit(); flash("Message sent.","success")
    messages=conn.execute("SELECT * FROM parent_teacher_messages WHERE school_id=? AND parent_id=? AND teacher_id=? AND student_id=? ORDER BY id",(current_school_id(),session["parent_id"],teacher_id,student_id)).fetchall()
    conn.execute("UPDATE parent_teacher_messages SET is_read=1 WHERE school_id=? AND parent_id=? AND teacher_id=? AND student_id=? AND sender_type='teacher'",(current_school_id(),session["parent_id"],teacher_id,student_id)); conn.commit(); conn.close()
    return render_template("parent_message_thread.html",child=child,teacher=teacher,messages=messages)

@app.route("/teacher/parent-messages")
@login_required("admin","sub_admin","teacher")
def teacher_parent_messages():
    conn=get_db(); school_id=current_school_id(); teacher_id=session["user_id"]
    threads=conn.execute("SELECT m.parent_id,m.student_id,m.teacher_id,MAX(m.id) latest_id,MAX(m.created_at) latest_at,p.name parent_name,s.first_name||' '||s.last_name student_name,c.name class_name,SUM(CASE WHEN m.sender_type='parent' AND m.is_read=0 THEN 1 ELSE 0 END) unread FROM parent_teacher_messages m JOIN parent_accounts p ON p.id=m.parent_id JOIN students s ON s.id=m.student_id JOIN classes c ON c.id=s.class_id WHERE m.school_id=? AND m.teacher_id=? GROUP BY m.parent_id,m.student_id,m.teacher_id ORDER BY latest_id DESC",(school_id,teacher_id)).fetchall()
    conn.close(); return render_template("teacher_parent_messages.html",threads=threads)

@app.route("/teacher/parent-messages/<int:parent_id>/<int:student_id>",methods=["GET","POST"])
@login_required("admin","sub_admin","teacher")
def teacher_parent_thread(parent_id,student_id):
    conn=get_db(); school_id=current_school_id(); teacher_id=session["user_id"]
    child=conn.execute("SELECT s.*,c.name class_name FROM students s JOIN classes c ON c.id=s.class_id WHERE s.id=? AND c.school_id=?",(student_id,school_id)).fetchone()
    parent=conn.execute("SELECT p.* FROM parent_accounts p JOIN parent_students ps ON ps.parent_id=p.id WHERE p.id=? AND ps.student_id=? AND p.school_id=?",(parent_id,student_id,school_id)).fetchone()
    authorized=bool(child and parent and (conn.execute("SELECT 1 FROM class_subjects WHERE teacher_id=? AND class_id=?",(teacher_id,child["class_id"])).fetchone() or conn.execute("SELECT 1 FROM classes WHERE id=? AND form_teacher_id=?",(child["class_id"],teacher_id)).fetchone() or session.get("role") in ("admin","sub_admin")))
    if not authorized:
        conn.close(); flash("You are not authorized to access this conversation.","error"); return redirect(url_for("teacher_parent_messages"))
    if request.method=="POST":
        body=request.form.get("body","").strip()
        if body and len(body)<=4000:
            conn.execute("INSERT INTO parent_teacher_messages(school_id,parent_id,teacher_id,student_id,body,sender_type,is_read) VALUES (?,?,?,?,?,'teacher',1)",(school_id,parent_id,teacher_id,student_id,body))
            conn.execute("INSERT INTO notifications(sender_label,school_id,target_role,title,message) VALUES (?,?,?,?,?)",(session.get("name","Teacher"),school_id,"parent","Teacher replied",f"Your teacher replied about {student_full_name(child)}."))
            conn.commit(); flash("Reply sent.","success")
    messages=conn.execute("SELECT * FROM parent_teacher_messages WHERE school_id=? AND parent_id=? AND teacher_id=? AND student_id=? ORDER BY id",(school_id,parent_id,teacher_id,student_id)).fetchall()
    conn.execute("UPDATE parent_teacher_messages SET is_read=1 WHERE school_id=? AND parent_id=? AND teacher_id=? AND student_id=? AND sender_type='parent'",(school_id,parent_id,teacher_id,student_id)); conn.commit(); conn.close()
    return render_template("teacher_parent_thread.html",parent=parent,child=child,messages=messages)


@app.route("/students/<int:student_id>/profile")
@login_required()
def student_profile(student_id):
    conn = get_db()
    student = student_in_school(conn, student_id)
    if not student:
        conn.close()
        flash("Student not found.", "error")
        return redirect(url_for("dashboard"))
    if session["role"] not in ("admin", "sub_admin") and student["class_id"] not in form_teacher_class_ids(conn, session["user_id"]):
        conn.close()
        flash("You don't have access to view this student's profile.", "error")
        return redirect(url_for("dashboard"))
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (student["class_id"],)).fetchone()
    enrollment_history = conn.execute(
        "SELECT e.*, s.name as session_name, c.name as class_name FROM enrollments e "
        "JOIN sessions s ON s.id=e.session_id JOIN classes c ON c.id=e.class_id "
        "WHERE e.student_id=? ORDER BY s.id", (student_id,)
    ).fetchall()
    conn.close()
    return render_template(
        "student_profile.html", student=student, class_row=class_row,
        student_full_name=student_full_name, enrollment_history=enrollment_history,
    )


def _can_manage_student(conn, student):
    if session["role"] in ("admin", "sub_admin") or student["class_id"] in form_teacher_class_ids(conn, session["user_id"]):
        return True
    try:
        return any(r["role"] == "Registrar / Admissions Officer" for r in active_role_assignments(conn, session["user_id"], current_school_id()))
    except Exception:
        return False


@app.route("/students/<int:student_id>/photo")
@login_required()
def student_photo(student_id):
    conn = get_db()
    student = student_in_school(conn, student_id)
    if not student or not _can_manage_student(conn, student):
        conn.close()
        return "", 404
    filename = student["photo_filename"]
    conn.close()
    if not filename:
        return "", 404
    return fs_http.serve(STORAGE, NS_STUDENT_PHOTOS, filename)


@app.route("/students/<int:student_id>/photo/upload", methods=["POST"])
@login_required()
def upload_student_photo(student_id):
    conn = get_db()
    student = student_in_school(conn, student_id)
    if not student or not _can_manage_student(conn, student):
        conn.close()
        flash("You don't have access to manage this student's profile.", "error")
        return redirect(url_for("dashboard"))
    file = request.files.get("photo")
    if not file or not file.filename:
        conn.close()
        flash("Please choose an image file to upload.", "error")
        return redirect(url_for("student_profile", student_id=student_id))
    size_error = _reject_oversize(file, "passport") or _verify_image(file, 500 * 1024, "Passport photograph")
    if size_error:
        conn.close(); flash(size_error, "error"); return redirect(url_for("student_profile", student_id=student_id))
    ext = file.filename.rsplit(".", 1)[-1].lower() if "." in file.filename else ""
    if ext not in ALLOWED_LOGO_EXTENSIONS:
        conn.close()
        flash("Passport photo must be a PNG, JPG, or GIF image.", "error")
        return redirect(url_for("student_profile", student_id=student_id))
    new_filename = f"student_{student_id}.jpg"
    try:
        file.stream.seek(0)
        photo_bytes = fit_passport(file.read())      # V107: one 4:5 passport frame for everyone
    except Exception:
        conn.close(); flash("That file could not be read as an image.", "error"); return redirect(url_for("student_profile", student_id=student_id))
    store_error = _storage_put(NS_STUDENT_PHOTOS, new_filename, photo_bytes, "image/jpeg")
    if store_error:
        conn.close(); flash(store_error, "error"); return redirect(url_for("student_profile", student_id=student_id))
    old_filename = student["photo_filename"]
    conn.execute("UPDATE students SET photo_filename=? WHERE id=?", (new_filename, student_id))
    conn.commit()
    conn.close()
    if old_filename and old_filename != new_filename:
        _storage_delete(NS_STUDENT_PHOTOS, old_filename)
    flash("Passport photo updated.", "success")
    return redirect(url_for("student_profile", student_id=student_id))


@app.route("/students/<int:student_id>/photo/remove", methods=["POST"])
@login_required()
def remove_student_photo(student_id):
    conn = get_db()
    student = student_in_school(conn, student_id)
    if not student or not _can_manage_student(conn, student):
        conn.close()
        flash("You don't have access to manage this student's profile.", "error")
        return redirect(url_for("dashboard"))
    if student["photo_filename"]:
        conn.execute("UPDATE students SET photo_filename=NULL WHERE id=?", (student_id,))
        conn.commit()
        _storage_delete(NS_STUDENT_PHOTOS, student["photo_filename"])
        flash("Passport photo removed.", "success")
    conn.close()
    return redirect(url_for("student_profile", student_id=student_id))


@app.route("/students/<int:student_id>/set_login", methods=["POST"])
@login_required()
def set_student_login(student_id):
    conn = get_db()
    student = student_in_school(conn, student_id)
    if not student or not _can_manage_student(conn, student):
        conn.close()
        flash("You don't have access to manage this student's login.", "error")
        return redirect(url_for("dashboard"))
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    if not username:
        conn.close()
        flash("Username is required.", "error")
        return redirect(url_for("student_profile", student_id=student_id))
    if password and len(password) < 6:
        conn.close()
        flash("Password must be at least 6 characters.", "error")
        return redirect(url_for("student_profile", student_id=student_id))
    import profile_core as _pc
    username = username.lower()
    if not re.fullmatch(r"[a-z0-9._\-]{3,40}", username):
        conn.close()
        flash("Username must be 3-40 characters: letters, numbers, dot, underscore or hyphen.", "error")
        return redirect(url_for("student_profile", student_id=student_id))
    # A username must never look like another student's admission/register number in this school (login would be ambiguous).
    if conn.execute("SELECT 1 FROM students s JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.id<>? AND (LOWER(TRIM(s.admission_no))=? OR LOWER(TRIM(COALESCE(s.register_no,'')))=?)",
                    (current_school_id(), student_id, username, username)).fetchone():
        conn.close()
        flash("That username matches another student's Admission/Register No. Choose a different one.", "error")
        return redirect(url_for("student_profile", student_id=student_id))
    try:
        conn.execute("BEGIN IMMEDIATE")
        if password:
            conn.execute(
                "UPDATE students SET username=?, password_hash=?, failed_logins=0, locked_until=NULL WHERE id=?",
                (username, generate_password_hash(password), student_id),
            )
        else:
            conn.execute("UPDATE students SET username=? WHERE id=?", (username, student_id))
        _pc.audit(conn, {"type": "staff", "id": session.get("user_id"), "name": session.get("name"), "role": _actor_role_label(),
                         "school_id": current_school_id(), "tenant_id": session.get("tenant_id")},
                  "student_login_set" if password else "student_username_set", "student", student_id,
                  {"username": [student["username"], username], "password_reset": bool(password)}, ip=request.remote_addr)
        conn.commit()
        flash("Student login saved. On first login the student needs the Class Login Code." if not student["first_login_completed_at"] else "Student login saved.", "success")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("That username is already taken by another student.", "error")
    except Exception:
        conn.rollback()
        app.logger.exception("set_student_login failed")
        flash("The login could not be saved. Please try again.", "error")
    conn.close()
    return redirect(url_for("student_profile", student_id=student_id))


@app.route("/students/<int:student_id>/remove_login", methods=["POST"])
@login_required()
def remove_student_login(student_id):
    conn = get_db()
    student = student_in_school(conn, student_id)
    if not student or not _can_manage_student(conn, student):
        conn.close()
        flash("You don't have access to manage this student's login.", "error")
        return redirect(url_for("dashboard"))
    conn.execute("UPDATE students SET username=NULL, password_hash=NULL, first_login_completed_at=NULL WHERE id=?", (student_id,))
    import profile_core as _pc
    _pc.audit(conn, {"type": "staff", "id": session.get("user_id"), "name": session.get("name"), "role": _actor_role_label(),
                     "school_id": current_school_id(), "tenant_id": session.get("tenant_id")}, "student_login_removed", "student", student_id, {"username": student["username"]}, ip=request.remote_addr)
    conn.commit()
    conn.close()
    flash("Student login removed.", "success")
    return redirect(url_for("student_profile", student_id=student_id))


@app.route("/admin/students/csv_template")
@login_required("admin", "sub_admin")
def students_csv_template():
    content = (
        "admission_no,first_name,last_name,other_names,gender,class_name,date_of_birth,religion,parent_name,parent_address,parent_email,parent_phone,parent_relationship\n"
        "010,Fatima,Bello,Amina,F,JSS1A,2012-05-14,Christian,Mr Bello,12 Ahmadu Bello Way,parent@example.com,08012345678,Father\n"
    )
    buf = io.BytesIO(content.encode("utf-8"))
    return send_file(buf, mimetype="text/csv", as_attachment=True, download_name="students_template.csv")


@app.route("/admin/students/bulk_upload", methods=["POST"])
@login_required("admin", "sub_admin")
def students_bulk_upload():
    """V104: validate EVERY row first; save nothing unless the whole file is valid (no half imports, nothing overwritten)."""
    file = request.files.get("csv_file")
    if not file or file.filename == "":
        flash("Please choose a CSV file to upload.", "error")
        return redirect(url_for("admin_students"))

    conn = get_db()
    school_id = current_school_id()
    classes_by_name = {row["name"].strip().lower(): row["id"] for row in conn.execute("SELECT id, name FROM classes WHERE school_id=?", (school_id,)).fetchall()}
    try:
        rows, ignored = csvi.read_table(file, required=("admission_no", "first_name", "last_name", "class_name", "gender", "date_of_birth"),
                                        optional=("other_names", "religion", "parent_name", "parent_address",
                                                  "parent_email", "parent_phone", "parent_relationship"))
    except csvi.CsvProblem as exc:
        conn.close()
        flash(f"Import not done: {exc}", "error")
        return redirect(url_for("admin_students"))

    allowed, message, _state = plan_limit_check(conn, school_id, "students", 0)
    if not allowed:
        conn.close()
        flash(message, "error")
        return redirect(url_for("admin_students"))
    school = get_school(conn, school_id)
    tenant_id = school["tenant_id"] if school else current_tenant_id()
    plan = subscription_plan_for_school(conn, school)
    current_usage = school_plan_usage(conn, school_id)["students"]
    student_limit = plan["max_students"] if plan and "max_students" in plan.keys() else None

    errors, ready, seen = [], [], {}
    for n, row in rows:
        before = len(errors)
        adm, fn, ln = row.get("admission_no", ""), row.get("first_name", ""), row.get("last_name", "")
        for col, val in (("admission_no", adm), ("first_name", fn), ("last_name", ln), ("class_name", row.get("class_name", ""))):
            if not val:
                errors.append(f"Row {n}, column {col}: required but empty")
        if row.get("__extra__"):
            errors.append(f"Row {n}: has more values than headings (put values that contain commas in quotes)")
        class_id = classes_by_name.get((row.get("class_name") or "").strip().lower())
        if row.get("class_name") and not class_id:
            errors.append(f"Row {n}, column class_name: class '{row['class_name']}' does not exist - create it first or fix the spelling")
        gender, e1 = csvi.v_gender(row.get("gender", ""))
        dob, e2 = csvi.v_date(row.get("date_of_birth", ""))
        pemail, e3 = csvi.v_email(row.get("parent_email", ""))
        pphone, e4 = csvi.v_phone(row.get("parent_phone", ""))
        if not (row.get("gender") or "").strip() and not e1: e1 = "gender is required - use M or F"          # V107: compulsory
        if not (row.get("date_of_birth") or "").strip() and not e2: e2 = "date of birth is required - use YYYY-MM-DD"   # V107: compulsory
        for col, e in (("gender", e1), ("date_of_birth", e2), ("parent_email", e3), ("parent_phone", e4)):
            if e:
                errors.append(f"Row {n}, column {col}: {e}")
        if adm and class_id:
            key = (class_id, adm.lower())
            if key in seen:
                errors.append(f"Row {n}, column admission_no: '{adm}' is repeated in this file for class '{row['class_name']}' (first on row {seen[key]})")
            else:
                seen[key] = n
                if conn.execute("SELECT 1 FROM students WHERE class_id=? AND LOWER(TRIM(admission_no))=LOWER(?)", (class_id, adm)).fetchone():
                    errors.append(f"Row {n}, column admission_no: '{adm}' already exists in class '{row['class_name']}' (the same number is allowed in a different class)")
        if len(errors) == before:
            ready.append((adm, fn, ln, row.get("other_names") or None, gender, class_id, dob, row.get("religion") or None, row.get("parent_name") or None,
                          row.get("parent_address") or None, pemail, pphone, row.get("parent_relationship") or None))
    if not errors and student_limit is not None and current_usage + len(ready) > student_limit:
        errors.append(f"Your plan allows {student_limit} students; this file would take you to {current_usage + len(ready)}")
    if errors:
        conn.close()
        flash(f"No students were imported - nothing was changed. {len(errors)} problem(s) to fix: {csvi.summarize(errors)}", "error")
        return redirect(url_for("admin_students"))
    try:
        for (adm, fn, ln, other, gender, class_id, dob, religion, pn, pa, pe, pp, pr) in ready:
            cur = insert_execute(conn, 
                "INSERT INTO students (school_id, tenant_id, admission_no, first_name, last_name, other_names, gender, "
                "class_id, date_of_birth, religion, parent_name, parent_address, parent_email, parent_phone, parent_relationship) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (school_id, tenant_id, adm, fn, ln, other, gender, class_id, dob, religion, pn, pa, pe, pp, pr))
            upsert_enrollment(conn, cur.lastrowid, class_id)
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        flash("The import could not be completed, so nothing was saved. Please check the file and try again.", "error")
        return redirect(url_for("admin_students"))
    conn.close()
    flash(f"Imported {len(ready)} student(s) successfully." + (f" (Ignored columns that are not part of the template: {', '.join(ignored)}.)" if ignored else ""), "success")
    return redirect(url_for("admin_students"))


@app.route("/admin/teachers", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_teachers():
    conn = get_db()
    school_id = current_school_id()
    if not require_scoped_permission("manage_users"):
        conn.close()
        flash("You do not have permission to manage teachers.", "error")
        return redirect(url_for("dashboard"))
    if request.method == "POST":
        allowed, message, _state = plan_limit_check(conn, school_id, "teachers", 1)
        if not allowed:
            conn.close()
            flash(message, "error")
            return redirect(url_for("admin_teachers"))
        name = request.form["name"].strip()
        username = " ".join(request.form["username"].strip().split())
        email = request.form.get("email", "").strip() or None
        phone = request.form.get("phone", "").strip() or None
        password = request.form["password"]
        staff_id_val = " ".join((request.form.get("staff_id") or "").split())[:40]     # V104: Staff / Employee ID is required when registering staff
        rbac_role=request.form.get("rbac_role","Teacher").strip()
        if rbac_role not in ROLE_CATALOG or rbac_role == "School Admin": rbac_role="Teacher"
        position={"Principal":"principal","Vice Principal":"vice_principal","Head Teacher":"principal","Class Teacher / Form Teacher":"form_teacher","Form Teacher":"form_teacher","Class Teacher":"form_teacher","Examination/Result Officer":"exam_officer","Examination Officer":"exam_officer","Vice Principal / Deputy Principal":"vice_principal"}.get(rbac_role)
        _dob, _gen, _ierrs = identity_errors(request.form, min_age=14)
        if _ierrs:
            for _e in _ierrs:
                flash(_e, "error")
        elif not staff_id_val:
            flash("Staff / Employee ID is required.", "error")
        elif conn.execute("SELECT 1 FROM users WHERE school_id=? AND LOWER(staff_id)=LOWER(?)", (school_id, staff_id_val)).fetchone():
            flash(f"Staff / Employee ID '{staff_id_val}' is already used by another staff member in this school.", "error")
        elif email and conn.execute("SELECT 1 FROM users WHERE LOWER(email)=LOWER(?)", (email,)).fetchone():
            flash("That email is already in use by another account.", "error")
        elif phone and conn.execute("SELECT 1 FROM users WHERE phone=?", (phone,)).fetchone():
            flash("That phone number is already in use by another account.", "error")
        elif conn.execute("SELECT 1 FROM users WHERE LOWER(username)=LOWER(?)", (username,)).fetchone():
            flash("That username is already taken.", "error")
        else:
            try:
                tenant=conn.execute("SELECT tenant_id FROM schools WHERE id=?",(school_id,)).fetchone()["tenant_id"]
                cur=insert_execute(conn, "INSERT INTO users (school_id,tenant_id,name,username,email,phone,password_hash,role,position,rbac_role) VALUES (?,?,?,?,?,?,?,?,?,?)",(school_id,tenant,name,username,email,phone,generate_password_hash(password),"teacher",position,rbac_role))
                conn.execute("UPDATE users SET staff_id=?, date_of_birth=?, gender=? WHERE id=?", (staff_id_val, _dob, _gen, cur.lastrowid))
                ra=insert_execute(conn, "INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All',?,'active',?,?,CURRENT_TIMESTAMP)",(cur.lastrowid,school_id,tenant,rbac_role,session.get("user_id"),session.get("user_id"))).lastrowid
                for perm in ROLE_CATALOG.get(rbac_role,[]): conn.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)",(ra,perm))
                conn.commit()
                flash(f"Teacher '{name}' added.", "success")
            except sqlite3.IntegrityError as exc:
                conn.rollback()
                app.logger.warning("Teacher creation rejected by database constraint: %s", exc)
                flash("That username, email or phone number is already in use.", "error")
            except Exception:
                conn.rollback()
                app.logger.exception("Teacher creation failed")
                flash("The teacher account could not be saved. Please check the details and try again.", "error")
    teachers = conn.execute("SELECT * FROM users WHERE role='teacher' AND school_id=? ORDER BY name", (school_id,)).fetchall()
    # V112 (v106 page): "Subjects / Classes" per staff member, from the real class_subjects / form-teacher assignments
    assign = {}
    for r in conn.execute("SELECT cs.teacher_id, sub.name AS subject, c.name AS class_name FROM class_subjects cs JOIN subjects sub ON sub.id=cs.subject_id JOIN classes c ON c.id=cs.class_id WHERE c.school_id=? AND cs.teacher_id IS NOT NULL ORDER BY sub.name, c.name", (school_id,)).fetchall():
        e = assign.setdefault(r["teacher_id"], {"subjects": [], "classes": []})
        if r["subject"] not in e["subjects"]: e["subjects"].append(r["subject"])
        if r["class_name"] not in e["classes"]: e["classes"].append(r["class_name"])
    for r in conn.execute("SELECT form_teacher_id, name FROM classes WHERE school_id=? AND form_teacher_id IS NOT NULL", (school_id,)).fetchall():
        e = assign.setdefault(r["form_teacher_id"], {"subjects": [], "classes": []}); e.setdefault("form", []).append(r["name"])
    conn.close()
    return render_template("admin_teachers.html", teachers=teachers, assign=assign, rbac_roles=assignable_roles(), position_labels=POSITION_LABELS)


@app.route("/admin/teachers/<int:teacher_id>/contact", methods=["POST"])
@login_required("admin", "sub_admin")
def update_teacher_contact(teacher_id):
    if not require_scoped_permission("manage_users"):
        flash("You do not have permission to manage this teacher.", "error")
        return redirect(url_for("admin_teachers"))
    conn = get_db()
    if not teacher_in_school(conn, teacher_id):
        conn.close()
        flash("Teacher not found.", "error")
        return redirect(url_for("admin_teachers"))
    email = request.form.get("email", "").strip() or None
    phone = request.form.get("phone", "").strip() or None
    if email and conn.execute("SELECT 1 FROM users WHERE LOWER(email)=LOWER(?) AND id!=?", (email, teacher_id)).fetchone():
        conn.close()
        flash("That email is already in use by another account.", "error")
        return redirect(url_for("admin_teachers"))
    if phone and conn.execute("SELECT 1 FROM users WHERE phone=? AND id!=?", (phone, teacher_id)).fetchone():
        conn.close()
        flash("That phone number is already in use by another account.", "error")
        return redirect(url_for("admin_teachers"))
    conn.execute("UPDATE users SET email=?, phone=? WHERE id=?", (email, phone, teacher_id))
    conn.commit()
    conn.close()
    flash("Contact info updated.", "success")
    return redirect(url_for("admin_teachers"))


@app.route("/admin/teachers/<int:teacher_id>/delete", methods=["POST"])
@login_required("admin", "sub_admin")
def delete_teacher(teacher_id):
    if not require_scoped_permission("manage_users"):
        flash("You do not have permission to manage this teacher.", "error")
        return redirect(url_for("admin_teachers"))
    conn = get_db()
    if not teacher_in_school(conn, teacher_id):
        conn.close()
        flash("Teacher not found.", "error")
        return redirect(url_for("admin_teachers"))
    conn.execute("UPDATE classes SET form_teacher_id=NULL WHERE form_teacher_id=?", (teacher_id,))
    conn.execute("UPDATE class_subjects SET teacher_id=NULL WHERE teacher_id=?", (teacher_id,))
    conn.execute("DELETE FROM users WHERE id=? AND role='teacher'", (teacher_id,))
    conn.commit()
    conn.close()
    flash("Teacher removed. Any classes/subjects they were assigned to are now unassigned.", "success")
    return redirect(url_for("admin_teachers"))


@app.route("/admin/teachers/<int:teacher_id>/set_position", methods=["POST"])
@login_required("admin", "sub_admin")
def set_teacher_position(teacher_id):
    if not require_scoped_permission("manage_users"):
        flash("You do not have permission to manage this teacher.", "error")
        return redirect(url_for("admin_teachers"))
    conn = get_db()
    if not teacher_in_school(conn, teacher_id):
        conn.close()
        flash("Teacher not found.", "error")
        return redirect(url_for("admin_teachers"))
    rbac_role=request.form.get("rbac_role","Teacher").strip()
    if rbac_role not in ROLE_CATALOG or rbac_role == "School Admin":
        conn.close(); flash("Not a valid RBAC role.","error"); return redirect(url_for("admin_teachers"))
    try:
        prev, _new = apply_active_role(conn, teacher_id, current_school_id(), rbac_role, session.get("user_id"), session.get("name"),
                                       reason=(request.form.get("reason") or "Role changed by School Admin")[:200])
        conn.commit()
        flash(f"Role changed from {prev} to {rbac_role}. It is active immediately.", "success")
    except ValueError as exc:
        conn.rollback(); flash(str(exc), "error")
    except Exception:
        conn.rollback(); app.logger.exception("Role change failed for user %s", teacher_id)
        flash("The role could not be changed. Please try again.", "error")
    finally:
        conn.close()
    return redirect(url_for("admin_teachers"))


POSITION_FOR_ROLE = {
    "Principal": "principal", "Vice Principal": "vice_principal", "Head Teacher": "principal",
    "Class Teacher / Form Teacher": "form_teacher", "Form Teacher": "form_teacher", "Class Teacher": "form_teacher",
    "Examination/Result Officer": "exam_officer", "Examination Officer": "exam_officer",
    "Vice Principal / Deputy Principal": "vice_principal",
}


def apply_active_role(conn, user_id, school_id, new_role, actor_id, actor_name, reason="Role changed by School Admin", action="role_changed"):
    """Make `new_role` the staff member's ACTIVE role immediately.

    * users.rbac_role / position are updated,
    * the previous primary assignment is closed (history kept) and a new ACTIVE assignment is created with the
      role's permissions, so the permission system (which reads active assignments) sees the change at once,
    * the change is written to both the role audit table and the protected audit history.
    No Super Admin approval is involved; this runs entirely inside the School Admin's own school.
    Returns (previous_role, new_role). The caller commits."""
    import profile_core as _pc
    user = conn.execute("SELECT id, rbac_role, position, tenant_id FROM users WHERE id=? AND school_id=?", (user_id, school_id)).fetchone()
    if not user:
        raise ValueError("User not found in this school.")
    if new_role not in ROLE_CATALOG or new_role == "School Admin":
        raise ValueError("That role cannot be assigned here.")
    tenant = user["tenant_id"] or (conn.execute("SELECT tenant_id FROM schools WHERE id=?", (school_id,)).fetchone() or [None])[0]
    prev = user["rbac_role"] or "Teacher"
    position = POSITION_FOR_ROLE.get(new_role, user["position"] if prev == new_role else (user["position"] if user["position"] in ("subject_teacher",) and new_role in ("Teacher", "Subject Teacher") else None))
    conn.execute("UPDATE users SET rbac_role=?, position=? WHERE id=? AND school_id=?", (new_role, position, user_id, school_id))
    old = conn.execute("SELECT id, role FROM role_assignments WHERE user_id=? AND school_id=? AND status='active' ORDER BY id DESC", (user_id, school_id)).fetchall()
    primary = old[0] if old else None
    if primary and primary["role"] == new_role:
        aid = primary["id"]
        conn.execute("DELETE FROM role_assignment_permissions WHERE assignment_id=?", (aid,))
    else:
        if primary:
            conn.execute("UPDATE role_assignments SET status='revoked', updated_at=CURRENT_TIMESTAMP WHERE id=?", (primary["id"],))
        aid = insert_execute(conn, 
            "INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at,reason) "
            "VALUES (?,?,?, 'All', ?, 'active', ?, ?, CURRENT_TIMESTAMP, ?)", (user_id, school_id, tenant, new_role, actor_id, actor_id, reason)).lastrowid
    for perm in ROLE_CATALOG[new_role]:
        conn.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (aid, perm))
    conn.execute(
        "INSERT INTO role_assignment_audit(assignment_id,user_id,school_id,actor_user_id,actor_name,action,previous_role,new_role,approval_status,reason) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)", (aid, user_id, school_id, actor_id, actor_name, action, prev, new_role, "active_immediately", reason))
    _pc.audit(conn, {"type": "staff", "id": actor_id, "name": actor_name, "role": "School Admin", "school_id": school_id, "tenant_id": tenant},
              action, "staff", user_id, {"role": [prev, new_role], "active": True, "reason": reason}, ip=request.remote_addr if request else None)
    return prev, new_role


@app.before_request
def _refresh_staff_identity():
    """Keep the session in step with the database on every request: a role change, a deactivation or a move takes
    effect immediately instead of at the next login."""
    uid = session.get("user_id")
    if not uid or request.endpoint in ("static", "logout"):
        return None
    try:
        conn = get_db()
        try:
            row = conn.execute("SELECT id, name, role, position, rbac_role, school_id, is_active FROM users WHERE id=?", (uid,)).fetchone()
        finally:
            conn.close()
    except Exception:
        app.logger.exception("Could not refresh the staff session")
        return None
    if not row or not row["is_active"] or row["school_id"] != session.get("school_id"):
        session.clear()
        return _ended_session_response("Your session has ended. Please sign in again.")
    if row["role"] == "teacher" and not (row["rbac_role"] or "").strip():
        # Staff who joined before role assignments existed (or whose signup predates them) get the default Teacher role once.
        try:
            conn = get_db()
            try:
                if not conn.execute("SELECT 1 FROM role_assignments WHERE user_id=? AND school_id=?", (row["id"], row["school_id"])).fetchone():
                    apply_active_role(conn, row["id"], row["school_id"], "Teacher", None, "System", reason="Default role for existing staff", action="role_assigned_default")
                    conn.commit()
                    row = conn.execute("SELECT id, name, role, position, rbac_role, school_id, is_active FROM users WHERE id=?", (uid,)).fetchone()
            finally:
                conn.close()
        except Exception:
            app.logger.exception("Could not provision the default Teacher role for user %s", uid)
    session["role"] = row["role"]
    session["position"] = row["position"]
    session["rbac_role"] = row["rbac_role"]
    session["name"] = row["name"]
    return None


@app.route("/admin/teachers/<int:teacher_id>/toggle_active", methods=["POST"])
@login_required("admin", "sub_admin")
def toggle_teacher_active(teacher_id):
    if not require_scoped_permission("manage_users"):
        flash("You do not have permission to manage this teacher.", "error")
        return redirect(url_for("admin_teachers"))
    conn = get_db()
    teacher = teacher_in_school(conn, teacher_id)
    if not teacher:
        conn.close()
        flash("Teacher not found.", "error")
        return redirect(url_for("admin_teachers"))
    new_status = 0 if teacher["is_active"] else 1
    conn.execute("UPDATE users SET is_active=? WHERE id=?", (new_status, teacher_id))
    conn.commit()
    conn.close()
    flash("Account deactivated. They can no longer sign in." if not new_status else "Account reactivated.", "success")
    return redirect(url_for("admin_teachers"))


@app.route("/admin/teachers/<int:teacher_id>/reset_password", methods=["POST"])
@login_required("admin", "sub_admin")
def admin_reset_teacher_password(teacher_id):
    if not require_scoped_permission("manage_users"):
        flash("You do not have permission to manage this teacher.", "error")
        return redirect(url_for("admin_teachers"))
    conn = get_db()
    teacher = teacher_in_school(conn, teacher_id)
    if not teacher:
        conn.close()
        flash("Teacher not found.", "error")
        return redirect(url_for("admin_teachers"))
    new_password = secrets.token_urlsafe(6)
    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_password), teacher_id))
    conn.commit()
    conn.close()
    flash(
        f"Password reset for {teacher['name']} (username: {teacher['username']}). "
        f"New temporary password: {new_password} — share this with them securely; "
        f"they can change it themselves afterward from Change Password.",
        "success",
    )
    return redirect(url_for("admin_teachers"))


# ---------- sub-admin management (main admin only) ----------

@app.route("/admin/subadmins", methods=["GET", "POST"])
@login_required("admin")
def admin_subadmins():
    conn = get_db()
    school_id = current_school_id()
    if request.method == "POST":
        name = request.form["name"].strip()
        username = request.form["username"].strip()
        password = request.form["password"]
        try:
            conn.execute(
                "INSERT INTO users (school_id, name, username, password_hash, role) VALUES (?,?,?,?, 'sub_admin')",
                (school_id, name, username, generate_password_hash(password)),
            )
            conn.commit()
            flash(f"Sub-Admin '{name}' added.", "success")
        except Exception:
            flash("That username is already taken.", "error")
    subadmins = conn.execute(
        "SELECT * FROM users WHERE role='sub_admin' AND school_id=? ORDER BY name", (school_id,)
    ).fetchall()
    conn.close()
    return render_template("admin_subadmins.html", subadmins=subadmins)


@app.route("/admin/subadmins/<int:user_id>/delete", methods=["POST"])
@login_required("admin")
def delete_subadmin(user_id):
    conn = get_db()
    conn.execute("DELETE FROM users WHERE id=? AND role='sub_admin' AND school_id=?", (user_id, current_school_id()))
    conn.commit()
    conn.close()
    flash("Sub-Admin removed.", "success")
    return redirect(url_for("admin_subadmins"))


@app.route("/admin/subadmins/<int:user_id>/reset_password", methods=["POST"])
@login_required("admin")
def reset_subadmin_password(user_id):
    conn = get_db()
    sub = conn.execute(
        "SELECT * FROM users WHERE id=? AND role='sub_admin' AND school_id=?", (user_id, current_school_id())
    ).fetchone()
    if not sub:
        conn.close()
        flash("Sub-Admin not found.", "error")
        return redirect(url_for("admin_subadmins"))
    new_password = secrets.token_urlsafe(6)
    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_password), user_id))
    conn.commit()
    conn.close()
    flash(
        f"Password reset for {sub['name']} (username: {sub['username']}). "
        f"New temporary password: {new_password} — share this with them securely.",
        "success",
    )
    return redirect(url_for("admin_subadmins"))


@app.route("/admin/grading", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_grading():
    conn = get_db()
    school_id = current_school_id()
    review = None
    proposed = None
    if request.method == "POST":
        ca1 = float(request.form["ca1_max"])
        ca2 = float(request.form["ca2_max"])
        ca3 = float(request.form.get("ca3_max") or 0)   # 0 = CA3 not used
        exam = float(request.form["exam_max"])
        problems = grading_problems(conn, school_id, ca1, ca2, ca3, exam)
        if problems:
            flash(" ".join(problems), "error")
        else:
            affected = grading_affected_scores(conn, school_id, ca1, ca2, ca3, exam)
            confirmed = request.form.get("confirm_override") == "1"
            if affected["count"] and not confirmed:
                # Don't save yet — show what would be left exceeding the new
                # maximums and ask an authorized user to explicitly confirm.
                # Nothing is deleted, capped, or overwritten by looking at this.
                review = affected
                proposed = {"ca1_max": ca1, "ca2_max": ca2, "ca3_max": ca3, "exam_max": exam}
            else:
                old_config = get_grading_config(conn)
                conn.execute("UPDATE grading_config SET ca1_max=?, ca2_max=?, ca3_max=?, exam_max=? WHERE school_id=?",
                             (ca1, ca2, ca3, exam, school_id))
                record_grading_config_change(conn, school_id, old_config, ca1, ca2, ca3, exam, affected,
                                              session.get("user_id"), session.get("name"))
                conn.commit()
                msg = "Grading weights updated."
                if abs(ca1 + ca2 + ca3 + exam - 100) > 0.001:
                    msg += f" Note: the maximums add up to {ca1 + ca2 + ca3 + exam:g}, not 100."
                if affected["count"]:
                    msg += (f" {affected['count']} saved score(s) now exceed one of the new maximums — they were "
                            "kept exactly as entered and will need review/correction; they were not changed.")
                flash(msg, "success")
    config = get_grading_config(conn)
    scale = conn.execute("SELECT * FROM grade_scale WHERE school_id=? ORDER BY min_score DESC", (school_id,)).fetchall()
    history = conn.execute(
        "SELECT * FROM grading_config_audit WHERE school_id=? ORDER BY changed_at DESC, id DESC LIMIT 10",
        (school_id,)).fetchall()
    conn.close()
    return render_template("admin_grading.html", config=config, scale=scale, review=review, proposed=proposed, history=history)


@app.route("/admin/grading/scale/add", methods=["POST"])
@login_required("admin", "sub_admin")
def add_grade_scale():
    conn = get_db()
    try:
        lo, hi = float(request.form["min_score"]), float(request.form["max_score"])
        problems = grade_band_problems(conn, current_school_id(), request.form["grade"], lo, hi)
        if problems:
            flash(" ".join(problems), "error")
            conn.close()
            return redirect(url_for("admin_grading"))
        conn.execute(
            "INSERT INTO grade_scale (school_id, grade, min_score, max_score, remark) VALUES (?,?,?,?,?)",
            (current_school_id(), request.form["grade"].strip(), lo, hi, request.form.get("remark", "").strip()),
        )
        conn.commit()
        flash("Grade band added.", "success")
    except Exception:
        flash("Couldn't add that grade band — check the values entered.", "error")
    conn.close()
    return redirect(url_for("admin_grading"))


@app.route("/admin/grading/scale/<int:scale_id>/edit", methods=["POST"])
@login_required("admin", "sub_admin")
def edit_grade_scale(scale_id):
    conn = get_db()
    try:
        lo, hi = float(request.form["min_score"]), float(request.form["max_score"])
        problems = grade_band_problems(conn, current_school_id(), request.form["grade"], lo, hi, exclude_id=scale_id)
        if problems:
            flash(" ".join(problems), "error")
            conn.close()
            return redirect(url_for("admin_grading"))
        conn.execute(
            "UPDATE grade_scale SET grade=?, min_score=?, max_score=?, remark=? WHERE id=? AND school_id=?",
            (request.form["grade"].strip(), lo, hi, request.form.get("remark", "").strip(), scale_id, current_school_id()),
        )
        conn.commit()
        flash("Grade band updated.", "success")
    except Exception:
        flash("Couldn't update that grade band — check the values entered.", "error")
    conn.close()
    return redirect(url_for("admin_grading"))


@app.route("/admin/grading/scale/<int:scale_id>/delete", methods=["POST"])
@login_required("admin", "sub_admin")
def delete_grade_scale(scale_id):
    conn = get_db()
    conn.execute("DELETE FROM grade_scale WHERE id=? AND school_id=?", (scale_id, current_school_id()))
    conn.commit()
    conn.close()
    flash("Grade band deleted.", "success")
    return redirect(url_for("admin_grading"))


@app.route("/admin/terms", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_terms():
    conn = get_db()
    school_id = current_school_id()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "new_session":
            name = request.form["session_name"].strip()
            try:
                conn.execute("INSERT INTO sessions (school_id, name, is_active, tenant_id) VALUES (?,?, 0, ?)", (school_id, name, session.get("tenant_id")))
                import profile_core as _pc
                _pc.audit(conn, {"type": "staff", "id": session.get("user_id"), "name": session.get("name"), "role": _actor_role_label(), "school_id": school_id, "tenant_id": session.get("tenant_id")}, "session_created", "session", name, {"name": name})
                conn.commit()
                flash("Session created.", "success")
            except Exception:
                flash("That session name already exists.", "error")
        elif action == "new_term":
            name = request.form["term_name"]
            session_id = request.form["session_id"]
            owner = conn.execute("SELECT * FROM sessions WHERE id=? AND school_id=?", (session_id, school_id)).fetchone()
            if owner:
                conn.execute("INSERT INTO terms (name, session_id, is_active) VALUES (?,?,0)", (name, session_id))
                import profile_core as _pc
                _pc.audit(conn, {"type": "staff", "id": session.get("user_id"), "name": session.get("name"), "role": _actor_role_label(), "school_id": school_id, "tenant_id": session.get("tenant_id")}, "term_created", "term", name, {"name": name, "session_id": session_id})
                conn.commit()
                flash("Term created.", "success")
        elif action in ("edit_term", "edit_session"):
            try:
                import profile_core as _pc
                _actor = {"type": "staff", "id": session.get("user_id"), "name": session.get("name"), "role": _actor_role_label(), "school_id": school_id, "tenant_id": session.get("tenant_id")}
                def _date(v, label):
                    v = (v or "").strip()
                    if not v:
                        return None
                    d = _pc.parse_date(v)
                    if not d:
                        raise ValueError(f"{label} is not a valid date.")
                    return d.isoformat()
                if action == "edit_term":
                    tid_ = request.form.get("term_id", type=int)
                    row = conn.execute("SELECT t.* FROM terms t JOIN sessions s ON s.id=t.session_id WHERE t.id=? AND s.school_id=?", (tid_, school_id)).fetchone()
                    if not row:
                        raise ValueError("Term not found.")
                    name = _pc.clean(request.form.get("name"))
                    if not 2 <= len(name) <= 40:
                        raise ValueError("Term name must be 2-40 characters.")
                    if conn.execute("SELECT 1 FROM terms WHERE session_id=? AND LOWER(name)=LOWER(?) AND id<>?", (row["session_id"], name, row["id"])).fetchone():
                        raise ValueError("That session already has a term with this name.")
                    sd, ed, nb = _date(request.form.get("start_date"), "Start date"), _date(request.form.get("end_date"), "End date"), _date(request.form.get("next_term_begins"), "Next term begins")
                    if sd and ed and ed < sd:
                        raise ValueError("The end date cannot be before the start date.")
                    conn.execute("UPDATE terms SET name=?, start_date=?, end_date=?, next_term_begins=? WHERE id=?", (name, sd, ed, nb, row["id"]))
                    _pc.audit(conn, _actor, "term_edited", "term", row["id"], _pc.diff(row, {"name": name, "start_date": sd, "end_date": ed, "next_term_begins": nb}, ["name", "start_date", "end_date", "next_term_begins"]))
                    flash("Term updated.", "success")
                else:
                    sid_ = request.form.get("session_id", type=int)
                    row = conn.execute("SELECT * FROM sessions WHERE id=? AND school_id=?", (sid_, school_id)).fetchone()
                    if not row:
                        raise ValueError("Session not found.")
                    name = _pc.clean(request.form.get("name"))
                    if not 4 <= len(name) <= 20:
                        raise ValueError("Session name must be 4-20 characters, for example 2026/2027.")
                    if conn.execute("SELECT 1 FROM sessions WHERE school_id=? AND LOWER(name)=LOWER(?) AND id<>?", (school_id, name, row["id"])).fetchone():
                        raise ValueError("A session with that name already exists.")
                    sd, ed = _date(request.form.get("start_date"), "Start date"), _date(request.form.get("end_date"), "End date")
                    if sd and ed and ed < sd:
                        raise ValueError("The end date cannot be before the start date.")
                    conn.execute("UPDATE sessions SET name=?, start_date=?, end_date=? WHERE id=?", (name, sd, ed, row["id"]))
                    _pc.audit(conn, _actor, "session_edited", "session", row["id"], _pc.diff(row, {"name": name, "start_date": sd, "end_date": ed}, ["name", "start_date", "end_date"]))
                    flash("Session updated.", "success")
                conn.commit()
            except ValueError as exc:
                conn.rollback()
                flash(str(exc), "error")
            except sqlite3.IntegrityError:
                conn.rollback()
                flash("That name is already in use.", "error")
        elif action == "activate_session":
            sid = request.form["session_id"]
            owner = conn.execute("SELECT * FROM sessions WHERE id=? AND school_id=?", (sid, school_id)).fetchone()
            if owner:
                conn.execute("UPDATE sessions SET is_active=0 WHERE school_id=?", (school_id,))
                conn.execute("UPDATE sessions SET is_active=1 WHERE id=?", (sid,))
                conn.commit()
                flash("Active session updated.", "success")
        elif action == "activate_term":
            tid = request.form["term_id"]
            owner = conn.execute(
                "SELECT terms.* FROM terms JOIN sessions ON sessions.id=terms.session_id "
                "WHERE terms.id=? AND sessions.school_id=?", (tid, school_id)
            ).fetchone()
            if owner:
                conn.execute(
                    "UPDATE terms SET is_active=0 WHERE session_id IN (SELECT id FROM sessions WHERE school_id=?)",
                    (school_id,),
                )
                conn.execute("UPDATE terms SET is_active=1, activated_at=COALESCE(activated_at, CURRENT_TIMESTAMP) WHERE id=?", (tid,))
                conn.commit()
                flash("Active term updated.", "success")
        elif action in ("publish_term", "unpublish_term"):
            # Publication is now class-by-class through the approval workflow (submit > review > approve > publish).
            conn.close()
            flash("Results are published through the approval workflow. Open Result approval to submit, review, approve and publish each class.", "error")
            return redirect(url_for("result_workflow", term_id=request.form.get("term_id", type=int)))
        elif action == "set_next_resumes":
            tid = request.form.get("term_id", type=int)
            raw = (request.form.get("next_term_resumes_date") or "").strip()
            term_row = conn.execute("SELECT t.id, t.next_term_resumes_date FROM terms t JOIN sessions se ON se.id=t.session_id WHERE t.id=? AND se.school_id=?", (tid, school_id)).fetchone() if tid else None
            parsed = None
            if raw:
                try:
                    parsed = datetime.date.fromisoformat(raw).isoformat()
                except ValueError:
                    parsed = False
            if not term_row:
                flash("Term not found.", "error")
            elif parsed is False:
                flash("Enter a valid Next Term Resumes date.", "error")
            else:
                conn.execute("UPDATE terms SET next_term_resumes_date=? WHERE id=?", (parsed, tid))
                log_audit(conn, session.get("role"), session.get("name"), "next_term_resumes_changed",
                          f"term {tid}: {term_row['next_term_resumes_date'] or '—'} -> {parsed or '—'}", school_id=school_id)
                msg = "Next Term Resumes date saved. It now appears on every report sheet of this term." if parsed else "Next Term Resumes date cleared."
                if parsed:
                    get_result_display(conn, school_id)   # V112: make sure the school's settings row exists (a brand-new school has none, so the old check never switched it on)
                    off = conn.execute("SELECT 1 FROM result_display_settings WHERE school_id=? AND show_next_term_resumes=0", (school_id,)).fetchone()
                    if off:
                        conn.execute("UPDATE result_display_settings SET show_next_term_resumes=1 WHERE school_id=?", (school_id,))
                        msg += " \"Show Next Term Resumes\" was switched on in Result Display Settings so it prints."
                conn.commit()
                flash(msg, "success")
        elif action == "set_resumption":
            tid = request.form.get("term_id", type=int)
            raw = (request.form.get("resumption_date") or "").strip()
            term_row = conn.execute("SELECT t.id, t.resumption_date FROM terms t JOIN sessions se ON se.id=t.session_id WHERE t.id=? AND se.school_id=?", (tid, school_id)).fetchone() if tid else None
            parsed = None
            if raw:
                try:
                    parsed = datetime.date.fromisoformat(raw).isoformat()
                except ValueError:
                    parsed = False
            if not term_row:
                flash("Term not found.", "error")
            elif parsed is False:
                flash("Enter a valid resumption date.", "error")
            else:
                conn.execute("UPDATE terms SET resumption_date=? WHERE id=?", (parsed, tid))
                log_audit(conn, session.get("role"), session.get("name"), "resumption_date_changed",
                          f"term {tid}: {term_row['resumption_date'] or '—'} -> {parsed or '—'}", school_id=school_id)
                conn.commit()
                flash("Resumption date saved." if parsed else "Resumption date cleared.", "success")
    sessions_ = conn.execute("SELECT * FROM sessions WHERE school_id=? ORDER BY id DESC", (school_id,)).fetchall()
    terms = conn.execute(
        "SELECT terms.*, sessions.name as session_name FROM terms "
        "JOIN sessions ON sessions.id=terms.session_id WHERE sessions.school_id=? ORDER BY terms.id DESC", (school_id,)
    ).fetchall()
    school = get_school(conn, school_id)
    conn.close()
    return render_template("admin_terms.html", sessions=sessions_, terms=terms, school=school)


@app.route("/admin/reset_demo_data", methods=["POST"])
@login_required("admin", "sub_admin")
def reset_demo_data():
    if request.form.get("confirm_text", "").strip().upper() != "RESET":
        flash('You must type RESET exactly to confirm clearing demo data.', "error")
        return redirect(url_for("dashboard"))

    conn = get_db()
    school_id = current_school_id()
    class_ids = [r["id"] for r in conn.execute("SELECT id FROM classes WHERE school_id=?", (school_id,)).fetchall()]
    if class_ids:
        placeholders = ",".join("?" * len(class_ids))
        student_ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM students WHERE class_id IN ({placeholders})", class_ids
        ).fetchall()]
        if student_ids:
            sp = ",".join("?" * len(student_ids))
            conn.execute(f"DELETE FROM student_skill_ratings WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM student_term_info WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM score_history WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM scores WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM enrollments WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM students WHERE id IN ({sp})", student_ids)
        conn.execute(f"DELETE FROM class_subjects WHERE class_id IN ({placeholders})", class_ids)
        conn.execute(f"DELETE FROM timetable_entries WHERE class_id IN ({placeholders})", class_ids)
        conn.execute(f"DELETE FROM timetable_entries_v2 WHERE class_id IN ({placeholders})", class_ids)
        conn.execute(f"DELETE FROM classes WHERE id IN ({placeholders})", class_ids)
    conn.execute("DELETE FROM subjects WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM users WHERE role='teacher' AND school_id=?", (school_id,))
    log_audit(conn, session["role"], session.get("name"), "clear_demo_data",
              details="Cleared demo/sample classes, subjects, students, and teachers", school_id=school_id)
    conn.commit()
    conn.close()
    flash("Demo data cleared. Sessions/terms, your admin login, the grading setup, and skill traits were kept. Start adding your real classes, subjects, teachers and students.", "success")
    return redirect(url_for("dashboard"))


# ---------- student promotion ----------

@app.route("/admin/promote", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_promote():
    conn = get_db()
    school_id = current_school_id()
    classes = conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name", (school_id,)).fetchall()

    from_class_id = request.values.get("from_class_id", type=int)
    students = []
    if from_class_id and class_in_school(conn, from_class_id):
        students = conn.execute(
            "SELECT * FROM students WHERE class_id=? AND is_active=1 ORDER BY admission_no, last_name",
            (from_class_id,),
        ).fetchall()

    if request.method == "POST":
        to_class_name = request.form.get("to_class_name", "").strip()
        to_class_id = request.form.get("to_class_id") or None
        student_ids = request.form.getlist("student_ids")

        if not class_in_school(conn, from_class_id):
            flash("Source class not found.", "error")
            return redirect(url_for("admin_promote"))

        if to_class_name:
            existing = conn.execute(
                "SELECT id FROM classes WHERE school_id=? AND name=?", (school_id, to_class_name)
            ).fetchone()
            if existing:
                to_class_id = existing["id"]
            else:
                cur = insert_execute(conn, "INSERT INTO classes (school_id, name) VALUES (?,?)", (school_id, to_class_name))
                to_class_id = cur.lastrowid
                conn.commit()
        elif to_class_id and not class_in_school(conn, to_class_id):
            flash("Destination class not found.", "error")
            return redirect(url_for("admin_promote", from_class_id=from_class_id))

        if not to_class_id:
            flash("Please choose or name a destination class.", "error")
            return redirect(url_for("admin_promote", from_class_id=from_class_id))
        if int(to_class_id) == from_class_id:
            flash("Destination class must be different from the source class.", "error")
            return redirect(url_for("admin_promote", from_class_id=from_class_id))
        if not student_ids:
            flash("Select at least one student to promote.", "error")
            return redirect(url_for("admin_promote", from_class_id=from_class_id))

        existing_admissions = {
            r["admission_no"]
            for r in conn.execute("SELECT admission_no FROM students WHERE class_id=?", (to_class_id,)).fetchall()
        }
        promoted, conflicts = 0, []
        for sid in student_ids:
            st = conn.execute("SELECT * FROM students WHERE id=? AND class_id=?", (sid, from_class_id)).fetchone()
            if not st:
                continue
            if st["admission_no"] in existing_admissions:
                conflicts.append(f"{student_full_name(st)} (Admission No./Register No. '{st['admission_no']}' already used in destination class)")
                continue
            conn.execute("UPDATE students SET class_id=? WHERE id=?", (to_class_id, sid))
            upsert_enrollment(conn, sid, to_class_id)
            existing_admissions.add(st["admission_no"])
            promoted += 1
        conn.commit()
        conn.close()

        if promoted:
            flash(f"Promoted {promoted} student(s) to their new class.", "success")
        if conflicts:
            preview = "; ".join(conflicts[:8]) + (f" (+{len(conflicts)-8} more)" if len(conflicts) > 8 else "")
            flash(f"Skipped {len(conflicts)} student(s) due to Admission No./Register No. conflicts in the destination class — resolve manually: {preview}", "error")
        return redirect(url_for("admin_promote"))

    conn.close()
    return render_template(
        "admin_promote.html", classes=classes, from_class_id=from_class_id, students=students,
        student_full_name=student_full_name,
    )


# ---------- automated timetable v2 ----------

DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
TIMETABLE_EDIT_ROLES = {"admin", "sub_admin", "Timetable Manager"}
TIMETABLE_APPROVER_ROLES = {"admin", "sub_admin", "Principal / Head of School", "HOD / Timetable Reviewer"}


def _tt_school(conn):
    sid = current_school_id()
    return conn.execute("SELECT * FROM schools WHERE id=?", (sid,)).fetchone()


def _tt_tenant(conn):
    school = _tt_school(conn)
    return (school["tenant_id"] if school and "tenant_id" in school.keys() else None) or str(current_school_id())


def _tt_role(conn):
    if session.get("role") == "admin":
        return "School Admin"
    if session.get("role") == "sub_admin":
        return "Sub-Admin"
    row = conn.execute("SELECT rbac_role,position FROM users WHERE id=? AND school_id=?", (session.get("user_id"), current_school_id())).fetchone()
    return ((row["rbac_role"] if row and row["rbac_role"] else None) or (row["position"] if row and row["position"] else None) or "Subject Teacher")


def _tt_can_manage(conn):
    return session.get("role") in ("admin", "sub_admin") or _tt_role(conn) in TIMETABLE_EDIT_ROLES


def _tt_can_approve(conn):
    return session.get("role") in ("admin", "sub_admin") or _tt_role(conn) in TIMETABLE_APPROVER_ROLES


def _tt_can_publish(conn):
    return session.get("role") in ("admin", "sub_admin") or _tt_role(conn) in {"Authorized Publisher", "Principal / Head of School"}


def _tt_scope_entry(conn, entry_id):
    return conn.execute("SELECT * FROM timetable_entries_v2 WHERE id=? AND school_id=? AND tenant_id=?", (entry_id, current_school_id(), _tt_tenant(conn))).fetchone()


def _tt_version(conn, version_id):
    return conn.execute("SELECT * FROM timetable_versions_v2 WHERE id=? AND school_id=? AND tenant_id=?", (version_id, current_school_id(), _tt_tenant(conn))).fetchone()


def _tt_slots(conn, template_id=None):
    sid=current_school_id(); tid=_tt_tenant(conn)
    q="SELECT ss.*,sd.day_name,sd.day_code,sd.day_order FROM schedule_slots ss JOIN school_days_v2 sd ON sd.id=ss.day_id WHERE ss.school_id=? AND ss.tenant_id=? AND ss.is_active=1"
    params=[sid,tid]
    if template_id:
        q += " AND ss.schedule_template_id=?"; params.append(template_id)
    return conn.execute(q+" ORDER BY sd.day_order,ss.slot_number,ss.id",params).fetchall()


def _tt_validate(conn, version_id):
    version=_tt_version(conn,version_id)
    if not version: return [], []
    sid=current_school_id(); tid=_tt_tenant(conn)
    conn.execute("DELETE FROM timetable_conflicts_v2 WHERE timetable_version_id=? AND school_id=?",(version_id,sid))
    entries=conn.execute("""SELECT te.*,ss.slot_type,ss.start_time,ss.end_time,ss.slot_number,ss.allows_timetable_entry,
        c.name class_name,s.name subject_name,u.name teacher_name,r.room_name
        FROM timetable_entries_v2 te JOIN schedule_slots ss ON ss.id=te.slot_id
        JOIN classes c ON c.id=te.class_id JOIN subjects s ON s.id=te.subject_id
        LEFT JOIN users u ON u.id=te.teacher_id LEFT JOIN timetable_rooms_v2 r ON r.id=te.room_id
        WHERE te.timetable_version_id=? AND te.school_id=? AND te.tenant_id=?""",(version_id,sid,tid)).fetchall()
    errors=[]; warnings=[]
    def add(kind,severity,entity,desc,action):
        # entity is {"id": <row id>}; the table stores a text entity_type and a numeric entity_id (a dict cannot be bound).
        entity_id=entity.get("id") if isinstance(entity,dict) else None
        entity_type="REQUIREMENT" if kind in ("REQUIREMENT","DAILY_LIMIT","BLOCK") else "ENTRY"
        msg=f"{severity} — {kind.replace('_',' ').title()} — {desc} — {action}"
        (errors if severity=="ERROR" else warnings).append(msg)
        conn.execute("INSERT INTO timetable_conflicts_v2(tenant_id,school_id,timetable_version_id,conflict_type,severity,entity_type,entity_id,description,suggested_action,resolved) VALUES(?,?,?,?,?,?,?,?,?,0)",(tid,sid,version_id,kind,severity,entity_type,entity_id,desc,action))
    # Hard conflicts by resource/slot.
    for key,label in [("teacher_id","Teacher"),("class_id","Class"),("room_id","Room")]:
        seen={}
        for e in entries:
            if not e[key]: continue
            k=(e[key],e["slot_id"])
            if k in seen:
                add("DOUBLE_BOOKING","ERROR",{"id":e["id"]},f"{label} {e[key]} is double-booked in {e['day_name']} {e['slot_number']}",f"Move one {label.lower()} assignment to another teaching slot")
            else: seen[k]=e["id"]
    for e in entries:
        if e["slot_type"]!="TEACHING" or not e["allows_timetable_entry"]:
            add("SLOT","ERROR",{"id":e["id"]},f"{e['day_name']} slot {e['slot_number']} is not a teaching slot", "Move the lesson to a TEACHING slot")
        if e["teacher_id"]:
            av=conn.execute("SELECT availability_status,is_hard_constraint FROM teacher_availability_v2 WHERE teacher_id=? AND day_id=? AND slot_id=? AND school_id=? AND tenant_id=? ORDER BY id DESC LIMIT 1",(e["teacher_id"],e["day_id"],e["slot_id"],sid,tid)).fetchone()
            if av and av["availability_status"]=="Unavailable" and av["is_hard_constraint"]:
                add("AVAILABILITY","ERROR",{"id":e["id"]},f"{e['teacher_name']} is unavailable in {e['day_name']} P{e['slot_number']}","Choose an available slot")
            eligible=conn.execute("SELECT 1 FROM class_subjects WHERE class_id=? AND subject_id=? AND teacher_id=?",(e["class_id"],e["subject_id"],e["teacher_id"])).fetchone()
            if not eligible:
                add("TEACHER_ASSIGNMENT","ERROR",{"id":e["id"]},f"{e['teacher_name']} is not assigned to {e['subject_name']} for {e['class_name']}","Assign the teacher to the subject/class first")
        if e["room_id"]:
            room=conn.execute("SELECT capacity,status FROM timetable_rooms_v2 WHERE id=? AND school_id=? AND tenant_id=?",(e["room_id"],sid,tid)).fetchone()
            if not room or room["status"]!="active":
                add("ROOM","ERROR",{"id":e["id"]},"Selected room is inactive or outside the school", "Select an active school room")
    # Weekly requirements.
    reqs=conn.execute("SELECT * FROM class_subject_requirements_v2 WHERE school_id=? AND tenant_id=? AND status='active'",(sid,tid)).fetchall()
    for r in reqs:
        count=sum(1 for e in entries if e["class_id"]==r["class_id"] and e["subject_id"]==r["subject_id"])
        if count<r["periods_per_week"]:
            _names=conn.execute("SELECT c.name cn, s.name sn, (SELECT COUNT(*) FROM class_subjects cs WHERE cs.class_id=c.id AND cs.subject_id=s.id AND cs.teacher_id IS NOT NULL) assigned FROM classes c, subjects s WHERE c.id=? AND s.id=?",(r["class_id"],r["subject_id"])).fetchone()
            _label=f"{_names['cn']} {_names['sn']}" if _names else f"class {r['class_id']} subject {r['subject_id']}"
            add("REQUIREMENT","ERROR",{"id":r["id"]},f"{_label} has {count}/{r['periods_per_week']} required periods",
                "Assign a teacher to this subject and class (Assign Subjects), then regenerate" if _names and not _names["assigned"] else "Add more teaching slots or free the teacher, then regenerate")
        if r["periods_per_day_limit"]:
            for day in range(1,7):
                c=sum(1 for e in entries if e["class_id"]==r["class_id"] and e["subject_id"]==r["subject_id"] and e["day_id"]==day)
                if c>r["periods_per_day_limit"]:
                    add("DAILY_LIMIT","ERROR",{"id":r["id"]},f"Subject exceeds daily limit for class {r['class_id']}","Move one occurrence to another day")
        if r["requires_double_period"] or r["requires_triple_period"]:
            needed=3 if r["requires_triple_period"] else 2; found=False
            for day in range(1,7):
                es=sorted([e for e in entries if e["class_id"]==r["class_id"] and e["subject_id"]==r["subject_id"] and e["day_id"]==day], key=lambda x:x["slot_number"])
                run=1; prev=None
                for e in es:
                    if prev is not None and e["slot_number"]==prev+1: run+=1
                    else: run=1
                    prev=e["slot_number"]
                    if run>=needed: found=True; break
                if found: break
            if not found:
                add("BLOCK","ERROR",{"id":r["id"]},f"Required {'triple' if needed==3 else 'double'} period for subject {r['subject_id']} is not consecutive","Place the required periods in consecutive TEACHING slots")
    conn.execute("UPDATE timetable_versions_v2 SET validation_status=?,status=CASE WHEN ?=1 AND status IN ('DRAFT','SAVED','VALIDATED') THEN 'VALIDATED' ELSE status END,updated_at=CURRENT_TIMESTAMP WHERE id=?",("PASSED" if not errors else "FAILED",0 if errors else 1,version_id))
    conn.commit()
    return errors,warnings


def _tt_generate_greedy(conn, version_id):
    """Constraint-aware generator. OR-Tools is used when installed; the deterministic
    fallback keeps the online module functional in minimal deployments."""
    sid=current_school_id(); tid=_tt_tenant(conn)
    reqs=conn.execute("SELECT * FROM class_subject_requirements_v2 WHERE school_id=? AND tenant_id=? AND status='active' ORDER BY priority DESC,id",(sid,tid)).fetchall()
    slots=[x for x in _tt_slots(conn) if x["slot_type"]=="TEACHING" and x["allows_timetable_entry"]]
    teachers=conn.execute("SELECT * FROM teacher_workload_profiles_v2 WHERE school_id=? AND tenant_id=? AND status='active'",(sid,tid)).fetchall()
    teacher_limits={r["teacher_id"]:(r["max_periods_per_day"],r["max_periods_per_week"]) for r in teachers}
    rooms=conn.execute("SELECT * FROM timetable_rooms_v2 WHERE school_id=? AND tenant_id=? AND status='active' ORDER BY id",(sid,tid)).fetchall()
    conn.execute("DELETE FROM timetable_entries_v2 WHERE timetable_version_id=?",(version_id,))
    teacher_used=set(); class_used=set(); room_used=set(); teacher_week={}; teacher_day={}; class_subject_day={}; created=0
    for req in reqs:
        assignments=conn.execute("SELECT teacher_id FROM class_subjects WHERE class_id=? AND subject_id=? AND teacher_id IS NOT NULL",(req["class_id"],req["subject_id"])).fetchall()
        teachers_for=[a["teacher_id"] for a in assignments]
        for n in range(req["periods_per_week"]):
            placed=False
            for sl in slots:
                day=sl["day_id"]; sk=(req["class_id"],sl["id"])
                if sk in class_used: continue
                for teacher_id in teachers_for:   # only real subject assignments are scheduled (no teacher => reported as missing, never invented)
                    if teacher_id and (teacher_id,sl["id"]) in teacher_used: continue
                    if teacher_id:
                        av=conn.execute("SELECT availability_status,is_hard_constraint FROM teacher_availability_v2 WHERE teacher_id=? AND day_id=? AND slot_id=? AND school_id=? AND tenant_id=? ORDER BY id DESC LIMIT 1",(teacher_id,day,sl["id"],sid,tid)).fetchone()
                        if av and av["availability_status"]=="Unavailable" and av["is_hard_constraint"]: continue
                        lim=teacher_limits.get(teacher_id,(99,9999));
                        if teacher_day.get((teacher_id,day),0)>=lim[0] or teacher_week.get(teacher_id,0)>=lim[1]: continue
                    if class_subject_day.get((req["class_id"],req["subject_id"],day),0)>=req["periods_per_day_limit"]: continue
                    room_id=None
                    special_required=bool(conn.execute("SELECT 1 FROM subject_room_requirements_v2 WHERE subject_id=? AND requirement_type='Required' AND school_id=? AND tenant_id=? LIMIT 1",(req["subject_id"],sid,tid)).fetchone())
                    if special_required:
                        compatible=conn.execute("SELECT room_id FROM subject_room_requirements_v2 WHERE subject_id=? AND requirement_type='Required' AND school_id=? AND tenant_id=?",(req["subject_id"],sid,tid)).fetchall()
                        for rr in compatible:
                            if (rr["room_id"],sl["id"]) not in room_used: room_id=rr["room_id"]; break
                        if not room_id: continue
                    else:
                        for r in rooms:
                            if (r["id"],sl["id"]) not in room_used and (not r["capacity"] or not req["arm_id"] or r["capacity"]>=0): room_id=r["id"]; break
                    conn.execute("INSERT INTO timetable_entries_v2(tenant_id,school_id,timetable_version_id,day_id,slot_id,class_id,arm_id,subject_id,teacher_id,room_id,entry_type,is_fixed) VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",(tid,sid,version_id,day,sl["id"],req["class_id"],req["arm_id"],req["subject_id"],teacher_id,room_id,"LESSON"))
                    class_used.add(sk); class_subject_day[(req["class_id"],req["subject_id"],day)]=class_subject_day.get((req["class_id"],req["subject_id"],day),0)+1; created+=1
                    if teacher_id: teacher_used.add((teacher_id,sl["id"])); teacher_week[teacher_id]=teacher_week.get(teacher_id,0)+1; teacher_day[(teacher_id,day)]=teacher_day.get((teacher_id,day),0)+1
                    if room_id: room_used.add((room_id,sl["id"]))
                    placed=True; break
                if placed: break
            if not placed: break
    conn.commit()
    return created


@app.route("/timetable")
@login_required()
def timetable_hub():
    conn=get_db(); sid=current_school_id(); tid=_tt_tenant(conn)
    versions=conn.execute("SELECT * FROM timetable_versions_v2 WHERE school_id=? AND tenant_id=? ORDER BY id DESC LIMIT 20",(sid,tid)).fetchall()
    classes=conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY level,name,arm",(sid,)).fetchall()
    teachers=conn.execute("SELECT id,name,rbac_role,position FROM users WHERE school_id=? AND role='teacher' AND COALESCE(is_active,1)=1 ORDER BY name",(sid,)).fetchall()
    latest=versions[0] if versions else None
    counts={"scheduled":0,"unassigned":0,"conflicts":0}
    if latest:
        counts["scheduled"]=conn.execute("SELECT COUNT(*) n FROM timetable_entries_v2 WHERE timetable_version_id=?",(latest["id"],)).fetchone()["n"]
        counts["conflicts"]=conn.execute("SELECT COUNT(*) n FROM timetable_conflicts_v2 WHERE timetable_version_id=? AND severity='ERROR' AND resolved=0",(latest["id"],)).fetchone()["n"]
    can_edit=_tt_can_manage(conn)
    conn.close()
    return render_template("timetable_hub.html",classes=classes,teachers=teachers,versions=versions,latest=latest,counts=counts,can_edit=can_edit)


def _tt_build_structure(first_start, minutes, count, breaks, names=None):
    """[(name, start 'HH:MM', end 'HH:MM', type)] for ONE day, from: first start time, period length, number of periods and
    breaks [(after_period, minutes, label)]. Pure function - the same structure is then applied to every selected day."""
    def to_min(t):
        h_, m_ = t.split(":"); return int(h_) * 60 + int(m_)
    def to_str(m_):
        return f"{m_ // 60:02d}:{m_ % 60:02d}"
    if not (1 <= count <= 14): raise ValueError("Use between 1 and 14 periods.")
    if not (10 <= minutes <= 120): raise ValueError("A period must be between 10 and 120 minutes.")
    cur = to_min(first_start); out = []
    after = {}
    for a, m_, label in breaks:
        if a < 1 or a >= count: raise ValueError("A break must come after a period between 1 and " + str(count - 1) + ".")
        if not (5 <= m_ <= 90): raise ValueError("A break must be between 5 and 90 minutes.")
        if a in after: raise ValueError("Only one break can follow the same period.")
        after[a] = (m_, label or "Break")
    for n in range(1, count + 1):
        label = (names[n - 1].strip() if names and n - 1 < len(names) and names[n - 1].strip() else f"Period {n}")
        out.append((label, to_str(cur), to_str(cur + minutes), "TEACHING")); cur += minutes
        if n in after:
            out.append((after[n][1], to_str(cur), to_str(cur + after[n][0]), "BREAK")); cur += after[n][0]
    if cur >= 24 * 60: raise ValueError("The structure runs past midnight - shorten the periods or breaks.")
    return out


@app.route("/timetable/setup", methods=["GET","POST"])
@login_required()
def timetable_setup():
    if not _tt_can_manage(get_db()):
        flash("You are not authorized to manage timetable setup.", "error"); return redirect(url_for("timetable_hub"))
    conn=get_db(); sid=current_school_id(); tid=_tt_tenant(conn)
    ensure_school_v61_defaults(conn, sid)   # schools created before the timetable existed had no days, leaving the Day list empty
    if request.method=="POST":
        action=request.form.get("action")
        try:
            if action in ("slot","edit_slot"):
                if not conn.execute("SELECT 1 FROM school_days_v2 WHERE id=? AND school_id=? AND tenant_id=? AND is_active=1",(request.form.get("day_id",type=int),sid,tid)).fetchone():
                    raise ValueError("Select a valid school day.")
            if action=="toggle_day":
                d=conn.execute("SELECT * FROM school_days_v2 WHERE id=? AND school_id=? AND tenant_id=?",(request.form.get("day_id",type=int),sid,tid)).fetchone()
                if not d: raise ValueError("Day not found.")
                if d["is_active"] and conn.execute("SELECT 1 FROM schedule_slots WHERE day_id=? AND school_id=? AND is_active=1 LIMIT 1",(d["id"],sid)).fetchone():
                    raise ValueError(f"{d['day_name']} still has schedule slots. Remove them before switching the day off.")
                conn.execute("UPDATE school_days_v2 SET is_active=? WHERE id=?",(0 if d["is_active"] else 1,d["id"]))
            elif action=="edit_slot":
                slot_id=request.form.get("slot_id",type=int); day_id=int(request.form["day_id"]); name=request.form["slot_name"].strip(); st=request.form["start_time"]; et=request.form["end_time"]; typ=request.form.get("slot_type","TEACHING")
                if typ not in ("TEACHING","BREAK","ASSEMBLY","ACTIVITY","OTHER"): raise ValueError("Choose a valid slot type.")
                cur_slot=conn.execute("SELECT * FROM schedule_slots WHERE id=? AND school_id=? AND tenant_id=?",(slot_id,sid,tid)).fetchone()
                if not cur_slot: raise ValueError("Slot not found.")
                if not name: raise ValueError("Slot name is required.")
                if st>=et: raise ValueError("Start time must be earlier than end time.")
                if conn.execute("SELECT 1 FROM schedule_slots WHERE school_id=? AND tenant_id=? AND day_id=? AND is_active=1 AND id<>? AND start_time<? AND end_time>?",(sid,tid,day_id,slot_id,et,st)).fetchone():
                    raise ValueError("Schedule slots on the same day cannot overlap.")
                if typ!="TEACHING" and conn.execute("SELECT 1 FROM timetable_entries_v2 WHERE slot_id=? AND school_id=? LIMIT 1",(slot_id,sid)).fetchone():
                    raise ValueError("Lessons are already scheduled in this slot, so it cannot become a break or non-teaching slot.")
                sh,sm=map(int,st.split(":")); eh,em=map(int,et.split(":"))
                conn.execute("UPDATE schedule_slots SET day_id=?,slot_name=?,slot_type=?,start_time=?,end_time=?,duration_minutes=?,allows_timetable_entry=? WHERE id=? AND school_id=? AND tenant_id=?",
                             (day_id,name,typ,st,et,(eh*60+em)-(sh*60+sm),1 if typ=="TEACHING" else 0,slot_id,sid,tid))
            elif action=="apply_structure":
                # One structure, many days: periods, breaks and times are entered once and written to every selected day.
                try:
                    first=request.form.get("first_start","08:00"); minutes=int(request.form.get("period_minutes","40")); count=int(request.form.get("period_count","8"))
                    breaks=[]
                    for a_,m_,l_ in zip(request.form.getlist("break_after"),request.form.getlist("break_minutes"),request.form.getlist("break_label")):
                        if str(a_).strip() and str(m_).strip(): breaks.append((int(a_),int(m_),l_.strip()[:40]))
                    names=[x for x in (request.form.get("period_names","") or "").splitlines()][:count]
                    structure=_tt_build_structure(first,minutes,count,breaks,names)
                except (ValueError,TypeError) as exc:
                    raise ValueError(str(exc) if str(exc) and "invalid literal" not in str(exc) else "Check the times and numbers you entered.")
                day_ids=[int(x) for x in request.form.getlist("day_ids") if x.isdigit()]
                days=[d for d in conn.execute("SELECT * FROM school_days_v2 WHERE school_id=? AND tenant_id=? AND is_active=1 ORDER BY day_order",(sid,tid)).fetchall() if d["id"] in day_ids]
                if not days: raise ValueError("Select at least one school day.")
                mode=request.form.get("mode","skip")
                tmpl=conn.execute("SELECT id FROM schedule_templates WHERE school_id=? AND tenant_id=? ORDER BY is_default DESC,id LIMIT 1",(sid,tid)).fetchone()
                if not tmpl:
                    tmpl={"id":insert_execute(conn,"INSERT INTO schedule_templates(tenant_id,school_id,name,is_default,status) VALUES(?,?,?,?,?)",(tid,sid,"Standard School Schedule",1,"active")).lastrowid}
                applied,skipped=[],[]
                for d in days:
                    existing=conn.execute("SELECT id FROM schedule_slots WHERE day_id=? AND school_id=? AND is_active=1",(d["id"],sid)).fetchall()
                    if existing:
                        if mode!="replace": skipped.append(f"{d['day_name']} (already has periods)"); continue
                        if conn.execute("SELECT 1 FROM timetable_entries_v2 WHERE school_id=? AND day_id=? LIMIT 1",(sid,d["id"])).fetchone():
                            skipped.append(f"{d['day_name']} (lessons already scheduled)"); continue
                        conn.execute("UPDATE schedule_slots SET is_active=0 WHERE day_id=? AND school_id=?",(d["id"],sid))
                    for n,(nm,st,et,typ) in enumerate(structure,1):
                        sh,sm=map(int,st.split(":")); eh,em=map(int,et.split(":"))
                        conn.execute("INSERT INTO schedule_slots(tenant_id,school_id,day_id,schedule_template_id,slot_number,slot_name,slot_type,start_time,end_time,duration_minutes,allows_timetable_entry) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                     (tid,sid,d["id"],tmpl["id"],n,nm,typ,st,et,(eh*60+em)-(sh*60+sm),1 if typ=="TEACHING" else 0))
                    applied.append(d["day_name"])
                log_audit(conn,session.get("role"),session.get("name"),"timetable_structure_applied",f"{len(structure)} slots x {len(applied)} days; skipped {len(skipped)}",school_id=sid)
                conn.commit()
                if applied: flash(f"Period structure applied to {', '.join(applied)}." + (f" Skipped: {', '.join(skipped)}." if skipped else ""),"success")
                else: flash("Nothing was applied. "+", ".join(skipped),"error")
                conn.close(); return redirect(url_for("timetable_setup"))
            elif action=="slot":
                day_id=int(request.form["day_id"]); name=request.form["slot_name"].strip(); st=request.form["start_time"]; et=request.form["end_time"]; typ=request.form.get("slot_type","TEACHING")
                session_id=request.form.get("academic_session_id",type=int); term_id=request.form.get("term_id",type=int)
                if session_id and not conn.execute("SELECT 1 FROM sessions WHERE id=? AND school_id=?",(session_id,sid)).fetchone(): raise ValueError("Select a valid academic session.")
                if term_id and not conn.execute("SELECT 1 FROM terms t JOIN sessions s ON s.id=t.session_id WHERE t.id=? AND s.school_id=?",(term_id,sid)).fetchone(): raise ValueError("Select a valid academic term.")
                if st>=et: raise ValueError("Start time must be earlier than end time.")
                overlap=conn.execute("SELECT 1 FROM schedule_slots WHERE school_id=? AND tenant_id=? AND day_id=? AND is_active=1 AND start_time<? AND end_time>?",(sid,tid,day_id,et,st)).fetchone()
                if overlap: raise ValueError("Schedule slots on the same day cannot overlap.")
                tmpl=conn.execute("SELECT id FROM schedule_templates WHERE school_id=? AND tenant_id=? ORDER BY is_default DESC,id LIMIT 1",(sid,tid)).fetchone()
                if not tmpl:
                    tmpl={"id":insert_execute(conn,"INSERT INTO schedule_templates(tenant_id,school_id,name,is_default,status) VALUES(?,?,?,?,?)",(tid,sid,"Standard School Schedule",1,"active")).lastrowid}
                sh,sm=map(int,st.split(":")); eh,em=map(int,et.split(":")); duration=(eh*60+em)-(sh*60+sm)
                maxno=conn.execute("SELECT COALESCE(MAX(slot_number),0) n FROM schedule_slots WHERE day_id=?",(day_id,)).fetchone()["n"]
                conn.execute("INSERT INTO schedule_slots(tenant_id,school_id,academic_session_id,term_id,day_id,schedule_template_id,slot_number,slot_name,slot_type,start_time,end_time,duration_minutes,is_active,is_fixed,allows_timetable_entry) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)",(tid,sid,session_id,term_id,day_id,tmpl["id"],maxno+1,name,typ,st,et,duration,0 if typ=="TEACHING" else 1,1 if typ=="TEACHING" else 0))
            elif action=="requirement":
                cid=int(request.form["class_id"]); sub=int(request.form["subject_id"]); teacher_id=request.form.get("teacher_id",type=int); ppw=max(1,min(40,int(request.form.get("periods_per_week",1)))); daily=max(1,min(8,int(request.form.get("periods_per_day_limit",1)))); dbl=1 if request.form.get("requires_double_period") else 0; tri=1 if request.form.get("requires_triple_period") else 0
                if not class_in_school(conn,cid) or not subject_in_school(conn,sub): raise ValueError("Class or subject is outside this school.")
                conn.execute("INSERT INTO class_subject_requirements_v2(tenant_id,school_id,class_id,arm_id,subject_id,periods_per_week,periods_per_day_limit,requires_double_period,requires_triple_period,preferred_period_type,priority,status) VALUES(?,?,?,?,?,?,?,?,?,?,?, 'active') ON CONFLICT(tenant_id,school_id,class_id,subject_id) DO UPDATE SET periods_per_week=excluded.periods_per_week,periods_per_day_limit=excluded.periods_per_day_limit,requires_double_period=excluded.requires_double_period,requires_triple_period=excluded.requires_triple_period",(tid,sid,cid,cid,sub,ppw,daily,dbl,tri,"ANY",1))
                if teacher_id:
                    conn.execute("UPDATE class_subjects SET teacher_id=? WHERE class_id=? AND subject_id=?",(teacher_id,cid,sub))
            elif action=="room":
                name=request.form["room_name"].strip(); code=request.form.get("room_code","").strip(); cap=max(0,int(request.form.get("capacity",0) or 0)); typ=request.form.get("room_type","ROOM");
                if not name: raise ValueError("Room name is required.")
                conn.execute("INSERT INTO timetable_rooms_v2(tenant_id,school_id,room_name,room_code,room_type,capacity,status) VALUES(?,?,?,?,?,?, 'active')",(tid,sid,name,code,typ,cap))
            elif action=="availability":
                teacher=int(request.form["teacher_id"]); day=int(request.form["day_id"]); slot=int(request.form["slot_id"]); status=request.form.get("availability_status","Available"); hard=1 if request.form.get("is_hard_constraint") else 0
                conn.execute("INSERT INTO teacher_availability_v2(tenant_id,school_id,teacher_id,day_id,slot_id,availability_status,reason,is_hard_constraint) VALUES(?,?,?,?,?,?,?,?)",(tid,sid,teacher,day,slot,status,request.form.get("reason",""),hard))
            elif action=="delete_slot":
                slot=int(request.form["slot_id"]); conn.execute("DELETE FROM schedule_slots WHERE id=? AND school_id=? AND tenant_id=?",(slot,sid,tid))
            elif action=="delete_room":
                room=int(request.form["room_id"]); conn.execute("UPDATE timetable_rooms_v2 SET status='inactive' WHERE id=? AND school_id=? AND tenant_id=?",(room,sid,tid))
            conn.commit(); flash("Timetable setup saved.","success")
        except Exception as exc:
            conn.rollback(); flash(str(exc) if isinstance(exc,ValueError) else "The timetable setup could not be saved. Please review the values.","error")
        conn.close(); return redirect(url_for("timetable_setup"))
    days=conn.execute("SELECT * FROM school_days_v2 WHERE school_id=? AND tenant_id=? AND is_active=1 ORDER BY day_order",(sid,tid)).fetchall()
    all_days=conn.execute("SELECT * FROM school_days_v2 WHERE school_id=? AND tenant_id=? ORDER BY day_order",(sid,tid)).fetchall()
    sessions=conn.execute("SELECT * FROM sessions WHERE school_id=? ORDER BY id DESC",(sid,)).fetchall(); active_session=next((x for x in sessions if x["is_active"]), sessions[0] if sessions else None)
    terms=conn.execute("SELECT t.*,s.name session_name FROM terms t JOIN sessions s ON s.id=t.session_id WHERE s.school_id=? ORDER BY t.id DESC",(sid,)).fetchall(); active_term=next((x for x in terms if x["is_active"]), terms[0] if terms else None)
    slots=_tt_slots(conn); classes=conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY level,name,arm",(sid,)).fetchall(); subjects=conn.execute("SELECT * FROM subjects WHERE school_id=? ORDER BY name",(sid,)).fetchall(); teachers=conn.execute("SELECT id,name FROM users WHERE school_id=? AND role='teacher' AND COALESCE(is_active,1)=1 ORDER BY name",(sid,)).fetchall(); rooms=conn.execute("SELECT * FROM timetable_rooms_v2 WHERE school_id=? AND tenant_id=? ORDER BY room_name",(sid,tid)).fetchall(); reqs=conn.execute("SELECT r.*,c.name class_name,s.name subject_name FROM class_subject_requirements_v2 r JOIN classes c ON c.id=r.class_id JOIN subjects s ON s.id=r.subject_id WHERE r.school_id=? AND r.tenant_id=? ORDER BY c.name,s.name",(sid,tid)).fetchall()
    conn.close(); return render_template("timetable_setup_v2.html",days=days,all_days=all_days,slots=slots,classes=classes,subjects=subjects,teachers=teachers,rooms=rooms,requirements=reqs,sessions=sessions,terms=terms,active_session=active_session,active_term=active_term)


@app.route("/timetable/generate",methods=["GET","POST"])
@login_required()
def timetable_generate():
    if not _tt_can_manage(get_db()):
        flash("You are not authorized to generate timetables.", "error"); return redirect(url_for("timetable_hub"))
    conn=get_db(); sid=current_school_id(); tid=_tt_tenant(conn)
    if request.method=="POST":
        # Never overwrite published data. Create a new draft/version.
        current=conn.execute("SELECT COALESCE(MAX(version_number),0) n FROM timetable_versions_v2 WHERE school_id=? AND tenant_id=?",(sid,tid)).fetchone()["n"]
        session_row=conn.execute("SELECT s.id session_id,t.id term_id FROM sessions s LEFT JOIN terms t ON t.session_id=s.id AND t.is_active=1 WHERE s.school_id=? AND s.is_active=1 ORDER BY s.id DESC LIMIT 1",(sid,)).fetchone()
        session_id=session_row["session_id"] if session_row else None; term_id=session_row["term_id"] if session_row else None
        tt_type=conn.execute("SELECT id FROM timetable_types_v2 WHERE school_id=? AND tenant_id=? AND type_code='REGULAR' LIMIT 1",(sid,tid)).fetchone()
        if not tt_type:
            tt_type={"id":insert_execute(conn,"INSERT INTO timetable_types_v2(tenant_id,school_id,name,type_code,description) VALUES(?,?,?,?,?)",(tid,sid,'Regular Academic Timetable','REGULAR','Standard academic timetable')).lastrowid}
        vid=insert_execute(conn,"INSERT INTO timetable_versions_v2(tenant_id,school_id,academic_session_id,term_id,timetable_type_id,version_number,status,validation_status,is_current,created_by) VALUES(?,?,?,?,?,?,?,?,?,?)",(tid,sid,session_id,term_id,tt_type["id"],current+1,"DRAFT","PENDING",1,session.get("user_id"))).lastrowid
        created=_tt_generate_greedy(conn,vid); errors,warnings=_tt_validate(conn,vid)
        conn.execute("UPDATE timetable_versions_v2 SET status='VALIDATED' WHERE id=? AND validation_status='PASSED'",(vid,)); conn.commit(); conn.close(); flash(f"Generated draft version {current+1} with {created} lesson(s)." + (f" {len(errors)} blocking issue(s) remain." if errors else " Validation passed."),"success" if not errors else "error"); return redirect(url_for("timetable_version",version_id=vid))
    req_count=conn.execute("SELECT COUNT(*) n FROM class_subject_requirements_v2 WHERE school_id=? AND tenant_id=? AND status='active'",(sid,tid)).fetchone()["n"]; slot_count=conn.execute("SELECT COUNT(*) n FROM schedule_slots WHERE school_id=? AND tenant_id=? AND is_active=1",(sid,tid)).fetchone()["n"]; teacher_count=conn.execute("SELECT COUNT(*) n FROM class_subjects cs JOIN classes c ON c.id=cs.class_id WHERE c.school_id=? AND cs.teacher_id IS NOT NULL",(sid,)).fetchone()["n"]; room_count=conn.execute("SELECT COUNT(*) n FROM timetable_rooms_v2 WHERE school_id=? AND tenant_id=? AND status='active'",(sid,tid)).fetchone()["n"]
    conn.close(); return render_template("timetable_generate_v2.html",req_count=req_count,slot_count=slot_count,teacher_count=teacher_count,room_count=room_count,ready=all(x>0 for x in (req_count,slot_count,teacher_count)))


@app.route("/timetable/version/<int:version_id>")
@login_required()
def timetable_version(version_id):
    conn=get_db(); v=_tt_version(conn,version_id)
    if not v: conn.close(); flash("Timetable version not found.","error"); return redirect(url_for("timetable_hub"))
    entries=conn.execute("""SELECT te.*,c.name class_name,s.name subject_name,u.name teacher_name,r.room_name,ss.slot_name,ss.start_time,ss.end_time,sd.day_name,sd.day_order
        FROM timetable_entries_v2 te JOIN classes c ON c.id=te.class_id JOIN subjects s ON s.id=te.subject_id LEFT JOIN users u ON u.id=te.teacher_id LEFT JOIN timetable_rooms_v2 r ON r.id=te.room_id JOIN schedule_slots ss ON ss.id=te.slot_id JOIN school_days_v2 sd ON sd.id=te.day_id WHERE te.timetable_version_id=? AND te.school_id=? AND te.tenant_id=? ORDER BY sd.day_order,ss.slot_number,c.name""",(version_id,current_school_id(),_tt_tenant(conn))).fetchall()
    conflicts=conn.execute("SELECT * FROM timetable_conflicts_v2 WHERE timetable_version_id=? ORDER BY CASE severity WHEN 'ERROR' THEN 0 WHEN 'WARNING' THEN 1 ELSE 2 END,id",(version_id,)).fetchall(); can_edit=_tt_can_manage(conn) and v["status"] in ("DRAFT","SAVED","VALIDATED","CHANGES_REQUESTED")
    conn.close(); return render_template("timetable_version_v2.html",version=v,entries=entries,conflicts=conflicts,can_edit=can_edit)


@app.route("/timetable/version/<int:version_id>/edit",methods=["GET","POST"])
@login_required()
def timetable_edit(version_id):
    conn=get_db(); v=_tt_version(conn,version_id)
    if not v or not _tt_can_manage(conn) or v["status"] not in ("DRAFT","SAVED","VALIDATED","CHANGES_REQUESTED"):
        conn.close(); flash("Only authorized users can edit draft timetable versions.","error"); return redirect(url_for("timetable_version",version_id=version_id))
    if request.method=="POST" and request.form.get("action")=="copy_day":
        sid_,tid_=current_school_id(),_tt_tenant(conn)
        src=request.form.get("source_day_id",type=int); dst=request.form.get("target_day_id",type=int)
        days={d["id"]:d for d in conn.execute("SELECT * FROM school_days_v2 WHERE school_id=? AND tenant_id=? AND is_active=1",(sid_,tid_)).fetchall()}
        if src not in days or dst not in days or src==dst:
            conn.close(); flash("Choose two different school days.","error"); return redirect(url_for("timetable_edit",version_id=version_id))
        src_slots={r["slot_number"]:r for r in conn.execute("SELECT * FROM schedule_slots WHERE day_id=? AND school_id=? AND is_active=1 AND slot_type='TEACHING'",(src,sid_)).fetchall()}
        dst_slots={r["slot_number"]:r for r in conn.execute("SELECT * FROM schedule_slots WHERE day_id=? AND school_id=? AND is_active=1 AND slot_type='TEACHING'",(dst,sid_)).fetchall()}
        if conn.execute("SELECT 1 FROM timetable_entries_v2 WHERE timetable_version_id=? AND day_id=? LIMIT 1",(version_id,dst)).fetchone() and request.form.get("overwrite")!="1":
            conn.close(); flash(f"{days[dst]['day_name']} already has lessons. Tick 'replace existing lessons' to overwrite them.","error"); return redirect(url_for("timetable_edit",version_id=version_id))
        if request.form.get("overwrite")=="1":
            conn.execute("DELETE FROM timetable_entries_v2 WHERE timetable_version_id=? AND day_id=? AND school_id=?",(version_id,dst,sid_))
        copied=skipped=0
        for e in conn.execute("SELECT te.*,ss.slot_number FROM timetable_entries_v2 te JOIN schedule_slots ss ON ss.id=te.slot_id WHERE te.timetable_version_id=? AND te.day_id=? AND te.school_id=?",(version_id,src,sid_)).fetchall():
            target=dst_slots.get(e["slot_number"])
            clash=target and any(conn.execute(f"SELECT 1 FROM timetable_entries_v2 WHERE timetable_version_id=? AND slot_id=? AND {col}=? AND school_id=?",(version_id,target["id"],e[col],sid_)).fetchone() for col in ("teacher_id","class_id","room_id") if e[col])
            if not target or clash:
                skipped+=1; continue
            conn.execute("INSERT INTO timetable_entries_v2(tenant_id,school_id,timetable_version_id,day_id,slot_id,class_id,arm_id,subject_id,teacher_id,room_id,entry_type,block_group_id,is_fixed) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (tid_,sid_,version_id,dst,target["id"],e["class_id"],e["arm_id"],e["subject_id"],e["teacher_id"],e["room_id"],e["entry_type"],None,e["is_fixed"])); copied+=1
        conn.execute("UPDATE timetable_versions_v2 SET status='DRAFT',validation_status='PENDING',updated_by=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",(session.get("user_id"),version_id))
        log_audit(conn,session.get("role"),session.get("name"),"timetable_day_copied",f"{days[src]['day_name']} -> {days[dst]['day_name']}: {copied} copied, {skipped} skipped",school_id=sid_)
        conn.commit(); _tt_validate(conn,version_id); conn.close()
        flash(f"Copied {copied} lesson(s) from {days[src]['day_name']} to {days[dst]['day_name']}." + (f" {skipped} could not be copied (no matching period or a teacher/class/room clash)." if skipped else ""),"success")
        return redirect(url_for("timetable_edit",version_id=version_id))
    if request.method=="POST":
        entry_id=request.form.get("entry_id",type=int); slot_id=request.form.get("slot_id",type=int); teacher_id=request.form.get("teacher_id",type=int); room_id=request.form.get("room_id",type=int)
        entry=conn.execute("SELECT * FROM timetable_entries_v2 WHERE id=? AND timetable_version_id=? AND school_id=? AND tenant_id=?",(entry_id,version_id,current_school_id(),_tt_tenant(conn))).fetchone()
        slot=conn.execute("SELECT * FROM schedule_slots WHERE id=? AND school_id=? AND tenant_id=? AND is_active=1",(slot_id,current_school_id(),_tt_tenant(conn))).fetchone()
        if not entry or not slot or slot["slot_type"]!="TEACHING":
            conn.close(); flash("Invalid timetable edit.","error"); return redirect(url_for("timetable_edit",version_id=version_id))
        _sid_,_tid_=current_school_id(),_tt_tenant(conn)
        if teacher_id and not conn.execute("SELECT 1 FROM users WHERE id=? AND school_id=? AND role='teacher'",(teacher_id,_sid_)).fetchone():
            conn.close(); flash("Choose a teacher from this school.","error"); return redirect(url_for("timetable_edit",version_id=version_id))
        if room_id and not conn.execute("SELECT 1 FROM timetable_rooms_v2 WHERE id=? AND school_id=? AND tenant_id=? AND status='active'",(room_id,_sid_,_tid_)).fetchone():
            conn.close(); flash("Choose a room from this school.","error"); return redirect(url_for("timetable_edit",version_id=version_id))
        for col,val,label in (("teacher_id",teacher_id,"This teacher is already teaching another class"),("class_id",entry["class_id"],"This class already has a lesson"),("room_id",room_id,"This room is already booked")):
            if val and conn.execute(f"SELECT 1 FROM timetable_entries_v2 WHERE timetable_version_id=? AND slot_id=? AND {col}=? AND id<>? AND school_id=?",(version_id,slot_id,val,entry_id,_sid_)).fetchone():
                conn.close(); flash(label+" in that slot. Nothing was changed.","error"); return redirect(url_for("timetable_edit",version_id=version_id))
        conn.execute("UPDATE timetable_entries_v2 SET day_id=?,slot_id=?,teacher_id=?,room_id=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",(slot["day_id"],slot_id,teacher_id,room_id,entry_id)); conn.execute("UPDATE timetable_versions_v2 SET status='DRAFT',validation_status='PENDING',updated_by=?,updated_at=CURRENT_TIMESTAMP WHERE id=?",(session.get("user_id"),version_id)); conn.commit(); errors,_=_tt_validate(conn,version_id); conn.close(); flash("Timetable change saved and revalidated." if not errors else f"Change saved; {len(errors)} blocking conflict(s) detected.","success" if not errors else "error"); return redirect(url_for("timetable_edit",version_id=version_id))
    entries=conn.execute("SELECT te.*,c.name class_name,s.name subject_name,u.name teacher_name,ss.slot_name,ss.start_time,ss.end_time,sd.day_name FROM timetable_entries_v2 te JOIN classes c ON c.id=te.class_id JOIN subjects s ON s.id=te.subject_id LEFT JOIN users u ON u.id=te.teacher_id JOIN schedule_slots ss ON ss.id=te.slot_id JOIN school_days_v2 sd ON sd.id=te.day_id WHERE te.timetable_version_id=? ORDER BY sd.day_order,ss.slot_number,c.name",(version_id,)).fetchall(); slots=_tt_slots(conn); teachers=conn.execute("SELECT id,name FROM users WHERE school_id=? AND role='teacher' AND COALESCE(is_active,1)=1 ORDER BY name",(current_school_id(),)).fetchall(); rooms=conn.execute("SELECT id,room_name FROM timetable_rooms_v2 WHERE school_id=? AND tenant_id=? AND status='active' ORDER BY room_name",(current_school_id(),_tt_tenant(conn))).fetchall(); days=conn.execute("SELECT id,day_name FROM school_days_v2 WHERE school_id=? AND is_active=1 ORDER BY day_order",(current_school_id(),)).fetchall(); conn.close()
    return render_template("timetable_edit_v2.html",version=v,entries=entries,slots=slots,teachers=teachers,rooms=rooms,days=days)


@app.route("/timetable/version/<int:version_id>/validate",methods=["POST"])
@login_required()
def timetable_validate(version_id):
    if not _tt_can_manage(get_db()):
        flash("You are not authorized to validate timetables.", "error"); return redirect(url_for("timetable_hub"))
    conn=get_db(); v=_tt_version(conn,version_id)
    if not v: conn.close(); flash("Timetable version not found.","error"); return redirect(url_for("timetable_hub"))
    errors,warnings=_tt_validate(conn,version_id); conn.close(); flash("Validation passed." if not errors else f"Validation found {len(errors)} blocking error(s).","success" if not errors else "error"); return redirect(url_for("timetable_version",version_id=version_id))


@app.route("/timetable/version/<int:version_id>/submit",methods=["POST"])
@login_required()
def timetable_submit(version_id):
    if not _tt_can_manage(get_db()):
        flash("You are not authorized to submit timetables.", "error"); return redirect(url_for("timetable_hub"))
    conn=get_db(); v=_tt_version(conn,version_id); errors,_=_tt_validate(conn,version_id) if v else (["missing"],[])
    if not v or errors: conn.close(); flash("A timetable must pass validation before submission.","error"); return redirect(url_for("timetable_version",version_id=version_id))
    conn.execute("UPDATE timetable_versions_v2 SET status='SUBMITTED',submitted_by=?,submitted_at=CURRENT_TIMESTAMP WHERE id=?",(session.get("user_id"),version_id)); conn.execute("INSERT INTO timetable_audit_v2(tenant_id,school_id,timetable_version_id,user_id,role,action,previous_status,new_status,reason) VALUES(?,?,?,?,?,?,?,?,?)",(_tt_tenant(conn),current_school_id(),version_id,session.get("user_id"),_tt_role(conn),"Submit",v["status"],"SUBMITTED","")); conn.commit(); conn.close(); flash("Timetable submitted for review.","success"); return redirect(url_for("timetable_version",version_id=version_id))


@app.route("/timetable/version/<int:version_id>/approve",methods=["POST"])
@login_required()
def timetable_approve(version_id):
    conn=get_db(); v=_tt_version(conn,version_id)
    if not v or not _tt_can_approve(conn): conn.close(); flash("You are not authorized to approve this timetable.","error"); return redirect(url_for("timetable_hub"))
    if v["created_by"]==session.get("user_id") and session.get("role") not in ("admin","sub_admin"): conn.close(); flash("Self-approval is blocked by default.","error"); return redirect(url_for("timetable_version",version_id=version_id))
    errors,_=_tt_validate(conn,version_id)
    if errors: conn.close(); flash("Final validation failed. Resolve blocking conflicts first.","error"); return redirect(url_for("timetable_version",version_id=version_id))
    conn.execute("UPDATE timetable_versions_v2 SET status='APPROVED',validation_status='PASSED',updated_at=CURRENT_TIMESTAMP WHERE id=?",(version_id,)); conn.execute("INSERT INTO timetable_approvals_v2(tenant_id,school_id,timetable_version_id,approval_level,assigned_role,assigned_user_id,status,decision,comment,decided_by,decided_at) VALUES(?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP)",(_tt_tenant(conn),current_school_id(),version_id,1,_tt_role(conn),session.get("user_id"),"approved","APPROVED",request.form.get("comment",""),session.get("user_id"))); conn.commit(); conn.close(); flash("Timetable approved.","success"); return redirect(url_for("timetable_version",version_id=version_id))


@app.route("/timetable/version/<int:version_id>/request-changes",methods=["POST"])
@login_required()
def timetable_request_changes(version_id):
    conn=get_db(); v=_tt_version(conn,version_id)
    if not v or not _tt_can_approve(conn): conn.close(); flash("You are not authorized to review this timetable.","error"); return redirect(url_for("timetable_hub"))
    comment=request.form.get("comment","").strip()
    if not comment: conn.close(); flash("Reviewer comment is required.","error"); return redirect(url_for("timetable_version",version_id=version_id))
    conn.execute("UPDATE timetable_versions_v2 SET status='CHANGES_REQUESTED',updated_at=CURRENT_TIMESTAMP WHERE id=?",(version_id,)); conn.execute("INSERT INTO timetable_audit_v2(tenant_id,school_id,timetable_version_id,user_id,role,action,previous_status,new_status,reason) VALUES(?,?,?,?,?,?,?,?,?)",(_tt_tenant(conn),current_school_id(),version_id,session.get("user_id"),_tt_role(conn),"Request changes",v["status"],"CHANGES_REQUESTED",comment)); conn.commit(); conn.close(); flash("Changes requested.","success"); return redirect(url_for("timetable_version",version_id=version_id))


@app.route("/timetable/version/<int:version_id>/reject",methods=["POST"])
@login_required()
def timetable_reject(version_id):
    conn=get_db(); v=_tt_version(conn,version_id); comment=request.form.get("comment","").strip()
    if not v or not _tt_can_approve(conn) or not comment: conn.close(); flash("Rejection requires approval permission and a reviewer comment.","error"); return redirect(url_for("timetable_version",version_id=version_id))
    conn.execute("UPDATE timetable_versions_v2 SET status='REJECTED',updated_at=CURRENT_TIMESTAMP WHERE id=?",(version_id,)); conn.execute("INSERT INTO timetable_audit_v2(tenant_id,school_id,timetable_version_id,user_id,role,action,previous_status,new_status,reason) VALUES(?,?,?,?,?,?,?,?,?)",(_tt_tenant(conn),current_school_id(),version_id,session.get("user_id"),_tt_role(conn),"Reject",v["status"],"REJECTED",comment)); conn.commit(); conn.close(); flash("Timetable rejected. Create a revision to continue.","success"); return redirect(url_for("timetable_version",version_id=version_id))


@app.route("/timetable/version/<int:version_id>/revision",methods=["POST"])
@login_required()
def timetable_revision(version_id):
    if not _tt_can_manage(get_db()):
        flash("You are not authorized to create timetable revisions.", "error"); return redirect(url_for("timetable_hub"))
    conn=get_db(); v=_tt_version(conn,version_id)
    if not v: conn.close(); flash("Timetable version not found.","error"); return redirect(url_for("timetable_hub"))
    new_no=conn.execute("SELECT COALESCE(MAX(version_number),0)+1 n FROM timetable_versions_v2 WHERE school_id=? AND tenant_id=?",(current_school_id(),_tt_tenant(conn))).fetchone()["n"]
    nid=insert_execute(conn,"INSERT INTO timetable_versions_v2(tenant_id,school_id,academic_session_id,term_id,timetable_type_id,version_number,status,validation_status,is_current,parent_version_id,created_by,revision_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(_tt_tenant(conn),current_school_id(),v["academic_session_id"],v["term_id"],v["timetable_type_id"],new_no,"DRAFT","PENDING",1,version_id,session.get("user_id"),request.form.get("reason","").strip())).lastrowid
    rows=conn.execute("SELECT day_id,slot_id,class_id,arm_id,subject_id,teacher_id,room_id,entry_type,is_fixed FROM timetable_entries_v2 WHERE timetable_version_id=?",(v["id"],)).fetchall()
    for r in rows: conn.execute("INSERT INTO timetable_entries_v2(tenant_id,school_id,timetable_version_id,day_id,slot_id,class_id,arm_id,subject_id,teacher_id,room_id,entry_type,is_fixed) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",(_tt_tenant(conn),current_school_id(),nid,*r))
    conn.commit(); conn.close(); flash(f"Revision {new_no} created.","success"); return redirect(url_for("timetable_version",version_id=nid))


@app.route("/timetable/version/<int:version_id>/publish",methods=["POST"])
@login_required()
def timetable_publish(version_id):
    conn=get_db(); v=_tt_version(conn,version_id)
    if not v or not _tt_can_publish(conn) or v["status"]!="APPROVED": conn.close(); flash("Publication requires an approved timetable and publication permission.","error"); return redirect(url_for("timetable_version",version_id=version_id))
    errors,_=_tt_validate(conn,version_id)
    if errors: conn.close(); flash("Final validation failed; publication is blocked.","error"); return redirect(url_for("timetable_version",version_id=version_id))
    conn.execute("UPDATE timetable_versions_v2 SET status='SUPERSEDED',is_current=0 WHERE school_id=? AND tenant_id=? AND status='PUBLISHED'",(current_school_id(),_tt_tenant(conn)))
    conn.execute("UPDATE timetable_versions_v2 SET status='PUBLISHED',is_current=1,published_by=?,published_at=CURRENT_TIMESTAMP WHERE id=?",(session.get("user_id"),version_id))
    conn.execute("INSERT INTO timetable_audit_v2(tenant_id,school_id,timetable_version_id,user_id,role,action,previous_status,new_status,reason) VALUES(?,?,?,?,?,?,?,?,?)",(_tt_tenant(conn),current_school_id(),version_id,session.get("user_id"),_tt_role(conn),"Publish",v["status"],"PUBLISHED","")); conn.commit(); conn.close(); flash("Timetable published successfully.","success"); return redirect(url_for("timetable_version",version_id=version_id))


@app.route("/timetable/class/<int:class_id>")
@login_required()
def timetable_class(class_id):
    conn=get_db(); sid=current_school_id(); tid=_tt_tenant(conn); cls=conn.execute("SELECT * FROM classes WHERE id=? AND school_id=?",(class_id,sid)).fetchone()
    if not cls: conn.close(); flash("Class not found.","error"); return redirect(url_for("timetable_hub"))
    version=conn.execute("SELECT * FROM timetable_versions_v2 WHERE school_id=? AND tenant_id=? AND status='PUBLISHED' ORDER BY id DESC LIMIT 1",(sid,tid)).fetchone()
    if not version: version=conn.execute("SELECT * FROM timetable_versions_v2 WHERE school_id=? AND tenant_id=? ORDER BY id DESC LIMIT 1",(sid,tid)).fetchone()
    entries=[]
    if version: entries=conn.execute("SELECT te.*,s.name subject_name,u.name teacher_name,r.room_name,ss.slot_name,ss.start_time,ss.end_time,sd.day_name,sd.day_order FROM timetable_entries_v2 te JOIN subjects s ON s.id=te.subject_id LEFT JOIN users u ON u.id=te.teacher_id LEFT JOIN timetable_rooms_v2 r ON r.id=te.room_id JOIN schedule_slots ss ON ss.id=te.slot_id JOIN school_days_v2 sd ON sd.id=te.day_id WHERE te.timetable_version_id=? AND te.class_id=? ORDER BY sd.day_order,ss.slot_number",(version["id"],class_id)).fetchall()
    conn.close(); return render_template("timetable_class_v2.html",class_row=cls,version=version,entries=entries,days=DAY_NAMES)


@app.route("/timetable/teacher/<int:teacher_id>")
@login_required()
def timetable_teacher(teacher_id):
    conn=get_db(); sid=current_school_id(); tid=_tt_tenant(conn); teacher=conn.execute("SELECT id,name,school_id FROM users WHERE id=? AND school_id=?",(teacher_id,sid)).fetchone()
    if not teacher: conn.close(); flash("Teacher not found.","error"); return redirect(url_for("timetable_hub"))
    if session.get("role") not in ("admin","sub_admin") and teacher_id!=session.get("user_id"):
        assigned=conn.execute("SELECT 1 FROM class_subjects cs JOIN classes c ON c.id=cs.class_id WHERE cs.teacher_id=? AND c.form_teacher_id=? AND c.school_id=? LIMIT 1",(session.get("user_id"),teacher_id,sid)).fetchone()
        if teacher_id!=session.get("user_id") and not assigned: conn.close(); flash("You don't have access to that teacher timetable.","error"); return redirect(url_for("timetable_hub"))
    version=conn.execute("SELECT * FROM timetable_versions_v2 WHERE school_id=? AND tenant_id=? AND status='PUBLISHED' ORDER BY id DESC LIMIT 1",(sid,tid)).fetchone(); entries=[]
    if version: entries=conn.execute("SELECT te.*,s.name subject_name,c.name class_name,r.room_name,ss.slot_name,ss.start_time,ss.end_time,sd.day_name,sd.day_order FROM timetable_entries_v2 te JOIN subjects s ON s.id=te.subject_id JOIN classes c ON c.id=te.class_id LEFT JOIN timetable_rooms_v2 r ON r.id=te.room_id JOIN schedule_slots ss ON ss.id=te.slot_id JOIN school_days_v2 sd ON sd.id=te.day_id WHERE te.timetable_version_id=? AND te.teacher_id=? ORDER BY sd.day_order,ss.slot_number",(version["id"],teacher_id)).fetchall()
    conn.close(); return render_template("timetable_teacher_v2.html",teacher=teacher,version=version,entries=entries)


@app.route("/timetable/export/<int:version_id>/<fmt>")
@login_required()
def timetable_export(version_id,fmt):
    conn=get_db(); v=_tt_version(conn,version_id)
    if not v: conn.close(); flash("Timetable version not found.","error"); return redirect(url_for("timetable_hub"))
    if v["status"] not in ("APPROVED","PUBLISHED","SUPERSEDED","ARCHIVED") and session.get("role") not in ("admin","sub_admin"):
        conn.close(); flash("You can only export published or approved timetables.","error"); return redirect(url_for("timetable_version",version_id=version_id))
    rows=conn.execute("SELECT sd.day_name,ss.slot_name,ss.start_time,ss.end_time,c.name,s.name,u.name,r.room_name FROM timetable_entries_v2 te JOIN school_days_v2 sd ON sd.id=te.day_id JOIN schedule_slots ss ON ss.id=te.slot_id JOIN classes c ON c.id=te.class_id JOIN subjects s ON s.id=te.subject_id LEFT JOIN users u ON u.id=te.teacher_id LEFT JOIN timetable_rooms_v2 r ON r.id=te.room_id WHERE te.timetable_version_id=? ORDER BY sd.day_order,ss.slot_number,c.name",(version_id,)).fetchall(); conn.close()
    headers=["Day","Slot","Start","End","Class/Arm","Subject","Teacher","Room"]; data=[tuple(r) for r in rows]
    if fmt=="csv":
        return send_file(build_csv(headers,data),as_attachment=True,download_name=f"timetable-v{v['version_number']}.csv",mimetype="text/csv")
    if fmt=="xlsx":
        return send_file(build_xlsx(f"Timetable v{v['version_number']}",headers,data),as_attachment=True,download_name=f"timetable-v{v['version_number']}.xlsx",mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    if fmt=="pdf":
        school=_tt_school(get_db()); buf=build_generic_table_pdf("School Timetable",f"Version {v['version_number']} · {v['status']}",headers,data,school_name=school['name'] if school else None); return send_file(buf,as_attachment=True,download_name=f"timetable-v{v['version_number']}.pdf",mimetype="application/pdf")
    return redirect(url_for("timetable_version",version_id=version_id))


@app.route("/my-class")
@login_required()
def my_class():
    """My Class Register. Lists ONLY the classes assigned to the signed-in staff member (Form Teacher of, or assigned subject teacher in),
    read live so an admin's change shows immediately. One Form class and nothing else goes straight to its register (as before)."""
    conn = get_db()
    mine = teacher_assigned_classes(conn, current_school_id(), session["user_id"])
    conn.close()
    if not mine:
        flash("You are not currently assigned to any class. Please ask your administrator to assign you.", "error")
        return redirect(url_for("dashboard"))
    if len(mine) == 1 and mine[0]["is_form"] and not mine[0]["subjects"]:
        return redirect(url_for("my_class_roster", class_id=mine[0]["id"]))
    return render_template("my_class_picker.html", classes=mine)


@app.route("/my-class/attendance")
@login_required()
def student_attendance_hub():
    """V104: 'Student Attendance' for class/form teachers: only the classes/arms they are assigned to (the roll-call page itself
    re-checks the assignment). One class -> straight to its roll call; several -> pick one."""
    conn = get_db()
    class_ids = form_teacher_class_ids(conn, session["user_id"])
    if not class_ids:
        conn.close()
        flash("You are not currently assigned as a Class/Form Teacher for any class, so there is no student attendance to take. Please ask your administrator to assign you.", "error")
        return redirect(url_for("dashboard"))
    if len(class_ids) == 1:
        conn.close()
        return redirect(url_for("roll_call", class_id=list(class_ids)[0]))
    qs = ",".join("?" for _ in class_ids)
    classes = conn.execute(f"SELECT * FROM classes WHERE id IN ({qs}) AND school_id=? ORDER BY name", (*class_ids, current_school_id())).fetchall()
    conn.close()
    return render_template("my_attendance_picker.html", classes=classes)


@app.route("/my-class/<int:class_id>", methods=["GET", "POST"])
@login_required()
def my_class_roster(class_id):
    conn = get_db()
    class_row = class_in_school(conn, class_id)
    if not class_row:
        conn.close()
        flash("Class not found.", "error")
        return redirect(url_for("dashboard"))
    if session["role"] not in ("admin", "sub_admin") and class_id not in form_teacher_class_ids(conn, session["user_id"]):
        conn.close()
        flash("You're not the form teacher for that class.", "error")
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        _dob, _gen, _ierrs = identity_errors(request.form, min_age=1)      # V107: Date of Birth and Gender are compulsory
        if _ierrs:
            conn.close()
            for _e in _ierrs:
                flash(_e, "error")
            return redirect(url_for("my_class_roster", class_id=class_id))
        try:
            cur = insert_execute(conn, 
                "INSERT INTO students (admission_no, first_name, last_name, other_names, "
                "gender, class_id, date_of_birth, religion, parent_name, parent_address, parent_email, parent_phone, parent_relationship) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    request.form["admission_no"].strip(),
                    request.form["first_name"].strip(),
                    request.form["last_name"].strip(),
                    request.form.get("other_names", "").strip() or None,
                    _gen,
                    class_id,
                    _dob,
                    request.form.get("religion", "").strip() or None,
                    request.form.get("parent_name", "").strip() or None,
                    request.form.get("parent_address", "").strip() or None,
                    request.form.get("parent_email", "").strip() or None,
                    request.form.get("parent_phone", "").strip() or None,
                    request.form.get("parent_relationship", "").strip() or None,
                ),
            )
            upsert_enrollment(conn, cur.lastrowid, class_id)
            conn.commit()
            flash("Student added to your class register.", "success")
        except Exception:
            flash("That Admission No. / Register No. is already in use in this class.", "error")

    students = conn.execute(
        "SELECT * FROM students WHERE class_id=? AND is_active=1 ORDER BY admission_no, last_name", (class_id,)
    ).fetchall()
    can_edit_adm = can_edit_admission_no(conn, class_id)
    conn.close()
    students = serial_numbers.add_serial_numbers(students)          # S/N: display only, numbered in the order shown
    return render_template(
        "my_class_roster.html", class_row=class_row, students=students, student_full_name=student_full_name,
        can_edit_adm=can_edit_adm
    )


REGISTER_ADMISSION_PERMISSION = "register.edit_admission_no"


def can_edit_admission_no(conn, class_id):
    """V155: may the signed-in person change student Admission / Register Nos. in THIS class's register?
    School Admin / Sub-Admin: yes. A Class Teacher: only for a class they are assigned to AND only while the School Admin's grant is ticked
    (read fresh from the database on every request, so revoking takes effect immediately). Everyone else: no."""
    if session.get("role") in ("admin", "sub_admin"):
        return True
    uid = session.get("user_id")
    if not uid or class_id not in form_teacher_class_ids(conn, uid):
        return False
    return v63_core.has_workflow_permission(conn, uid, REGISTER_ADMISSION_PERMISSION)


def admission_no_taken(conn, class_id, admission_no, exclude_student_id=None):
    """V155: True when another student of THIS class already has that Admission / Register No. (trimmed, case-insensitive).
    The same number may exist in a different class, so the check is never wider than the class."""
    row = conn.execute(
        "SELECT 1 FROM students WHERE class_id=? AND LOWER(TRIM(admission_no))=LOWER(TRIM(?)) AND id<>? LIMIT 1",
        (class_id, admission_no, exclude_student_id or 0)).fetchone()
    return bool(row)


def _require_own_class(conn, class_id):
    class_row = class_in_school(conn, class_id)
    if not class_row:
        return None
    if session["role"] not in ("admin", "sub_admin") and class_id not in form_teacher_class_ids(conn, session["user_id"]):
        return None
    return class_row


STUDENT_ATTENDANCE_STATUSES = ("present", "absent", "late", "excused")


@app.route("/my-class/<int:class_id>/roll-call", methods=["GET", "POST"])
@login_required()
@sqlite_ops.retry_on_lock
def roll_call(class_id):
    conn = get_db()
    class_row = _require_own_class(conn, class_id)
    if not class_row:
        conn.close()
        flash("You're not the form teacher for that class.", "error")
        return redirect(url_for("dashboard"))

    term = current_term(conn)
    if not term:
        conn.close()
        flash("There's no active term set up yet. Ask your admin to set one under Setup → Terms.", "error")
        return redirect(url_for("dashboard"))

    school_id = current_school_id()
    # Attendance can only ever be taken for the school's CURRENT date, read from the server clock in the school's timezone.
    # No date is accepted from the browser (a date picker or a hidden field is ignored/validated, never trusted).
    today = v63_core.school_today(conn, school_id)
    students = conn.execute(
        "SELECT * FROM students WHERE class_id=? AND is_active=1 ORDER BY admission_no, last_name", (class_id,)
    ).fetchall()
    existing_rows = {r["student_id"]: r for r in conn.execute(
        "SELECT * FROM attendance_records WHERE class_id=? AND term_id=? AND date=?", (class_id, term["id"], today)).fetchall()}

    if request.method == "POST":
        ok, message = v63_core.validate_attendance_date(conn, school_id, request.form.get("date"))
        if not ok:
            conn.close()
            flash(message, "error")
            return redirect(url_for("roll_call", class_id=class_id))
        correcting = request.form.get("mode") == "correct"
        reason = (request.form.get("correction_reason") or "").strip()[:300]
        if existing_rows and not correcting:
            conn.close()
            flash("Attendance for today has already been recorded for this class. Use the correction form below (a reason is required).", "error")
            return redirect(url_for("roll_call", class_id=class_id))
        if correcting and (not existing_rows or not reason):
            conn.close()
            flash("A correction needs existing attendance for today and a reason.", "error")
            return redirect(url_for("roll_call", class_id=class_id))
        arm = class_row["arm"] if "arm" in class_row.keys() else None
        counts = {k: 0 for k in STUDENT_ATTENDANCE_STATUSES}
        changed = 0
        for s in students:
            raw = request.form.get(f"status_{s['id']}")
            detail = raw if raw in STUDENT_ATTENDANCE_STATUSES else "present"
            status = "absent" if detail in ("absent", "excused") else "present"
            counts[detail] += 1
            prev = existing_rows.get(s["id"])
            if prev is None:
                conn.execute(
                    "INSERT INTO attendance_records (student_id, class_id, term_id, date, status, detail_status, recorded_by, source, server_recorded_at, recorded_at) "
                    "VALUES (?,?,?,?,?,?,?,'online',?,?)",
                    (s["id"], class_id, term["id"], today, status, detail, session["user_id"], v63_core.server_stamp(), v63_core.server_stamp()))
                v63_core.audit_attendance(conn, school_id=school_id, subject_type="student", subject_id=s["id"], attendance_date=today, status=detail,
                                          action="record", recorded_by=session["user_id"], recorder_name=session.get("name"),
                                          recorder_role=_actor_role_label(), class_id=class_id, class_arm=arm, term_id=term["id"])
                changed += 1
            elif (prev["detail_status"] or prev["status"]) != detail:
                conn.execute(
                    "UPDATE attendance_records SET status=?, detail_status=?, corrected_at=?, corrected_by=?, correction_reason=? WHERE id=?",
                    (status, detail, v63_core.server_stamp(), session["user_id"], reason, prev["id"]))
                v63_core.audit_attendance(conn, school_id=school_id, subject_type="student", subject_id=s["id"], attendance_date=today, status=detail,
                                          previous_status=prev["detail_status"] or prev["status"], action="correct", recorded_by=session["user_id"],
                                          recorder_name=session.get("name"), recorder_role=_actor_role_label(), class_id=class_id, class_arm=arm,
                                          term_id=term["id"], correction_reason=reason)
                changed += 1
            recompute_attendance(conn, s["id"], term["id"])
        conn.commit()
        log_audit(
            conn, session["role"], session.get("name"),
            "roll_call_correction" if correcting else "roll_call",
            f"{class_row['name']} — {today}: " + ", ".join(f"{n} {k}" for k, n in counts.items() if n),
            school_id=school_id,
        )
        flash(f"Attendance {'corrected' if correcting else 'saved'} for {format_dmy(today)} — "
              f"{counts['present']} present, {counts['late']} late, {counts['absent']} absent, {counts['excused']} excused.", "success")
        conn.close()
        return redirect(url_for("roll_call", class_id=class_id))

    existing = {sid_: (r["detail_status"] or r["status"]) for sid_, r in existing_rows.items()}
    now_label = v63_core.friendly_now(conn, school_id)
    conn.close()
    return render_template(
        "roll_call.html", class_row=class_row, students=students, student_full_name=student_full_name,
        date_str=today, existing=existing, today=today, now_label=now_label, recorded=bool(existing_rows),
        statuses=STUDENT_ATTENDANCE_STATUSES,
    )


@app.route("/my-class/<int:class_id>/roll-call/history")
@login_required()
def roll_call_history(class_id):
    conn = get_db()
    class_row = _require_own_class(conn, class_id)
    if not class_row:
        conn.close()
        flash("You're not the form teacher for that class.", "error")
        return redirect(url_for("dashboard"))

    term = current_term(conn)
    if not term:
        conn.close()
        flash("There's no active term set up yet. Ask your admin to set one under Setup → Terms.", "error")
        return redirect(url_for("dashboard"))

    students = conn.execute(
        "SELECT s.*, sti.days_school_opened, sti.days_present, sti.days_absent "
        "FROM students s LEFT JOIN student_term_info sti ON sti.student_id=s.id AND sti.term_id=? "
        "WHERE s.class_id=? AND s.is_active=1 ORDER BY s.admission_no, s.last_name",
        (term["id"], class_id),
    ).fetchall()
    summaries = []
    for s in students:
        opened = s["days_school_opened"] or 0
        present = s["days_present"] or 0
        absent = s["days_absent"] or 0
        summaries.append({
            "student": s, "opened": opened, "present": present, "absent": absent,
            "percentage": attendance_percentage(present, opened),
        })

    dates = conn.execute(
        "SELECT date, "
        "SUM(CASE WHEN status='present' THEN 1 ELSE 0 END) AS present, "
        "SUM(CASE WHEN status='absent' THEN 1 ELSE 0 END) AS absent "
        "FROM attendance_records WHERE class_id=? AND term_id=? GROUP BY date ORDER BY date DESC",
        (class_id, term["id"]),
    ).fetchall()
    conn.close()
    return render_template(
        "roll_call_history.html", class_row=class_row, summaries=summaries, dates=dates,
        student_full_name=student_full_name,
    )


@app.route("/my-class/<int:class_id>/csv_template")
@login_required()
def my_class_csv_template(class_id):
    conn = get_db()
    class_row = _require_own_class(conn, class_id)
    if not class_row:
        conn.close()
        flash("You're not the form teacher for that class.", "error")
        return redirect(url_for("dashboard"))
    students = conn.execute(
        "SELECT * FROM students WHERE class_id=? AND is_active=1 ORDER BY admission_no, last_name", (class_id,)
    ).fetchall()
    conn.close()

    buf = io.StringIO()
    writer = csv_module.writer(buf)
    writer.writerow([
        "S/N", "admission_no", "first_name", "last_name", "other_names", "gender",
        "date_of_birth", "religion", "parent_name", "parent_address", "parent_email", "parent_phone", "parent_relationship",
    ])
    for n, s in enumerate(students, start=1):
        writer.writerow([
            n, s["admission_no"], s["first_name"], s["last_name"], s["other_names"] or "",
            s["gender"] or "", s["date_of_birth"] or "", s["religion"] or "",
            s["parent_name"] or "", s["parent_address"] or "", s["parent_email"] or "", s["parent_phone"] or "",
            s["parent_relationship"] or "",
        ])
    mem = io.BytesIO(buf.getvalue().encode("utf-8"))
    fname = f"class_register_{class_row['name']}.csv".replace(" ", "_")
    return send_file(mem, mimetype="text/csv", as_attachment=True, download_name=fname)


@app.route("/my-class/<int:class_id>/register/export")
@login_required()
def class_register_export(class_id):
    """Class Register as CSV / Excel / PDF, numbered 1..N in the order shown on screen. Same access rule as the register page."""
    conn = get_db()
    class_row = _require_own_class(conn, class_id)
    if not class_row:
        conn.close()
        flash("You're not the form teacher for that class.", "error")
        return redirect(url_for("dashboard"))
    students = conn.execute(
        "SELECT * FROM students WHERE class_id=? AND is_active=1 ORDER BY last_name, first_name", (class_id,)).fetchall()
    conn.close()
    headers, rows = serial_numbers.with_serial_column(
        ["Admission No.", "Student", "Gender", "Status", "Register No."],
        [[s["admission_no"], student_full_name(s), s["gender"] or "", s["status"] or "Active", s["register_no"] or ""] for s in students])
    fname = f"class_register_{class_row['name']}".replace(" ", "_")
    fmt = request.args.get("format", "csv")
    return _send_report(fmt if fmt in ("csv", "xlsx", "pdf") else "csv", "Class Register", headers, rows, fname, subtitle=class_row["name"])


@app.route("/my-class/<int:class_id>/csv_upload", methods=["POST"])
@login_required()
def my_class_csv_upload(class_id):
    """V104: validate everything first; existing students are updated ONLY with the cells the file actually fills in
    (a blank cell never erases saved data) and nothing is saved unless the whole file is valid."""
    conn = get_db()
    class_row = _require_own_class(conn, class_id)
    if not class_row:
        conn.close()
        flash("You're not the form teacher for that class.", "error")
        return redirect(url_for("dashboard"))
    file = request.files.get("csv_file")
    if not file or file.filename == "":
        conn.close()
        flash("Please choose a CSV file to upload.", "error")
        return redirect(url_for("my_class_roster", class_id=class_id))
    try:
        rows, ignored = csvi.read_table(file, required=("admission_no", "first_name", "last_name", "gender", "date_of_birth"),
                                        optional=("other_names", "religion", "parent_name", "parent_address",
                                                  "parent_email", "parent_phone", "parent_relationship"))
    except csvi.CsvProblem as exc:
        conn.close()
        flash(f"Import not done: {exc}", "error")
        return redirect(url_for("my_class_roster", class_id=class_id))
    existing = {(s["admission_no"] or "").strip().lower(): s["id"] for s in conn.execute("SELECT id, admission_no FROM students WHERE class_id=?", (class_id,)).fetchall()}
    errors, plan_rows, seen = [], [], {}
    for n, row in rows:
        before = len(errors)
        adm, fn, ln = row.get("admission_no", ""), row.get("first_name", ""), row.get("last_name", "")
        for col, val in (("admission_no", adm), ("first_name", fn), ("last_name", ln)):
            if not val:
                errors.append(f"Row {n}, column {col}: required but empty")
        if row.get("__extra__"):
            errors.append(f"Row {n}: has more values than headings (put values that contain commas in quotes)")
        gender, e1 = csvi.v_gender(row.get("gender", ""))
        dob, e2 = csvi.v_date(row.get("date_of_birth", ""))
        pemail, e3 = csvi.v_email(row.get("parent_email", ""))
        pphone, e4 = csvi.v_phone(row.get("parent_phone", ""))
        if not (row.get("gender") or "").strip() and not e1: e1 = "gender is required - use M or F"          # V107: compulsory
        if not (row.get("date_of_birth") or "").strip() and not e2: e2 = "date of birth is required - use YYYY-MM-DD"   # V107: compulsory
        for col, e in (("gender", e1), ("date_of_birth", e2), ("parent_email", e3), ("parent_phone", e4)):
            if e:
                errors.append(f"Row {n}, column {col}: {e}")
        if adm:
            if adm.lower() in seen:
                errors.append(f"Row {n}, column admission_no: '{adm}' is repeated in this file (first on row {seen[adm.lower()]})")
            seen.setdefault(adm.lower(), n)
        if len(errors) == before:
            plan_rows.append((adm, fn, ln, {"other_names": row.get("other_names") or None, "gender": gender, "date_of_birth": dob, "religion": row.get("religion") or None,
                                            "parent_name": row.get("parent_name") or None, "parent_address": row.get("parent_address") or None,
                                            "parent_email": pemail, "parent_phone": pphone, "parent_relationship": row.get("parent_relationship") or None}))
    if errors:
        conn.close()
        flash(f"No changes were saved. {len(errors)} problem(s) to fix: {csvi.summarize(errors)}", "error")
        return redirect(url_for("my_class_roster", class_id=class_id))
    added = updated = 0
    try:
        for adm, fn, ln, extra in plan_rows:
            sid_existing = existing.get(adm.lower())
            if sid_existing:
                sets, vals = ["first_name=?", "last_name=?"], [fn, ln]
                for col, val in extra.items():
                    if val not in (None, ""):                       # blank cell = leave the saved value alone
                        sets.append(f"{col}=?"); vals.append(val)
                conn.execute(f"UPDATE students SET {', '.join(sets)} WHERE id=? AND class_id=?", (*vals, sid_existing, class_id))
                updated += 1
            else:
                cur = insert_execute(conn, 
                    "INSERT INTO students (admission_no, first_name, last_name, other_names, gender, class_id, date_of_birth, religion, parent_name, "
                    "parent_address, parent_email, parent_phone, parent_relationship) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (adm, fn, ln, extra["other_names"], extra["gender"], class_id, extra["date_of_birth"], extra["religion"], extra["parent_name"],
                     extra["parent_address"], extra["parent_email"], extra["parent_phone"], extra["parent_relationship"]))
                upsert_enrollment(conn, cur.lastrowid, class_id)
                added += 1
        conn.commit()
    except Exception:
        conn.rollback()
        conn.close()
        flash("The import could not be completed, so nothing was saved. Please check the file and try again.", "error")
        return redirect(url_for("my_class_roster", class_id=class_id))
    conn.close()
    flash(f"Imported: {added} new student(s) added, {updated} existing student(s) updated.", "success")
    return redirect(url_for("my_class_roster", class_id=class_id))


@app.route("/my-class/<int:class_id>/students/<int:student_id>/edit", methods=["POST"])
@login_required()
def my_class_edit_student(class_id, student_id):
    conn = get_db()
    class_row = class_in_school(conn, class_id)
    if not class_row or (session["role"] not in ("admin", "sub_admin") and class_id not in form_teacher_class_ids(conn, session["user_id"])):
        conn.close()
        flash("You're not the form teacher for that class.", "error")
        return redirect(url_for("dashboard"))
    existing_student = conn.execute("SELECT * FROM students WHERE id=? AND class_id=?", (student_id, class_id)).fetchone()
    if not existing_student:
        conn.close()
        flash("Student not found in this class.", "error")
        return redirect(url_for("my_class_roster", class_id=class_id))
    is_school_admin_user = session["role"] in ("admin", "sub_admin")
    try:
        status = request.form.get("status", "Active")
        if status not in ("Active", "Graduated", "Transferred", "Withdrawn", "Suspended"):
            status = "Active"
        _dob, _gen, _ierrs = identity_errors(request.form, min_age=1)
        if _ierrs:
            conn.close()
            for _e in _ierrs:
                flash(_e, "error")
            return redirect(request.referrer or url_for("dashboard"))
        # Administrative status stays with the school administration. The Admission No. / Register No. can also be changed by an assigned
        # Class Teacher, but only while the School Admin has granted that permission (V155).
        if not is_school_admin_user:
            status = existing_student["status"] or "Active"
        old_adm = existing_student["admission_no"]
        protected_admission_no = old_adm
        submitted_adm = (request.form.get("admission_no") or "").strip()
        if submitted_adm != (old_adm or "").strip() or not submitted_adm:
            if not can_edit_admission_no(conn, class_id):
                if submitted_adm and submitted_adm != (old_adm or "").strip():
                    flash("You do not have permission to change Admission / Register Nos. Other details were saved. Ask the School Admin if this should change.", "error")
            elif not submitted_adm:
                conn.close()
                flash("Admission No. / Register No. cannot be empty.", "error")
                return redirect(url_for("my_class_roster", class_id=class_id))
            elif admission_no_taken(conn, class_id, submitted_adm, exclude_student_id=student_id):
                conn.close()
                flash(f"Admission No. / Register No. '{submitted_adm}' is already used by another student in this class. "
                      "(The same number may be used in a different class.) Nothing was changed.", "error")
                return redirect(url_for("my_class_roster", class_id=class_id))
            else:
                protected_admission_no = submitted_adm
        conn.execute(
            "UPDATE students SET first_name=?, last_name=?, other_names=?, admission_no=?, gender=?, "
            "date_of_birth=?, religion=?, parent_name=?, parent_address=?, parent_email=?, parent_phone=?, parent_relationship=?, "
            "status=?, phone=?, is_active=? "
            "WHERE id=? AND class_id=?",
            (
                request.form["first_name"].strip(),
                request.form["last_name"].strip(),
                request.form.get("other_names", "").strip() or None,
                protected_admission_no,
                _gen,
                _dob,
                request.form.get("religion", "").strip() or None,
                request.form.get("parent_name", "").strip() or None,
                request.form.get("parent_address", "").strip() or None,
                request.form.get("parent_email", "").strip() or None,
                request.form.get("parent_phone", "").strip() or None,
                request.form.get("parent_relationship", "").strip() or None,
                status,
                request.form.get("phone", "").strip() or None,
                (1 if status == "Active" else 0) if is_school_admin_user else existing_student["is_active"],
                student_id, class_id,
            ),
        )
        conn.commit()
        student_name = f"{request.form['first_name'].strip()} {request.form['last_name'].strip()}"
        if protected_admission_no != old_adm:
            log_audit(conn, session["role"], session.get("name"), "student_admission_no_changed",
                      f"{student_name}: Admission/Register No. '{old_adm}' -> '{protected_admission_no}'",
                      school_id=current_school_id(), class_id=class_id)
        if status != (existing_student["status"] or "Active"):
            log_audit(conn, session["role"], session.get("name"), "student_status_changed",
                      f"{student_name}: {existing_student['status'] or 'Active'} -> {status}",
                      school_id=current_school_id(), class_id=class_id)
        else:
            log_audit(conn, session["role"], session.get("name"), "student_profile_updated",
                      f"{student_name} profile updated", school_id=current_school_id(), class_id=class_id)
        flash("Student details updated.", "success")
    except sqlite3.IntegrityError:
        conn.rollback()
        flash("That Admission No. / Register No. is already used by another student in this class.", "error")
    except Exception:
        conn.rollback()
        app.logger.exception("Roster student edit failed")
        flash("The student could not be saved. Please check the details and try again.", "error")
    conn.close()
    return redirect(url_for("my_class_roster", class_id=class_id))


# ---------- score entry (teacher) ----------

SCORE_SORT_MODES = ("default", "az", "za")


def score_sort_mode(raw):
    """V155: the Score Entry order the person asked for. Anything unknown means the school's normal register order."""
    raw = (raw or "").strip().lower()
    return raw if raw in SCORE_SORT_MODES else "default"


def sort_students_for_scores(students, mode):
    """V155: A-Z / Z-A by the name shown on screen (Surname Firstname Othername), case- and accent-insensitive; ties keep register order."""
    mode = score_sort_mode(mode)
    rows = list(students)
    if mode == "default":
        return rows
    return sorted(rows, key=lambda r: student_full_name(r).casefold(), reverse=(mode == "za"))


def _score_boot(class_row, subject_row, config, students, existing, grade_bands, lock, sort_mode="default"):
    """V106: everything the React score grid needs, as plain JSON (fields + their maximums, grade bands, lock, students + saved scores)."""
    fields = [{"key": "ca1", "label": "CA1", "max": config["ca1_max"]}, {"key": "ca2", "label": "CA2", "max": config["ca2_max"]}]
    if ca3_enabled(config):
        fields.append({"key": "ca3", "label": "CA3", "max": config["ca3_max"]})
    fields.append({"key": "exam", "label": "Exam", "max": config["exam_max"]})
    rows = []
    for st in students:
        ex = existing.get(st["id"])
        rec = {"id": st["id"], "adm": st["admission_no"], "name": student_full_name(st), "has_row": ex is not None,
               "v": ((ex["updated_at"] if "updated_at" in ex.keys() else "") or "") if ex is not None else ""}
        for f in fields:
            rec[f["key"]] = (ex[f["key"]] if ex is not None else None)
        rows.append(rec)
    return {"fields": fields, "bands": [{"grade": b["grade"], "remark": b["remark"], "min_score": b["min_score"], "max_score": b["max_score"]} for b in grade_bands],
            "lock": lock, "students": rows, "csrf": get_csrf_token(), "sort": sort_mode,
            "save_url": url_for("api_score_row", class_id=class_row["id"], subject_id=subject_row["id"])}


@app.route("/scores/<int:class_id>/<int:subject_id>", methods=["GET", "POST"])
@login_required()
@sqlite_ops.retry_on_lock
def score_entry(class_id, subject_id):
    conn = get_db()
    term = current_term(conn)
    if not term:
        conn.close()
        flash("No active term set. Ask the admin to activate a term.", "error")
        return redirect(url_for("dashboard"))

    class_row = class_in_school(conn, class_id)
    subject_row = subject_in_school(conn, subject_id)
    if not class_row or not subject_row:
        conn.close()
        flash("Class or subject not found.", "error")
        return redirect(url_for("dashboard"))
    level = class_row["level"] if "level" in class_row.keys() else None
    needed = "edit" if request.method == "POST" else "view"
    # Oversight roles (admin, sub-admin, principal, vice principal, exam officer) may LOOK at any class + subject; nobody but the assigned
    # subject teacher may write (score_write_denial, below, also guards the POST and every other write path).
    _oversight = is_senior_staff(conn)
    if not can_access_scope(session.get("user_id"), current_school_id(), needed,
                            school_level=level, class_id=class_id, subject_id=subject_id) and not (needed == "view" and _oversight):
        conn.close()
        flash("You do not have permission for this class and subject.", "error")
        return redirect(url_for("dashboard"))

    cs = conn.execute(
        "SELECT * FROM class_subjects WHERE class_id=? AND subject_id=?", (class_id, subject_id)
    ).fetchone()
    if not cs:
        conn.close()
        flash("This subject is not assigned to this class.", "error")
        return redirect(url_for("dashboard"))
    if session["role"] == "teacher" and cs["teacher_id"] != session["user_id"] and not (needed == "view" and _oversight):
        conn.close()
        flash("You are not assigned to teach this subject/class.", "error")
        return redirect(url_for("dashboard"))

    config = get_grading_config(conn)
    _write_denied = score_write_denial(conn, class_id, subject_id)

    if request.method == "POST":
        if _write_denied:
            conn.close()
            flash(_write_denied, "error")
            return redirect(url_for("score_entry", class_id=class_id, subject_id=subject_id))
        _lock = v63_core.publication_status(conn, current_school_id(), class_id, term["id"])
        if _lock in v63_core.LOCKED_STATES:
            conn.close()
            flash(f"Scores are locked - this class's result is '{v63_core.STATE_LABELS[_lock]}'. It must be returned or reopened (with a reason) before scores can change.", "error")
            return redirect(url_for("score_entry", class_id=class_id, subject_id=subject_id))
        students_ids = request.form.getlist("student_id")
        allowed_ids = {r["id"] for r in conn.execute(
            "SELECT id FROM students WHERE class_id=?", (class_id,)).fetchall()}
        use_ca3 = ca3_enabled(config)
        bad_rows = []
        for sid in students_ids:
            if not sid.isdigit() or int(sid) not in allowed_ids:
                continue  # never write a score for a student outside this class
            sid = int(sid)
            try:
                ca1 = float(request.form.get(f"ca1_{sid}", "0") or "0")
                ca2 = float(request.form.get(f"ca2_{sid}", "0") or "0")
                ca3 = float(request.form.get(f"ca3_{sid}", "0") or "0") if use_ca3 else 0.0
                exam = float(request.form.get(f"exam_{sid}", "0") or "0")
            except ValueError:
                bad_rows.append(f"student {sid}: scores must be numbers")
                continue
            errs = score_range_errors(config, ca1, ca2, ca3, exam)
            if errs:
                bad_rows.append(f"student {sid}: " + "; ".join(errs))
                continue
            try:
                save_score(conn, sid, subject_id, term["id"], ca1, ca2, ca3, exam, session["user_id"],
                           reason=request.form.get("change_reason"))
            except ScoreChangeError as exc:
                bad_rows.append(f"student {sid}: {exc}")
        conn.commit()
        if bad_rows:
            flash("Some rows were not saved — " + " | ".join(bad_rows[:5]), "error")
        else:
            flash("Scores saved.", "success")

    students = conn.execute(
        "SELECT * FROM students WHERE class_id=? AND is_active=1 ORDER BY admission_no, last_name", (class_id,)
    ).fetchall()
    sort_mode = score_sort_mode(request.args.get("sort"))
    students = sort_students_for_scores(students, sort_mode)
    existing = {
        row["student_id"]: row
        for row in conn.execute(
            "SELECT * FROM scores WHERE subject_id=? AND term_id=? AND student_id IN "
            "(SELECT id FROM students WHERE class_id=?)", (subject_id, term["id"], class_id)
        ).fetchall()
    }
    grade_bands = [dict(r) for r in conn.execute(
        "SELECT grade, remark, min_score, max_score FROM grade_scale WHERE school_id=? ORDER BY min_score DESC", (current_school_id(),)).fetchall()]
    _state = v63_core.publication_status(conn, current_school_id(), class_id, term["id"])
    lock = {"locked": _state in v63_core.LOCKED_STATES, "label": v63_core.STATE_LABELS.get(_state, _state), "published": bool(term["is_published"]) if "is_published" in term.keys() else False}
    read_only = bool(_write_denied)
    view_rows, teacher_name = [], None
    if read_only:
        # View-only page: totals and grades are computed server-side with the same rules as the result sheets.
        for st in students:
            ex = existing.get(st["id"])
            row = {"adm": st["admission_no"], "name": student_full_name(st), "entered": ex is not None}
            if ex is not None:
                tot = compute_total(ex["ca1"], ex["ca2"], ex["exam"], ex["ca3"])
                row.update(ca1=ex["ca1"], ca2=ex["ca2"], ca3=ex["ca3"], exam=ex["exam"], total=tot)
                row["grade"], row["remark"] = grade_for(tot, conn, current_school_id())
            view_rows.append(row)
        t = conn.execute("SELECT name FROM users WHERE id=? AND school_id=?", (cs["teacher_id"], current_school_id())).fetchone() if cs["teacher_id"] else None
        teacher_name = t["name"] if t else None
    conn.close()
    shown_students = serial_numbers.add_serial_numbers(students)        # S/N: display only, numbered in the order shown
    view_rows = serial_numbers.add_serial_numbers(view_rows)
    return render_template(
        "score_entry.html", students=shown_students, existing=existing, config=config,
        class_row=class_row, subject_row=subject_row, term=term, student_full_name=student_full_name,
        grade_bands=grade_bands, lock=lock, use_ca3=ca3_enabled(config),
        read_only=read_only, read_only_reason=_write_denied, view_rows=view_rows, teacher_name=teacher_name,
        score_boot=None if read_only else _score_boot(class_row, subject_row, config, students, existing, grade_bands, lock, sort_mode),
        sort_mode=sort_mode,
    )


@app.route("/api/scores/<int:class_id>/<int:subject_id>/row", methods=["POST"])
@login_required()
@sqlite_ops.retry_on_lock
def api_score_row(class_id, subject_id):
    """V106: save ONE student's score row from the React score-entry grid (JSON in, JSON out). It applies exactly the rules of the
    form POST above - same permission scope, same assigned-teacher check, same result lock, same range validation, same
    save_score() (so the audit trail and the 'reason required once published' rule are identical) - then returns the
    authoritative total / grade / remark computed by the server."""
    import math
    body = request.get_json(silent=True) or {}
    conn = get_db()
    term = current_term(conn)
    if not term:
        conn.close(); return jsonify({"ok": False, "error": "No active term set."}), 409
    class_row, subject_row = class_in_school(conn, class_id), subject_in_school(conn, subject_id)
    if not class_row or not subject_row:
        conn.close(); return jsonify({"ok": False, "error": "Class or subject not found."}), 404
    level = class_row["level"] if "level" in class_row.keys() else None
    if not can_access_scope(session.get("user_id"), current_school_id(), "edit", school_level=level, class_id=class_id, subject_id=subject_id):
        conn.close(); return jsonify({"ok": False, "error": "You do not have permission for this class and subject."}), 403
    cs = conn.execute("SELECT * FROM class_subjects WHERE class_id=? AND subject_id=?", (class_id, subject_id)).fetchone()
    if not cs:
        conn.close(); return jsonify({"ok": False, "error": "This subject is not assigned to this class."}), 404
    _denied = score_write_denial(conn, class_id, subject_id)
    if _denied:
        security_event(conn, "score_write_denied", "denied", f"class={class_id} subject={subject_id}", "score", f"{class_id}/{subject_id}", school_id=current_school_id())
        conn.commit(); conn.close(); return jsonify({"ok": False, "error": _denied}), 403
    _lock = v63_core.publication_status(conn, current_school_id(), class_id, term["id"])
    if _lock in v63_core.LOCKED_STATES:
        conn.close()
        return jsonify({"ok": False, "locked": True, "error": f"Scores are locked - this class's result is '{v63_core.STATE_LABELS[_lock]}'."}), 423
    sid = body.get("student_id")
    allowed = {r["id"] for r in conn.execute("SELECT id FROM students WHERE class_id=?", (class_id,)).fetchall()}
    if not isinstance(sid, int) or sid not in allowed:
        conn.close(); return jsonify({"ok": False, "error": "That student is not in this class."}), 404
    config = get_grading_config(conn)
    use_ca3 = ca3_enabled(config)
    vals = {}
    for key in ("ca1", "ca2", "ca3", "exam"):
        raw = body.get(key)
        try:
            v = 0.0 if raw in (None, "") else float(raw)
        except (TypeError, ValueError):
            conn.close(); return jsonify({"ok": False, "errors": {key: "Enter a number."}, "error": f"{key.upper()} must be a number."}), 400
        if not math.isfinite(v):
            conn.close(); return jsonify({"ok": False, "errors": {key: "Enter a number."}, "error": f"{key.upper()} must be a number."}), 400
        vals[key] = v if (key != "ca3" or use_ca3) else 0.0
    errs = score_range_errors(config, vals["ca1"], vals["ca2"], vals["ca3"], vals["exam"])
    if errs:
        conn.close(); return jsonify({"ok": False, "error": "; ".join(errs)}), 400
    try:
        save_score(conn, sid, subject_id, term["id"], vals["ca1"], vals["ca2"], vals["ca3"], vals["exam"], session["user_id"],
                   reason=(body.get("reason") or None))
    except ScoreChangeError as exc:
        conn.close(); return jsonify({"ok": False, "needs_reason": True, "error": str(exc)}), 422
    conn.commit()
    total = compute_total(vals["ca1"], vals["ca2"], vals["exam"], vals["ca3"])
    grade, remark = grade_for(total, conn, current_school_id())
    _ver = conn.execute("SELECT updated_at FROM scores WHERE student_id=? AND subject_id=? AND term_id=?", (sid, subject_id, term["id"])).fetchone()
    conn.close()
    return jsonify({"ok": True, "student_id": sid, "total": total, "grade": grade, "remark": remark,
                    "updated_at": (_ver["updated_at"] if _ver else "") or "",
                    "saved_at": datetime.datetime.now().strftime("%H:%M:%S")})


@app.route("/scores/<int:class_id>/<int:subject_id>/csv_template")
@login_required()
def score_csv_template(class_id, subject_id):
    conn = get_db()
    class_row = class_in_school(conn, class_id)
    subject_row = subject_in_school(conn, subject_id)
    term = current_term(conn)
    if not class_row or not subject_row or not term:
        conn.close()
        flash("Class, subject, or active term not found.", "error")
        return redirect(url_for("dashboard"))
    level = class_row["level"] if "level" in class_row.keys() else None
    if not can_access_scope(session.get("user_id"), current_school_id(), "view", school_level=level, class_id=class_id, subject_id=subject_id):
        conn.close()
        flash("You do not have permission for this class and subject.", "error")
        return redirect(url_for("dashboard"))

    config = get_grading_config(conn)
    students = conn.execute(
        "SELECT * FROM students WHERE class_id=? AND is_active=1 ORDER BY admission_no, last_name", (class_id,)
    ).fetchall()
    existing = {
        row["student_id"]: row
        for row in conn.execute(
            "SELECT * FROM scores WHERE subject_id=? AND term_id=? AND student_id IN "
            "(SELECT id FROM students WHERE class_id=?)", (subject_id, term["id"], class_id)
        ).fetchall()
    }
    conn.close()

    buf = io.StringIO()
    writer = csv_module.writer(buf)
    use_ca3 = ca3_enabled(config)
    # V104: headings are the fields the import reads (no student_name / total columns, no comment row). S/N leads the file for the teacher's
    # reference (same order as the sheet); the import ignores it and it is never stored.
    rows = []
    for s in students:
        sc = existing.get(s["id"])
        ca1 = sc["ca1"] if sc else ""
        ca2 = sc["ca2"] if sc else ""
        ca3 = (sc["ca3"] or 0) if sc else ""
        exam = sc["exam"] if sc else ""
        rows.append([s["admission_no"], ca1, ca2] + ([ca3] if use_ca3 else []) + [exam])
    headers, rows = serial_numbers.with_serial_column(["admission_no", "ca1", "ca2"] + (["ca3"] if use_ca3 else []) + ["exam"], rows)
    writer.writerow(headers)
    writer.writerows(rows)
    mem = io.BytesIO(buf.getvalue().encode("utf-8"))
    fname = f"scores_{class_row['name']}_{subject_row['name']}.csv".replace(" ", "_")
    return send_file(mem, mimetype="text/csv", as_attachment=True, download_name=fname)


@app.route("/scores/<int:class_id>/<int:subject_id>/csv_upload", methods=["POST"])
@login_required()
def score_csv_upload(class_id, subject_id):
    conn = get_db()
    class_row = class_in_school(conn, class_id)
    subject_row = subject_in_school(conn, subject_id)
    term = current_term(conn)
    if not class_row or not subject_row or not term:
        conn.close()
        flash("Class, subject, or active term not found.", "error")
        return redirect(url_for("dashboard"))
    level = class_row["level"] if "level" in class_row.keys() else None
    if not can_access_scope(session.get("user_id"), current_school_id(), "edit", school_level=level, class_id=class_id, subject_id=subject_id):
        conn.close()
        flash("You do not have permission for this class and subject.", "error")
        return redirect(url_for("dashboard"))

    _denied = score_write_denial(conn, class_id, subject_id)
    if _denied:
        conn.close()
        flash(_denied, "error")
        return redirect(url_for("score_entry", class_id=class_id, subject_id=subject_id))

    file = request.files.get("csv_file")
    if not file or file.filename == "":
        conn.close()
        flash("Please choose a CSV file to upload.", "error")
        return redirect(url_for("score_entry", class_id=class_id, subject_id=subject_id))

    students_by_adm = {(s["admission_no"] or "").strip().lower(): s for s in conn.execute("SELECT * FROM students WHERE class_id=?", (class_id,)).fetchall()}
    config = get_grading_config(conn)
    use_ca3 = ca3_enabled(config)
    score_cols = ("ca1", "ca2", "ca3", "exam") if use_ca3 else ("ca1", "ca2", "exam")
    try:
        rows, ignored = csvi.read_table(file, required=("admission_no",), optional=("ca1", "ca2", "ca3", "exam"), min_any=set(score_cols))
    except csvi.CsvProblem as exc:
        conn.close()
        flash(f"Import not done: {exc}", "error")
        return redirect(url_for("score_entry", class_id=class_id, subject_id=subject_id))
    existing_scores = {r["student_id"]: r for r in conn.execute("SELECT * FROM scores WHERE subject_id=? AND term_id=?", (subject_id, term["id"])).fetchall()}
    errors, ready, seen = [], [], {}
    for n, row in rows:
        adm = row.get("admission_no", "")
        if not adm:
            errors.append(f"Row {n}, column admission_no: required but empty")
            continue
        student = students_by_adm.get(adm.lower())
        if not student:
            errors.append(f"Row {n}, column admission_no: no student with Admission No./Register No. '{adm}' in this class")
            continue
        if adm.lower() in seen:
            errors.append(f"Row {n}, column admission_no: '{adm}' is repeated in this file (first on row {seen[adm.lower()]})")
            continue
        seen[adm.lower()] = n
        vals, bad = {}, False
        for col in score_cols:
            v, e = csvi.v_number(row.get(col, ""))
            if e:
                errors.append(f"Row {n}, column {col}: {e}")
                bad = True
            vals[col] = v
        if bad:
            continue
        if all(v is None for v in vals.values()):
            continue                                              # nothing provided for this student -> leave the saved scores alone
        cur = existing_scores.get(student["id"])
        merged = {c: (vals.get(c) if vals.get(c) is not None else (float(cur[c] or 0) if cur is not None else 0.0)) for c in ("ca1", "ca2", "ca3", "exam")}
        if not use_ca3:
            merged["ca3"] = 0.0
        label = f"{student_full_name(student)} ({adm})"
        range_errs = score_range_errors(config, merged["ca1"], merged["ca2"], merged["ca3"], merged["exam"])
        if range_errs:
            errors.append(f"Row {n} ({label}): " + "; ".join(range_errs))
            continue
        ready.append((student["id"], label, n, merged))
    if not errors and not ready:
        conn.close()
        flash("The file contains no scores to import (every score cell was empty).", "error")
        return redirect(url_for("score_entry", class_id=class_id, subject_id=subject_id))
    if not errors:
        try:
            for sid, label, n, m in ready:
                try:
                    save_score(conn, sid, subject_id, term["id"], m["ca1"], m["ca2"], m["ca3"], m["exam"], session["user_id"],
                               reason=request.form.get("change_reason"), source="csv_import")
                except ScoreChangeError as exc:
                    errors.append(f"Row {n} ({label}): {exc}")
                    break
            if not errors:
                conn.commit()
        except Exception:
            errors.append("an unexpected error stopped the import")
    if errors:
        conn.rollback()
        conn.close()
        flash(f"No scores were saved - nothing was changed. {len(errors)} problem(s) to fix: {csvi.summarize(errors)}", "error")
        return redirect(url_for("score_entry", class_id=class_id, subject_id=subject_id))
    conn.close()
    flash(f"Updated scores for {len(ready)} student(s) from the uploaded file.", "success")
    return redirect(url_for("score_entry", class_id=class_id, subject_id=subject_id))


@app.route("/scores/<int:class_id>/<int:subject_id>/history")
@login_required()
def score_history_view(class_id, subject_id):
    conn = get_db()
    class_row = class_in_school(conn, class_id)
    subject_row = subject_in_school(conn, subject_id)
    if not class_row or not subject_row:
        conn.close()
        flash("Class or subject not found.", "error")
        return redirect(url_for("dashboard"))
    level = class_row["level"] if "level" in class_row.keys() else None
    _oversight = is_senior_staff(conn)     # oversight roles may read the change history of any class + subject (read-only page)
    if not _oversight and not can_access_scope(session.get("user_id"), current_school_id(), "view", school_level=level, class_id=class_id, subject_id=subject_id):
        conn.close()
        flash("You do not have permission for this class and subject.", "error")
        return redirect(url_for("dashboard"))
    cs = conn.execute("SELECT * FROM class_subjects WHERE class_id=? AND subject_id=?", (class_id, subject_id)).fetchone()
    if not _oversight and session["role"] == "teacher" and (not cs or cs["teacher_id"] != session["user_id"]):
        conn.close()
        flash("You are not assigned to teach this subject/class.", "error")
        return redirect(url_for("dashboard"))

    term_id = request.args.get("term_id", type=int)
    term_row = None
    if term_id:
        term_row = conn.execute("SELECT t.* FROM terms t JOIN sessions se ON se.id=t.session_id WHERE t.id=? AND se.school_id=?",
                                (term_id, current_school_id())).fetchone()
    if not term_row:
        term_row = resolve_term(conn, None)
    history = conn.execute(
        "SELECT * FROM score_audit WHERE school_id=? AND tenant_id=? AND class_id=? AND subject_id=? AND term_id=? ORDER BY id DESC",
        (current_school_id(), session.get("tenant_id"), class_id, subject_id, term_row["id"] if term_row else -1)
    ).fetchall()
    terms = all_terms_for_school(conn)
    conn.close()
    return render_template(
        "score_history.html", class_row=class_row, subject_row=subject_row, history=history,
        student_full_name=student_full_name, term=term_row, all_terms=terms,
    )


@app.route("/scores/overview")
@login_required()
def score_overview():
    """Score Entry for oversight roles (Admin, Sub-Admin, Principal, Vice Principal, Exam Officer): every class x subject for the active term,
    who teaches it, how many scores are in, the average and the result status, each opening the VIEW-ONLY score page. A row offers "Enter
    scores" only where the viewer is the assigned subject teacher (score_write_denial); everything else is read-only. Scoped to this school."""
    conn = get_db()
    if not is_senior_staff(conn):
        conn.close()
        return redirect(url_for("teaching_workspace"))
    school_id, term = current_school_id(), current_term(conn)
    if not term:
        conn.close()
        flash("No active term set, so there are no scores to show yet.", "error")
        return redirect(url_for("dashboard"))
    f_class, f_subject = request.args.get("class_id", type=int), request.args.get("subject_id", type=int)
    f_status = request.args.get("status", "")
    pairs = conn.execute(
        "SELECT cs.class_id, cs.subject_id, cs.teacher_id, c.name AS class_name, sub.name AS subject_name, u.name AS teacher_name "
        "FROM class_subjects cs JOIN classes c ON c.id=cs.class_id JOIN subjects sub ON sub.id=cs.subject_id "
        "LEFT JOIN users u ON u.id=cs.teacher_id AND u.school_id=c.school_id WHERE c.school_id=? AND sub.school_id=?", (school_id, school_id)).fetchall()
    roster = {r["class_id"]: r["n"] for r in conn.execute(
        "SELECT s.class_id, COUNT(*) n FROM students s JOIN classes c ON c.id=s.class_id WHERE c.school_id=? AND s.is_active=1 GROUP BY s.class_id", (school_id,)).fetchall()}
    agg = {}
    for r in conn.execute(
            "SELECT s.class_id, sc.subject_id, sc.ca1, sc.ca2, sc.ca3, sc.exam FROM scores sc JOIN students s ON s.id=sc.student_id AND s.is_active=1 "
            "JOIN classes c ON c.id=s.class_id WHERE sc.term_id=? AND c.school_id=?", (term["id"], school_id)).fetchall():
        a = agg.setdefault((r["class_id"], r["subject_id"]), [0, 0.0])
        a[0] += 1
        a[1] += float(compute_total(r["ca1"], r["ca2"], r["exam"], r["ca3"]) or 0)
    uid, rows = session.get("user_id"), []
    states = {}
    for p in sorted(pairs, key=lambda r: (class_sort_key(r["class_name"]), r["subject_name"].lower())):
        n, (done, tot) = roster.get(p["class_id"], 0), agg.get((p["class_id"], p["subject_id"]), [0, 0.0])
        status = "none" if not done else ("complete" if n and done >= n else "partial")
        if f_class and p["class_id"] != f_class or f_subject and p["subject_id"] != f_subject or f_status and f_status != status:
            continue
        if p["class_id"] not in states:
            states[p["class_id"]] = v63_core.STATE_LABELS.get(v63_core.publication_status(conn, school_id, p["class_id"], term["id"]), "")
        rows.append({**dict(p), "students": n, "done": done, "pct": round(min(done, n) * 100 / n) if n else 0,
                     "avg": round(tot / done, 1) if done else None, "status": status, "state": states[p["class_id"]],
                     "can_edit": p["teacher_id"] == uid})
    classes = sort_classes(conn.execute("SELECT id, name FROM classes WHERE school_id=?", (school_id,)).fetchall())
    subjects = conn.execute("SELECT id, name FROM subjects WHERE school_id=? ORDER BY name", (school_id,)).fetchall()
    conn.close()
    return render_template("score_overview.html", rows=rows, term=term, classes=classes, subjects=subjects,
                           f_class=f_class, f_subject=f_subject, f_status=f_status)


# ---------- broadsheet ----------

def _ca3_on():
    """True only while the school's assessment configuration has CA3 activated (drives every broadsheet view)."""
    try:
        c = get_db()
        try:
            return bool(ca3_enabled(get_grading_config(c)))
        finally:
            c.close()
    except Exception:
        return False


app.jinja_env.globals["ca3_on"] = _ca3_on
from db import DOMAIN_RATING_LABELS
app.jinja_env.globals["domain_labels"] = DOMAIN_RATING_LABELS
app.jinja_env.globals["domain_key"] = " · ".join(f"{k} = {v}" for k, v in DOMAIN_RATING_LABELS.items())


# ---------- calculation reuse + batched score loading ----------
# Result sheets, broadsheets and cumulative results read the same scores, grade bands and class data again and again. They are
# now loaded in batches, and a multi-student operation (whole-class PDF, e-mailing a class) can wrap itself in
# reuse_calculations() so each class is calculated once. The cache lives only inside that block and only holds reads, so
# nothing can go stale between requests or cross from one school to another (school_id is part of every key).
_calc_cache = contextvars.ContextVar("calc_cache", default=None)


@contextlib.contextmanager
def reuse_calculations(cache=None):
    if cache is None:
        cache = _calc_cache.get() if _calc_cache.get() is not None else {}
    token = _calc_cache.set(cache)
    try:
        yield
    finally:
        _calc_cache.reset(token)


def _memo(key, compute):
    cache = _calc_cache.get()
    if cache is None:
        return compute()
    if key not in cache:
        cache[key] = compute()
    return cache[key]


def load_grade_bands(conn, school_id):
    return _memo(("bands", school_id), lambda: conn.execute(
        "SELECT grade, remark, min_score, max_score FROM grade_scale WHERE school_id=?", (school_id,)).fetchall())


def grade_from_bands(bands, score):
    """Same answer as db.grade_for (first band with min_score <= score <= max_score), without a query per score."""
    for band in bands:
        if band["min_score"] <= score <= band["max_score"]:
            return band["grade"], band["remark"]
    return "-", "-"


def load_scores(conn, student_ids, subject_ids, term_ids):
    """{(student_id, subject_id, term_id): score row} in one query per 900 students."""
    found = {}
    student_ids, subject_ids, term_ids = list(student_ids), list(subject_ids), list(term_ids)
    if not (student_ids and subject_ids and term_ids):
        return found
    marks = lambda items: ",".join("?" * len(items))
    for start in range(0, len(student_ids), 900):
        chunk = student_ids[start:start + 900]
        for r in conn.execute(
                "SELECT student_id, subject_id, term_id, ca1, ca2, ca3, exam FROM scores "
                f"WHERE term_id IN ({marks(term_ids)}) AND student_id IN ({marks(chunk)}) AND subject_id IN ({marks(subject_ids)})",
                (*term_ids, *chunk, *subject_ids)).fetchall():
            found[(r["student_id"], r["subject_id"], r["term_id"])] = r
    return found


def competition_positions(pairs):
    """[(student_id, total)] -> {student_id: position}, standard competition ranking (1,2,2,4)."""
    out, prev, rank = {}, None, 0
    for i, (student_id, total) in enumerate(sorted(pairs, key=lambda x: -x[1]), 1):
        if total != prev:
            rank, prev = i, total
        out[student_id] = rank
    return out


def rank_with_ties(rows, key):
    """Assigns 'position' using standard competition ranking (1,2,2,4): students tied on `key`
    share the same position, and the position after a tie skips ahead to the student's actual
    rank rather than just counting ties as one place. This is the same convention
    `compute_subject_positions` already uses for subject-level positions, so a class's "Overall
    Position" on the broadsheet and on each student's result sheet never disagrees with a tie
    that's visibly identical in the subject columns."""
    rows = sorted(rows, key=lambda r: -key(r))
    prev, rank = None, 0
    for i, r in enumerate(rows, 1):
        v = key(r)
        if v != prev:
            rank = i
            prev = v
        r["position"] = rank
    return rows


def build_broadsheet_data(conn, class_id, term_id):
    """(subjects, ranked rows) for one class and term. Read-only; callers must not modify the returned rows."""
    return _memo(("broadsheet", current_school_id(), class_id, term_id), lambda: _compute_broadsheet(conn, class_id, term_id))


def _compute_broadsheet(conn, class_id, term_id):
    school_id = current_school_id()
    subjects = conn.execute(
        "SELECT s.* FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id "
        "WHERE cs.class_id=? ORDER BY s.name", (class_id,)
    ).fetchall()
    # Use the enrollment record for this term's session if one exists (so a
    # later promotion doesn't rewrite which class a student appears under
    # for a past term); fall back to their current class otherwise.
    term_row = conn.execute("SELECT session_id FROM terms WHERE id=?", (term_id,)).fetchone()
    session_id = term_row["session_id"] if term_row else None
    students = conn.execute(
        "SELECT s.* FROM students s "
        "LEFT JOIN enrollments e ON e.student_id = s.id AND e.session_id = ? "
        "WHERE COALESCE(e.class_id, s.class_id) = ? AND s.is_active=1 ORDER BY s.last_name",
        (session_id, class_id),
    ).fetchall()

    bands = load_grade_bands(conn, school_id)
    scores = load_scores(conn, [st["id"] for st in students], [x["id"] for x in subjects], [term_id])
    rows = []
    for st in students:
        subj_scores = {}
        total = 0
        count = 0
        for subj in subjects:
            score = scores.get((st["id"], subj["id"], term_id))
            if score:
                t = compute_total(score["ca1"], score["ca2"], score["exam"], score["ca3"])
                grade, remark = grade_from_bands(bands, t)
                subj_scores[subj["id"]] = {"total": t, "grade": grade, "ca1": score["ca1"], "ca2": score["ca2"], "ca3": score["ca3"], "exam": score["exam"]}
                total += t
                count += 1
            else:
                subj_scores[subj["id"]] = {"total": "-", "grade": "-", "ca1": "-", "ca2": "-", "ca3": "-", "exam": "-"}
        average = round(total / count, 2) if count else 0
        rows.append({
            "student": st, "scores": subj_scores, "total": total, "average": average
        })

    rows = rank_with_ties(rows, lambda r: r["total"])

    return subjects, rows


def resolve_term_in_session(conn, session_id, requested_term_id=None):
    """V80: picks which term's Cumulative/Annual Result to show, scoped to a single
    academic session (which may not be the currently active one). This is what pins
    down "based on the selected term" for the Cumulative/Annual Result feature: First
    Term selected consolidates only First Term, Second Term consolidates First+Second,
    Third Term consolidates all three (build_cumulative_broadsheet_data below does the
    actual cutoff once this term is known). Falls back to the session's own active
    term, or its chronologically latest term if none in this session is active, when
    no specific term was requested — so a bare link into this page still resolves to
    a sensible, well-defined term rather than silently meaning "every term that
    happens to have data yet", which was the old, spec-violating default."""
    terms = terms_for_session(conn, session_id)
    if not terms:
        return None
    if requested_term_id:
        match = next((t for t in terms if t["id"] == requested_term_id), None)
        if match:
            return match
    active = next((t for t in terms if t["is_active"]), None)
    return active or terms[-1]


def only_activated_terms(conn, terms, keep_term_id=None):
    """V104: result sheets/broadsheets show a term only once the School Admin has activated it (or it is published / has
    recorded scores, which can only follow activation). A never-activated Second/Third Term is not displayed as an empty column."""
    ids = [t["id"] for t in terms]
    used = {r[0] for r in conn.execute(f"SELECT DISTINCT term_id FROM scores WHERE term_id IN ({','.join('?' * len(ids))})", ids).fetchall()} if ids else set()
    out = []
    for t in terms:
        keys = t.keys()
        if (t["id"] == keep_term_id or ("activated_at" in keys and t["activated_at"]) or t["is_active"] or ("is_published" in keys and t["is_published"]) or t["id"] in used):
            out.append(t)
    return out


def build_cumulative_broadsheet_data(conn, class_id, session_id, upto_term_id=None):
    return _memo(("cumulative", current_school_id(), class_id, session_id, upto_term_id),
                 lambda: _compute_cumulative_broadsheet(conn, class_id, session_id, upto_term_id))


def _compute_cumulative_broadsheet(conn, class_id, session_id, upto_term_id=None):
    """Annual/Cumulative broadsheet: for each subject, averages the totals
    from every term UP TO AND INCLUDING upto_term_id (chronologically -- 1st/2nd/3rd
    Term order, via term_sort_key) that has a score recorded (a term with no score for
    that subject simply isn't counted — it doesn't drag the average down to 0, and a
    term AFTER upto_term_id is excluded entirely rather than shown as a blank/zero
    column, so a Second Term cumulative never leaks a preview of Third Term work),
    then ranks students by their overall cumulative average. upto_term_id=None keeps
    the old "every term in the session" behaviour, for callers that haven't resolved
    a specific term (e.g. resolve_term_in_session found none)."""
    school_id = current_school_id()
    subjects = conn.execute(
        "SELECT s.* FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id "
        "WHERE cs.class_id=? ORDER BY s.name", (class_id,)
    ).fetchall()
    terms = terms_for_session(conn, session_id)
    if upto_term_id:
        upto_term = next((t for t in terms if t["id"] == upto_term_id), None)
        if upto_term:
            cutoff = term_sort_key(upto_term)
            terms = [t for t in terms if term_sort_key(t) <= cutoff]
    terms = only_activated_terms(conn, terms, upto_term_id)
    students = conn.execute(
        "SELECT s.* FROM students s "
        "LEFT JOIN enrollments e ON e.student_id = s.id AND e.session_id = ? "
        "WHERE COALESCE(e.class_id, s.class_id) = ? AND s.is_active=1 ORDER BY s.last_name",
        (session_id, class_id),
    ).fetchall()

    # V97: the new Cumulative/Annual result sheet shows, per subject, a position for EACH term
    # (not just the overall cumulative one) -- exactly the same per-term/per-subject ranking the
    # regular single-term sheet already shows via compute_subject_positions, just run once per
    # term here so every term column on the cumulative table gets its own "Pos." figure.
    cohort_ids = [s["id"] for s in students]
    subject_ids = [s["id"] for s in subjects]
    scores = load_scores(conn, cohort_ids, subject_ids, [t["id"] for t in terms])
    pairs_by_term_subject = {}
    for (student_id, subject_id, term_id), r in scores.items():
        pairs_by_term_subject.setdefault((term_id, subject_id), []).append((student_id, compute_total(r["ca1"], r["ca2"], r["exam"], r["ca3"])))
    term_subj_pos = {t["id"]: {sj: competition_positions(pairs_by_term_subject.get((t["id"], sj), [])) for sj in subject_ids} for t in terms}
    bands = load_grade_bands(conn, school_id)

    rows = []
    for st in students:
        subj_cumulative = {}
        overall_total = 0
        overall_count = 0
        for subj in subjects:
            term_values = []
            term_positions = []
            term_components = []   # V103: every term's CA1/CA2/(CA3)/Exam/Total, so the broadsheet can show them all
            present_totals = []
            for term in terms:
                score = scores.get((st["id"], subj["id"], term["id"]))
                if score:
                    t = compute_total(score["ca1"], score["ca2"], score["exam"], score["ca3"])
                    term_values.append(t)
                    present_totals.append(t)
                    term_components.append({"ca1": score["ca1"], "ca2": score["ca2"], "ca3": score["ca3"], "exam": score["exam"], "total": t})
                else:
                    term_values.append(None)
                    term_components.append(None)
                term_positions.append(term_subj_pos[term["id"]].get(subj["id"], {}).get(st["id"]))
            if present_totals:
                cum_avg = round(sum(present_totals) / len(present_totals), 2)
                grade, remark = grade_from_bands(bands, cum_avg)
                overall_total += cum_avg
                overall_count += 1
                cum_total = sum(present_totals)
            else:
                cum_avg, grade, remark, cum_total = "-", "-", "-", None
            subj_cumulative[subj["id"]] = {
                "term_values": term_values, "term_positions": term_positions, "term_components": term_components,
                "average": cum_avg, "grade": grade, "remark": remark, "cum_total": cum_total,
            }
        overall_average = round(overall_total / overall_count, 2) if overall_count else 0
        rows.append({"student": st, "subjects": subj_cumulative, "average": overall_average})

    rows = rank_with_ties(rows, lambda r: r["average"])

    # Overall Cumulative "Pos." per subject -- this student's rank, among their classmates, on
    # that subject's cum_total (same competition-ranking convention as compute_subject_positions;
    # ranking by cum_total rather than the rounded cum_avg keeps ties resolved on the real figure).
    for subj in subjects:
        ranked = sorted(
            ((r["student"]["id"], r["subjects"][subj["id"]]["cum_total"]) for r in rows if r["subjects"][subj["id"]]["cum_total"] is not None),
            key=lambda x: -x[1],
        )
        pos, prev, rank = 0, None, 0
        positions = {}
        for i, (stu, tot) in enumerate(ranked, 1):
            if tot != prev:
                rank = i
                prev = tot
            positions[stu] = rank
        for r in rows:
            r["subjects"][subj["id"]]["position"] = positions.get(r["student"]["id"])

    return subjects, terms, rows


def _cum_next_resumes(conn, student_id, session_id, upto_term_id):
    """V111: the Next Term Resumes date for a cumulative sheet = the one for the term it runs through (the latest term of the session if none chosen)."""
    row = conn.execute("SELECT * FROM terms WHERE id=? AND session_id=?", (upto_term_id, session_id)).fetchone() if upto_term_id else None
    if row is None:
        row = conn.execute("SELECT * FROM terms WHERE session_id=? ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
    return resolve_next_term_resumes(conn, row, student_id) if row else None


def build_cumulative_result_data(conn, student_id, session_id, upto_term_id=None):
    student = conn.execute("SELECT * FROM students WHERE id=?", (student_id,)).fetchone()
    class_id = student_class_for_session(conn, student_id, session_id)
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
    subjects, terms, rows = build_cumulative_broadsheet_data(conn, class_id, session_id, upto_term_id)

    my_row = next((r for r in rows if r["student"]["id"] == student_id), None)
    school_id = current_school_id()
    average = my_row["average"] if my_row else 0
    grade, remark = grade_for(average, conn, school_id) if my_row else ("-", "-")
    show_ca3 = ca3_enabled(get_grading_config(conn))

    # V87: every term's CA1/CA2/[CA3]/Exam/Total, not just the running total the class-wide
    # cumulative broadsheet above needs -- one extra cheap per-subject-per-term lookup for just
    # THIS student (the broadsheet deliberately stays totals-only: a full breakdown for every
    # student in the class, in one grid, would be unreadable and isn't what was asked for).
    subject_details = []
    by_subject = {}
    # A student on the class list already has every term's components in my_row; anyone else (e.g. inactive) is loaded once here.
    own = {} if my_row else load_scores(conn, [student_id], [x["id"] for x in subjects], [t["id"] for t in terms])
    for subj in subjects:
        cell = my_row["subjects"][subj["id"]] if my_row else {
            "term_values": [None] * len(terms), "term_positions": [None] * len(terms),
            "average": "-", "grade": "-", "remark": "-", "cum_total": None, "position": None,
        }
        if my_row:
            components = [dict(c) if c else None for c in cell["term_components"]]
        else:
            components = []
            for term in terms:
                score = own.get((student_id, subj["id"], term["id"]))
                components.append({
                    "ca1": score["ca1"], "ca2": score["ca2"], "ca3": score["ca3"],
                    "exam": score["exam"], "total": compute_total(score["ca1"], score["ca2"], score["exam"], score["ca3"]),
                } if score else None)
        detail = {"name": subj["name"], **cell, "term_components": components}
        subject_details.append(detail)
        by_subject[subj["name"]] = detail

    # V97: the TOTAL/AVERAGE footer rows on the Cumulative/Annual table -- one entry per term,
    # summing/averaging only the subjects that actually have a score that term (a subject with
    # nothing recorded yet is left out of that term's sum rather than dragging it down to 0),
    # exactly the same convention the regular per-term sheet's own TOTAL/AVERAGE rows already use.
    term_totals, term_averages = [], []
    for i in range(len(terms)):
        present = [d["term_components"][i] for d in subject_details if d["term_components"][i]]
        if present:
            keys = ("ca1", "ca2", "ca3", "exam", "total") if show_ca3 else ("ca1", "ca2", "exam", "total")
            tot = {k: sum((c[k] or 0) for c in present) for k in keys}
            term_totals.append(tot)
            term_averages.append({k: round(tot[k] / len(present), 1) for k in keys})
        else:
            term_totals.append(None)
            term_averages.append(None)
    cum_totals = [d["cum_total"] for d in subject_details if d.get("cum_total") is not None]
    cum_grand_total = sum(cum_totals) if cum_totals else None
    cum_grand_average = round(cum_grand_total / len(subject_details), 1) if cum_grand_total is not None and subject_details else None

    # V87: the ONE shape every consumer of a cumulative breakdown uses -- the dedicated
    # Annual/Cumulative Result page (which spreads this whole dict into its template context,
    # so "cumulative" below becomes directly available there too) AND the cumulative section
    # embedded in the result sheet (build_result_data() below just takes this same key instead of
    # re-deriving its own copy). One calculation, used everywhere.
    cumulative = {
        "terms": [t["name"] for t in terms], "by_subject": by_subject, "show_ca3": show_ca3,
        "term_totals": term_totals, "term_averages": term_averages,
        "cum_grand_total": cum_grand_total, "cum_grand_average": cum_grand_average,
    }

    # V97: the new Academic Performance Summary strip (also shown on the cumulative/annual sheet
    # now) needs a max-score-per-subject-per-term figure for its Percentage line, the same way
    # build_result_data() already computes one for the per-term sheet.
    _gc = get_grading_config(conn)
    try:
        max_each = sum((_gc[k] or 0) for k in ("ca1_max", "ca2_max", "ca3_max", "exam_max")) or 100
    except (KeyError, IndexError, TypeError):
        max_each = 100

    return {
        "student": student, "class_row": class_row, "terms": terms, "subjects": subject_details,
        "average": average, "grade": grade, "remark": remark,
        "position": my_row["position"] if my_row else "-", "class_size": len(rows),
        "show_ca3": show_ca3, "cumulative": cumulative, "max_each": max_each,
        "next_term_resumes_iso": _cum_next_resumes(conn, student_id, session_id, upto_term_id),
    }


@app.route("/broadsheet/<int:class_id>")
@login_required()
def broadsheet(class_id):
    conn = get_db()
    denied = require_class_result_access(conn, class_id)
    if denied:
        conn.close()
        return denied
    term = resolve_term(conn, request.args.get("term_id", type=int))
    if not term:
        conn.close()
        flash("No term set yet.", "error")
        return redirect(url_for("dashboard"))
    subjects, rows = build_broadsheet_data(conn, class_id, term["id"])
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
    all_terms = all_terms_for_school(conn)
    conn.close()
    return render_template(
        "broadsheet.html", subjects=subjects, rows=rows, class_row=class_row, term=term,
        student_full_name=student_full_name, all_terms=all_terms,
    )


@app.route("/broadsheet/<int:class_id>/pdf")
@login_required()
def broadsheet_pdf(class_id):
    conn = get_db()
    denied = require_class_result_access(conn, class_id)
    if denied:
        conn.close()
        return denied
    term = resolve_term(conn, request.args.get("term_id", type=int))
    if not term:
        conn.close()
        flash("No term set yet.", "error")
        return redirect(url_for("dashboard"))
    if pdf_background_wanted():
        class_row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
        conn.close()
        return enqueue_pdf_job("broadsheet", f"broadsheet_{class_row['name']}_{term['name']}.pdf".replace(" ", "_"),
                               back_url=url_for("broadsheet", class_id=class_id, term_id=term["id"]))
    subjects, rows = build_broadsheet_data(conn, class_id, term["id"])
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
    school = get_school(conn, current_school_id())
    logo_path = _stored_path(NS_LOGOS, school["logo_filename"]) if school else None
    conn.close()
    render_args = dict(
        school_name=school["name"] if school else None,
        logo_path=logo_path, student_full_name=student_full_name,
        font_choice=school["pdf_font"] if school else "Helvetica",
        use_ca3=_ca3_on(),
    )
    fname = f"broadsheet_{class_row['name']}_{term['name']}.pdf".replace(" ", "_")
    buf = build_broadsheet_pdf(class_row, term, subjects, rows, **render_args)
    return pdf_response(buf, fname)


# ---- status / download of background PDF jobs (job state lives in pdf_jobs.py; ownership is checked on every request)
def _owned_pdf_job(job_id):
    store, _local = _pdf_job_runtime()
    return store.owned_by(job_id, current_school_id(), session.get("user_id"))


@app.route("/pdf-jobs/<job_id>")
@login_required()
def pdf_job_page(job_id):
    job = _owned_pdf_job(job_id)
    if not job:
        return "That PDF job was not found (it may have expired).", 404
    back = request.args.get("back", "")
    back = back if back.startswith("/") and not back.startswith("//") else None      # same-site paths only
    return render_template("pdf_job.html", job=_pdf_jobs.public_view(job), back_url=back)


@app.route("/pdf-jobs/<job_id>/status")
@login_required()
def pdf_job_status(job_id):
    job = _owned_pdf_job(job_id)
    if not job:
        return jsonify({"ok": False, "error": "not found"}), 404
    if job["status"] in _pdf_jobs.ACTIVE:
        _wake_pdf_consumer()                       # picks up work a restart left behind (a live renderer holds the lock)
    response = jsonify(_pdf_jobs.public_view(job))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/pdf-jobs/<job_id>/retry", methods=["POST"])
@login_required()
def pdf_job_retry(job_id):
    job = _owned_pdf_job(job_id)
    if not job:
        return "That PDF job was not found (it may have expired).", 404
    store, _local = _pdf_job_runtime()
    try:
        again = store.retry(job_id, session=_pdf_session_copy())
    except _pdf_jobs.TooManyJobs as exc:
        flash(f"{exc} Please wait for one to finish, then try again.", "error")
        again = None
    if again:
        _wake_pdf_consumer()
        job_id = again["id"]
    return redirect(url_for("pdf_job_page", job_id=job_id))


@app.route("/pdf-jobs/<job_id>/download")
@login_required()
def pdf_job_download(job_id):
    job = _owned_pdf_job(job_id)
    store, _local = _pdf_job_runtime()
    path = store.pdf_path(job_id) if job else None
    if not job or job["status"] != _pdf_jobs.DONE or not path or not os.path.exists(path):
        return "That PDF is not ready or has expired.", 404
    return send_file(path, mimetype="application/pdf", as_attachment=True, download_name=job["filename"])


@app.route("/cumulative/<int:class_id>")
@login_required()
def cumulative_broadsheet(class_id):
    conn = get_db()
    denied = require_class_result_access(conn, class_id)
    if denied:
        conn.close()
        return denied
    denied = require_cumulative_enabled(conn)
    if denied:
        conn.close()
        return denied
    session_row = resolve_session(conn, request.args.get("session_id", type=int))
    if not session_row:
        conn.close()
        flash("No academic session set up yet.", "error")
        return redirect(url_for("dashboard"))
    # V80: "based on the selected term" -- First Term consolidates only First Term, Second
    # consolidates First+Second, Third consolidates all three (see build_cumulative_broadsheet_data).
    selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
    session_terms = terms_for_session(conn, session_row["id"])
    subjects, terms, rows = build_cumulative_broadsheet_data(
        conn, class_id, session_row["id"], selected_term["id"] if selected_term else None)
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
    all_sessions = conn.execute(
        "SELECT * FROM sessions WHERE school_id=? ORDER BY id DESC", (current_school_id(),)
    ).fetchall()
    # V85: at least the school's colors/logo now theme the cumulative broadsheet too. Its PDF stays
    # on the existing, simpler builder for now (already correctly landscape-fixed and width-based,
    # unlike the single-student sheet's FIT_FLOOR/orientation mechanism) -- a deliberate, smaller
    # scope than the single-student cumulative result got.
    rs = result_sheet_settings(conn, current_school_id())
    show_ca3 = ca3_enabled(get_grading_config(conn))
    conn.close()
    return render_template(
        "cumulative_broadsheet.html", show_ca3=show_ca3, class_row=class_row, academic_session=session_row, subjects=subjects,
        terms=terms, rows=rows, all_sessions=all_sessions, student_full_name=student_full_name,
        selected_term=selected_term, session_terms=session_terms, rs=rs,
    )


@app.route("/class/<int:class_id>/email_results", methods=["POST"])
@login_required()
def email_class_results(class_id):
    conn = get_db()
    denied = require_class_result_access(conn, class_id)
    if denied:
        conn.close()
        return denied
    term = current_term(conn)
    if not term:
        conn.close()
        flash("No active term set.", "error")
        return redirect(url_for("dashboard"))
    if not result_class_published(conn, current_school_id(), class_id, term["id"]):
        conn.close()
        flash(
            "This class's results haven't been published yet. Ask your admin/principal to "
            "approve and publish this class (Results → Workflow) before emailing results to parents.",
            "error",
        )
        return redirect(url_for("broadsheet", class_id=class_id))

    school = get_school(conn, current_school_id())
    students = conn.execute(
        "SELECT * FROM students WHERE class_id=? AND is_active=1 ORDER BY last_name", (class_id,)
    ).fetchall()

    sent, skipped = 0, 0
    calculated = {}                                  # one class calculation shared by every e-mailed result
    for st in students:
        if not st["parent_email"]:
            skipped += 1
            continue
        with reuse_calculations(calculated):
            data = build_result_data(conn, st["id"], term["id"])
        logo_path = _stored_path(NS_LOGOS, school["logo_filename"]) if school else None
        pdf_buf = build_result_pdf(data, term, school_name=school["name"] if school else None,
                                    logo_path=logo_path, student_full_name=student_full_name,
                                    font_choice=school["pdf_font"] if school else "Helvetica")
        ok, _ = send_email(
            school, st["parent_email"],
            f"{student_full_name(st)}'s Result — {term['session_name']} {term['name']}",
            f"Please find attached {student_full_name(st)}'s result for {term['session_name']} {term['name']}.",
            attachment_bytes=pdf_buf.getvalue(),
            attachment_filename=f"result_{st['admission_no']}.pdf".replace("/", "-"),
        )
        if ok:
            sent += 1
        else:
            skipped += 1
    conn.close()
    flash(f"Emailed {sent} result(s). {skipped} skipped (no parent email on file, or sending failed).",
          "success" if sent else "error")
    return redirect(url_for("broadsheet", class_id=class_id))


# ---------- terminal result ----------

def compute_subject_positions(conn, student_ids, subject_ids, term_id):
    """{subject_id: {student_id: position}} using standard competition ranking (1,2,2,4): equal totals share a
    position. Only students with a recorded score in that subject are ranked. Calculated on every render, so the
    school can switch the display on later without recalculating anything."""
    out = {sj: {} for sj in subject_ids}
    if not student_ids or not subject_ids:
        return out
    ph_s, ph_j = ",".join("?" * len(student_ids)), ",".join("?" * len(subject_ids))
    rows = conn.execute(
        f"SELECT student_id, subject_id, ca1, ca2, ca3, exam FROM scores WHERE term_id=? AND student_id IN ({ph_s}) AND subject_id IN ({ph_j})",
        (term_id, *student_ids, *subject_ids)).fetchall()
    per = {}
    for r in rows:
        per.setdefault(r["subject_id"], []).append((r["student_id"], compute_total(r["ca1"], r["ca2"], r["exam"], r["ca3"])))
    for sj, lst in per.items():
        out[sj] = competition_positions(lst)
    return out


def _file_data_uri(namespace, filename):
    """Inline a stored image so the printable sheet is self-contained (print preview == PDF == screen)."""
    return fs_access.data_uri(STORAGE, namespace, filename, max_bytes=600 * 1024)


def _signature_data_uri(filename):
    """A signer's stored signature prepared for the sheet (darker, trimmed, original untouched). Falls back to the original image."""
    data = fs_access.read_bytes(STORAGE, NS_SIGNATURES, filename, 600 * 1024)
    if data is None:
        return None
    return signature_render.data_uri(data, fs_valid.content_type_for_extension((filename or "").rsplit(".", 1)[-1].lower()))


def ordinal_text(n):
    try:
        n = int(n)
    except (TypeError, ValueError):
        return str(n)
    suf = "th" if 10 <= n % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suf}"


app.jinja_env.globals["ordinal_text"] = ordinal_text


def result_sheet_settings(conn, school_id, cfg_override=None, logo_url=None):
    """What a result sheet may show. (V106: `cfg_override` lets the live preview render UNSAVED values through this same function.) Built ONLY from the central Result Display Settings (one row per school), plus
    the school's own identity (name, uploaded logo, address/contact). Used identically by preview, print and PDF."""
    sc = get_school(conn, school_id)
    k = sc.keys() if sc else []
    g = lambda name, default=None: (sc[name] if sc is not None and name in k and sc[name] is not None else default)
    cfg = get_result_display(conn, school_id)
    if cfg_override:
        cfg = {**dict(cfg), **cfg_override}
    logo, logo_path = None, None
    if cfg["show_logo"] and logo_url:
        logo = logo_url                      # on-screen preview only; print and PDF keep the self-contained image below
    elif cfg["show_logo"] and sc is not None and g("logo_filename"):
        logo = _file_data_uri(NS_LOGOS, sc["logo_filename"])
        logo_path = _stored_path(NS_LOGOS, sc["logo_filename"]) if logo else None
    contact = " · ".join(x for x in (g("school_address") if cfg["show_address"] else None,
                                     g("registered_phone") if cfg["show_phone"] else None,
                                     g("registered_email") if cfg["show_email"] else None) if x)
    rs = {key: bool(cfg[key]) for key, _l, _d in RESULT_BOOL_SETTINGS}
    rs.update({
        "school_name": g("name", ""), "tagline": (g("school_tagline") if cfg["show_motto"] else None), "logo": logo, "logo_path": logo_path,
        "template": cfg["template"], "title": cfg["title"] or "Terminal Report Sheet", "footer": cfg["footer_text"],
        "watermark": (cfg["watermark_text"] or g("name", "")) if cfg["show_watermark"] else None,
        "contact": contact, "accent": cfg["accent_color"] or g("result_accent_color") or "#0b2a6f",
        "text_align": cfg["text_align"] if cfg["text_align"] in ("left", "center", "right") else "",
        "secondary": cfg["secondary_color"] or "#29a9e0", "header_layout": cfg["header_layout"], "signature_layout": cfg["signature_layout"],
        "pdf_font": g("pdf_font", "Helvetica"),
        "page_orientation": cfg["page_orientation"] if cfg["page_orientation"] in ("portrait", "landscape", "auto") else "portrait",
        "font_scale": cfg["font_scale"] if cfg["font_scale"] in FONT_SCALE_FACTORS else "normal",
        "paper_size": cfg["paper_size"] if cfg["paper_size"] in PAPER_SIZES else "A4",
        "custom_width_mm": cfg["custom_width_mm"],
        "custom_height_mm": cfg["custom_height_mm"],
    })
    rs["font_scale_factor"] = FONT_SCALE_FACTORS.get(rs["font_scale"], 1.0)
    # The portrait-baseline page size in mm (width <= height) that every print/PDF/JS fit
    # calculation is driven from -- A4 by default, so nothing changes for a school that never
    # opens the paper-size setting (V91, 10th requirements doc, Phases 6-7).
    rs["page_w_mm"], rs["page_h_mm"] = paper_dims_mm(rs)
    # one master switch: when "All comments" is OFF neither comment is shown, whatever the individual switches say
    if not cfg["show_all_comments"]:
        rs["show_teacher_comment"] = rs["show_principal_comment"] = False
    # V104: Custom School Information fields the admin ticked "Show on result sheets" (only when the display switch is on)
    rs["custom_info"] = []
    if rs.get("show_custom_info", True):
        rs["custom_info"] = [[r["label"], r["value"]] for r in conn.execute(
            "SELECT label, value FROM school_custom_info WHERE school_id=? AND show_on_result=1 AND TRIM(COALESCE(value,''))<>'' ORDER BY sort_order, id", (school_id,)).fetchall()]
    return rs


def effective_attendance(conn, student_id, term_id, info):
    """Attendance for a result. Recorded attendance (the daily register) flows in automatically; a manual entry
    is used only when the staff member explicitly chose manual figures for this result.
    Returns dict(opened, present, absent, source) where source is 'register', 'manual' or None."""
    manual_opened = info.get("days_school_opened") if info else None
    if info and info.get("attendance_source") == "manual" and (manual_opened or info.get("days_present") or info.get("days_absent")):
        return {"opened": info.get("days_school_opened"), "present": info.get("days_present"), "absent": info.get("days_absent"), "source": "manual"}
    row = conn.execute("SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN status='present' THEN 1 ELSE 0 END),0) p FROM attendance_records WHERE student_id=? AND term_id=?",
                       (student_id, term_id)).fetchone()
    if row and row["n"]:
        return {"opened": row["n"], "present": row["p"], "absent": row["n"] - row["p"], "source": "register"}
    if info and (manual_opened or info.get("days_present") or info.get("days_absent")):
        return {"opened": info.get("days_school_opened"), "present": info.get("days_present"), "absent": info.get("days_absent"), "source": "manual"}
    return {"opened": None, "present": None, "absent": None, "source": None}


def validate_attendance(opened, present, absent):
    """Returns (opened, present, absent, error). Whole numbers only; Present + Absent must equal Opened."""
    vals = []
    for label, raw in (("Days School Opened", opened), ("Days Present", present), ("Days Absent", absent)):
        raw = ("" if raw is None else str(raw)).strip()
        if raw == "":
            return None, None, None, f"{label} is required when entering attendance manually."
        if not re.fullmatch(r"-?\d+", raw):
            return None, None, None, f"{label} must be a whole number."
        vals.append(int(raw))
    o, p, a = vals
    if o < 0 or p < 0 or a < 0:
        return None, None, None, "Attendance figures cannot be negative."
    if p > o:
        return None, None, None, f"Days Present ({p}) cannot exceed Days School Opened ({o})."
    if a > o:
        return None, None, None, f"Days Absent ({a}) cannot exceed Days School Opened ({o})."
    if p + a != o:
        return None, None, None, f"Days Present ({p}) + Days Absent ({a}) = {p + a}, which does not equal Days School Opened ({o}). Please correct the figures."
    return o, p, a, None


def apply_published_sheet_snapshot(conn, rs, school_id, class_id, term_id):
    """V104: a PUBLISHED class result keeps the design + display settings it was published with. Settings changed later
    only affect results that are not published yet. (A result published before this version has no snapshot: the
    settings in force the first time it is shown are frozen then.)"""
    try:
        row = conn.execute("SELECT status, sheet_snapshot FROM result_publication WHERE school_id=? AND class_id=? AND term_id=?",
                           (school_id, class_id, term_id)).fetchone()
    except Exception:
        return rs
    if not row or row["status"] != "published":
        return rs
    if row["sheet_snapshot"]:
        import json as _json
        try:
            merged = dict(rs); merged.update(_json.loads(row["sheet_snapshot"])); return merged
        except Exception:
            return rs
    return rs


def freeze_legacy_published_sheets():
    """Run once at start-up: class results that were published BEFORE sheet snapshots existed get the school's current
    design/settings frozen now, so they keep today's appearance from here on. Safe to run on every start (only fills NULLs)."""
    import json as _json
    conn = get_db()
    try:
        rows = conn.execute("SELECT DISTINCT school_id FROM result_publication WHERE status='published' AND sheet_snapshot IS NULL").fetchall()
        for r in rows:
            snap = _json.dumps(result_sheet_settings(conn, r["school_id"]))
            conn.execute("UPDATE result_publication SET sheet_snapshot=? WHERE school_id=? AND status='published' AND sheet_snapshot IS NULL", (snap, r["school_id"]))
        conn.commit()
    except Exception:
        pass
    finally:
        conn.close()


def class_teacher_sign_date(conn, class_id, term_id):
    """The Class Teacher's sign date is ONE date per class and term (the teacher signs the whole class's report sheets on
    one day). Returns (date_iso, signed_by_user_id) as recorded on the class's sheets, or (None, None).

    A sheet that has no date of its own (a student who joined after the date was set, a sheet saved blank earlier, a
    sheet never opened) therefore shows the class date instead of a blank. If old data holds more than one date the most
    common one wins (the latest on a tie). Reads only; nothing is written here."""
    if not class_id or not term_id:
        return None, None
    term = conn.execute("SELECT session_id FROM terms WHERE id=?", (term_id,)).fetchone()
    if not term:
        return None, None
    found = conn.execute(
        "SELECT sti.teacher_signed_date d, sti.teacher_signed_by b FROM student_term_info sti "
        "JOIN students s ON s.id=sti.student_id "
        "LEFT JOIN enrollments e ON e.student_id=s.id AND e.session_id=? "
        "WHERE sti.term_id=? AND COALESCE(e.class_id, s.class_id)=? AND s.is_active=1 "
        "AND TRIM(COALESCE(sti.teacher_signed_date,''))<>''",
        (term["session_id"], term_id, class_id),
    ).fetchall()
    if not found:
        return None, None
    counts = {}
    for row in found:
        counts[row["d"]] = counts.get(row["d"], 0) + 1
    date = max(counts, key=lambda d: (counts[d], d))
    signers = [row["b"] for row in found if row["d"] == date and row["b"]]
    return date, (max(signers) if signers else None)


def build_result_data(conn, student_id, term_id):
    student = conn.execute("SELECT * FROM students WHERE id=?", (student_id,)).fetchone()
    historical_class_id = student_class_for_term(conn, student_id, term_id)
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (historical_class_id,)).fetchone()
    subjects, rows = build_broadsheet_data(conn, historical_class_id, term_id)

    my_row = next((r for r in rows if r["student"]["id"] == student_id), None)
    class_size = len(rows)
    school_id = current_school_id()

    bands = load_grade_bands(conn, school_id)
    subj_pos = {x["id"]: competition_positions([(r["student"]["id"], r["scores"][x["id"]]["total"]) for r in rows
                                                if r["scores"][x["id"]]["total"] != "-"]) for x in subjects}
    own = {} if my_row else load_scores(conn, [student_id], [x["id"] for x in subjects], [term_id])
    subject_details = []
    subjects_written = 0
    for subj in subjects:
        if my_row:
            cell = my_row["scores"][subj["id"]]
            score = cell if cell["total"] != "-" else None
        else:
            score = own.get((student_id, subj["id"], term_id))
        if score:
            subjects_written += 1
            total = compute_total(score["ca1"], score["ca2"], score["exam"], score["ca3"])
            grade, remark = grade_from_bands(bands, total)
            subject_details.append({
                "name": subj["name"], "ca1": score["ca1"], "ca2": score["ca2"], "ca3": score["ca3"] or 0,
                "exam": score["exam"], "total": total, "grade": grade, "remark": remark,
                "position": subj_pos.get(subj["id"], {}).get(student_id), "position_text": ordinal_text(subj_pos[subj["id"]][student_id]) if student_id in subj_pos.get(subj["id"], {}) else "-",
            })
        else:
            subject_details.append({
                "name": subj["name"], "ca1": "-", "ca2": "-", "ca3": "-", "exam": "-",
                "total": "-", "grade": "-", "remark": "-", "position": None, "position_text": "-"
            })

    # Class statistics per subject, computed from the same scores the broadsheet uses (nothing is invented):
    for _sd, _subj in zip(subject_details, subjects):
        _vals = [r["scores"][_subj["id"]]["total"] for r in rows if isinstance(r["scores"].get(_subj["id"], {}).get("total"), (int, float))]
        _sd["highest"] = max(_vals) if _vals else None
        _sd["lowest"] = min(_vals) if _vals else None
        _sd["class_avg"] = round(sum(_vals) / len(_vals), 1) if _vals else None
    _grade_counts = {}
    for _sd in subject_details:
        if _sd["grade"] not in (None, "-"):
            _grade_counts[_sd["grade"]] = _grade_counts.get(_sd["grade"], 0) + 1
    _gc = _memo(("grading_config", school_id), lambda: get_grading_config(conn))
    try:
        _max_each = sum((_gc[k] or 0) for k in ("ca1_max", "ca2_max", "ca3_max", "exam_max")) or 100
    except (KeyError, IndexError, TypeError):
        _max_each = 100

    info_row = conn.execute(
        "SELECT * FROM student_term_info WHERE student_id=? AND term_id=?", (student_id, term_id)
    ).fetchone()

    # info stays exactly as before (a Row, or None) unless this school has
    # turned on auto-generated comments — in which case we swap in a dict
    # with the comment field(s) computed from the student's grade, so
    # schools that never touch the new toggle see zero behavior change.
    info = dict(info_row) if info_row else {
        "days_school_opened": None, "days_present": None, "days_absent": None, "teacher_signed_date": None, "principal_signed_date": None,
        "teacher_comment": None, "principal_comment": None, "teacher_signed_by": None, "principal_signed_by": None,
        "promotion_status": None, "result_date": None, "attendance_source": "auto",
    }
    # The Teacher Sign Date belongs to the whole class: a sheet without a date of its own shows the class's date.
    if not (info.get("teacher_signed_date") or "").strip():
        _class_date, _class_signer = _memo(("sign_date", school_id, historical_class_id, term_id),
                                           lambda: class_teacher_sign_date(conn, historical_class_id, term_id))
        if _class_date:
            info["teacher_signed_date"] = _class_date
            if not info.get("teacher_signed_by") and _class_signer:
                info["teacher_signed_by"] = _class_signer
    average = my_row["average"] if my_row else 0
    school = get_school(conn, school_id)
    if school and (school["auto_teacher_comment"] or school["auto_principal_comment"]):
        _, remark = grade_from_bands(bands, average)
        # Generated text only fills a comment nobody has written; a saved comment is never overwritten.
        if school["auto_teacher_comment"] and not (info.get("teacher_comment") or "").strip():
            info["teacher_comment"] = generate_teacher_comment(remark, average, subjects_written)
        if school["auto_principal_comment"] and not (info.get("principal_comment") or "").strip():
            info["principal_comment"] = generate_principal_comment(remark, average, subjects_written)
    att = effective_attendance(conn, student_id, term_id, info)
    info["days_school_opened"], info["days_present"], info["days_absent"] = att["opened"], att["present"], att["absent"]
    info["attendance_from"] = att["source"]
    # V97: "Days Late" on the new result sheet -- only meaningful when attendance comes from the
    # real daily register (a manual Opened/Present/Absent entry has never tracked lateness, so it
    # shows "-" rather than a guessed 0).
    info["days_late"] = conn.execute(
        "SELECT COUNT(*) c FROM attendance_records WHERE student_id=? AND term_id=? AND detail_status='late'",
        (student_id, term_id)
    ).fetchone()["c"] if att["source"] == "register" else None

    ratings = conn.execute(
        "SELECT st.name, st.category, r.rating FROM student_skill_ratings r "
        "JOIN skill_traits st ON st.id=r.trait_id WHERE r.student_id=? AND r.term_id=? AND COALESCE(st.is_active,1)=1 "
        "ORDER BY st.sort_order, st.name",
        (student_id, term_id),
    ).fetchall()
    _memo(("v61_defaults", school_id), lambda: ensure_school_v61_defaults(conn, school_id))
    domain_rows = conn.execute("SELECT * FROM educational_domains WHERE school_id=? AND is_active=1 ORDER BY sort_order, id", (school_id,)).fetchall()
    domain_groups = []
    for d in domain_rows:
        items = [(r["name"], r["rating"]) for r in ratings if r["category"] == d["domain_key"]]
        if items:
            domain_groups.append({"label": d["label"], "items": items})

    # Digital signatures: only shown when the specific signer recorded on
    # *this* result has one uploaded AND has turned it on — never "whoever
    # is logged in now", and teacher/principal are always looked up
    # separately so one can never appear in the other's slot.
    def _signature_user(field):
        if not info:
            return None
        signer_id = info[field] if field in info.keys() else None
        if not signer_id:
            return None
        row = conn.execute(
            "SELECT id, name, signature_filename, use_digital_signature FROM users WHERE id=? AND school_id=?",
            (signer_id, school_id),
        ).fetchone()
        if row and row["signature_filename"] and row["use_digital_signature"]:
            return row
        return None

    if info and ("teacher_signed_by" not in info.keys() or not info["teacher_signed_by"]):
        fallback=conn.execute("SELECT u.id,u.name,u.signature_filename,u.use_digital_signature FROM users u JOIN classes c ON c.form_teacher_id=u.id WHERE c.id=? AND u.school_id=? AND u.role='teacher'",(historical_class_id,school_id)).fetchone()
        if fallback:
            info=dict(info); info["teacher_signed_by"]=fallback["id"]
    if info and ("principal_signed_by" not in info.keys() or not info["principal_signed_by"]):
        fallback=conn.execute("SELECT u.id,u.name,u.signature_filename,u.use_digital_signature FROM users u WHERE u.school_id=? AND u.role='teacher' AND (u.rbac_role IN ('Principal','Head Teacher') OR u.position IN ('principal')) AND COALESCE(u.is_active,1)=1 ORDER BY u.id LIMIT 1",(school_id,)).fetchone()
        if fallback:
            info=dict(info); info["principal_signed_by"]=fallback["id"]
    # V104: school-defined additional fields (label/value pairs that print; inputs for the Update Result Details form)
    custom_fields, custom_field_inputs = [], []
    _vals = {r["field_id"]: r["value"] for r in conn.execute("SELECT field_id, value FROM result_custom_values WHERE student_id=? AND term_id=?", (student_id, term_id)).fetchall()}
    for _f in conn.execute("SELECT * FROM result_custom_fields WHERE school_id=? AND is_active=1 ORDER BY sort_order, id", (school_id,)).fetchall():
        custom_field_inputs.append({"id": _f["id"], "label": _f["label"], "type": _f["field_type"], "options": [o.strip() for o in (_f["options"] or "").split(",") if o.strip()] if _f["field_type"] == "choice" else [],
                                    "max": _f["options"] if _f["field_type"] == "number" else None, "value": _vals.get(_f["id"]) or ""})
        if _f["show_on_sheet"] and _vals.get(_f["id"]):
            custom_fields.append([_f["label"], _vals[_f["id"]]])
    rs = apply_published_sheet_snapshot(conn, dict(_memo(("sheet_settings", school_id), lambda: result_sheet_settings(conn, school_id))),
                                        school_id, historical_class_id, term_id)
    teacher_signature_user = _signature_user("teacher_signed_by") if rs["show_teacher_signature"] else None
    principal_signature_user = _signature_user("principal_signed_by") if rs["show_principal_signature"] else None
    teacher_name = teacher_signature_user["name"] if teacher_signature_user and rs["show_teacher_name"] else None
    principal_name = principal_signature_user["name"] if principal_signature_user and rs["show_principal_name"] else None

    rs["passport_path"] = _stored_path(NS_STUDENT_PHOTOS, student["photo_filename"]) if student["photo_filename"] and rs["show_passport"] else None
    rs["passport"] = _file_data_uri(NS_STUDENT_PHOTOS, student["photo_filename"]) if student["photo_filename"] and rs["show_passport"] else None
    _sig = lambda user: _memo(("signature", school_id, user["signature_filename"]), lambda: _signature_data_uri(user["signature_filename"]))
    rs["teacher_sig"] = _sig(teacher_signature_user) if teacher_signature_user else None
    rs["principal_sig"] = _sig(principal_signature_user) if principal_signature_user else None
    rs["grading_scale"] = conn.execute("SELECT grade,min_score,max_score,remark FROM grade_scale WHERE school_id=? ORDER BY min_score DESC", (school_id,)).fetchall()
    promotion = info.get("promotion_status")
    term_row_for_dates = conn.execute("SELECT * FROM terms WHERE id=?", (term_id,)).fetchone()
    # "Next Term Resumes" is never this term's own date — it's whatever comes after it
    # (First Term shows Second Term's date, etc.), and it's left blank rather than guessed
    # when that hasn't been configured yet.
    _ntr = next_term_resumes_info(conn, term_row_for_dates) if term_row_for_dates else {"date_iso": None}
    # V103: a date entered on this student's Academic Record page wins; otherwise the school-wide date of the next term.
    _ntr_default = resolve_next_term_resumes(conn, term_row_for_dates) if term_row_for_dates else None   # V111: admin-set date for this term, else the following term's date
    _ntr_iso = (info.get("next_term_resumes") or "").strip() or _ntr_default
    rs["next_term_resumes"] = format_dmy(_ntr_iso) if (rs.get("show_next_term_resumes") and _ntr_iso) else None
    _overall_grade, _overall_remark = grade_from_bands(bands, average) if subjects_written else ("-", "-")
    # V87: the cumulative section embedded in a term result (only when the school has the
    # Cumulative / Annual Result switched on) now reuses build_cumulative_result_data()'s own
    # "cumulative" key directly -- the exact same calculation, with the full per-term
    # CA1/CA2/[CA3]/Exam/Total breakdown, that the dedicated Annual/Cumulative Result page uses
    # -- rather than this function deriving its own separate, thinner copy. One shared
    # calculation service, so the figures can never drift apart between the two views, and
    # switching which of the 16 result-sheet designs is selected can never make this section's
    # data differ -- only whether a given design has markup to show it (see _result_sheet.html
    # and templates/sheets/*.html, which all now include the shared _cumulative_breakdown.html).
    cumulative = None
    cum_summary = None
    if school and school["cumulative_enabled"]:
        try:
            _sess = conn.execute("SELECT session_id FROM terms WHERE id=?", (term_id,)).fetchone()["session_id"]
            _cum_data = build_cumulative_result_data(conn, student_id, _sess)
            cumulative = _cum_data["cumulative"]
            # V97: the Academic Performance Summary strip now also shows on the cumulative/annual
            # sheet -- using the SAME average/grade/remark the dedicated Annual/Cumulative Result
            # page and the broadsheet already use (avg-of-term-totals), not the differently-scaled
            # cum_grand_average inside the breakdown table itself (see cumulative dict notes),
            # so the Grade shown here always matches the Grade shown everywhere else for this
            # student's cumulative result.
            cum_summary = {
                "subjects_written": sum(1 for s in cumulative["by_subject"].values() if s.get("cum_total") is not None),
                "total": cumulative.get("cum_grand_total"),
                "average": _cum_data.get("average"),
                "grade": _cum_data.get("grade"),
                "remark": _cum_data.get("remark"),
                "max_each": _cum_data.get("max_each"),
            }
        except Exception:
            app.logger.exception("Cumulative columns unavailable for the result sheet")
    _dob = student["date_of_birth"] if "date_of_birth" in student.keys() else None
    return {
        "grade_distribution": sorted(_grade_counts.items()), "overall_grade": _overall_grade, "overall_remark": _overall_remark,
        "total_obtainable": subjects_written * _max_each, "max_each": _max_each, "cumulative": cumulative, "cum_summary": cum_summary,
        "gender_text": {"M": "Male", "F": "Female"}.get(student["gender"] if "gender" in student.keys() else None, ""), "dob_text": format_dmy(_dob) if _dob else "",
        "rs": rs, "domain_groups": domain_groups, "position_text": ordinal_text(my_row["position"]) if my_row and str(my_row["position"]).isdigit() else (my_row["position"] if my_row else "-"),
        "custom_fields": custom_fields, "custom_field_inputs": custom_field_inputs, "ntr_iso": _ntr_iso, "ntr_default_iso": _ntr_default, "promotion_status": promotion, "student_status": student["status"] if "status" in student.keys() else None,
        "student": student, "class_row": class_row, "subjects": subject_details,
        "total": my_row["total"] if my_row else 0,
        "average": my_row["average"] if my_row else 0,
        "position": my_row["position"] if my_row else "-",
        "class_size": class_size, "info": info, "ratings": ratings,
        "subjects_written": subjects_written,
        "show_ca3": ca3_enabled(conn.execute(
            "SELECT ca3_max FROM grading_config WHERE school_id=? LIMIT 1", (school_id,)).fetchone()),
        "teacher_signature_user": teacher_signature_user,
        "principal_signature_user": principal_signature_user,
        "teacher_signature_path": _stored_path(NS_SIGNATURES, teacher_signature_user["signature_filename"]) if teacher_signature_user else None,
        "principal_signature_path": _stored_path(NS_SIGNATURES, principal_signature_user["signature_filename"]) if principal_signature_user else None,
        "teacher_name": teacher_name, "principal_name": principal_name,
        "show_form_teacher_name": rs["show_teacher_name"], "show_form_teacher_signature": rs["show_teacher_signature"],
        "show_principal_name": rs["show_principal_name"], "show_principal_signature": rs["show_principal_signature"],
    }


@app.route("/result/<int:student_id>")
@login_required()
def result(student_id):
    conn = get_db()
    student_row = student_in_school(conn, student_id)
    if not student_row:
        conn.close()
        flash("Student not found.", "error")
        return redirect(url_for("dashboard"))
    term = resolve_term(conn, request.args.get("term_id", type=int))
    if not term:
        conn.close()
        flash("No term set yet.", "error")
        return redirect(url_for("dashboard"))
    historical_class_id = student_class_for_term(conn, student_id, term["id"])
    denied = require_class_result_access(conn, historical_class_id)
    if denied:
        conn.close()
        return denied
    data = build_result_data(conn, student_id, term["id"])
    all_traits = conn.execute("SELECT * FROM skill_traits WHERE school_id=? ORDER BY category, name", (current_school_id(),)).fetchall()
    all_terms = all_terms_for_school(conn)
    class_row_for_flags = data.get("class_row")
    can_teacher_comment_flag = can_edit_teacher_comment(conn, class_row_for_flags["id"]) if class_row_for_flags else False
    # Rating inputs: every active trait, grouped under its configured domain, with the student's current rating.
    current = {r["trait_id"]: r["rating"] for r in conn.execute(
        "SELECT trait_id, rating FROM student_skill_ratings WHERE student_id=? AND term_id=?", (student_id, term["id"]))}
    rating_groups = []
    for d in conn.execute("SELECT * FROM educational_domains WHERE school_id=? AND is_active=1 ORDER BY sort_order, id", (current_school_id(),)):
        items = [{"id": t["id"], "name": t["name"], "rating": current.get(t["id"])} for t in conn.execute(
            "SELECT * FROM skill_traits WHERE school_id=? AND category=? AND COALESCE(is_active,1)=1 ORDER BY sort_order, name", (current_school_id(), d["domain_key"]))]
        if items:
            rating_groups.append({"label": d["label"], "items": items})
    conn.close()
    return render_template(
        "result.html", term=term, all_traits=all_traits, student_full_name=student_full_name,
        all_terms=all_terms, rating_groups=rating_groups, can_teacher_comment=can_teacher_comment_flag,
        can_principal_comment=can_edit_principal_comment(), **data
    )


@app.route("/result/<int:student_id>/pdf")
@login_required()
def result_pdf(student_id):
    conn = get_db()
    student_row = student_in_school(conn, student_id)
    if not student_row:
        conn.close()
        flash("Student not found.", "error")
        return redirect(url_for("dashboard"))
    term = resolve_term(conn, request.args.get("term_id", type=int))
    if not term:
        conn.close()
        flash("No term set yet.", "error")
        return redirect(url_for("dashboard"))
    historical_class_id = student_class_for_term(conn, student_id, term["id"])
    denied = require_class_result_access(conn, historical_class_id)
    if denied:
        conn.close()
        return denied
    data = build_result_data(conn, student_id, term["id"])
    school = get_school(conn, current_school_id())
    logo_path = _stored_path(NS_LOGOS, school["logo_filename"]) if school else None
    teacher_signature = None
    if data.get("teacher_signature_user"):
        u = data["teacher_signature_user"]
        teacher_signature = {"path": _stored_path(NS_SIGNATURES, u["signature_filename"]), "name": u["name"]}
    principal_signature = None
    if data.get("principal_signature_user"):
        u = data["principal_signature_user"]
        principal_signature = {"path": _stored_path(NS_SIGNATURES, u["signature_filename"]), "name": u["name"]}
    conn.close()
    buf = build_result_pdf(
        data, term, school_name=school["name"] if school else None,
        logo_path=logo_path, student_full_name=student_full_name,
        font_choice=school["pdf_font"] if school else "Helvetica",
        accent_color=school["result_accent_color"] if school and school["result_accent_color"] else "#0b2a6f",
        name_align=school["name_align"] if school else None,
        teacher_signature=teacher_signature, principal_signature=principal_signature,
    )
    fname = f"result_{data['student']['admission_no']}_{term['name']}.pdf".replace(" ", "_").replace("/", "-")
    return pdf_response(buf, fname)


@app.route("/cumulative/student/<int:student_id>")
@login_required()
def cumulative_result(student_id):
    conn = get_db()
    student_row = student_in_school(conn, student_id)
    if not student_row:
        conn.close()
        flash("Student not found.", "error")
        return redirect(url_for("dashboard"))
    denied = require_cumulative_enabled(conn)
    if denied:
        conn.close()
        return denied
    session_row = resolve_session(conn, request.args.get("session_id", type=int))
    if not session_row:
        conn.close()
        flash("No academic session set up yet.", "error")
        return redirect(url_for("dashboard"))
    historical_class_id = student_class_for_session(conn, student_id, session_row["id"])
    denied = require_class_result_access(conn, historical_class_id)
    if denied:
        conn.close()
        return denied
    # V80: "based on the selected term" -- see resolve_term_in_session / build_cumulative_broadsheet_data.
    selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
    session_terms = terms_for_session(conn, session_row["id"])
    data = build_cumulative_result_data(conn, student_id, session_row["id"], selected_term["id"] if selected_term else None)
    # V85: full Result Display Settings (colors, logo, watermark, footer) now apply to the
    # cumulative page too, the same way they already did for the regular (per-term) result.
    rs = result_sheet_settings(conn, current_school_id())
    all_sessions = conn.execute(
        "SELECT * FROM sessions WHERE school_id=? ORDER BY id DESC", (current_school_id(),)
    ).fetchall()
    conn.close()
    return render_template(
        "cumulative_result.html", academic_session=session_row, all_sessions=all_sessions,
        student_full_name=student_full_name, selected_term=selected_term, session_terms=session_terms, rs=rs,
        print_url=url_for("cumulative_result_print", student_id=student_id, session_id=session_row["id"],
                          term_id=selected_term["id"] if selected_term else None),
        **data
    )


@app.route("/cumulative/student/<int:student_id>/print")
@login_required()
def cumulative_result_print(student_id):
    conn = get_db()
    try:
        student_row = student_in_school(conn, student_id)
        if not student_row:
            flash("Student not found.", "error")
            return redirect(url_for("dashboard"))
        denied = require_cumulative_enabled(conn)
        if denied:
            return denied
        session_row = resolve_session(conn, request.args.get("session_id", type=int))
        if not session_row:
            flash("No academic session set up yet.", "error")
            return redirect(url_for("dashboard"))
        historical_class_id = student_class_for_session(conn, student_id, session_row["id"])
        denied = require_class_result_access(conn, historical_class_id)
        if denied:
            return denied
        selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
        data = build_cumulative_result_data(conn, student_id, session_row["id"], selected_term["id"] if selected_term else None)
        rs = result_sheet_settings(conn, current_school_id())
        return render_template(
            "cumulative_result_print.html", academic_session=session_row, selected_term=selected_term, rs=rs,
            student_full_name=student_full_name,
            pdf_url=url_for("cumulative_result_pdf", student_id=student_id, session_id=session_row["id"],
                            term_id=selected_term["id"] if selected_term else None),
            back_url=url_for("cumulative_result", student_id=student_id, session_id=session_row["id"],
                             term_id=selected_term["id"] if selected_term else None),
            autoprint=request.args.get("auto") == "1", **data
        )
    finally:
        conn.close()


@app.route("/cumulative/student/<int:student_id>/pdf")
@login_required()
def cumulative_result_pdf(student_id):
    conn = get_db()
    student_row = student_in_school(conn, student_id)
    if not student_row:
        conn.close()
        flash("Student not found.", "error")
        return redirect(url_for("dashboard"))
    denied = require_cumulative_enabled(conn)
    if denied:
        conn.close()
        return denied
    session_row = resolve_session(conn, request.args.get("session_id", type=int))
    if not session_row:
        conn.close()
        flash("No academic session set up yet.", "error")
        return redirect(url_for("dashboard"))
    historical_class_id = student_class_for_session(conn, student_id, session_row["id"])
    denied = require_class_result_access(conn, historical_class_id)
    if denied:
        conn.close()
        return denied
    selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
    data = build_cumulative_result_data(conn, student_id, session_row["id"], selected_term["id"] if selected_term else None)
    rs = result_sheet_settings(conn, current_school_id())
    conn.close()
    buf = build_cumulative_result_pdf_html(data, session_row, selected_term, rs)
    fname = f"annual_result_{data['student']['admission_no']}_{session_row['name']}.pdf".replace(" ", "_").replace("/", "-")
    return pdf_response(buf, fname)


# ------------------------------------------------------------------ V85: parent/student-facing cumulative results
def _cumulative_term_gate(conn, student_id, session_row, selected_term):
    """V85: the publication check the staff cumulative route deliberately does NOT have (staff may
    look at unpublished data internally) but a self-service student/parent view MUST have, scoped to
    the specific cutoff term being viewed -- mirrors the same gate student_result()/parent_result()
    already use for the regular (per-term) result, so an unpublished cumulative figure can never leak
    to a student or parent just because an earlier term in the same session was published."""
    if not selected_term:
        return False
    cls_for_term = student_class_for_term(conn, student_id, selected_term["id"])
    return bool(result_class_published(conn, current_school_id(), cls_for_term, selected_term["id"]))


@app.route("/parent/children/<int:student_id>/cumulative")
@parent_login_required
def parent_cumulative_result(student_id):
    conn = get_db()
    try:
        child = parent_child(conn, session["parent_id"], student_id)
        if not child:
            flash("That child isn't linked to your account.", "error")
            return redirect(url_for("parent_children_page"))
        denied = require_cumulative_enabled(conn)
        if denied:
            return denied
        session_row = resolve_session(conn, request.args.get("session_id", type=int))
        if not session_row:
            flash("No academic session set up yet.", "error")
            return redirect(url_for("parent_children_page"))
        selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
        if not _cumulative_term_gate(conn, student_id, session_row, selected_term):
            flash("That cumulative result isn't published yet.", "error")
            return redirect(url_for("parent_children_page"))
        session_terms = terms_for_session(conn, session_row["id"])
        data = build_cumulative_result_data(conn, student_id, session_row["id"], selected_term["id"])
        rs = result_sheet_settings(conn, current_school_id())
        all_sessions = conn.execute(
            "SELECT * FROM sessions WHERE school_id=? ORDER BY id DESC", (session["school_id"],)
        ).fetchall()
        return render_template(
            "parent_cumulative_result.html", academic_session=session_row, all_sessions=all_sessions, child=child,
            student_full_name=student_full_name, selected_term=selected_term, session_terms=session_terms, rs=rs,
            **data
        )
    finally:
        conn.close()


@app.route("/parent/children/<int:student_id>/cumulative/print")
@parent_login_required
def parent_cumulative_result_print(student_id):
    conn = get_db()
    try:
        child = parent_child(conn, session["parent_id"], student_id)
        if not child:
            flash("That child isn't linked to your account.", "error")
            return redirect(url_for("parent_children_page"))
        denied = require_cumulative_enabled(conn)
        if denied:
            return denied
        session_row = resolve_session(conn, request.args.get("session_id", type=int))
        if not session_row:
            flash("No academic session set up yet.", "error")
            return redirect(url_for("parent_children_page"))
        selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
        if not _cumulative_term_gate(conn, student_id, session_row, selected_term):
            flash("That cumulative result isn't published yet.", "error")
            return redirect(url_for("parent_children_page"))
        data = build_cumulative_result_data(conn, student_id, session_row["id"], selected_term["id"])
        rs = result_sheet_settings(conn, current_school_id())
        return render_template(
            "cumulative_result_print.html", academic_session=session_row, selected_term=selected_term, rs=rs,
            student_full_name=student_full_name,
            pdf_url=url_for("parent_cumulative_result_pdf", student_id=student_id, session_id=session_row["id"], term_id=selected_term["id"]),
            back_url=url_for("parent_cumulative_result", student_id=student_id, session_id=session_row["id"], term_id=selected_term["id"]),
            autoprint=request.args.get("auto") == "1", **data
        )
    finally:
        conn.close()


@app.route("/parent/children/<int:student_id>/cumulative/pdf")
@parent_login_required
def parent_cumulative_result_pdf(student_id):
    conn = get_db()
    try:
        child = parent_child(conn, session["parent_id"], student_id)
        if not child:
            flash("That child isn't linked to your account.", "error")
            return redirect(url_for("parent_children_page"))
        denied = require_cumulative_enabled(conn)
        if denied:
            return denied
        session_row = resolve_session(conn, request.args.get("session_id", type=int))
        if not session_row:
            flash("No academic session set up yet.", "error")
            return redirect(url_for("parent_children_page"))
        selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
        if not _cumulative_term_gate(conn, student_id, session_row, selected_term):
            flash("That cumulative result isn't published yet.", "error")
            return redirect(url_for("parent_children_page"))
        data = build_cumulative_result_data(conn, student_id, session_row["id"], selected_term["id"])
        rs = result_sheet_settings(conn, current_school_id())
        buf = build_cumulative_result_pdf_html(data, session_row, selected_term, rs)
        fname = f"annual_result_{data['student']['admission_no']}_{session_row['name']}.pdf".replace(" ", "_").replace("/", "-")
        return pdf_response(buf, fname)
    finally:
        conn.close()


@app.route("/result/<int:student_id>/email", methods=["POST"])
@login_required()
def email_result(student_id):
    conn = get_db()
    student_row = student_in_school(conn, student_id)
    if not student_row:
        conn.close()
        flash("Student not found.", "error")
        return redirect(url_for("dashboard"))
    denied = require_class_result_access(conn, student_row["class_id"])
    if denied:
        conn.close()
        return denied
    if not student_row["parent_email"]:
        conn.close()
        flash("This student has no parent email on file. Add one from Setup → Students.", "error")
        return redirect(url_for("result", student_id=student_id))

    term = current_term(conn)
    if not term:
        conn.close()
        flash("No active term set.", "error")
        return redirect(url_for("dashboard"))
    cls_for_term = student_class_for_term(conn, student_id, term["id"])
    if not result_class_published(conn, current_school_id(), cls_for_term, term["id"]):
        conn.close()
        flash(
            "This student's class result hasn't been published yet. Ask your admin/principal to "
            "approve and publish the class (Results → Workflow) before emailing results to parents.",
            "error",
        )
        return redirect(url_for("result", student_id=student_id))

    data = build_result_data(conn, student_id, term["id"])
    school = get_school(conn, current_school_id())
    logo_path = _stored_path(NS_LOGOS, school["logo_filename"]) if school else None
    pdf_buf = build_result_pdf(data, term, school_name=school["name"] if school else None,
                                logo_path=logo_path, student_full_name=student_full_name,
                                font_choice=school["pdf_font"] if school else "Helvetica")
    conn.close()
    ok, msg = send_email(
        school, student_row["parent_email"],
        f"{student_full_name(student_row)}'s Result — {term['session_name']} {term['name']}",
        f"Please find attached {student_full_name(student_row)}'s result for {term['session_name']} {term['name']}.",
        attachment_bytes=pdf_buf.getvalue(),
        attachment_filename=f"result_{student_row['admission_no']}.pdf".replace("/", "-"),
    )
    flash(msg, "success" if ok else "error")
    return redirect(url_for("result", student_id=student_id))


def can_edit_teacher_comment(conn, class_id):
    """The Class/Form Teacher of that class, or the school administration. A Principal-only role cannot touch it."""
    if session.get("role") in ("admin", "sub_admin"):
        return True
    return session.get("role") == "teacher" and class_id in form_teacher_class_ids(conn, session.get("user_id"))


def can_edit_principal_comment():
    """Principal / Vice Principal and the school administration only. A form teacher cannot write or overwrite it."""
    return session.get("role") in ("admin", "sub_admin") or session.get("position") in ("principal", "vice_principal") \
        or (session.get("rbac_role") or "") in ("Principal", "Head Teacher", "Vice Principal", "Vice Principal / Deputy Principal")


@app.route("/result/<int:student_id>/extra", methods=["POST"])
@login_required()
def result_extra(student_id):
    conn = get_db()
    student_row = student_in_school(conn, student_id)
    if not student_row:
        conn.close()
        flash("Student not found.", "error")
        return redirect(url_for("dashboard"))
    denied = require_class_result_access(conn, student_row["class_id"], permission="edit")
    if denied:
        conn.close()
        return denied
    back = url_for("result", student_id=student_id)
    term_id = request.form.get("term_id", type=int)
    if not term_id or not conn.execute("SELECT 1 FROM terms t JOIN sessions se ON se.id=t.session_id WHERE t.id=? AND se.school_id=?", (term_id, current_school_id())).fetchone():
        conn.close()
        flash("That term does not belong to your school.", "error")
        return redirect(back)
    back = url_for("result", student_id=student_id, term_id=term_id)
    # comments / domains / sign-off details follow the same approval workflow as scores: once the class result is submitted,
    # approved or published they are locked until it is returned or reopened (with a reason)
    _lock = v63_core.publication_status(conn, current_school_id(), student_row["class_id"], term_id)
    if _lock in v63_core.LOCKED_STATES:
        conn.close()
        flash(f"This result is '{v63_core.STATE_LABELS[_lock]}', so its comments and ratings are locked. Ask for it to be returned (or reopened) to make changes.", "error")
        return redirect(back)
    import profile_core as _pc
    existing = conn.execute("SELECT * FROM student_term_info WHERE student_id=? AND term_id=?", (student_id, term_id)).fetchone()
    ex = dict(existing) if existing else {}
    promotion_status = (request.form.get("promotion_status", "") or "").strip()[:80] or None

    # ---- attendance: follow the register, or validated manual figures --------------------------------------------
    source = "manual" if request.form.get("attendance_source") == "manual" else "auto"
    d_open, d_pres, d_abs = ex.get("days_school_opened"), ex.get("days_present"), ex.get("days_absent")
    if source == "manual":
        d_open, d_pres, d_abs, att_err = validate_attendance(request.form.get("days_school_opened"), request.form.get("days_present"), request.form.get("days_absent"))
        if att_err:
            conn.close()
            app.logger.info("Attendance rejected for student %s: %s", student_id, att_err)
            flash(att_err, "error")
            return redirect(back)

    # ---- dates ---------------------------------------------------------------------------------------------------
    def _date(name, label):
        v = (request.form.get(name, "") or "").strip()
        if not v:
            return None, None
        d = _pc.parse_date(v)
        if not d:
            return None, f"{label} is not a valid date."
        return d.isoformat(), None
    teacher_signed_date, e1 = _date("teacher_signed_date", "Teacher sign date")
    principal_signed_date, e2 = _date("principal_signed_date", "Principal sign date")
    result_date, e3 = _date("result_date", "Result date")
    for e in (e1, e2, e3):
        if e:
            conn.close(); flash(e, "error"); return redirect(back)

    # ---- comments: separate fields, separate permissions, never overwrite each other -------------------------------
    teacher_comment = ex.get("teacher_comment")
    principal_comment = ex.get("principal_comment")
    if "teacher_comment" in request.form:
        if can_edit_teacher_comment(conn, student_row["class_id"]):
            teacher_comment = request.form.get("teacher_comment", "").strip()[:1000]
        # V101: not allowed to edit this comment -> keep the stored one and carry on saving the rest (ratings,
        # attendance...). It used to abort the whole save, which blocked form teachers whenever the Principal's
        # comment box was shown (the read-only box is still submitted, and line-endings alone made it "differ").
    if "principal_comment" in request.form:
        if can_edit_principal_comment():
            principal_comment = request.form.get("principal_comment", "").strip()[:1000]
        # V101: a form teacher saving ratings with the Principal's comment shown is NOT an error: that field is
        # ignored (the stored principal comment is kept) and the rest of the form is saved.
    # sign dates follow the same ownership as the comments they belong to
    # The Teacher Sign Date is one date for the whole class and term. What this sheet showed (and the form pre-filled)
    # before the save is its own date, or else the class's date.
    sign_date_note = None
    sheet_class_id = student_class_for_term(conn, student_id, term_id) or student_row["class_id"]
    _own_date = (ex.get("teacher_signed_date") or "").strip() or None
    _class_date, _class_signer = class_teacher_sign_date(conn, sheet_class_id, term_id)
    _shown_date = _own_date or _class_date
    can_sign_teacher = can_edit_teacher_comment(conn, student_row["class_id"])
    teacher_date_sent = "teacher_signed_date" in request.form       # a post without the field never wipes the class date
    if not can_sign_teacher or not teacher_date_sent:
        teacher_signed_date = ex.get("teacher_signed_date")
    teacher_date_changed = bool(can_sign_teacher and teacher_date_sent and teacher_signed_date != _shown_date)
    if not can_edit_principal_comment():
        principal_signed_date = ex.get("principal_signed_date")
    teacher_signed_by = ex.get("teacher_signed_by")
    if teacher_date_changed and teacher_signed_date and session.get("role") == "teacher":
        teacher_signed_by = session["user_id"]
    elif teacher_signed_date and not _own_date and not teacher_signed_by and not teacher_date_changed:
        teacher_signed_by = _class_signer            # this sheet just takes over the class's date and its signer
    principal_signed_by = ex.get("principal_signed_by")
    if principal_signed_date and principal_signed_date != ex.get("principal_signed_date") and can_edit_principal_comment():
        principal_signed_by = session["user_id"]

    conn.execute(
        "INSERT INTO student_term_info (student_id, term_id, days_present, days_absent, "
        "days_school_opened, teacher_comment, principal_comment, teacher_signed_date, principal_signed_date, "
        "teacher_signed_by, principal_signed_by, promotion_status, result_date, attendance_source) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(student_id, term_id) DO UPDATE SET "
        "days_present=excluded.days_present, days_absent=excluded.days_absent, "
        "days_school_opened=excluded.days_school_opened, "
        "teacher_comment=excluded.teacher_comment, principal_comment=excluded.principal_comment, "
        "teacher_signed_date=excluded.teacher_signed_date, principal_signed_date=excluded.principal_signed_date, "
        "teacher_signed_by=excluded.teacher_signed_by, principal_signed_by=excluded.principal_signed_by, promotion_status=excluded.promotion_status, "
        "result_date=excluded.result_date, attendance_source=excluded.attendance_source",
        (student_id, term_id, d_pres, d_abs, d_open, teacher_comment, principal_comment, teacher_signed_date, principal_signed_date,
         teacher_signed_by, principal_signed_by, promotion_status, result_date, source),
    )
    # V104: additional result fields (school-defined text / number / choice)
    from result_fields import clean_value as _cf_clean
    _cf_errors = []
    for _f in conn.execute("SELECT * FROM result_custom_fields WHERE school_id=? AND is_active=1", (current_school_id(),)).fetchall():
        _key = f"cf_{_f['id']}"
        if _key not in request.form:
            continue
        _val, _err = _cf_clean(_f, request.form.get(_key))
        if _err:
            _cf_errors.append(_err)
        elif _val is None:
            conn.execute("DELETE FROM result_custom_values WHERE student_id=? AND term_id=? AND field_id=?", (student_id, term_id, _f["id"]))
        else:
            conn.execute("DELETE FROM result_custom_values WHERE student_id=? AND term_id=? AND field_id=?", (student_id, term_id, _f["id"]))
            conn.execute("INSERT INTO result_custom_values(school_id, student_id, term_id, field_id, value) VALUES (?,?,?,?,?)", (current_school_id(), student_id, term_id, _f["id"], _val))
    for _e in _cf_errors:
        flash(_e + " (not saved)", "error")
    if "next_term_resumes" in request.form:
        _raw = (request.form.get("next_term_resumes") or "").strip()
        try:
            _val = datetime.datetime.strptime(_raw, "%Y-%m-%d").strftime("%Y-%m-%d") if _raw else None
        except ValueError:
            _val = None
        conn.execute("UPDATE student_term_info SET next_term_resumes=? WHERE student_id=? AND term_id=?", (_val, student_id, term_id))
    _pc.audit(conn, {"type": "staff", "id": session.get("user_id"), "name": session.get("name"), "role": _actor_role_label(),
                     "school_id": current_school_id(), "tenant_id": session.get("tenant_id")}, "result_details_saved", "student", student_id,
              _pc.diff(ex or {"k": None}, {"teacher_comment": teacher_comment, "principal_comment": principal_comment, "result_date": result_date,
                                          "teacher_signed_date": teacher_signed_date, "principal_signed_date": principal_signed_date,
                                          "days_school_opened": d_open, "attendance_source": source}, ["teacher_comment", "principal_comment", "result_date", "teacher_signed_date", "principal_signed_date", "days_school_opened", "attendance_source"]) if existing else {"created": True},
              ip=request.remote_addr)
    all_traits = conn.execute("SELECT * FROM skill_traits WHERE school_id=? AND COALESCE(is_active,1)=1", (current_school_id(),)).fetchall()
    for trait in all_traits:
        val = request.form.get(f"trait_{trait['id']}")
        if val is not None and val.strip() == "":
            # V101: the rating table sends a blank for "no rating" -> clear any earlier rating for that item
            conn.execute("DELETE FROM student_skill_ratings WHERE student_id=? AND term_id=? AND trait_id=?", (student_id, term_id, trait["id"]))
        elif val and val.isdigit() and 1 <= int(val) <= 5:
            conn.execute(
                "INSERT INTO student_skill_ratings (student_id, term_id, trait_id, rating) "
                "VALUES (?,?,?,?) ON CONFLICT(student_id, term_id, trait_id) "
                "DO UPDATE SET rating=excluded.rating",
                (student_id, term_id, trait["id"], int(val)),
            )
    # A sign date is a one-time, whole-cohort event (the teacher/principal signs on one day, not a
    # separate day per student), so changing it here also applies it to every OTHER student it covers
    # for this term: the Class/Form Teacher's date to the rest of their own class, the Principal's date
    # to the rest of the school. Only the date and who-signed-it are touched on those other students --
    # every other field of their own student_term_info row (comments, attendance, etc.) is untouched.
    # A class whose result is locked (submitted/approved/published) is skipped, same as the single-
    # student save above would refuse to touch it.
    # Teacher date, class-wide:
    #   * changed (set, replaced or cleared) -> every sheet of the class gets exactly that;
    #   * unchanged but present            -> only sheets that are still blank are filled in (never overwrites).
    # Sheets with no row/date of their own also read the class date when they are displayed (build_result_data), so a
    # student who joins later shows it too.
    session_row = conn.execute("SELECT session_id FROM terms WHERE id=?", (term_id,)).fetchone()
    session_id = session_row["session_id"] if session_row else None
    if session_id and can_sign_teacher and teacher_date_sent and (teacher_date_changed or teacher_signed_date) \
            and v63_core.publication_status(conn, current_school_id(), sheet_class_id, term_id) not in v63_core.LOCKED_STATES:
        classmates = conn.execute(
            "SELECT s.id, sti.teacher_signed_date AS d FROM students s "
            "LEFT JOIN enrollments e ON e.student_id=s.id AND e.session_id=? "
            "LEFT JOIN student_term_info sti ON sti.student_id=s.id AND sti.term_id=? "
            "WHERE COALESCE(e.class_id, s.class_id)=? AND s.is_active=1 AND s.id!=?",
            (session_id, term_id, sheet_class_id, student_id),
        ).fetchall()
        touched = 0
        for mate in classmates:
            current = (mate["d"] or "").strip()
            if teacher_date_changed:
                if teacher_signed_date:
                    if current == teacher_signed_date:
                        continue
                    conn.execute(
                        "INSERT INTO student_term_info (student_id, term_id, teacher_signed_date, teacher_signed_by) VALUES (?,?,?,?) "
                        "ON CONFLICT(student_id, term_id) DO UPDATE SET teacher_signed_date=excluded.teacher_signed_date, teacher_signed_by=excluded.teacher_signed_by",
                        (mate["id"], term_id, teacher_signed_date, teacher_signed_by),
                    )
                else:
                    if not current:
                        continue
                    conn.execute("UPDATE student_term_info SET teacher_signed_date=NULL WHERE student_id=? AND term_id=?", (mate["id"], term_id))
            else:
                if current:
                    continue
                conn.execute(
                    "INSERT INTO student_term_info (student_id, term_id, teacher_signed_date, teacher_signed_by) VALUES (?,?,?,?) "
                    "ON CONFLICT(student_id, term_id) DO UPDATE SET teacher_signed_date=excluded.teacher_signed_date, teacher_signed_by=excluded.teacher_signed_by "
                    "WHERE TRIM(COALESCE(student_term_info.teacher_signed_date,''))=''",
                    (mate["id"], term_id, teacher_signed_date, teacher_signed_by),
                )
            touched += 1
        if touched:
            _pc.audit(conn, {"type": "staff", "id": session.get("user_id"), "name": session.get("name"), "role": _actor_role_label(),
                             "school_id": current_school_id(), "tenant_id": session.get("tenant_id")}, "teacher_sign_date_applied_to_class",
                      "class", sheet_class_id, {"term_id": term_id, "date": teacher_signed_date, "students_affected": touched}, ip=request.remote_addr)
            sign_date_note = (f"Teacher sign date applied to {touched} other report sheet{'s' if touched != 1 else ''} in this class."
                              if teacher_signed_date else
                              f"Teacher sign date cleared on {touched} other report sheet{'s' if touched != 1 else ''} in this class.")
    if session_id and principal_signed_date and principal_signed_date != ex.get("principal_signed_date"):
        schoolmates = conn.execute(
            "SELECT s.id student_id, COALESCE(e.class_id, s.class_id) class_id FROM students s "
            "LEFT JOIN enrollments e ON e.student_id=s.id AND e.session_id=? "
            "JOIN classes c ON c.id=COALESCE(e.class_id, s.class_id) "
            "WHERE c.school_id=? AND s.is_active=1 AND s.id!=?",
            (session_id, current_school_id(), student_id),
        ).fetchall()
        by_class = {}
        for row in schoolmates:
            by_class.setdefault(row["class_id"], []).append(row["student_id"])
        affected = 0
        for cls_id, ids in by_class.items():
            if v63_core.publication_status(conn, current_school_id(), cls_id, term_id) in v63_core.LOCKED_STATES:
                continue
            for sid_ in ids:
                conn.execute(
                    "INSERT INTO student_term_info (student_id, term_id, principal_signed_date, principal_signed_by) VALUES (?,?,?,?) "
                    "ON CONFLICT(student_id, term_id) DO UPDATE SET principal_signed_date=excluded.principal_signed_date, principal_signed_by=excluded.principal_signed_by",
                    (sid_, term_id, principal_signed_date, principal_signed_by),
                )
                affected += 1
        if affected:
            _pc.audit(conn, {"type": "staff", "id": session.get("user_id"), "name": session.get("name"), "role": _actor_role_label(),
                             "school_id": current_school_id(), "tenant_id": session.get("tenant_id")}, "principal_sign_date_applied_to_school",
                      "school", current_school_id(), {"term_id": term_id, "date": principal_signed_date, "students_affected": affected}, ip=request.remote_addr)
    conn.commit()
    conn.close()
    flash("Report card details updated.", "success")
    if sign_date_note:
        flash(sign_date_note, "success")
    return redirect(url_for("result", student_id=student_id, term_id=term_id))


@app.route("/class/<int:class_id>/results")
@login_required()
def class_results_list(class_id):
    conn = get_db()
    denied = require_class_result_access(conn, class_id)
    if denied:
        conn.close()
        return denied
    term = resolve_term(conn, request.args.get("term_id", type=int))
    if not term:
        conn.close()
        flash("No term set yet.", "error")
        return redirect(url_for("dashboard"))
    students = conn.execute(
        "SELECT s.* FROM students s "
        "LEFT JOIN enrollments e ON e.student_id = s.id AND e.session_id = ? "
        "WHERE COALESCE(e.class_id, s.class_id) = ? AND s.is_active=1 ORDER BY s.last_name",
        (term["session_id"], class_id),
    ).fetchall()
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
    all_terms = all_terms_for_school(conn)
    # V103: show where this class's result stands (and who submitted it) so a reviewer who just clicked "Start review"
    # lands on the submitted results with the context they need.
    review_info = None
    try:
        pubrow = conn.execute(
            "SELECT p.status, p.submitted_at, p.last_reason, u.name AS submitter FROM result_publication p "
            "LEFT JOIN users u ON u.id=p.submitted_by WHERE p.class_id=? AND p.term_id=? AND p.school_id=?",
            (class_id, term["id"], current_school_id())).fetchone()
        if pubrow:
            review_info = {"status": pubrow["status"], "label": {"draft": "Draft", "submitted": "Submitted for review", "under_review": "Under review", "returned": "Returned for correction",
                                                                 "approved": "Approved — ready to publish", "published": "Published", "reopened": "Reopened — correction"}.get(pubrow["status"], pubrow["status"]),
                           "submitter": pubrow["submitter"], "submitted_at": pubrow["submitted_at"]}
    except Exception:
        review_info = None
    conn.close()
    students = serial_numbers.add_serial_numbers(students)          # S/N: display only, numbered in the order shown
    return render_template(
        "class_results_list.html", students=students, class_row=class_row, term=term,
        student_full_name=student_full_name, all_terms=all_terms, review_info=review_info,
    )


@app.route("/class/<int:class_id>/results_pdf")
@login_required()
def class_results_pdf(class_id):
    conn = get_db()
    denied = require_class_result_access(conn, class_id)
    if denied:
        conn.close()
        return denied
    term = resolve_term(conn, request.args.get("term_id", type=int))
    if not term:
        conn.close()
        flash("No term set yet.", "error")
        return redirect(url_for("dashboard"))
    students = conn.execute(
        "SELECT s.* FROM students s "
        "LEFT JOIN enrollments e ON e.student_id = s.id AND e.session_id = ? "
        "WHERE COALESCE(e.class_id, s.class_id) = ? AND s.is_active=1 ORDER BY s.last_name",
        (term["session_id"], class_id),
    ).fetchall()
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
    if not students:
        conn.close()
        flash("No students found for this class/term.", "error")
        return redirect(url_for("class_results_list", class_id=class_id, term_id=term["id"]))
    if pdf_background_wanted(len(students)):
        conn.close()
        return enqueue_pdf_job("class_results", f"all_results_{class_row['name']}_{term['name']}.pdf".replace(" ", "_"),
                               back_url=url_for("class_results_list", class_id=class_id, term_id=term["id"]),
                               simple=pdf_batches.use_simple_renderer(len(students)))

    school = get_school(conn, current_school_id())
    logo_path = _stored_path(NS_LOGOS, school["logo_filename"]) if school else None

    conn.close()
    calculated = {}                                  # class positions are worked out once and shared by every batch

    def load_batch(student_ids):
        batch_conn = get_db()
        try:
            with reuse_calculations(calculated):
                return [build_result_data(batch_conn, student_id, term["id"]) for student_id in student_ids]
        finally:
            batch_conn.close()

    data_list = pdf_batches.ClassSheets([s["id"] for s in students], load_batch)      # built a few students at a time
    fname = f"all_results_{class_row['name']}_{term['name']}.pdf".replace(" ", "_")
    render_args = dict(
        school_name=school["name"] if school else None,
        logo_path=logo_path, student_full_name=student_full_name,
        font_choice=school["pdf_font"] if school else "Helvetica",
        accent_color=school["result_accent_color"] if school and school["result_accent_color"] else "#0b2a6f",
        name_align=school["name_align"] if school else None,
    )
    buf = build_class_results_pdf(data_list, term, **render_args)
    return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=fname)


@app.route("/classes")
@login_required()
def classes_list():
    conn = get_db()
    classes = conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name", (current_school_id(),)).fetchall()
    accessible = get_accessible_class_ids(conn, session.get("role"), session.get("position"), session["user_id"])
    conn.close()
    return render_template("classes_list.html", classes=classes, accessible=accessible)


# ---------- learning materials ----------

def _material_extension(filename):
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def _staff_accessible_classes(conn):
    """Classes this staff member is allowed to see materials for — the
    exact same rule already used for results/broadsheets, so a subject
    teacher who isn't a Form Teacher sees the same classes here as
    everywhere else in the app, no new permission surface."""
    accessible = get_accessible_class_ids(conn, session.get("role"), session.get("position"), session["user_id"])
    if accessible == "all":
        return conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name", (current_school_id(),)).fetchall()
    if not accessible:
        return []
    placeholders = ",".join("?" * len(accessible))
    return conn.execute(
        f"SELECT * FROM classes WHERE id IN ({placeholders}) ORDER BY name", accessible
    ).fetchall()


@app.route("/materials", methods=["GET", "POST"])
@login_required()
def materials():
    conn = get_db()
    school_id = current_school_id()
    can_upload = session.get("role") in ("admin", "sub_admin") and require_scoped_permission("create")

    if request.method == "POST":
        if not can_upload:
            conn.close()
            flash("You do not have permission to upload learning materials in your assigned scope.", "error")
            return redirect(url_for("materials"))
        session_id = request.form.get("session_id", type=int)
        class_id = request.form.get("class_id", type=int)
        subject_id = request.form.get("subject_id", type=int)
        title = request.form.get("title", "").strip()
        kind = request.form.get("kind", "Notes")
        external_url = request.form.get("external_url", "").strip()
        kind = kind if kind in MATERIAL_KINDS else "Notes"

        owner_session = conn.execute("SELECT * FROM sessions WHERE id=? AND school_id=?", (session_id, school_id)).fetchone()
        owner_class = conn.execute("SELECT * FROM classes WHERE id=? AND school_id=?", (class_id, school_id)).fetchone()
        owner_subject = conn.execute(
            "SELECT s.* FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id "
            "WHERE s.id=? AND cs.class_id=? AND s.school_id=?", (subject_id, class_id, school_id)
        ).fetchone()

        file = request.files.get("file")
        has_file = file and file.filename

        if not (owner_session and owner_class and owner_subject):
            flash("Choose a valid session, class and subject.", "error")
        elif not can_access_scope(session.get("user_id"), school_id, "create",
                                  school_level=owner_class["level"] if "level" in owner_class.keys() else None,
                                  class_id=class_id, subject_id=subject_id):
            flash("You do not have permission for this class and subject.", "error")
        elif not title:
            flash("Give the material a title.", "error")
        elif not has_file and not external_url:
            flash("Attach a file or provide a link.", "error")
        else:
            filename = original_filename = None
            if has_file:
                ext = _material_extension(file.filename)
                if ext not in MATERIAL_EXTENSIONS:
                    conn.close()
                    flash("File type not supported. Upload a PDF, Word, PowerPoint or image file — for videos, paste a link instead.", "error")
                    return redirect(url_for("materials"))
                size_error = _reject_oversize(file, "learning_material")
                if size_error:
                    conn.close(); flash(size_error, "error"); return redirect(url_for("materials", session_id=session_id, class_id=class_id, subject_id=subject_id))
                file.stream.seek(0)
                material_bytes = file.read()
                if not fs_valid.signature_matches(ext, material_bytes):
                    conn.close()
                    flash("The file's content does not match its type. Upload a genuine PDF, Word, PowerPoint or image file.", "error")
                    return redirect(url_for("materials", session_id=session_id, class_id=class_id, subject_id=subject_id))
                original_filename = secure_filename(file.filename)
                filename = f"{secrets.token_hex(8)}.{ext}"
                store_error = _storage_put(NS_MATERIALS, f"{school_id}/{filename}", material_bytes, fs_valid.content_type_for_extension(ext))
                if store_error:
                    conn.close(); flash(store_error, "error")
                    return redirect(url_for("materials", session_id=session_id, class_id=class_id, subject_id=subject_id))

            conn.execute(
                "INSERT INTO materials (school_id, session_id, class_id, subject_id, title, kind, "
                "filename, original_filename, external_url, uploaded_by) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (school_id, session_id, class_id, subject_id, title, kind,
                 filename, original_filename, external_url or None, session["user_id"]),
            )
            conn.commit()
            log_audit(conn, session["role"], session.get("name"), "material_upload",
                       f"{title} — {owner_class['name']} / {owner_subject['name']}", school_id=school_id)
            conn.commit()
            flash("Material uploaded.", "success")
        return redirect(url_for(
            "materials", session_id=session_id, class_id=class_id, subject_id=subject_id
        ))

    accessible_classes = _staff_accessible_classes(conn)
    accessible_ids = [c["id"] for c in accessible_classes]

    all_sessions = conn.execute("SELECT * FROM sessions WHERE school_id=? ORDER BY id DESC", (school_id,)).fetchall()
    active_session = conn.execute("SELECT * FROM sessions WHERE school_id=? AND is_active=1", (school_id,)).fetchone()
    session_id = request.args.get("session_id", type=int) or (active_session["id"] if active_session else None)

    class_id = request.args.get("class_id", type=int)
    if class_id not in accessible_ids:
        class_id = accessible_ids[0] if accessible_ids else None

    subjects = []
    items = []
    if class_id:
        subjects = conn.execute(
            "SELECT s.* FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id "
            "WHERE cs.class_id=? ORDER BY s.name", (class_id,)
        ).fetchall()
        subject_id = request.args.get("subject_id", type=int)
        query = (
            "SELECT m.*, sub.name as subject_name, u.name as uploaded_by_name FROM materials m "
            "JOIN subjects sub ON sub.id=m.subject_id LEFT JOIN users u ON u.id=m.uploaded_by "
            "WHERE m.class_id=? AND m.session_id=?"
        )
        params = [class_id, session_id]
        if subject_id:
            query += " AND m.subject_id=?"
            params.append(subject_id)
        query += " ORDER BY m.uploaded_at DESC"
        items = conn.execute(query, params).fetchall()

    conn.close()
    return render_template(
        "materials.html", can_upload=can_upload, accessible_classes=accessible_classes,
        all_sessions=all_sessions, session_id=session_id, class_id=class_id,
        subjects=subjects, items=items, kinds=MATERIAL_KINDS,
        selected_subject_id=request.args.get("subject_id", type=int),
    )


@app.route("/materials/<int:material_id>/delete", methods=["POST"])
@login_required("admin", "sub_admin")
def delete_material(material_id):
    conn = get_db()
    m = conn.execute("SELECT * FROM materials WHERE id=? AND school_id=?", (material_id, current_school_id())).fetchone()
    if not m:
        conn.close()
        flash("Material not found.", "error")
        return redirect(url_for("materials"))
    class_row = class_in_school(conn, m["class_id"])
    if not class_row or not can_access_scope(session.get("user_id"), current_school_id(), "delete",
                                             school_level=class_row["level"] if "level" in class_row.keys() else None,
                                             class_id=m["class_id"], subject_id=m["subject_id"]):
        conn.close()
        flash("You do not have permission to delete that material.", "error")
        return redirect(url_for("materials"))
    conn.execute("DELETE FROM materials WHERE id=?", (material_id,))
    conn.commit()
    if m["filename"]:
        _storage_delete(NS_MATERIALS, f"{current_school_id()}/{m['filename']}")
    log_audit(conn, session["role"], session.get("name"), "material_delete", m["title"], school_id=current_school_id())
    conn.commit()
    conn.close()
    flash("Material removed.", "success")
    return redirect(url_for("materials", session_id=m["session_id"], class_id=m["class_id"]))


def _authorize_material_for_download(conn, material_id):
    """Returns the material row if the current staff member is allowed to
    see it — the same class-access rule already used for results and
    broadsheets — or None otherwise, so the caller can refuse."""
    m = conn.execute("SELECT * FROM materials WHERE id=? AND school_id=?", (material_id, current_school_id())).fetchone()
    if not m:
        return None
    class_row = class_in_school(conn, m["class_id"])
    if class_row and can_access_scope(session.get("user_id"), current_school_id(), "view",
                                      school_level=class_row["level"] if "level" in class_row.keys() else None,
                                      class_id=m["class_id"], subject_id=m["subject_id"]):
        return m
    if not can_view_class_results(conn, session.get("role"), session.get("position"), session.get("user_id"), m["class_id"]):
        return None
    return m


@app.route("/materials/<int:material_id>/download")
@login_required()
def download_material(material_id):
    conn = get_db()
    m = _authorize_material_for_download(conn, material_id)
    conn.close()
    if not m:
        flash("You don't have access to that material.", "error")
        return redirect(url_for("materials"))
    if m["external_url"]:
        return redirect(m["external_url"])
    return fs_http.serve(STORAGE, NS_MATERIALS, f"{current_school_id()}/{m['filename']}",
                         as_attachment=True, download_name=m["original_filename"] or m["filename"])


# ---------- staff attendance ----------

@app.route("/admin/staff-attendance", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
@sqlite_ops.retry_on_lock
def staff_attendance():
    conn = get_db()
    school_id = current_school_id()
    today = v63_core.school_today(conn, school_id)       # server date in the school's timezone; the browser has no say
    date_str = today

    if request.method == "POST":
        ok, message = v63_core.validate_attendance_date(conn, school_id, request.form.get("date"))
        if not ok:
            conn.close()
            flash(message, "error")
            return redirect(url_for("staff_attendance"))
        correcting = request.form.get("mode") == "correct"
        reason = (request.form.get("correction_reason") or "").strip()[:300]
        if correcting and not reason:
            conn.close()
            flash("A correction needs a reason.", "error")
            return redirect(url_for("staff_attendance"))
        staff = conn.execute("SELECT * FROM users WHERE school_id=? ORDER BY name", (school_id,)).fetchall()
        counts = {s: 0 for s in STAFF_ATTENDANCE_STATUSES}
        skipped = 0
        stamp_time = v63_core.school_now(conn, school_id).strftime("%H:%M:%S")
        for member in staff:
            status = request.form.get(f"status_{member['id']}", "Present")
            if status not in STAFF_ATTENDANCE_STATUSES:
                status = "Present"
            prev = conn.execute("SELECT * FROM staff_attendance WHERE school_id=? AND user_id=? AND date=?", (school_id, member["id"], today)).fetchone()
            if prev is None:
                conn.execute(
                    "INSERT INTO staff_attendance (school_id,user_id,date,status,recorded_by,recorded_at,source,check_in_at,server_recorded_at) "
                    "VALUES (?,?,?,?,?,?,'online',?,?)",
                    (school_id, member["id"], today, status, session["user_id"], v63_core.server_stamp(),
                     stamp_time if status in ("Present", "Late") else None, v63_core.server_stamp()))
                v63_core.audit_attendance(conn, school_id=school_id, subject_type="staff", subject_id=member["id"], attendance_date=today, status=status,
                                          action="record", recorded_by=session["user_id"], recorder_name=session.get("name"), recorder_role=_actor_role_label())
                counts[status] += 1
            elif correcting and prev["status"] != status:
                conn.execute("UPDATE staff_attendance SET status=?, corrected_at=?, corrected_by=?, correction_reason=? WHERE id=?",
                             (status, v63_core.server_stamp(), session["user_id"], reason, prev["id"]))
                v63_core.audit_attendance(conn, school_id=school_id, subject_type="staff", subject_id=member["id"], attendance_date=today, status=status,
                                          previous_status=prev["status"], action="correct", recorded_by=session["user_id"], recorder_name=session.get("name"),
                                          recorder_role=_actor_role_label(), correction_reason=reason)
                counts[status] += 1
            else:
                skipped += 1
        conn.commit()
        log_audit(conn, session["role"], session.get("name"), "staff_attendance_correction" if correcting else "staff_attendance",
                  f"{today}: " + ", ".join(f"{v} {k}" for k, v in counts.items() if v), school_id=school_id)
        conn.commit(); conn.close()
        msg = f"Staff attendance {'corrected' if correcting else 'saved'} for {format_dmy(today)}."
        if skipped:
            msg += f" {skipped} staff already had attendance today and were left unchanged (use a correction to change them)."
        flash(msg, "success")
        return redirect(url_for("staff_attendance", q=request.form.get("q", ""), status=request.form.get("filter_status", "")))

    q = request.args.get("q", "").strip().lower()
    filter_status = request.args.get("status", "").strip()
    params = [school_id]
    sql = "SELECT * FROM users WHERE school_id=?"
    if q:
        sql += " AND (LOWER(name) LIKE ? OR LOWER(COALESCE(username,'')) LIKE ? OR LOWER(COALESCE(position,'')) LIKE ?)"
        like = f"%{q}%"; params.extend([like, like, like])
    sql += " ORDER BY name"
    staff = conn.execute(sql, params).fetchall()
    rows = conn.execute("SELECT * FROM staff_attendance WHERE school_id=? AND date=?", (school_id, today)).fetchall()
    existing = {r["user_id"]: r for r in rows if not filter_status or r["status"] == filter_status}
    if filter_status:
        staff = [m for m in staff if m["id"] in existing]
    now_label = v63_core.friendly_now(conn, school_id)
    conn.close()
    return render_template("staff_attendance.html", staff=staff, date_str=date_str, existing=existing, today=today, now_label=now_label,
                           statuses=STAFF_ATTENDANCE_STATUSES, position_labels=POSITION_LABELS, search=q, filter_status=filter_status)


@app.route("/admin/staff-attendance/history")
@login_required()
def staff_attendance_history():
    conn = get_db()
    school_id = current_school_id()
    today = datetime.date.today()
    start = request.args.get("start", "").strip() or today.replace(day=1).isoformat()
    end = request.args.get("end", "").strip() or today.isoformat()
    try:
        datetime.date.fromisoformat(start)
        datetime.date.fromisoformat(end)
    except ValueError:
        start, end = today.replace(day=1).isoformat(), today.isoformat()

    if session.get("role") in ("admin", "sub_admin"):
        staff = conn.execute("SELECT * FROM users WHERE school_id=? ORDER BY role, name", (school_id,)).fetchall()
    else:
        staff = conn.execute("SELECT * FROM users WHERE id=? AND school_id=?", (session.get("user_id"), school_id)).fetchall()
    summaries = []
    for member in staff:
        counts = {s: 0 for s in STAFF_ATTENDANCE_STATUSES}
        rows = conn.execute(
            "SELECT status, COUNT(*) as c FROM staff_attendance "
            "WHERE school_id=? AND user_id=? AND date BETWEEN ? AND ? GROUP BY status",
            (school_id, member["id"], start, end),
        ).fetchall()
        for r in rows:
            counts[r["status"]] = r["c"]
        summaries.append({"staff": member, "counts": counts, "total": sum(counts.values())})

    days = conn.execute(
        "SELECT date, "
        "SUM(CASE WHEN status='Present' THEN 1 ELSE 0 END) AS present, "
        "SUM(CASE WHEN status='Absent' THEN 1 ELSE 0 END) AS absent, "
        "SUM(CASE WHEN status='Late' THEN 1 ELSE 0 END) AS late, "
        "SUM(CASE WHEN status='Leave' THEN 1 ELSE 0 END) AS leave_count "
        "FROM staff_attendance WHERE school_id=? AND date BETWEEN ? AND ? GROUP BY date ORDER BY date DESC",
        (school_id, start, end),
    ).fetchall()
    conn.close()
    return render_template(
        "staff_attendance_history.html", summaries=summaries, days=days, start=start, end=end,
        position_labels=POSITION_LABELS,
    )


@app.route("/reports/staff_attendance")
@login_required("admin", "sub_admin")
def report_staff_attendance(fmt=None):
    fmt = request.args.get("format", "csv")
    conn = get_db()
    school_id = current_school_id()
    today = datetime.date.today()
    start = request.args.get("start", "").strip() or today.replace(day=1).isoformat()
    end = request.args.get("end", "").strip() or today.isoformat()
    try:
        datetime.date.fromisoformat(start)
        datetime.date.fromisoformat(end)
    except ValueError:
        start, end = today.replace(day=1).isoformat(), today.isoformat()

    staff = conn.execute("SELECT * FROM users WHERE school_id=? ORDER BY role, name", (school_id,)).fetchall()
    headers = ["Staff Name", "Role", "Present", "Absent", "Late", "Leave", "Days Recorded"]
    rows = []
    for member in staff:
        counts = {s: 0 for s in STAFF_ATTENDANCE_STATUSES}
        for r in conn.execute(
            "SELECT status, COUNT(*) as c FROM staff_attendance WHERE user_id=? AND date BETWEEN ? AND ? GROUP BY status",
            (member["id"], start, end),
        ).fetchall():
            counts[r["status"]] = r["c"]
        role_label = POSITION_LABELS.get(member["position"], member["role"].replace("_", " ").title())
        rows.append([
            member["name"], role_label, counts["Present"], counts["Absent"], counts["Late"], counts["Leave"],
            sum(counts.values()),
        ])
    conn.close()
    fname = f"staff_attendance_{start}_to_{end}".replace("/", "-")
    return _send_report(fmt, "Staff Attendance", headers, rows, fname, subtitle=f"{format_dmy(start)} to {format_dmy(end)}")


# ---------- staff self check-in/out ----------

@app.route("/staff-attendance/check-in", methods=["POST"])
@login_required()
@sqlite_ops.retry_on_lock
def staff_attendance_check_in():
    conn=get_db(); sid=current_school_id(); uid=session.get("user_id")
    if session.get("role") not in ("admin","sub_admin","teacher"):
        conn.close(); return jsonify({"ok":False,"error":"You do not have permission to record Staff Attendance."}),403
    now=v63_core.school_now(conn,sid).replace(microsecond=0); date_str=now.date().isoformat(); stamp=now.strftime('%H:%M:%S')
    row=conn.execute("SELECT * FROM staff_attendance WHERE school_id=? AND user_id=? AND date=?",(sid,uid,date_str)).fetchone()
    if row:
        if row["status"] in ("Absent","Leave"):
            conn.close(); return jsonify({"ok":False,"error":f"Your attendance for today is already recorded as {row['status']}. Ask an administrator to correct it."}),409
        conn.close(); return jsonify({"ok":True,"date":date_str,"time":row["check_in_at"] or stamp,"status":"checked_in"})
    conn.execute("INSERT INTO staff_attendance (school_id,user_id,date,status,recorded_by,recorded_at,source,check_in_at,server_recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
                 (sid,uid,date_str,"Present",uid,v63_core.server_stamp(),"online",stamp,v63_core.server_stamp()))
    v63_core.audit_attendance(conn,school_id=sid,subject_type="staff",subject_id=uid,attendance_date=date_str,status="Present",action="check_in",
                              recorded_by=uid,recorder_name=session.get("name"),recorder_role=_actor_role_label())
    conn.commit(); conn.close(); return jsonify({"ok":True,"date":date_str,"time":stamp,"status":"checked_in"})

@app.route("/staff-attendance/check-out", methods=["POST"])
@login_required()
@sqlite_ops.retry_on_lock
def staff_attendance_check_out():
    conn=get_db(); sid=current_school_id(); uid=session.get("user_id")
    if session.get("role") not in ("admin","sub_admin","teacher"):
        conn.close(); return jsonify({"ok":False,"error":"You do not have permission to record Staff Attendance."}),403
    now=v63_core.school_now(conn,sid).replace(microsecond=0); date_str=now.date().isoformat()
    row=conn.execute("SELECT id FROM staff_attendance WHERE school_id=? AND user_id=? AND date=?",(sid,uid,date_str)).fetchone()
    if not row:
        conn.close(); return jsonify({"ok":False,"error":"Check in before checking out."}),400
    stamp=now.strftime('%H:%M:%S')
    conn.execute("UPDATE staff_attendance SET check_out_at=COALESCE(check_out_at,?) WHERE id=? AND school_id=? AND user_id=?",(stamp,row["id"],sid,uid))
    v63_core.audit_attendance(conn,school_id=sid,subject_type="staff",subject_id=uid,attendance_date=date_str,status="Present",action="check_out",
                              recorded_by=uid,recorder_name=session.get("name"),recorder_role=_actor_role_label())
    log_audit(conn,session.get("role"),session.get("name"),"staff_check_out",f"{date_str} {stamp}",school_id=sid)
    conn.commit(); conn.close(); return jsonify({"ok":True,"date":date_str,"time":stamp,"status":"checked_out"})

# ---------- reports & analytics ----------

@app.route("/reports")
@login_required()
def reports_hub():
    conn = get_db()
    school_id = current_school_id()
    all_classes = conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name", (school_id,)).fetchall()
    classes = [c for c in all_classes if can_access_scope(session.get("user_id"), school_id, "view",
                                                         school_level=c["level"] if "level" in c.keys() else None,
                                                         class_id=c["id"])]
    all_terms = all_terms_for_school(conn)
    students = conn.execute(
        "SELECT s.*, c.name as class_name FROM students s JOIN classes c ON c.id=s.class_id "
        "WHERE c.school_id=? AND s.is_active=1 ORDER BY c.name, s.last_name", (school_id,)
    ).fetchall()
    conn.close()
    return render_template("reports_hub.html", classes=classes, all_terms=all_terms, students=students, student_full_name=student_full_name)


def _send_report(fmt, title, headers, rows, filename_base, subtitle=""):
    if fmt == "xlsx":
        buf = build_xlsx(title, headers, rows)
        return send_file(
            buf, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            as_attachment=True, download_name=f"{filename_base}.xlsx",
        )
    if fmt == "pdf":
        conn = get_db()
        school = get_school(conn, current_school_id())
        logo_path = _stored_path(NS_LOGOS, school["logo_filename"]) if school else None
        conn.close()
        buf = build_generic_table_pdf(
            title.upper(), subtitle, headers, rows,
            school_name=school["name"] if school else None, logo_path=logo_path,
            font_choice=school["pdf_font"] if school else "Helvetica",
        )
        return send_file(buf, mimetype="application/pdf", as_attachment=True, download_name=f"{filename_base}.pdf")
    buf = build_csv(headers, rows)
    return send_file(buf, mimetype="text/csv", as_attachment=True, download_name=f"{filename_base}.csv")


@app.route("/reports/broadsheet")
@login_required("admin", "sub_admin")
def report_broadsheet(fmt=None):
    fmt = request.args.get("format", "csv")
    class_id = request.args.get("class_id", type=int)
    conn = get_db()
    class_row = class_in_school(conn, class_id) if class_id else None
    if not class_row:
        conn.close()
        flash("Please choose a class.", "error")
        return redirect(url_for("reports_hub"))
    if not can_access_scope(session.get("user_id"), current_school_id(), "view",
                            school_level=class_row["level"] if "level" in class_row.keys() else None, class_id=class_id):
        conn.close()
        flash("You do not have permission to view this class report.", "error")
        return redirect(url_for("reports_hub"))
    term = resolve_term(conn, request.args.get("term_id", type=int))
    subjects, rows_data = build_broadsheet_data(conn, class_id, term["id"])
    conn.close()

    headers = ["Admission No. / Register No.", "Student Name"] + [s["name"] for s in subjects] + ["Total", "Average", "Position"]
    rows = []
    for r in rows_data:
        row = [r["student"]["admission_no"], student_full_name(r["student"])]
        for subj in subjects:
            row.append(r["scores"][subj["id"]]["total"])
        row.extend([r["total"], r["average"], r["position"]])
        rows.append(row)
    headers, rows = serial_numbers.with_serial_column(headers, rows)      # S/N first, in the exported order

    fname = f"broadsheet_{class_row['name']}_{term['name']}".replace(" ", "_")
    return _send_report(fmt, "Broadsheet", headers, rows, fname)


@app.route("/reports/subject_performance")
@login_required("admin", "sub_admin")
def report_subject_performance(fmt=None):
    fmt = request.args.get("format", "csv")
    conn = get_db()
    term = resolve_term(conn, request.args.get("term_id", type=int))
    if not term:
        conn.close()
        flash("No term set yet.", "error")
        return redirect(url_for("reports_hub"))

    school_id = current_school_id()
    all_classes = conn.execute("SELECT * FROM classes WHERE school_id=? ORDER BY name", (school_id,)).fetchall()
    classes = [c for c in all_classes if can_access_scope(session.get("user_id"), school_id, "view",
                                                         school_level=c["level"] if "level" in c.keys() else None, class_id=c["id"])]
    headers = ["Class", "Subject", "Students with Scores", "Average", "Highest", "Lowest"]
    rows = []
    for class_row in classes:
        subjects, rows_data = build_broadsheet_data(conn, class_row["id"], term["id"])
        for subj in subjects:
            totals = [
                r["scores"][subj["id"]]["total"] for r in rows_data
                if r["scores"][subj["id"]]["total"] != "-"
            ]
            if totals:
                rows.append([
                    class_row["name"], subj["name"], len(totals),
                    round(sum(totals) / len(totals), 2), max(totals), min(totals),
                ])
            else:
                rows.append([class_row["name"], subj["name"], 0, "-", "-", "-"])
    conn.close()

    fname = f"subject_performance_{term['session_name']}_{term['name']}".replace(" ", "_").replace("/", "-")
    return _send_report(fmt, "Subject Performance", headers, rows, fname)


@app.route("/reports/attendance")
@login_required("admin", "sub_admin")
def report_attendance(fmt=None):
    fmt = request.args.get("format", "csv")
    conn = get_db()
    term = resolve_term(conn, request.args.get("term_id", type=int))
    if not term:
        conn.close()
        flash("No term set yet.", "error")
        return redirect(url_for("reports_hub"))
    class_id = request.args.get("class_id", type=int)

    school_id = current_school_id()
    if class_id:
        class_row = class_in_school(conn, class_id)
        if not class_row or not can_access_scope(session.get("user_id"), school_id, "view",
                                                 school_level=class_row["level"] if "level" in class_row.keys() else None, class_id=class_id):
            conn.close()
            flash("You do not have permission to view attendance for this class.", "error")
            return redirect(url_for("reports_hub"))
    query = (
        "SELECT s.*, c.name as class_name, sti.days_school_opened, sti.days_present, sti.days_absent "
        "FROM students s JOIN classes c ON c.id=s.class_id "
        "LEFT JOIN student_term_info sti ON sti.student_id=s.id AND sti.term_id=? "
        "WHERE c.school_id=? AND s.is_active=1"
    )
    params = [term["id"], school_id]
    if class_id:
        query += " AND c.id=?"
        params.append(class_id)
    query += " ORDER BY c.name, s.last_name"
    students = conn.execute(query, params).fetchall()
    conn.close()

    headers = ["Admission No. / Register No.", "Student Name", "Class", "Days School Opened", "Days Present", "Days Absent", "Attendance %"]
    rows = []
    for s in students:
        opened = s["days_school_opened"] or 0
        present = s["days_present"] or 0
        absent = s["days_absent"] or 0
        pct = round((present / opened) * 100, 1) if opened else "-"
        rows.append([s["admission_no"], student_full_name(s), s["class_name"], opened, present, absent, pct])

    fname = f"attendance_{term['session_name']}_{term['name']}".replace(" ", "_").replace("/", "-")
    return _send_report(fmt, "Attendance", headers, rows, fname)


@app.route("/reports/student_history")
@login_required("admin", "sub_admin")
def report_student_history(fmt=None):
    fmt = request.args.get("format", "csv")
    student_id = request.args.get("student_id", type=int)
    conn = get_db()
    student = student_in_school(conn, student_id) if student_id else None
    if not student:
        conn.close()
        flash("Please choose a student.", "error")
        return redirect(url_for("reports_hub"))
    student_class = conn.execute("SELECT * FROM classes WHERE id=? AND school_id=?", (student["class_id"], current_school_id())).fetchone()
    if not student_class or not can_access_scope(session.get("user_id"), current_school_id(), "view",
                                                 school_level=student_class["level"] if "level" in student_class.keys() else None, class_id=student_class["id"]):
        conn.close()
        flash("You do not have permission to view this student's history.", "error")
        return redirect(url_for("reports_hub"))

    terms = all_terms_for_school(conn)
    headers = ["Session", "Term", "Class / Arm", "Subject", "CA1", "CA2", "Exam", "Total", "Grade"]
    rows = []
    school_id = current_school_id()
    for term in terms:
        enrolled = conn.execute(
            "SELECT 1 FROM enrollments WHERE student_id=? AND session_id=?", (student_id, term["session_id"])
        ).fetchone()
        if not enrolled:
            continue
        class_id = student_class_for_term(conn, student_id, term["id"])
        class_row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone()
        subjects = conn.execute(
            "SELECT s.* FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id WHERE cs.class_id=? ORDER BY s.name",
            (class_id,),
        ).fetchall()
        for subj in subjects:
            score = conn.execute(
                "SELECT * FROM scores WHERE student_id=? AND subject_id=? AND term_id=?",
                (student_id, subj["id"], term["id"]),
            ).fetchone()
            if score:
                total = compute_total(score["ca1"], score["ca2"], score["exam"], score["ca3"])
                grade, _ = grade_for(total, conn, school_id)
                rows.append([term["session_name"], term["name"], class_row["name"], subj["name"],
                             score["ca1"], score["ca2"], score["exam"], total, grade])
    conn.close()

    fname = f"academic_history_{student['admission_no']}".replace("/", "-")
    return _send_report(fmt, "Academic History", headers, rows, fname)




def student_login_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if "student_id" not in session:
            return redirect(url_for("student_login"))
        # A student session must never outlive or cross its account: re-check the
        # student, class, school and tenant on every request.
        conn = get_db()
        try:
            row = conn.execute(
                "SELECT s.id, s.is_active, s.tenant_id AS s_tenant, c.school_id, sc.tenant_id AS school_tenant, "
                "sc.activation_status, sc.is_suspended, sc.is_archived "
                "FROM students s JOIN classes c ON c.id=s.class_id JOIN schools sc ON sc.id=c.school_id "
                "WHERE s.id=?", (session["student_id"],)).fetchone()
        finally:
            conn.close()
        ok = bool(row and row["is_active"] and session.get("school_id") == row["school_id"]
                  and session.get("tenant_id") == row["school_tenant"]
                  and row["activation_status"] == "active" and not row["is_suspended"] and not row["is_archived"])
        if not ok:
            session.clear()
            flash("Your session is no longer valid. Please sign in again.", "error")
            return redirect(url_for("student_login"))
        return f(*args, **kwargs)
    return wrapped


@app.route("/student/login", methods=["GET", "POST"])
@rate_limit(max_attempts=10, window_seconds=300)
def student_login():
    """V81: there is no longer a separate student sign-in PAGE -- GET here goes straight to
    the one unified /login form, which has its own "Student logging in for the first time?"
    section for the class code (the ninth spec's Phase 4: "one unified login form for all
    user roles", no separate page per role). POST still works exactly as before (for any
    old bookmark, saved shortcut, or cached page still pointing here with the original
    identifier/class_code field names), by calling the very same _try_student_login the
    unified form itself now uses -- it's the same account check either way, just one fewer
    page for a person to land on by mistake. GET renders the exact same unified template
    (not a redirect), so a CSRF token is present here too, for the same reason: there's
    genuinely only one login page's worth of HTML in the whole app now."""
    if request.method == "GET":
        return render_template("login.html")
    if request.method == "POST":
        conn = get_db()
        try:
            identifier = (request.form.get("identifier") or request.form.get("username") or "").strip()
            password = request.form.get("password", "")
            class_code_raw = request.form.get("class_code", "")
            hint = request.form.get("school_code", "")
            outcome = _try_student_login(conn, identifier, password, class_code_raw, hint)
        except Exception:
            # Full technical detail goes to the server log; the student sees a clear, safe message.
            app.logger.exception("Student login failed unexpectedly")
            flash("We could not complete your sign-in right now. Please try again shortly or contact your school.", "error")
            return redirect(url_for("login"))
        finally:
            conn.close()
        if outcome is not None:
            return outcome
        flash(GENERIC_STUDENT_LOGIN_ERROR, "error")
        return render_template("login.html")


STUDENT_MAX_FAILS = 8
STUDENT_LOCK_MINUTES = 15
_DUMMY_PASSWORD_HASH = generate_password_hash("dummy-password-for-timing")
GENERIC_STUDENT_LOGIN_ERROR = "Invalid login details. Please check them and try again."


def normalize_class_code(raw):
    return re.sub(r"[^A-Z0-9]", "", str(raw or "").upper())


def find_active_class_code(conn, raw_code):
    """Return the class_login_codes row for a live code, or None. Expired codes are retired on sight."""
    code = normalize_class_code(raw_code)
    if len(code) < 6:
        return None
    row = conn.execute("SELECT * FROM class_login_codes WHERE code=? AND status='active'", (code,)).fetchone()
    if not row:
        return None
    if row["expires_at"] and row["expires_at"] < datetime.datetime.utcnow().isoformat(timespec="seconds"):
        conn.execute("UPDATE class_login_codes SET status='expired', ended_at=CURRENT_TIMESTAMP, end_reason='expired' WHERE id=? AND status='active'", (row["id"],))
        conn.commit()
        return None
    return row


def _try_student_login(conn, identifier, password, class_code_raw, hint):
    """V81: the student half of the unified /login form (previously its own dedicated page,
    /student/login) -- returns a Flask response (and completes the session login) when this
    identifier+password match exactly one student account, or None to let the caller try
    other account types, since a wrong password here doesn't necessarily mean this wasn't a
    staff/parent/platform-admin login attempt. Preserves every security property the old
    dedicated page had, unchanged: constant-time handling for an identifier that matches no
    student at all, per-student lockout after repeated failures, the "multiple schools share
    this number" disambiguation, and the class-login-code requirement on a student's very
    first login. conn is the SAME connection login() already opened for the parent/staff
    checks -- this function reads/writes it but never closes it; the caller does."""
    identifier = (identifier or "").strip()[:60]
    hint = (hint or "").strip().lower()
    if not identifier or not password:
        return None
    now = datetime.datetime.utcnow()
    now_iso = now.isoformat(timespec="seconds")

    def blocked(msg=GENERIC_STUDENT_LOGIN_ERROR):
        flash(msg, "error")
        return render_template("login.html")

    ident = identifier.lower()
    candidates = conn.execute(
        "SELECT st.*, c.school_id AS cls_school, c.id AS cls_id FROM students st JOIN classes c ON c.id=st.class_id "
        "WHERE st.is_active=1 AND (LOWER(st.username)=? OR LOWER(TRIM(st.admission_no))=? "
        "OR LOWER(TRIM(COALESCE(st.register_no,'')))=?)", (ident, ident, ident)).fetchall()
    if not candidates:
        # Not a student account at all -- let the caller try other account types. A dummy-hash
        # check keeps this branch's timing close to a real check, same as the old page did for
        # an unknown identifier, so a login attempt can't be timed to learn whether a given
        # number belongs to a student.
        check_password_hash(_DUMMY_PASSWORD_HASH, password or "x")
        return None
    code_row = find_active_class_code(conn, class_code_raw) if normalize_class_code(class_code_raw) else None
    if normalize_class_code(class_code_raw) and not code_row:
        # A wrong/expired/revoked code must not leak whether the student exists: same generic answer.
        candidates = []
    # The tenant always comes from the matched student's own class/school, never from the browser.
    # A school hint or a class code can only NARROW the candidates; it never grants access.
    schools = {}
    scoped = []
    for st in candidates:
        sc = schools.get(st["cls_school"]) or get_school(conn, st["cls_school"])
        schools[st["cls_school"]] = sc
        if not sc:
            continue
        if hint and hint not in {str(sc["school_code"] or "").lower(), str(sc["tenant_id"] or "").lower(),
                                 str(sc["school_id_public"] or "").lower(), str(sc["id"])}:
            continue
        if code_row and (code_row["class_id"] != st["cls_id"] or code_row["school_id"] != sc["id"]):
            continue
        scoped.append(st)
    matches = []
    locked_seen = False
    for st in scoped:
        locked = bool(st["locked_until"] and st["locked_until"] > now_iso)
        locked_seen = locked_seen or locked
        has_pw = bool(st["password_hash"])
        ok = check_password_hash(st["password_hash"] if has_pw else _DUMMY_PASSWORD_HASH, password)
        if ok and has_pw and not locked:
            matches.append(st)
    if not scoped:
        check_password_hash(_DUMMY_PASSWORD_HASH, password or "x")   # constant-ish timing for unknown identifiers
    if len(matches) > 1:
        # Several schools have a student with this number AND this exact password. Only reachable with a correct
        # password, so it leaks nothing; we refuse rather than guess whose account to open.
        return blocked("Your details match more than one school or class. Sign in with your username instead, or open \"Two schools use my number?\", enter your School ID or Class Code and try again.")
    # Count failures against the accounts this identifier points to (only when the password was wrong),
    # then let the caller try other account types rather than assuming this login attempt was
    # necessarily a student's -- a real student number exists, but it might still be a coincidental
    # match while the person is actually signing in as staff/parent/platform-admin.
    if len(matches) != 1:
        for st in scoped:
            if st in matches:
                continue
            fails = (st["failed_logins"] or 0) + 1
            lock = (now + datetime.timedelta(minutes=STUDENT_LOCK_MINUTES)).isoformat(timespec="seconds") if fails >= STUDENT_MAX_FAILS else st["locked_until"]
            conn.execute("UPDATE students SET failed_logins=?, locked_until=? WHERE id=?", (0 if fails >= STUDENT_MAX_FAILS else fails, lock, st["id"]))
        if scoped:
            conn.commit()
        try:
            security_event(conn, "STUDENT_LOGIN_FAILED", "failed", f"identifier_len={len(identifier)} candidates={len(scoped)} locked={locked_seen}", "student")
            conn.commit()
        except Exception:
            pass
        return None
    student = matches[0]
    school = schools[student["cls_school"]]
    # ---- first login needs the class code of the student's OWN class ----
    first_time = not student["first_login_completed_at"]
    # The class code only links/enrols a student who has no password yet; a student with valid credentials signs in without it.
    if first_time and code_row and code_row["class_id"] != student["cls_id"]:
        return blocked()
    # ---- school state (only reported after the credentials proved who this is) ----
    if school["activation_status"] != "active":
        return blocked("This school hasn't been activated yet.")
    if school["is_archived"]:
        return blocked("This school's account has been archived. Contact the platform administrator.")
    if school["is_suspended"]:
        return blocked("This school's account has been suspended. Contact the platform administrator.")
    if not subscription_login_allowed(school):
        return blocked("This school's subscription or trial has expired. Contact the platform administrator.")
    if g.portal_school and school["id"] != g.portal_school["id"]:
        return blocked(GENERIC_STUDENT_LOGIN_ERROR)
    if not school["tenant_id"]:
        app.logger.error("School %s has no tenant_id; student login blocked", school["id"])
        return blocked("This school's account setup is incomplete. Please contact the platform administrator.")
    conn.execute("UPDATE students SET failed_logins=0, locked_until=NULL, last_login_at=?, "
                 "first_login_completed_at=COALESCE(first_login_completed_at, ?) WHERE id=?", (now_iso, now_iso, student["id"]))
    if first_time and code_row and code_row["class_id"] == student["cls_id"]:
        conn.execute("UPDATE class_login_codes SET use_count=use_count+1 WHERE id=?", (code_row["id"],))
    conn.commit()
    session.clear()
    session["student_id"] = student["id"]
    session["role"] = "student"
    session["school_id"] = school["id"]
    session["tenant_id"] = school["tenant_id"]
    session["school_code"] = school["school_code"]
    session["login_time"] = now_iso
    return redirect(url_for("student_dashboard"))


def _try_platform_login(conn, identifier, password):
    """V81: the Platform/Super Admin half of the unified /login form (previously its own
    page, /platform/login). Platform admins have no school/tenant context at all -- none of
    the school-state checks the other account types go through apply here. This portal was
    deliberately never linked from the public login screen, and stays that way: this check
    just runs silently against whatever was typed, with no visible UI difference."""
    admin = conn.execute("SELECT * FROM platform_admins WHERE username=?", (identifier,)).fetchone()
    if not admin or not admin["password_hash"] or not check_password_hash(admin["password_hash"], password):
        return None
    session.clear()
    session["platform_admin_id"] = admin["id"]
    session["platform_admin_name"] = admin["name"]
    log_audit(conn, "platform_admin", admin["name"], "login")
    conn.commit()
    return redirect(url_for("platform_dashboard"))


@app.route("/student/logout")
def student_logout():
    session.clear()
    return redirect(url_for("student_login"))


@app.route("/student/dashboard")
@student_login_required
def student_dashboard():
    conn = get_db()
    student = conn.execute("SELECT * FROM students WHERE id=?", (session["student_id"],)).fetchone()
    if not student:
        session.clear()
        conn.close()
        return redirect(url_for("student_login"))
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (student["class_id"],)).fetchone()
    published_terms = conn.execute(
        "SELECT terms.*, sessions.name as session_name FROM terms "
        "JOIN sessions ON sessions.id = terms.session_id "
        "JOIN enrollments e ON e.session_id = sessions.id "
        "WHERE e.student_id=? AND terms.is_published=1 "
        "AND EXISTS (SELECT 1 FROM result_publication rp WHERE rp.term_id=terms.id AND rp.status='published' AND rp.class_id=e.class_id) "
        "ORDER BY sessions.id DESC, terms.id DESC",
        (student["id"],),
    ).fetchall()
    school_id = current_school_id()
    performance = student_academic_performance(conn, school_id, student["id"], published_terms)
    attendance = student_attendance_stats(conn, student["id"])
    attendance_trend = student_attendance_trend(conn, student["id"])
    activities = student_recent_activities(conn, school_id, student)
    # V112 (v106 dashboard): latest published term's class position / size, from the same builder the result sheet uses
    sd = {"term": published_terms[0] if published_terms else None, "position": None, "class_size": None, "avg": None}
    if published_terms:
        try:
            _rd = build_result_data(conn, student["id"], published_terms[0]["id"])
            sd["position"] = _rd.get("position_text"); sd["class_size"] = _rd.get("class_size")
        except Exception:
            pass
    if performance.get("trend"):
        sd["avg"] = performance["trend"][-1]["average"]
    conn.close()
    return render_template(
        "student_dashboard.html", sd=sd, student=student, class_row=class_row,
        published_terms=published_terms, student_full_name=student_full_name,
        performance=performance, attendance=attendance, attendance_trend=attendance_trend,
        activities=activities,
    )


@app.route("/student/notifications")
@student_login_required
def student_notifications():
    conn = get_db()
    _prev = conn.execute("SELECT last_notification_seen_id FROM students WHERE id=?", (session["student_id"],)).fetchone()
    seen_before = (_prev["last_notification_seen_id"] if _prev else 0) or 0
    notifications = get_visible_notifications(conn, "student", session.get("school_id"))
    if notifications:
        conn.execute(
            "UPDATE students SET last_notification_seen_id=? WHERE id=?",
            (notifications[0]["id"], session["student_id"]),
        )
        conn.commit()
    conn.close()
    return render_template("notifications_inbox.html", notifications=notifications, seen_before=seen_before)


@app.route("/student/materials")
@student_login_required
def student_materials():
    conn = get_db()
    student_id = session["student_id"]
    student = conn.execute("SELECT * FROM students WHERE id=?", (student_id,)).fetchone()
    if not student:
        session.clear()
        conn.close()
        return redirect(url_for("student_login"))

    # A student may only browse sessions they were actually enrolled in —
    # never an arbitrary session_id typed into the URL.
    enrolled_sessions = conn.execute(
        "SELECT sessions.* FROM sessions JOIN enrollments e ON e.session_id=sessions.id "
        "WHERE e.student_id=? ORDER BY sessions.id DESC", (student_id,)
    ).fetchall()
    active_session = conn.execute(
        "SELECT * FROM sessions WHERE school_id=? AND is_active=1", (session.get("school_id"),)
    ).fetchone()
    requested_session_id = request.args.get("session_id", type=int)
    valid_ids = [s["id"] for s in enrolled_sessions]
    if requested_session_id in valid_ids:
        session_id = requested_session_id
    elif active_session and active_session["id"] in valid_ids:
        session_id = active_session["id"]
    elif valid_ids:
        session_id = valid_ids[0]
    else:
        session_id = None

    class_id = student["class_id"]
    if session_id:
        enrollment = conn.execute(
            "SELECT class_id FROM enrollments WHERE student_id=? AND session_id=?", (student_id, session_id)
        ).fetchone()
        if enrollment:
            class_id = enrollment["class_id"]

    subjects = []
    items = []
    if session_id and class_id:
        subjects = conn.execute(
            "SELECT s.* FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id "
            "WHERE cs.class_id=? ORDER BY s.name", (class_id,)
        ).fetchall()
        items = conn.execute(
            "SELECT m.*, sub.name as subject_name FROM materials m "
            "JOIN subjects sub ON sub.id=m.subject_id "
            "WHERE m.class_id=? AND m.session_id=? ORDER BY sub.name, m.uploaded_at DESC",
            (class_id, session_id),
        ).fetchall()
    class_row = conn.execute("SELECT * FROM classes WHERE id=?", (class_id,)).fetchone() if class_id else None
    conn.close()
    return render_template(
        "student_materials.html", enrolled_sessions=enrolled_sessions, session_id=session_id,
        class_row=class_row, subjects=subjects, items=items,
    )


@app.route("/student/materials/<int:material_id>/download")
@student_login_required
def student_download_material(material_id):
    conn = get_db()
    student = conn.execute("SELECT * FROM students WHERE id=?", (session["student_id"],)).fetchone()
    if not student:
        conn.close()
        return redirect(url_for("student_login"))
    m = conn.execute("SELECT * FROM materials WHERE id=? AND school_id=?", (material_id, session.get("school_id"))).fetchone()
    # A student's class for that material's OWN session is the access
    # boundary — not just their current class — so materials from before a
    # promotion stay reachable, but a material from any other class
    # (including another category/arm at the same level) never is.
    my_class_for_that_session = student_class_for_session(conn, student["id"], m["session_id"]) if m else None
    conn.close()
    if not m or my_class_for_that_session != m["class_id"]:
        flash("That material isn't available to you.", "error")
        return redirect(url_for("student_materials"))
    if m["external_url"]:
        return redirect(m["external_url"])
    return fs_http.serve(STORAGE, NS_MATERIALS, f"{session['school_id']}/{m['filename']}",
                         as_attachment=True, download_name=m["original_filename"] or m["filename"])


@app.route("/student/result/<int:term_id>")
@student_login_required
def student_result(term_id):
    conn = get_db()
    student_id = session["student_id"]
    term = conn.execute(
        "SELECT terms.*, sessions.name as session_name FROM terms "
        "JOIN sessions ON sessions.id=terms.session_id WHERE terms.id=?", (term_id,)
    ).fetchone()
    if not term:
        conn.close()
        flash("That term's result isn't published yet.", "error")
        return redirect(url_for("student_dashboard"))
    enrolled = conn.execute(
        "SELECT 1 FROM enrollments WHERE student_id=? AND session_id=?", (student_id, term["session_id"])
    ).fetchone()
    if not enrolled:
        conn.close()
        flash("You weren't enrolled in that term.", "error")
        return redirect(url_for("student_dashboard"))
    cls_for_term = student_class_for_term(conn, student_id, term_id)
    if not result_class_published(conn, session["school_id"], cls_for_term, term_id):
        conn.close()
        flash("That term's result isn't published yet.", "error")
        return redirect(url_for("student_dashboard"))
    data = build_result_data(conn, student_id, term_id)
    all_traits = conn.execute(
        "SELECT * FROM skill_traits WHERE school_id=? ORDER BY category, name", (session["school_id"],)
    ).fetchall()
    conn.close()
    return render_template(
        "student_result.html", term=term, student_full_name=student_full_name, all_traits=all_traits, **data
    )


@app.route("/student/result/<int:term_id>/pdf")
@student_login_required
def student_result_pdf(term_id):
    conn = get_db()
    student_id = session["student_id"]
    term = conn.execute(
        "SELECT terms.*, sessions.name as session_name FROM terms "
        "JOIN sessions ON sessions.id=terms.session_id WHERE terms.id=?", (term_id,)
    ).fetchone()
    if not term:
        conn.close()
        flash("That term's result isn't published yet.", "error")
        return redirect(url_for("student_dashboard"))
    enrolled = conn.execute(
        "SELECT 1 FROM enrollments WHERE student_id=? AND session_id=?", (student_id, term["session_id"])
    ).fetchone()
    if not enrolled:
        conn.close()
        flash("You weren't enrolled in that term.", "error")
        return redirect(url_for("student_dashboard"))
    cls_for_term = student_class_for_term(conn, student_id, term_id)
    if not result_class_published(conn, session["school_id"], cls_for_term, term_id):
        conn.close()
        flash("That term's result isn't published yet.", "error")
        return redirect(url_for("student_dashboard"))
    data = build_result_data(conn, student_id, term_id)
    school = get_school(conn, session["school_id"])
    logo_path = _stored_path(NS_LOGOS, school["logo_filename"]) if school else None
    conn.close()
    buf = build_result_pdf(data, term, school_name=school["name"] if school else None,
                            logo_path=logo_path, student_full_name=student_full_name,
                            font_choice=school["pdf_font"] if school else "Helvetica")
    fname = f"result_{data['student']['admission_no']}_{term['name']}.pdf".replace(" ", "_").replace("/", "-")
    return pdf_response(buf, fname)


# ------------------------------------------------------------------ V85: student-facing cumulative results
@app.route("/student/cumulative")
@student_login_required
def student_cumulative_result():
    conn = get_db()
    try:
        student_id = session["student_id"]
        denied = require_cumulative_enabled(conn)
        if denied:
            return denied
        session_row = resolve_session(conn, request.args.get("session_id", type=int))
        if not session_row:
            flash("No academic session set up yet.", "error")
            return redirect(url_for("student_dashboard"))
        selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
        if not _cumulative_term_gate(conn, student_id, session_row, selected_term):
            flash("That cumulative result isn't published yet.", "error")
            return redirect(url_for("student_dashboard"))
        session_terms = terms_for_session(conn, session_row["id"])
        data = build_cumulative_result_data(conn, student_id, session_row["id"], selected_term["id"])
        rs = result_sheet_settings(conn, current_school_id())
        all_sessions = conn.execute(
            "SELECT * FROM sessions WHERE school_id=? ORDER BY id DESC", (session["school_id"],)
        ).fetchall()
        return render_template(
            "student_cumulative_result.html", academic_session=session_row, all_sessions=all_sessions,
            student_full_name=student_full_name, selected_term=selected_term, session_terms=session_terms, rs=rs,
            **data
        )
    finally:
        conn.close()


@app.route("/student/cumulative/print")
@student_login_required
def student_cumulative_result_print():
    conn = get_db()
    try:
        student_id = session["student_id"]
        denied = require_cumulative_enabled(conn)
        if denied:
            return denied
        session_row = resolve_session(conn, request.args.get("session_id", type=int))
        if not session_row:
            flash("No academic session set up yet.", "error")
            return redirect(url_for("student_dashboard"))
        selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
        if not _cumulative_term_gate(conn, student_id, session_row, selected_term):
            flash("That cumulative result isn't published yet.", "error")
            return redirect(url_for("student_dashboard"))
        data = build_cumulative_result_data(conn, student_id, session_row["id"], selected_term["id"])
        rs = result_sheet_settings(conn, current_school_id())
        return render_template(
            "cumulative_result_print.html", academic_session=session_row, selected_term=selected_term, rs=rs,
            student_full_name=student_full_name,
            pdf_url=url_for("student_cumulative_result_pdf", session_id=session_row["id"], term_id=selected_term["id"]),
            back_url=url_for("student_cumulative_result", session_id=session_row["id"], term_id=selected_term["id"]),
            autoprint=request.args.get("auto") == "1", **data
        )
    finally:
        conn.close()


@app.route("/student/cumulative/pdf")
@student_login_required
def student_cumulative_result_pdf():
    conn = get_db()
    try:
        student_id = session["student_id"]
        denied = require_cumulative_enabled(conn)
        if denied:
            return denied
        session_row = resolve_session(conn, request.args.get("session_id", type=int))
        if not session_row:
            flash("No academic session set up yet.", "error")
            return redirect(url_for("student_dashboard"))
        selected_term = resolve_term_in_session(conn, session_row["id"], request.args.get("term_id", type=int))
        if not _cumulative_term_gate(conn, student_id, session_row, selected_term):
            flash("That cumulative result isn't published yet.", "error")
            return redirect(url_for("student_dashboard"))
        data = build_cumulative_result_data(conn, student_id, session_row["id"], selected_term["id"])
        rs = result_sheet_settings(conn, current_school_id())
        buf = build_cumulative_result_pdf_html(data, session_row, selected_term, rs)
        fname = f"annual_result_{data['student']['admission_no']}_{session_row['name']}.pdf".replace(" ", "_").replace("/", "-")
        return pdf_response(buf, fname)
    finally:
        conn.close()


# ---------- platform (super admin) tier ----------
#
# A Super Admin oversees the whole platform, not any one school. Their login
# is completely separate from school staff/students (platform_admins table),
# and their access to school data is deliberately limited to metadata and
# moderation (counts, status, suspend/activate/delete) rather than browsing
# actual student names/scores — that stays isolated to each school's own
# staff, per the "strict data isolation between schools" requirement.

def platform_admin_required(f):
    @wraps(f)
    def wrapped(*args, **kwargs):
        if "platform_admin_id" not in session:
            return redirect(url_for("platform_login"))
        return f(*args, **kwargs)
    return wrapped


@app.route("/platform/login", methods=["GET", "POST"])
@rate_limit(max_attempts=10, window_seconds=300)
def platform_login():
    """V81: there is no longer a separate platform-admin sign-in PAGE -- GET here goes to the
    one unified /login form (see student_login()'s docstring for the same reasoning), which
    quietly accepts a platform admin's username/password too. Deliberately still not linked
    from anywhere public -- the old platform_login.html page itself said "This portal is not
    listed on the public school login screen," and that stays true. POST still works exactly
    as before, for any old bookmark, by calling the very same _try_platform_login the unified
    form itself now uses. GET renders the same unified template directly (not a redirect), so
    a CSRF token is present here too."""
    if request.method == "GET":
        return render_template("login.html")
    username = request.form.get("username", "").strip()
    password = request.form.get("password", "")
    conn = get_db()
    try:
        outcome = _try_platform_login(conn, username, password)
    finally:
        conn.close()
    if outcome is not None:
        return outcome
    flash("Invalid username or password.", "error")
    return render_template("login.html")


@app.route("/platform/logout")
def platform_logout():
    session.clear()
    return redirect(url_for("platform_login"))


@app.route("/platform/dashboard")
@platform_admin_required
def platform_dashboard():
    conn = get_db()
    stats = {
        "schools_total": conn.execute("SELECT COUNT(*) c FROM schools").fetchone()["c"],
        "schools_active": conn.execute("SELECT COUNT(*) c FROM schools WHERE is_suspended=0").fetchone()["c"],
        "schools_suspended": conn.execute("SELECT COUNT(*) c FROM schools WHERE is_suspended=1").fetchone()["c"],
        "students": conn.execute("SELECT COUNT(*) c FROM students WHERE is_active=1").fetchone()["c"],
        "teachers": conn.execute("SELECT COUNT(*) c FROM users WHERE role='teacher'").fetchone()["c"],
        "admins": conn.execute("SELECT COUNT(*) c FROM users WHERE role IN ('admin','sub_admin')").fetchone()["c"],
        "classes": conn.execute("SELECT COUNT(*) c FROM classes").fetchone()["c"],
        "published_terms": conn.execute("SELECT COUNT(*) c FROM terms WHERE is_published=1").fetchone()["c"],
        "schools_trial": conn.execute("SELECT COUNT(*) c FROM schools WHERE subscription_status='trial'").fetchone()["c"],
        "parents": conn.execute("SELECT COUNT(*) c FROM parent_accounts").fetchone()["c"],
        # a "result generated" = one student's scores for one term; "published" = classes whose results are officially published
        "results_generated": conn.execute("SELECT COUNT(*) c FROM (SELECT DISTINCT student_id, term_id FROM scores)").fetchone()["c"],
        "results_published": conn.execute("SELECT COUNT(*) c FROM result_publication WHERE status='published'").fetchone()["c"],
        "pending_tasks": (conn.execute("SELECT COUNT(*) c FROM result_publication WHERE status IN ('submitted','under_review','approved')").fetchone()["c"]
                          + conn.execute("SELECT COUNT(*) c FROM schools WHERE COALESCE(readiness_status,'pending')<>'ready'").fetchone()["c"]),
        "notifications": conn.execute("SELECT COUNT(*) c FROM platform_notifications").fetchone()["c"],
    }
    stats["staff"] = {"total": 0, "male": 0, "female": 0}
    for r in conn.execute("SELECT gender FROM users WHERE COALESCE(is_active,1)=1 AND COALESCE(is_deleted,0)=0 AND COALESCE(account_status,'active') IN ('active','') AND role IN ('admin','sub_admin','teacher')").fetchall():
        stats["staff"]["total"] += 1
        g = (r["gender"] or "").strip().lower()
        if g in ("m", "male"): stats["staff"]["male"] += 1
        elif g in ("f", "female"): stats["staff"]["female"] += 1
    recent_audit = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 10").fetchall()
    _platform_specs = role_charts.platform_specs(conn)
    conn.close()
    return render_template("platform_dashboard.html", stats=stats, recent_audit=recent_audit, role_charts=_platform_specs)


@app.route("/platform/control-center")
@platform_admin_required
def platform_control_center():
    """Platform-wide non-sensitive health/readiness view for all schools."""
    conn = get_db()
    schools = conn.execute("SELECT * FROM schools ORDER BY name").fetchall()
    rows = []
    totals = {"ready": 0, "pending": 0, "suspended": 0, "archived": 0, "attention": 0}
    for school in schools:
        try:
            checks, ready = school_readiness_checks(conn, school["id"])
        except Exception:
            app.logger.exception("Readiness check failed for school %s", school["id"])
            checks, ready = [], False
        identity = [
            bool((school["school_code"] or "").strip()),
            bool((school["tenant_id"] or "").strip()),
            (conn.execute("SELECT COUNT(*) n FROM schools WHERE school_code=?", (school["school_code"],)).fetchone()["n"] == 1 if school["school_code"] else False),
            (conn.execute("SELECT COUNT(*) n FROM schools WHERE tenant_id=?", (school["tenant_id"],)).fetchone()["n"] == 1 if school["tenant_id"] else False),
        ]
        admin_mismatch = conn.execute(
            "SELECT COUNT(*) n FROM users WHERE school_id=? AND role='admin' AND (tenant_id IS NULL OR tenant_id<>?)",
            (school["id"], school["tenant_id"]),
        ).fetchone()["n"]
        role_mismatch = 0
        if table_exists(conn, "role_assignments"):
            role_mismatch = conn.execute(
                "SELECT COUNT(*) n FROM role_assignments WHERE school_id=? AND (tenant_id IS NULL OR tenant_id<>?)",
                (school["id"], school["tenant_id"]),
            ).fetchone()["n"]
        identity_ok = all(identity) and admin_mismatch == 0 and role_mismatch == 0
        failed_readiness = sum(1 for _, ok in checks if not ok)
        status = school["readiness_status"] or ("ready" if ready else "pending")
        archived = bool(school["is_archived"])
        suspended = bool(school["is_suspended"])
        attention = (not identity_ok) or failed_readiness > 0 or archived or suspended or school["activation_status"] != "active"
        if status == "ready": totals["ready"] += 1
        else: totals["pending"] += 1
        if suspended: totals["suspended"] += 1
        if archived: totals["archived"] += 1
        if attention: totals["attention"] += 1
        total_checks = len(checks) or 1
        passed = total_checks - failed_readiness
        rows.append({
            "school": school,
            "ready": ready,
            "status": status,
            "identity_ok": identity_ok,
            "failed_readiness": failed_readiness,
            "readiness_percent": round(passed * 100 / total_checks),
            "attention": attention,
            "admin_mismatch": admin_mismatch,
            "role_mismatch": role_mismatch,
        })
    conn.close()
    # Subscription breakdown uses the same rules as the Subscriptions page (expiry dates beat stale status text).
    sub_totals = {"total": len(rows), "Active": 0, "Trial": 0, "Expired": 0, "Suspended": 0}
    for r in rows:
        try:
            r["sub_status"] = app.jinja_env.globals["subscription_label"](r["school"])
        except Exception:
            app.logger.exception("Could not work out subscription status for school %s", r["school"]["id"])
            r["sub_status"] = "Unknown"
        if r["sub_status"] in sub_totals:
            sub_totals[r["sub_status"]] += 1
    sub_totals["active_schools"] = sum(1 for r in rows if (r["school"]["activation_status"] == "active") and not r["school"]["is_suspended"] and not r["school"]["is_archived"])
    return render_template("platform_control_center.html", rows=rows, totals=totals, sub_totals=sub_totals)


@app.route("/platform/plans", methods=["GET", "POST"])
@platform_admin_required
def platform_plans():
    conn = get_db()
    if request.method == "POST":
        code = (request.form.get("code") or "").strip().lower()
        try:
            row = conn.execute("SELECT id FROM subscription_plans WHERE code=?", (code,)).fetchone()
            if not row: raise ValueError("Plan not found")
            price = max(0, float(request.form.get("price_ngn", "0")))
            billing_days = max(1, min(3650, int(request.form.get("billing_days", "365"))))
            max_students = max(1, int(request.form.get("max_students", "1")))
            max_teachers = max(1, int(request.form.get("max_teachers", "1")))
            max_storage = max(1, int(request.form.get("max_storage_mb", "100")))
            name = (request.form.get("name") or code.title()).strip()[:80]
            features = {k: True for k in request.form.getlist("feature")}
            conn.execute("UPDATE subscription_plans SET name=?,price_ngn=?,billing_days=?,max_students=?,max_teachers=?,max_storage_mb=?,features_json=?,updated_at=CURRENT_TIMESTAMP WHERE code=?", (name,price,billing_days,max_students,max_teachers,max_storage,json.dumps(features),code))
            conn.commit(); flash(f"Updated {name} plan.", "success")
        except (ValueError, TypeError) as e:
            conn.rollback(); flash(f"Plan update failed: {e}", "error")
        finally:
            conn.close()
        return redirect(url_for("platform_plans"))
    plans = conn.execute("SELECT * FROM subscription_plans ORDER BY CASE code WHEN 'trial' THEN 1 WHEN 'basic' THEN 2 WHEN 'standard' THEN 3 WHEN 'premium' THEN 4 ELSE 5 END, name").fetchall()
    conn.close()
    return render_template("platform_plans.html", plans=plans)



def _gateway_secret(provider):
    provider = (provider or "").lower()
    if provider == "paystack":
        return os.environ.get("PAYSTACK_WEBHOOK_SECRET", "")
    if provider == "flutterwave":
        return os.environ.get("FLUTTERWAVE_WEBHOOK_SECRET", "")
    return ""

def _verify_gateway_signature(provider, raw_body):
    """Verify provider webhook authenticity without exposing secrets.

    Paystack signs the raw request body with HMAC-SHA512. Flutterwave uses
    the configured secret hash in the verif-hash header.
    """
    secret = _gateway_secret(provider)
    if not secret:
        return False, "gateway webhook secret is not configured"
    if provider == "paystack":
        supplied = request.headers.get("x-paystack-signature", "")
        expected = hmac.new(secret.encode(), raw_body, hashlib.sha512).hexdigest()
        return bool(supplied) and hmac.compare_digest(supplied, expected), "invalid Paystack signature"
    supplied = request.headers.get("verif-hash", "")
    return bool(supplied) and hmac.compare_digest(supplied, secret), "invalid Flutterwave verification hash"

def _gateway_payload(provider):
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ValueError("Invalid JSON webhook payload")
    if provider == "paystack":
        event_type = str(payload.get("event") or "")[:100]
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        provider_event_id = str(data.get("id") or data.get("reference") or payload.get("id") or data.get("reference") or "")[:150]
        reference = str(data.get("reference") or "")[:100]
        status = str(data.get("status") or "")[:50].lower()
        amount_kobo = data.get("amount")
        amount_ngn = float(amount_kobo or 0) / 100.0
        currency = str(data.get("currency") or "NGN")[:10].upper()
        return event_type, provider_event_id, reference, status, amount_ngn, currency, data
    event_type = str(payload.get("event") or payload.get("event.type") or "")[:100]
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    provider_event_id = str(data.get("id") or data.get("tx_ref") or data.get("transaction_id") or payload.get("id") or "")[:150]
    reference = str(data.get("tx_ref") or data.get("flw_ref") or data.get("reference") or "")[:100]
    status = str(data.get("status") or payload.get("status") or "")[:50].lower()
    amount_ngn = float(data.get("amount") or 0)
    currency = str(data.get("currency") or "NGN")[:10].upper()
    return event_type, provider_event_id, reference, status, amount_ngn, currency, data



def _financial_audit(conn, event_type, actor_type, actor_name=None, school_id=None, payment_id=None, invoice_id=None, reference=None, details=None):
    """Append-only financial audit event. Never edits or deletes prior events."""
    conn.execute(
        """INSERT INTO billing_financial_audit
        (event_type,actor_type,actor_name,school_id,payment_id,invoice_id,reference,details)
        VALUES (?,?,?,?,?,?,?,?)""",
        (event_type, actor_type, actor_name, school_id, payment_id, invoice_id, reference, details),
    )

def _issue_billing_receipt(conn, payment):
    existing = conn.execute("SELECT * FROM billing_receipts WHERE payment_id=?", (payment["id"],)).fetchone()
    if existing:
        return existing
    number = "RCT-" + datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3).upper()
    conn.execute("""INSERT INTO billing_receipts
        (school_id,invoice_id,payment_id,receipt_number,amount_ngn,currency,provider,payment_reference)
        VALUES (?,?,?,?,?,?,?,?)""",
        (payment["school_id"], payment["invoice_id"], payment["id"], number, payment["amount_ngn"], payment["currency"], payment["provider"], payment["payment_reference"]))
    return conn.execute("SELECT * FROM billing_receipts WHERE payment_id=?", (payment["id"],)).fetchone()

def _confirm_billing_payment(conn, payment_id, confirmed_by, provider_event=None):
    payment = conn.execute("SELECT * FROM billing_payments WHERE id=?", (payment_id,)).fetchone()
    if not payment:
        raise ValueError("Payment not found")
    if payment["status"] == "confirmed":
        return payment, conn.execute("SELECT * FROM billing_receipts WHERE payment_id=?", (payment_id,)).fetchone(), False
    invoice = conn.execute("SELECT * FROM billing_invoices WHERE id=?", (payment["invoice_id"],)).fetchone() if payment["invoice_id"] else None
    if not invoice:
        raise ValueError("Linked invoice not found")
    plan = conn.execute("SELECT * FROM subscription_plans WHERE code=? AND is_active=1", (invoice["plan_code"],)).fetchone()
    if not plan:
        raise ValueError("The invoice plan is no longer active")
    if payment["currency"].upper() != "NGN":
        raise ValueError("Only NGN billing is supported")
    if abs(float(payment["amount_ngn"]) - float(invoice["amount_ngn"])) > 0.01:
        raise ValueError("Payment amount does not match the invoice")
    now = datetime.datetime.utcnow()
    end = now + datetime.timedelta(days=int(invoice["billing_days"] or plan["billing_days"]))
    confirmed_by = (confirmed_by or "gateway")[:100]
    conn.execute("UPDATE billing_payments SET status='confirmed',confirmed_at=?,confirmed_by=? WHERE id=?", (_iso_utc(now), confirmed_by, payment_id))
    conn.execute("UPDATE billing_invoices SET status='paid',paid_at=?,payment_reference=? WHERE id=?", (_iso_utc(now), payment["payment_reference"], invoice["id"]))
    conn.execute("UPDATE schools SET subscription_plan=?,subscription_status='active',subscription_started_at=?,subscription_ends_at=?,grace_ends_at=NULL,subscription_reference=? WHERE id=?", (invoice["plan_code"], _iso_utc(now), _iso_utc(end), payment["payment_reference"], payment["school_id"]))
    payment = conn.execute("SELECT * FROM billing_payments WHERE id=?", (payment_id,)).fetchone()
    receipt = _issue_billing_receipt(conn, payment)
    _financial_audit(conn, "payment_confirmed", "platform_or_gateway", confirmed_by, payment["school_id"], payment_id, invoice["id"], payment["payment_reference"], f"Receipt {receipt['receipt_number']}; provider={payment['provider']}")
    return payment, receipt, True


def _process_gateway_webhook(provider):
    raw = request.get_data(cache=True)
    ok, reason = _verify_gateway_signature(provider, raw)
    if not ok:
        return jsonify({"ok": False, "error": reason}), 401
    try:
        event_type, event_id, reference, status, amount, currency, data = _gateway_payload(provider)
    except (TypeError, ValueError) as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    if not event_id or not reference:
        return jsonify({"ok": False, "error": "Webhook is missing a provider event ID or payment reference"}), 400
    payload_hash = hashlib.sha256(raw).hexdigest()
    conn = get_db()
    try:
        existing = conn.execute("SELECT * FROM billing_webhook_events WHERE provider=? AND provider_event_id=?", (provider, event_id)).fetchone()
        if existing:
            conn.close()
            return jsonify({"ok": True, "duplicate": True, "status": existing["status"]}), 200
        conn.execute("INSERT INTO billing_webhook_events(provider,provider_event_id,event_type,payment_reference,payload_hash,status) VALUES (?,?,?,?,?,'received')", (provider,event_id,event_type,reference,payload_hash))
        if status not in {"success", "successful", "completed"} or (provider == "paystack" and event_type != "charge.success"):
            conn.execute("UPDATE billing_webhook_events SET status='ignored',processed_at=CURRENT_TIMESTAMP WHERE provider=? AND provider_event_id=?", (provider,event_id))
            conn.commit(); conn.close()
            return jsonify({"ok": True, "processed": False, "reason": "non-success event"}), 200
        invoice = conn.execute("SELECT * FROM billing_invoices WHERE payment_reference=? OR invoice_number=?", (reference, reference)).fetchone()
        # Paystack references normally belong to the payment record; our hosted checkout reference
        # can be the invoice number. Accept either, but never activate without a matching invoice.
        if not invoice:
            invoice = conn.execute("SELECT * FROM billing_invoices WHERE invoice_number=?", (reference,)).fetchone()
        if not invoice:
            raise ValueError("No matching invoice for payment reference")
        if currency.upper() != "NGN" or abs(float(amount) - float(invoice["amount_ngn"])) > 0.01:
            raise ValueError("Webhook amount or currency does not match the invoice")
        payment = conn.execute("SELECT * FROM billing_payments WHERE payment_reference=?", (reference,)).fetchone()
        if not payment:
            conn.execute("INSERT INTO billing_payments(school_id,invoice_id,provider,payment_reference,amount_ngn,currency,status,paid_at,raw_metadata) VALUES (?,?,?,?,?,?, 'pending', ?, ?)", (invoice["school_id"],invoice["id"],provider,reference,amount,currency,_iso_utc(datetime.datetime.utcnow()),json.dumps(data, separators=(",",":"))))
            payment = conn.execute("SELECT * FROM billing_payments WHERE payment_reference=?", (reference,)).fetchone()
        elif payment["invoice_id"] != invoice["id"] or payment["school_id"] != invoice["school_id"]:
            raise ValueError("Payment is linked to a different school or invoice")
        conn.execute("UPDATE billing_payments SET raw_metadata=?,paid_at=? WHERE id=?", (json.dumps(data, separators=(",",":")), _iso_utc(datetime.datetime.utcnow()), payment["id"]))
        payment, receipt, changed = _confirm_billing_payment(conn, payment["id"], f"{provider}_webhook", provider_event=event_id)
        conn.execute("UPDATE billing_webhook_events SET status='processed',processed_at=CURRENT_TIMESTAMP WHERE provider=? AND provider_event_id=?", (provider,event_id))
        log_audit(conn, "gateway", provider, "payment_webhook_confirmed", details=f"Confirmed {reference}; receipt {receipt['receipt_number']}", school_id=invoice["school_id"])
        conn.commit(); conn.close()
        return jsonify({"ok": True, "processed": True, "receipt_number": receipt["receipt_number"], "changed": changed}), 200
    except Exception as exc:
        conn.execute("UPDATE billing_webhook_events SET status='failed',error_message=?,processed_at=CURRENT_TIMESTAMP WHERE provider=? AND provider_event_id=?", (str(exc)[:500],provider,event_id))
        conn.commit(); conn.close()
        return jsonify({"ok": False, "error": "Webhook received but could not be applied"}), 200


@app.route("/webhooks/paystack", methods=["POST"])
def paystack_webhook():
    return _process_gateway_webhook("paystack")


@app.route("/webhooks/flutterwave", methods=["POST"])
def flutterwave_webhook():
    return _process_gateway_webhook("flutterwave")



def _billing_notification_insert(conn, school_id, event_key, notification_type, title, message):
    """Insert an automated in-app billing notification once per unique event key."""
    try:
        cur = conn.execute(
            "INSERT INTO billing_notification_events(school_id,event_key,notification_type) VALUES (?,?,?)",
            (school_id, event_key, notification_type),
        )
    except sqlite3.IntegrityError:
        return False
    conn.execute(
        "INSERT INTO notifications(sender_label,school_id,target_role,title,message) VALUES (?,?,?,?,?)",
        ("Billing System", school_id, "admin", title[:150], message),
    )
    return True


def _run_billing_notifications(conn, now=None):
    """Generate tenant-scoped in-app billing reminders.

    This function is idempotent: each school/event combination is recorded once.
    It never changes subscription state and never deletes billing or school data.
    """
    now = now or datetime.datetime.utcnow()
    schools = conn.execute("SELECT * FROM schools ORDER BY id").fetchall()
    sent = []
    for school in schools:
        school_id = school["id"]
        state = subscription_state(school, now)
        status = state.get("status")
        days = state.get("days_left")
        if status in ("trial", "active") and days is not None:
            try:
                days = int(days)
            except (TypeError, ValueError):
                days = None
            if days in (14, 7, 3, 1):
                label = "trial" if status == "trial" else "subscription"
                event_key = f"{label}-expiry-{school['subscription_ends_at'] if 'subscription_ends_at' in school.keys() and school['subscription_ends_at'] else (school['trial_ends_at'] if 'trial_ends_at' in school.keys() else None)}-{days}"
                title = f"{label.title()} expires in {days} day{'s' if days != 1 else ''}"
                message = (f"Your {label} for {school['name']} expires in {days} day{'s' if days != 1 else ''}. "
                           "Open Billing & Subscription to review your plan and renewal options.")
                if _billing_notification_insert(conn, school_id, event_key, "expiry_reminder", title, message):
                    sent.append((school_id, "expiry_reminder"))
        elif status in ("expired", "suspended", "cancelled"):
            event_key = f"access-status-{status}-{school['subscription_ends_at'] if 'subscription_ends_at' in school.keys() and school['subscription_ends_at'] else (school['trial_ends_at'] if 'trial_ends_at' in school.keys() else None)}"
            title = "Subscription access requires attention"
            message = (f"Your school's billing status is {status}. Existing school data is retained. "
                       "Contact the platform administrator or open Billing & Subscription for details.")
            if _billing_notification_insert(conn, school_id, event_key, "status_alert", title, message):
                sent.append((school_id, "status_alert"))

        invoices = conn.execute(
            "SELECT * FROM billing_invoices WHERE school_id=? AND status='pending' ORDER BY id DESC",
            (school_id,),
        ).fetchall()
        for invoice in invoices:
            due = invoice["due_at"]
            if not due:
                continue
            try:
                due_dt = datetime.datetime.fromisoformat(str(due).replace("Z", ""))
            except ValueError:
                continue
            delta = (due_dt - now).total_seconds() / 86400.0
            if -0.5 <= delta <= 1.5:
                bucket = "due-today"
            elif delta < -0.5:
                bucket = "overdue"
            elif delta <= 7.5:
                bucket = "due-soon"
            else:
                continue
            event_key = f"invoice-{invoice['id']}-{bucket}"
            if bucket == "overdue":
                title = f"Invoice {invoice['invoice_number']} is overdue"
                message = f"Invoice {invoice['invoice_number']} for ₦{float(invoice['amount_ngn']):,.2f} is overdue. Review Billing & Subscription for payment instructions."
            elif bucket == "due-today":
                title = f"Invoice {invoice['invoice_number']} is due today"
                message = f"Invoice {invoice['invoice_number']} for ₦{float(invoice['amount_ngn']):,.2f} is due today. Review Billing & Subscription to complete payment."
            else:
                title = f"Invoice {invoice['invoice_number']} is due soon"
                message = f"Invoice {invoice['invoice_number']} for ₦{float(invoice['amount_ngn']):,.2f} is due within 7 days. Review Billing & Subscription to complete payment."
            if _billing_notification_insert(conn, school_id, event_key, "invoice_reminder", title, message):
                sent.append((school_id, "invoice_reminder"))
    return sent


def _billing_email_enabled():
    return os.environ.get("BILLING_EMAIL_NOTIFICATIONS_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")


def _run_billing_email_notifications(conn, now=None):
    """Deliver newly-created billing notifications by email and retry failures.

    Email delivery is best-effort and never changes subscription/payment state.
    Only the school's registered administrator email is used.
    """
    if not _billing_email_enabled():
        return {"sent": 0, "failed": 0, "skipped": 0}
    now = now or datetime.datetime.utcnow()
    stats = {"sent": 0, "failed": 0, "skipped": 0}
    rows = conn.execute("""
        SELECT e.school_id, e.event_key, e.notification_type, n.title, n.message,
               s.name AS school_name, s.registered_email, s.billing_email_notifications
        FROM billing_notification_events e
        JOIN schools s ON s.id=e.school_id
        JOIN notifications n ON n.school_id=e.school_id AND n.target_role='admin'
             AND LOWER(n.title)=LOWER(e.event_key)
        WHERE 1=0
    """).fetchall()
    # The notification table has no event-key foreign key, so match by event creation time
    # through the deterministic event key and title/message generated below.
    events = conn.execute("""
        SELECT e.school_id, e.event_key, e.notification_type, e.created_at,
               s.name AS school_name, s.registered_email, s.billing_email_notifications
        FROM billing_notification_events e
        JOIN schools s ON s.id=e.school_id
        WHERE COALESCE(s.billing_email_notifications,1)=1
          AND s.registered_email IS NOT NULL AND TRIM(s.registered_email)<>''
        ORDER BY e.id ASC
    """).fetchall()
    for event in events:
        school_id = event["school_id"]
        key = event["event_key"]
        recipient = event["registered_email"].strip()
        # Reconstruct the human-readable billing message from the event type/key.
        if event["notification_type"] == "expiry_reminder":
            m = re.search(r"-(\d+)$", key)
            days = int(m.group(1)) if m else None
            subject = f"Billing reminder – {event['school_name']}"
            message = (f"Your school account ({event['school_name']}) has a billing item requiring attention."
                       + (f" Your subscription/trial expires in {days} day{'s' if days != 1 else ''}." if days is not None else "")
                       + " Please sign in to Billing & Subscription to review renewal options.")
        elif event["notification_type"] == "invoice_reminder":
            subject = f"School billing invoice reminder – {event['school_name']}"
            message = f"Your school account ({event['school_name']}) has a pending billing invoice. Please sign in to Billing & Subscription to review payment instructions."
        else:
            subject = f"School subscription status – {event['school_name']}"
            message = f"Your school account ({event['school_name']}) has a subscription status requiring attention. Existing school data is retained. Please sign in to Billing & Subscription or contact the platform administrator."

        row = conn.execute("SELECT * FROM billing_email_delivery WHERE school_id=? AND event_key=?", (school_id, key)).fetchone()
        if row and row["status"] == "sent":
            stats["skipped"] += 1
            continue
        if not row:
            conn.execute("INSERT INTO billing_email_delivery(school_id,event_key,recipient,notification_type,subject,status) VALUES (?,?,?,?,?,'pending')", (school_id,key,recipient,event["notification_type"],subject))
            row = conn.execute("SELECT * FROM billing_email_delivery WHERE school_id=? AND event_key=?", (school_id,key)).fetchone()
        else:
            conn.execute("UPDATE billing_email_delivery SET recipient=?,subject=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (recipient,subject,row["id"]))

        conn.commit()   # short transactions: release the write lock BEFORE the (slow) SMTP call; the 'pending' row is the retry record
        ok, msg = send_platform_email(recipient, subject, message)
        if ok:
            conn.execute("UPDATE billing_email_delivery SET status='sent',attempt_count=attempt_count+1,last_error=NULL,sent_at=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (_iso_utc(now), row["id"]))
            stats["sent"] += 1
        else:
            conn.execute("UPDATE billing_email_delivery SET status='failed',attempt_count=attempt_count+1,last_error=?,updated_at=CURRENT_TIMESTAMP WHERE id=?", (msg[:500], row["id"]))
            stats["failed"] += 1
    return stats


def _acquire_billing_job_lock(conn, job_name="billing_notifications", stale_minutes=30):
    """Acquire a short-lived database lock so duplicate cron invocations cannot overlap."""
    now = datetime.datetime.utcnow()
    stale_before = now - datetime.timedelta(minutes=stale_minutes)
    try:
        conn.execute("BEGIN IMMEDIATE")
        active = conn.execute(
            "SELECT id, started_at FROM billing_job_runs WHERE job_name=? AND status='running' ORDER BY id DESC LIMIT 1",
            (job_name,),
        ).fetchone()
        if active:
            try:
                started = datetime.datetime.fromisoformat(str(active["started_at"]).replace("Z", ""))
            except ValueError:
                started = now
            if started > stale_before:
                conn.rollback()
                return None
            conn.execute("UPDATE billing_job_runs SET status='stale', finished_at=? WHERE id=?", (_iso_utc(now), active["id"]))
        cur = insert_execute(conn, "INSERT INTO billing_job_runs(job_name,started_at,status) VALUES (?,?, 'running')", (job_name, _iso_utc(now)))
        run_id = cur.lastrowid
        conn.commit()
        return run_id
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise


def _finish_billing_job(conn, run_id, status, result=None, error_message=None):
    conn.execute(
        "UPDATE billing_job_runs SET status=?, finished_at=?, result_json=?, error_message=? WHERE id=?",
        (status, _iso_utc(datetime.datetime.utcnow()), json.dumps(result or {}, separators=(",", ":")), (error_message or "")[:1000] or None, run_id),
    )
    conn.commit()


@app.route("/internal/billing-notifications", methods=["POST"])
def internal_billing_notifications():
    """Cron-safe endpoint for automated billing reminders; protected and overlap-safe."""
    expected = os.environ.get("BILLING_NOTIFICATION_CRON_SECRET", "").strip()
    supplied = request.headers.get("X-Billing-Cron-Secret", "").strip()
    if not expected or not supplied or not secrets.compare_digest(expected, supplied):
        return jsonify({"error": "unauthorized"}), 401
    conn = get_db()
    run_id = None
    try:
        run_id = _acquire_billing_job_lock(conn)
        if run_id is None:
            return jsonify({"ok": True, "skipped": True, "reason": "billing job already running"}), 202
        sent = _run_billing_notifications(conn)
        email_stats = _run_billing_email_notifications(conn)
        result = {"notifications_created": len(sent), "email": email_stats}
        _finish_billing_job(conn, run_id, "completed", result=result)
        return jsonify({"ok": True, "run_id": run_id, **result})
    except Exception as exc:
        conn.rollback()
        if run_id is not None:
            try:
                _finish_billing_job(conn, run_id, "failed", error_message=str(exc))
            except Exception:
                pass
        return jsonify({"ok": False, "error": str(exc)[:300], "run_id": run_id}), 500
    finally:
        conn.close()


@app.route("/billing")
@login_required("admin")
def school_billing_portal():
    """School Admin's read-only billing portal.

    Billing records are always constrained to the authenticated user's school;
    no school ID supplied by the browser is trusted for authorization.
    """
    school_id = current_school_id()
    conn = get_db()
    school = conn.execute("SELECT * FROM schools WHERE id=?", (school_id,)).fetchone()
    if not school:
        conn.close()
        session.clear()
        return redirect(url_for("login"))
    state = subscription_state(school)
    plan = subscription_plan_for_school(conn, school)
    usage = school_plan_usage(conn, school_id)
    limits = plan_limit_state(plan, usage)
    invoices = conn.execute(
        "SELECT * FROM billing_invoices WHERE school_id=? ORDER BY id DESC", (school_id,)
    ).fetchall()
    payments = conn.execute(
        "SELECT p.*, i.invoice_number, i.plan_code FROM billing_payments p "
        "LEFT JOIN billing_invoices i ON i.id=p.invoice_id "
        "WHERE p.school_id=? ORDER BY p.id DESC", (school_id,)
    ).fetchall()
    receipts = conn.execute(
        "SELECT r.*, i.invoice_number FROM billing_receipts r "
        "LEFT JOIN billing_invoices i ON i.id=r.invoice_id "
        "WHERE r.school_id=? ORDER BY r.id DESC", (school_id,)
    ).fetchall()
    email_deliveries = conn.execute(
        "SELECT event_key, notification_type, recipient, status, attempt_count, last_error, sent_at, created_at "
        "FROM billing_email_delivery WHERE school_id=? ORDER BY id DESC LIMIT 20", (school_id,)
    ).fetchall()
    conn.close()
    return render_template(
        "school_billing_portal.html",
        school=school, state=state, plan=plan, limits=limits,
        invoices=invoices, payments=payments, receipts=receipts, email_deliveries=email_deliveries,
    )


@app.route("/billing/email-preferences", methods=["POST"])
@login_required("admin")
def billing_email_preferences():
    _check_csrf()
    school_id = current_school_id()
    enabled = 1 if request.form.get("billing_email_notifications") else 0
    conn = get_db()
    conn.execute("UPDATE schools SET billing_email_notifications=? WHERE id=?", (enabled, school_id))
    log_audit(conn, session.get("user_id"), "billing_email_preference_changed", details=f"Billing email notifications {'enabled' if enabled else 'disabled'}", school_id=school_id)
    conn.commit(); conn.close()
    flash("Billing email notifications updated.", "success")
    return redirect(url_for("school_billing_portal"))


@app.route("/billing/receipt/<int:receipt_id>")
@login_required("admin")
def school_billing_receipt(receipt_id):
    """Printable receipt; receipt must belong to the authenticated school."""
    school_id = current_school_id()
    conn = get_db()
    receipt = conn.execute(
        "SELECT r.*, i.invoice_number, i.plan_code, i.billing_days "
        "FROM billing_receipts r LEFT JOIN billing_invoices i ON i.id=r.invoice_id "
        "WHERE r.id=? AND r.school_id=?", (receipt_id, school_id)
    ).fetchone()
    school = conn.execute("SELECT * FROM schools WHERE id=?", (school_id,)).fetchone()
    conn.close()
    if not receipt or not school:
        flash("Receipt not found.", "error")
        return redirect(url_for("school_billing_portal"))
    return render_template("school_billing_receipt.html", school=school, receipt=receipt)


@app.route("/platform/billing-analytics")
@platform_admin_required
def platform_billing_analytics():
    """Aggregated Super Admin billing analytics. No student-level data is exposed."""
    conn = get_db()
    now = datetime.datetime.utcnow()
    # Confirmed payments are the revenue source; pending/failed transactions are excluded.
    total_confirmed = conn.execute(
        "SELECT COALESCE(SUM(amount_ngn),0) AS total FROM billing_payments WHERE status='confirmed'"
    ).fetchone()["total"]
    confirmed_count = conn.execute(
        "SELECT COUNT(*) AS n FROM billing_payments WHERE status='confirmed'"
    ).fetchone()["n"]
    pending_amount = conn.execute(
        "SELECT COALESCE(SUM(amount_ngn),0) AS total FROM billing_payments WHERE status='pending'"
    ).fetchone()["total"]
    overdue_amount = conn.execute(
        "SELECT COALESCE(SUM(amount_ngn),0) AS total FROM billing_invoices WHERE status='pending' AND due_at IS NOT NULL AND due_at < ?",
        (_iso_utc(now),),
    ).fetchone()["total"]
    invoice_total = conn.execute("SELECT COUNT(*) AS n FROM billing_invoices").fetchone()["n"]
    paid_invoice_count = conn.execute(
        "SELECT COUNT(DISTINCT invoice_id) AS n FROM billing_payments WHERE status='confirmed' AND invoice_id IS NOT NULL"
    ).fetchone()["n"]
    collection_rate = (paid_invoice_count / invoice_total * 100.0) if invoice_total else 0.0

    monthly_rows = conn.execute("""
        SELECT substr(COALESCE(p.paid_at, p.created_at),1,7) AS month,
               COALESCE(SUM(p.amount_ngn),0) AS revenue,
               COUNT(*) AS payments
        FROM billing_payments p
        WHERE p.status='confirmed'
          AND COALESCE(p.paid_at, p.created_at) >= ?
        GROUP BY substr(COALESCE(p.paid_at, p.created_at),1,7)
        ORDER BY month ASC
    """, (_iso_utc(now - datetime.timedelta(days=365)),)).fetchall()
    monthly = {r["month"]: {"revenue": float(r["revenue"] or 0), "payments": int(r["payments"] or 0)} for r in monthly_rows}
    months = []
    cursor = datetime.datetime(now.year, now.month, 1)
    for _ in range(12):
        key = cursor.strftime("%Y-%m")
        months.append({"month": key, **monthly.get(key, {"revenue": 0.0, "payments": 0})})
        cursor = (cursor.replace(day=1) - datetime.timedelta(days=1)).replace(day=1)
    months.reverse()

    plan_rows = conn.execute("""
        SELECT COALESCE(NULLIF(subscription_plan,''),'legacy') AS plan,
               COUNT(*) AS schools
        FROM schools
        WHERE is_archived=0
        GROUP BY COALESCE(NULLIF(subscription_plan,''),'legacy')
        ORDER BY schools DESC, plan ASC
    """).fetchall()
    status_rows = conn.execute("""
        SELECT COALESCE(subscription_status,'unknown') AS status, COUNT(*) AS schools
        FROM schools WHERE is_archived=0
        GROUP BY COALESCE(subscription_status,'unknown')
        ORDER BY schools DESC
    """).fetchall()
    top_revenue = conn.execute("""
        SELECT s.id, s.name, s.school_code,
               COALESCE(SUM(CASE WHEN p.status='confirmed' THEN p.amount_ngn ELSE 0 END),0) AS revenue,
               COUNT(CASE WHEN p.status='confirmed' THEN 1 END) AS payments
        FROM schools s LEFT JOIN billing_payments p ON p.school_id=s.id
        WHERE s.is_archived=0
        GROUP BY s.id, s.name, s.school_code
        ORDER BY revenue DESC, s.name ASC LIMIT 20
    """).fetchall()
    recent_confirmed = conn.execute("""
        SELECT p.payment_reference, p.amount_ngn, p.paid_at, p.provider,
               s.name AS school_name, s.school_code, i.invoice_number
        FROM billing_payments p JOIN schools s ON s.id=p.school_id
        LEFT JOIN billing_invoices i ON i.id=p.invoice_id
        WHERE p.status='confirmed'
        ORDER BY COALESCE(p.paid_at,p.created_at) DESC LIMIT 25
    """).fetchall()
    conn.close()
    return render_template(
        "platform_billing_analytics.html",
        total_confirmed=float(total_confirmed or 0), confirmed_count=int(confirmed_count or 0),
        pending_amount=float(pending_amount or 0), overdue_amount=float(overdue_amount or 0),
        invoice_total=int(invoice_total or 0), paid_invoice_count=int(paid_invoice_count or 0),
        collection_rate=collection_rate, months=months, plan_rows=plan_rows,
        status_rows=status_rows, top_revenue=top_revenue, recent_confirmed=recent_confirmed,
    )



def _billing_report_date_range():
    """Return an inclusive UTC date range for Super Admin billing exports."""
    today = datetime.datetime.utcnow().date()
    start_raw = (request.args.get("start") or "").strip()
    end_raw = (request.args.get("end") or "").strip()
    try:
        start = datetime.date.fromisoformat(start_raw) if start_raw else today.replace(day=1)
    except ValueError:
        start = today.replace(day=1)
    try:
        end = datetime.date.fromisoformat(end_raw) if end_raw else today
    except ValueError:
        end = today
    if end < start:
        start, end = end, start
    return start, end


def _billing_export_response(title, headers, rows, fmt, filename):
    if fmt == "xlsx":
        payload = build_xlsx(title, headers, rows)
        return send_file(payload, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         as_attachment=True, download_name=filename)
    payload = build_csv(headers, rows)
    return send_file(payload, mimetype="text/csv", as_attachment=True, download_name=filename)


@app.route("/platform/billing-reports")
@platform_admin_required
def platform_billing_reports():
    """Super Admin financial reporting hub. Reports contain billing data only."""
    start, end = _billing_report_date_range()
    return render_template("platform_billing_reports.html", start=start.isoformat(), end=end.isoformat())


@app.route("/platform/billing-reports/<report_name>")
@platform_admin_required
def platform_billing_report_export(report_name):
    """Export billing financial reports as CSV or XLSX for the selected date range."""
    start, end = _billing_report_date_range()
    fmt = (request.args.get("format") or "csv").lower()
    if fmt not in {"csv", "xlsx"}:
        fmt = "csv"
    start_iso = start.isoformat() + " 00:00:00"
    end_iso = (end + datetime.timedelta(days=1)).isoformat() + " 00:00:00"
    conn = get_db()

    if report_name == "payments":
        headers = ["Payment ID", "School", "School ID", "Invoice", "Provider", "Payment Reference", "Amount NGN", "Currency", "Status", "Paid At", "Confirmed At"]
        rows = conn.execute("""
            SELECT p.id, s.name, s.school_code, COALESCE(i.invoice_number,''), p.provider,
                   p.payment_reference, p.amount_ngn, p.currency, p.status, p.paid_at, p.confirmed_at
            FROM billing_payments p JOIN schools s ON s.id=p.school_id
            LEFT JOIN billing_invoices i ON i.id=p.invoice_id
            WHERE COALESCE(p.paid_at,p.created_at) >= ? AND COALESCE(p.paid_at,p.created_at) < ?
            ORDER BY COALESCE(p.paid_at,p.created_at) DESC
        """, (start_iso, end_iso)).fetchall()
        rows = [tuple(r) for r in rows]
        title, filename = "Payments", f"billing_payments_{start}_{end}.{fmt}"
    elif report_name == "invoices":
        headers = ["Invoice ID", "Invoice Number", "School", "School ID", "Plan", "Amount NGN", "Billing Days", "Status", "Issued At", "Due At", "Paid At", "Payment Reference"]
        rows = conn.execute("""
            SELECT i.id, i.invoice_number, s.name, s.school_code, i.plan_code, i.amount_ngn,
                   i.billing_days, i.status, i.issued_at, i.due_at, i.paid_at, COALESCE(i.payment_reference,'')
            FROM billing_invoices i JOIN schools s ON s.id=i.school_id
            WHERE i.issued_at >= ? AND i.issued_at < ?
            ORDER BY i.issued_at DESC
        """, (start_iso, end_iso)).fetchall()
        rows = [tuple(r) for r in rows]
        title, filename = "Invoices", f"billing_invoices_{start}_{end}.{fmt}"
    elif report_name == "revenue":
        headers = ["Month", "Confirmed Revenue NGN", "Confirmed Payments", "Paid Invoices"]
        rows = conn.execute("""
            SELECT substr(COALESCE(p.paid_at,p.confirmed_at,p.created_at),1,7) AS month,
                   COALESCE(SUM(p.amount_ngn),0), COUNT(*), COUNT(DISTINCT p.invoice_id)
            FROM billing_payments p
            WHERE p.status='confirmed'
              AND COALESCE(p.paid_at,p.confirmed_at,p.created_at) >= ?
              AND COALESCE(p.paid_at,p.confirmed_at,p.created_at) < ?
            GROUP BY month ORDER BY month ASC
        """, (start_iso, end_iso)).fetchall()
        rows = [tuple(r) for r in rows]
        title, filename = "Revenue Summary", f"billing_revenue_{start}_{end}.{fmt}"
    elif report_name == "renewals":
        headers = ["School", "School ID", "Plan", "Subscription Status", "Start", "Expiry", "Days Remaining", "Confirmed Revenue NGN"]
        rows = conn.execute("""
            SELECT s.name, s.school_code, COALESCE(s.subscription_plan,'legacy'),
                   COALESCE(s.subscription_status,'unknown'), s.subscription_start, s.subscription_end,
                   s.subscription_end,
                   COALESCE((SELECT SUM(p.amount_ngn) FROM billing_payments p
                             WHERE p.school_id=s.id AND p.status='confirmed'
                               AND COALESCE(p.paid_at,p.confirmed_at,p.created_at) >= ?
                               AND COALESCE(p.paid_at,p.confirmed_at,p.created_at) < ?),0)
            FROM schools s
            WHERE s.is_archived=0
            ORDER BY s.name ASC
        """, (start_iso, end_iso)).fetchall()
        rows = [tuple(r[:6]) + (days_between_iso_dates(datetime.datetime.now(datetime.timezone.utc).date().isoformat(), r[6]),) + tuple(r[7:]) for r in rows]
        title, filename = "Subscription Renewals", f"billing_renewals_{start}_{end}.{fmt}"
    else:
        conn.close()
        return jsonify({"error": "Unknown billing report."}), 404

    conn.execute("INSERT INTO billing_report_downloads(actor_type,actor_name,report_name,format,start_date,end_date,row_count) VALUES (?,?,?,?,?,?,?)", ("platform_admin", session.get("platform_admin_name"), report_name, fmt, start.isoformat(), end.isoformat(), len(rows)))
    _financial_audit(conn, "report_exported", "platform_admin", session.get("platform_admin_name"), None, None, None, report_name, f"format={fmt}; start={start.isoformat()}; end={end.isoformat()}; rows={len(rows)}")
    conn.commit()
    conn.close()
    return _billing_export_response(title, headers, rows, fmt, filename)


@app.route("/platform/billing-audit")
@platform_admin_required
def platform_billing_audit():
    """Read-only Super Admin financial audit trail."""
    conn = get_db()
    events = conn.execute("""
        SELECT a.*, s.name AS school_name, s.school_code
        FROM billing_financial_audit a
        LEFT JOIN schools s ON s.id=a.school_id
        ORDER BY a.id DESC LIMIT 300
    """).fetchall()
    history = conn.execute("""
        SELECT h.*, s.name AS school_name, s.school_code
        FROM billing_payment_history h
        LEFT JOIN schools s ON s.id=h.school_id
        ORDER BY h.id DESC LIMIT 200
    """).fetchall()
    downloads = conn.execute("SELECT * FROM billing_report_downloads ORDER BY id DESC LIMIT 100").fetchall()
    conn.close()
    return render_template("platform_billing_audit.html", events=events, history=history, downloads=downloads)


@app.route("/platform/billing-operations")
@platform_admin_required
def platform_billing_operations():
    """Super Admin operational billing health dashboard; no school-level secrets or student records."""
    conn = get_db()
    now = datetime.datetime.utcnow()
    now_iso = _iso_utc(now)
    horizon_iso = _iso_utc(now + datetime.timedelta(days=14))

    invoice_counts = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM billing_invoices GROUP BY status"
    ).fetchall()}
    payment_counts = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM billing_payments GROUP BY status"
    ).fetchall()}
    email_counts = {r["status"]: r["n"] for r in conn.execute(
        "SELECT status, COUNT(*) n FROM billing_email_delivery GROUP BY status"
    ).fetchall()}

    overdue_invoices = conn.execute("""
        SELECT i.*, s.name AS school_name, s.school_code
        FROM billing_invoices i JOIN schools s ON s.id=i.school_id
        WHERE i.status='pending' AND i.due_at IS NOT NULL AND i.due_at < ?
        ORDER BY i.due_at ASC LIMIT 100
    """, (now_iso,)).fetchall()

    expiring = conn.execute("""
        SELECT id, name, school_code, tenant_id, subscription_plan, subscription_status,
               trial_ends_at, subscription_ends_at, grace_ends_at
        FROM schools
        WHERE is_archived=0 AND subscription_status IN ('trial','active')
          AND COALESCE(subscription_ends_at, trial_ends_at) IS NOT NULL
          AND COALESCE(subscription_ends_at, trial_ends_at) >= ?
          AND COALESCE(subscription_ends_at, trial_ends_at) <= ?
        ORDER BY COALESCE(subscription_ends_at, trial_ends_at) ASC LIMIT 100
    """, (now_iso, horizon_iso)).fetchall()

    failed_emails = conn.execute("""
        SELECT e.*, s.name AS school_name, s.school_code
        FROM billing_email_delivery e JOIN schools s ON s.id=e.school_id
        WHERE e.status='failed'
        ORDER BY e.updated_at DESC LIMIT 100
    """).fetchall()

    recent_payments = conn.execute("""
        SELECT p.*, s.name AS school_name, s.school_code, i.invoice_number
        FROM billing_payments p JOIN schools s ON s.id=p.school_id
        LEFT JOIN billing_invoices i ON i.id=p.invoice_id
        ORDER BY p.id DESC LIMIT 50
    """).fetchall()

    job_runs = conn.execute("""
        SELECT * FROM billing_job_runs
        WHERE job_name='billing_notifications'
        ORDER BY id DESC LIMIT 25
    """).fetchall()
    latest_job = job_runs[0] if job_runs else None

    attention = {
        "overdue_invoices": len(overdue_invoices),
        "expiring_subscriptions": len(expiring),
        "failed_emails": len(failed_emails),
        "failed_payments": payment_counts.get('failed', 0),
        "job_failures": sum(1 for r in job_runs if r["status"] == "failed"),
    }
    conn.close()
    return render_template(
        "platform_billing_operations.html",
        invoice_counts=invoice_counts, payment_counts=payment_counts, email_counts=email_counts,
        overdue_invoices=overdue_invoices, expiring=expiring, failed_emails=failed_emails,
        recent_payments=recent_payments, job_runs=job_runs, latest_job=latest_job, attention=attention,
    )


@app.route("/platform/billing")
@platform_admin_required
def platform_billing():
    conn = get_db()
    invoices = conn.execute("""SELECT i.*, s.name AS school_name, s.school_code
        FROM billing_invoices i JOIN schools s ON s.id=i.school_id
        ORDER BY i.id DESC LIMIT 200""").fetchall()
    payments = conn.execute("""SELECT p.*, s.name AS school_name, s.school_code, i.invoice_number
        FROM billing_payments p JOIN schools s ON s.id=p.school_id
        LEFT JOIN billing_invoices i ON i.id=p.invoice_id
        ORDER BY p.id DESC LIMIT 200""").fetchall()
    counts = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) n FROM billing_invoices GROUP BY status").fetchall()}
    webhook_counts = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) n FROM billing_webhook_events GROUP BY status").fetchall()}
    receipts = conn.execute("SELECT r.*, s.name AS school_name, i.invoice_number FROM billing_receipts r JOIN schools s ON s.id=r.school_id LEFT JOIN billing_invoices i ON i.id=r.invoice_id ORDER BY r.id DESC LIMIT 100").fetchall()
    conn.close()
    return render_template("platform_billing.html", invoices=invoices, payments=payments, counts=counts, webhook_counts=webhook_counts, receipts=receipts)


@app.route("/platform/schools/<int:school_id>/billing", methods=["GET", "POST"])
@platform_admin_required
def platform_school_billing(school_id):
    conn = get_db()
    school = conn.execute("SELECT * FROM schools WHERE id=?", (school_id,)).fetchone()
    if not school:
        conn.close(); flash("School not found.", "error"); return redirect(url_for("platform_billing"))
    if request.method == "POST":
        action = request.form.get("action", "").strip()
        try:
            if action == "create_invoice":
                plan_code = (request.form.get("plan") or "standard").strip().lower()
                plan = conn.execute("SELECT * FROM subscription_plans WHERE code=? AND is_active=1", (plan_code,)).fetchone()
                if not plan or plan_code == "trial": raise ValueError("Select an active paid plan")
                days = max(1, min(3650, int(request.form.get("days") or plan["billing_days"])))
                invoice_no = "INV-" + datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3).upper()
                conn.execute("INSERT INTO billing_invoices (school_id,invoice_number,plan_code,amount_ngn,billing_days,status,due_at,created_by) VALUES (?,?,?,?,?,'pending',?,?)", (school_id, invoice_no, plan_code, float(plan["price_ngn"]), days, _iso_utc(datetime.datetime.utcnow()+datetime.timedelta(days=7)), session.get("platform_admin_name")))
                event = f"Created invoice {invoice_no}"
            elif action == "record_payment":
                invoice_id = int(request.form.get("invoice_id") or 0)
                invoice = conn.execute("SELECT * FROM billing_invoices WHERE id=? AND school_id=?", (invoice_id, school_id)).fetchone()
                if not invoice: raise ValueError("Invoice not found")
                ref = (request.form.get("payment_reference") or "").strip()[:100]
                if not ref: raise ValueError("Payment reference is required")
                amount = max(0, float(request.form.get("amount_ngn") or invoice["amount_ngn"]))
                conn.execute("INSERT INTO billing_payments (school_id,invoice_id,provider,payment_reference,amount_ngn,paid_at,status) VALUES (?,?,?, ?,?,?,'pending')", (school_id, invoice_id, (request.form.get("provider") or "manual").strip()[:40], ref, amount, _iso_utc(datetime.datetime.utcnow())))
                event = f"Recorded payment reference {ref} as pending"
            elif action == "confirm_payment":
                payment_id = int(request.form.get("payment_id") or 0)
                payment = conn.execute("SELECT * FROM billing_payments WHERE id=? AND school_id=?", (payment_id, school_id)).fetchone()
                if not payment: raise ValueError("Payment not found")
                if payment["status"] == "confirmed": raise ValueError("Payment is already confirmed")
                invoice = conn.execute("SELECT * FROM billing_invoices WHERE id=?", (payment["invoice_id"],)).fetchone() if payment["invoice_id"] else None
                if not invoice: raise ValueError("Linked invoice not found")
                plan = conn.execute("SELECT * FROM subscription_plans WHERE code=? AND is_active=1", (invoice["plan_code"],)).fetchone()
                if not plan: raise ValueError("The invoice plan is no longer active")
                payment, receipt, changed = _confirm_billing_payment(conn, payment_id, session.get("platform_admin_name"))
                event = f"Confirmed payment {payment['payment_reference']} and activated {plan['name']} (receipt {receipt['receipt_number']})"
            else:
                raise ValueError("Unknown billing action")
            log_audit(conn, "platform_admin", session.get("platform_admin_name"), "billing_change", details=f"{event} for '{school['name']}'", school_id=school_id)
            _financial_audit(conn, "billing_action", "platform_admin", session.get("platform_admin_name"), school_id, payment_id if action == "confirm_payment" else None, invoice_id if action in ("create_invoice", "record_payment") else None, ref if action == "record_payment" else None, event)
            conn.commit(); flash(event + ".", "success")
        except (ValueError, TypeError, sqlite3.IntegrityError) as e:
            conn.rollback(); flash(f"Billing action failed: {e}", "error")
        finally:
            conn.close()
        return redirect(url_for("platform_school_billing", school_id=school_id))
    plans = conn.execute("SELECT * FROM subscription_plans WHERE is_active=1 AND code!='trial' ORDER BY price_ngn").fetchall()
    invoices = conn.execute("SELECT * FROM billing_invoices WHERE school_id=? ORDER BY id DESC", (school_id,)).fetchall()
    payments = conn.execute("SELECT p.*, i.invoice_number FROM billing_payments p LEFT JOIN billing_invoices i ON i.id=p.invoice_id WHERE p.school_id=? ORDER BY p.id DESC", (school_id,)).fetchall()
    state = subscription_state(school)
    conn.close()
    return render_template("platform_school_billing.html", school=school, plans=plans, invoices=invoices, payments=payments, state=state)


@app.route("/platform/subscriptions")
@platform_admin_required
def platform_subscriptions():
    conn = get_db()
    schools = conn.execute("SELECT * FROM schools ORDER BY name").fetchall()
    rows = []
    counts = {"legacy": 0, "trial": 0, "active": 0, "grace": 0, "expired": 0, "suspended": 0, "cancelled": 0}
    for school in schools:
        state = subscription_state(school)
        counts[state["status"]] = counts.get(state["status"], 0) + 1
        rows.append({"school": school, "state": state})
    conn.close()
    return render_template("platform_subscriptions.html", rows=rows, counts=counts)


@app.route("/platform/schools/<int:school_id>/subscription", methods=["GET", "POST"])
@platform_admin_required
def platform_school_subscription(school_id):
    conn = get_db()
    school = conn.execute("SELECT * FROM schools WHERE id=?", (school_id,)).fetchone()
    if not school:
        conn.close(); flash("School not found.", "error"); return redirect(url_for("platform_subscriptions"))
    if request.method == "POST":
        action = request.form.get("action", "").strip()
        now = datetime.datetime.utcnow()
        try:
            if action == "start_trial":
                days = max(1, min(365, int(request.form.get("days", "30"))))
                end = now + datetime.timedelta(days=days)
                conn.execute("UPDATE schools SET subscription_plan='trial', subscription_status='trial', trial_started_at=?, trial_ends_at=?, subscription_started_at=NULL, subscription_ends_at=NULL, grace_ends_at=NULL WHERE id=?", (_iso_utc(now), _iso_utc(end), school_id))
                event = f"Started {days}-day trial"
            elif action == "activate":
                plan = (request.form.get("plan") or "standard").strip().lower()[:50]
                plan_row = conn.execute("SELECT * FROM subscription_plans WHERE code=? AND is_active=1", (plan,)).fetchone()
                if not plan_row or plan == "trial": raise ValueError("Select an active paid plan")
                days = max(1, min(3650, int(request.form.get("days") or plan_row["billing_days"])))
                end = now + datetime.timedelta(days=days)
                conn.execute("UPDATE schools SET subscription_plan=?, subscription_status='active', subscription_started_at=?, subscription_ends_at=?, grace_ends_at=NULL WHERE id=?", (plan, _iso_utc(now), _iso_utc(end), school_id))
                event = f"Activated {plan_row['name']} subscription for {days} days"
            elif action == "extend":
                days = max(1, min(3650, int(request.form.get("days", "30"))))
                state = subscription_state(school)
                base_raw = school["subscription_ends_at"] if "subscription_ends_at" in school.keys() else None
                if state["status"] == "trial": base_raw = school["trial_ends_at"]
                base = now
                if base_raw:
                    try: base = max(now, datetime.datetime.fromisoformat(base_raw.replace("Z", "")))
                    except ValueError: pass
                end = base + datetime.timedelta(days=days)
                field = "trial_ends_at" if state["status"] == "trial" else "subscription_ends_at"
                conn.execute(f"UPDATE schools SET {field}=? WHERE id=?", (_iso_utc(end), school_id))
                event = f"Extended {state['label']} by {days} days"
            elif action == "grace":
                days = max(1, min(90, int(request.form.get("days", "7"))))
                end = now + datetime.timedelta(days=days)
                conn.execute("UPDATE schools SET grace_ends_at=? WHERE id=?", (_iso_utc(end), school_id))
                event = f"Granted {days}-day grace period"
            elif action == "suspend":
                conn.execute("UPDATE schools SET subscription_status='suspended' WHERE id=?", (school_id,)); event = "Suspended subscription"
            elif action == "cancel":
                conn.execute("UPDATE schools SET subscription_status='cancelled' WHERE id=?", (school_id,)); event = "Cancelled subscription"
            elif action == "legacy":
                conn.execute("UPDATE schools SET subscription_plan='legacy', subscription_status='legacy', grace_ends_at=NULL WHERE id=?", (school_id,)); event = "Restored legacy access"
            else:
                raise ValueError("Unknown subscription action")
            log_audit(conn, "platform_admin", session.get("platform_admin_name"), "subscription_change", details=f"{event} for '{school['name']}'", school_id=school_id)
            conn.commit(); flash(f"{event} for {school['name']}.", "success")
        except (ValueError, TypeError) as e:
            conn.rollback(); flash(f"Subscription change failed: {e}", "error")
        finally:
            conn.close()
        return redirect(url_for("platform_school_subscription", school_id=school_id))
    state = subscription_state(school)
    plan = subscription_plan_for_school(conn, school)
    usage = school_plan_usage(conn, school_id)
    limits = plan_limit_state(plan, usage)
    plans = conn.execute("SELECT * FROM subscription_plans WHERE is_active=1 AND code != 'trial' ORDER BY price_ngn").fetchall()
    conn.close()
    return render_template("platform_school_subscription.html", school=school, state=state, plan=plan, usage=usage, limits=limits, plans=plans)


@app.route("/platform/schools")
@platform_admin_required
def platform_schools():
    conn = get_db()
    schools = conn.execute(
        "SELECT s.*, "
        "(SELECT COUNT(*) FROM users u WHERE u.school_id=s.id AND u.role IN ('admin','sub_admin')) as admin_count, "
        "(SELECT COUNT(*) FROM users u WHERE u.school_id=s.id AND u.role='teacher') as teacher_count, "
        "(SELECT COUNT(*) FROM classes c WHERE c.school_id=s.id) as class_count, "
        "(SELECT COUNT(*) FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=s.id AND st.is_active=1) as student_count, "
        "(SELECT ac.code FROM activation_codes ac WHERE ac.school_id=s.id ORDER BY ac.id DESC LIMIT 1) as activation_code "
        "FROM schools s ORDER BY s.name"
    ).fetchall()
    code_status = {s["id"]: current_activation_code_status(conn, s["id"]) for s in schools}
    conn.close()
    return render_template("platform_schools.html", schools=schools, code_status=code_status)


@app.route("/platform/schools/new", methods=["GET", "POST"])
@platform_admin_required
def platform_new_school():
    if request.method == "POST":
        school_name = request.form.get("school_name", "").strip()
        registered_email = request.form.get("registered_email", "").strip()
        admin_name = request.form.get("admin_name", "").strip()
        admin_username = request.form.get("admin_username", "").strip()

        errors = []
        if not school_name or not registered_email or not admin_name or not admin_username:
            errors.append("Please fill in every field.")
        if registered_email and ("@" not in registered_email or "." not in registered_email.split("@")[-1]):
            errors.append("Please provide a valid school email address.")
        if errors:
            for e in errors:
                flash(e, "error")
            return render_template("platform_new_school.html")

        conn = get_db()
        try:
            trial_start = datetime.datetime.utcnow()
            trial_end = trial_start + datetime.timedelta(days=30)
            # Generate a collision-safe permanent School ID *before* the INSERT.
            # The previous implementation inserted the base school_code first, so
            # a UNIQUE constraint could fail before the collision-repair UPDATE ran.
            tenant_id = "TEN-" + secrets.token_hex(6).upper()
            while conn.execute("SELECT 1 FROM schools WHERE tenant_id=?", (tenant_id,)).fetchone():
                tenant_id = "TEN-" + secrets.token_hex(6).upper()

            code = generate_school_id(conn, school_name)

            cur = insert_execute(conn, 
                "INSERT INTO schools (name, registered_email, activation_status, tenant_id, school_code, subscription_plan, subscription_status, trial_started_at, trial_ends_at) VALUES (?,?, 'pending', ?, ?, 'trial', 'trial', ?, ?)",
                (school_name, registered_email, tenant_id, code, _iso_utc(trial_start), _iso_utc(trial_end)),
            )
            school_id = cur.lastrowid
            # No usable password yet — the School Admin sets a real one during activation.
            placeholder_hash = generate_password_hash(secrets.token_urlsafe(32))
            tenant_id = conn.execute("SELECT tenant_id FROM schools WHERE id=?", (school_id,)).fetchone()["tenant_id"]
            conn.execute(
                "INSERT INTO users (school_id, tenant_id, name, username, password_hash, role, first_login_required) VALUES (?,?,?,?,?, 'admin', 1)",
                (school_id, tenant_id, admin_name, admin_username, placeholder_hash),
            )
            code, expires_at = generate_activation_code(conn, school_id, created_by=session.get("platform_admin_name"))
            log_audit(conn, "platform_admin", session.get("platform_admin_name"), "onboard_school",
                      details=f"Onboarded '{school_name}' ({registered_email})", school_id=school_id)
            conn.commit()
        except sqlite3.IntegrityError as e:
            conn.rollback()
            conn.close()
            if "users.username" in str(e):
                flash("That admin username is already taken — please choose another.", "error")
            else:
                flash(f"Couldn't create the school: {e}", "error")
            return render_template("platform_new_school.html")

        conn.close()
        flash(f"'{school_name}' created and placed in pending activation.", "success")
        return redirect(url_for("platform_activation_requests"))

    return render_template("platform_new_school.html")


@app.route("/platform/schools/<int:school_id>/verification")
@platform_admin_required
def platform_school_verification(school_id):
    """Platform-only tenant identity and readiness verification for one school."""
    conn = get_db()
    school = get_school(conn, school_id)
    if not school:
        conn.close()
        flash("School not found.", "error")
        return redirect(url_for("platform_schools"))

    checks, ready = school_readiness_checks(conn, school_id)
    identity_checks = []
    identity_checks.append(("School has a permanent School ID", bool((school["school_code"] or "").strip())))
    identity_checks.append(("School has a permanent Tenant ID", bool((school["tenant_id"] or "").strip())))
    identity_checks.append(("School ID is unique", conn.execute("SELECT COUNT(*) n FROM schools WHERE school_code=?", (school["school_code"],)).fetchone()["n"] == 1 if school["school_code"] else False))
    identity_checks.append(("Tenant ID is unique", conn.execute("SELECT COUNT(*) n FROM schools WHERE tenant_id=?", (school["tenant_id"],)).fetchone()["n"] == 1 if school["tenant_id"] else False))
    identity_checks.append(("School Admin users carry the same Tenant ID", conn.execute("SELECT COUNT(*) n FROM users WHERE school_id=? AND role='admin' AND (tenant_id IS NULL OR tenant_id<>?)", (school_id, school["tenant_id"])).fetchone()["n"] == 0))
    role_mismatch = 0
    if table_exists(conn, "role_assignments"):
        role_mismatch = conn.execute("SELECT COUNT(*) n FROM role_assignments WHERE school_id=? AND (tenant_id IS NULL OR tenant_id<>?)", (school_id, school["tenant_id"])).fetchone()["n"]
    identity_checks.append(("Role assignments carry the same Tenant ID", role_mismatch == 0))
    data_counts = {
        "students": conn.execute("SELECT COUNT(*) n FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=?", (school_id,)).fetchone()["n"],
        "teachers": conn.execute("SELECT COUNT(*) n FROM users WHERE school_id=? AND role='teacher'", (school_id,)).fetchone()["n"],
        "classes": conn.execute("SELECT COUNT(*) n FROM classes WHERE school_id=?", (school_id,)).fetchone()["n"],
        "subjects": conn.execute("SELECT COUNT(*) n FROM subjects WHERE school_id=?", (school_id,)).fetchone()["n"],
        "sessions": conn.execute("SELECT COUNT(*) n FROM sessions WHERE school_id=?", (school_id,)).fetchone()["n"],
    }
    conn.close()
    return render_template("platform_school_verification.html", school=school, readiness_checks=checks, readiness_ready=ready, identity_checks=identity_checks, data_counts=data_counts)


@app.route("/platform/schools/<int:school_id>/provisioning")
@platform_admin_required
def platform_school_provisioning(school_id):
    """Show a non-sensitive onboarding/provisioning checklist for one school."""
    conn = get_db()
    school = conn.execute("SELECT * FROM schools WHERE id=?", (school_id,)).fetchone()
    if not school:
        conn.close()
        flash("School not found.", "error")
        return redirect(url_for("platform_schools"))
    admin = conn.execute(
        "SELECT id, name, username, role FROM users WHERE school_id=? AND role='admin' ORDER BY id LIMIT 1",
        (school_id,),
    ).fetchone()
    role_count = conn.execute(
        "SELECT COUNT(*) AS n FROM role_assignments WHERE school_id=? AND status='active'",
        (school_id,),
    ).fetchone()["n"] if table_exists(conn, "role_assignments") else 0
    class_count = conn.execute("SELECT COUNT(*) AS n FROM classes WHERE school_id=?", (school_id,)).fetchone()["n"]
    student_count = conn.execute(
        "SELECT COUNT(*) AS n FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=?",
        (school_id,),
    ).fetchone()["n"]
    code_status = current_activation_code_status(conn, school_id)
    checks = {
        "school_id": bool(school["school_code"]),
        "tenant_id": bool(school["tenant_id"]),
        "admin": bool(admin),
        "activated": school["activation_status"] == "active",
        "not_suspended": not bool(school["is_suspended"]),
        "not_archived": not bool(school["is_archived"]),
        "role_assignment": role_count > 0,
    }
    conn.close()
    return render_template(
        "platform_school_provisioning.html", school=school, admin=admin,
        role_count=role_count, class_count=class_count, student_count=student_count,
        code_status=code_status, checks=checks,
    )


@app.route("/platform/schools/<int:school_id>/regenerate_code", methods=["POST"])
@platform_admin_required
def platform_regenerate_code(school_id):
    conn = get_db()
    school = get_school(conn, school_id)
    if not school:
        conn.close()
        flash("School not found.", "error")
        return redirect(url_for("platform_schools"))
    code, expires_at = generate_activation_code(conn, school_id, created_by=session.get("platform_admin_name"))
    log_audit(conn, "platform_admin", session.get("platform_admin_name"), "regenerate_activation_code",
              details=f"Regenerated code for '{school['name']}'", school_id=school_id)
    conn.commit()
    sent, msg = (False, "No registered email on file.")
    if school["registered_email"]:
        sent, msg = send_platform_email(
            school["registered_email"], f"New activation code for {school['name']}",
            f"A new activation code has been issued: {code}\nThis code expires {format_dmy(expires_at)} "
            "and invalidates any previous code.",
        )
    conn.close()
    if sent:
        flash(f"Activation code generated and sent successfully. Super Admin can also view the current code in the Schools / Activation Requests screens: {code}", "success")
    else:
        # Delivery configuration is optional. The Super Admin is authorized to
        # view the newly generated code in the protected platform screens, so
        # missing email/SMS/WhatsApp configuration must not make regeneration
        # look like a failed operation.
        flash(f"Activation code generated successfully. Delivery is not configured, so use the protected Super Admin screen to view the code: {code}", "success")
    return redirect(url_for("platform_schools"))


@app.route("/platform/schools/<int:school_id>/archive", methods=["POST"])
@platform_admin_required
def platform_archive_school(school_id):
    conn = get_db()
    school = get_school(conn, school_id)
    if school:
        conn.execute("UPDATE schools SET is_archived=1 WHERE id=?", (school_id,))
        log_audit(conn, "platform_admin", session.get("platform_admin_name"), "archive_school",
                  details=f"Archived '{school['name']}'", school_id=school_id)
        conn.commit()
        flash(f"'{school['name']}' has been archived. Its staff and students can no longer log in.", "success")
    conn.close()
    return redirect(url_for("platform_schools"))


@app.route("/platform/schools/<int:school_id>/unarchive", methods=["POST"])
@platform_admin_required
def platform_unarchive_school(school_id):
    conn = get_db()
    school = get_school(conn, school_id)
    if school:
        conn.execute("UPDATE schools SET is_archived=0 WHERE id=?", (school_id,))
        log_audit(conn, "platform_admin", session.get("platform_admin_name"), "unarchive_school",
                  details=f"Unarchived '{school['name']}'", school_id=school_id)
        conn.commit()
        flash(f"'{school['name']}' has been unarchived.", "success")
    conn.close()
    return redirect(url_for("platform_schools"))


@app.route("/platform/schools/<int:school_id>/force_logout", methods=["POST"])
@platform_admin_required
def platform_force_logout_school(school_id):
    conn = get_db()
    school = get_school(conn, school_id)
    if school:
        conn.execute("UPDATE schools SET force_logout_at=? WHERE id=?",
                     (datetime.datetime.utcnow().isoformat(timespec="seconds"), school_id))
        log_audit(conn, "platform_admin", session.get("platform_admin_name"), "force_logout_school",
                  details=f"Forced logout for all of '{school['name']}'s users", school_id=school_id)
        conn.commit()
        flash(f"All of '{school['name']}'s staff and students will be signed out on their next action.", "success")
    conn.close()
    return redirect(url_for("platform_schools"))


@app.route("/activate", methods=["GET", "POST"])
@rate_limit(max_attempts=8, window_seconds=600)
def activate_school():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        code = request.form.get("code", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")

        conn = get_db()
        user = conn.execute("SELECT * FROM users WHERE username=? AND role='admin'", (username,)).fetchone()
        if not user:
            conn.close()
            flash("No pending school admin account found with that username.", "error")
            return render_template("activate.html")
        school = get_school(conn, user["school_id"])
        if school["activation_status"] == "active":
            conn.close()
            flash("This school is already active — please log in instead.", "error")
            return redirect(url_for("login"))
        if len(password) < 6:
            conn.close()
            flash("Password must be at least 6 characters.", "error")
            return render_template("activate.html")
        if password != confirm:
            conn.close()
            flash("Password and confirmation don't match.", "error")
            return render_template("activate.html")

        ok, reason = verify_activation_code(conn, school["id"], code)
        if not ok:
            conn.close()
            flash(reason, "error")
            return render_template("activate.html")

        conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(password), user["id"]))
        conn.execute(
            "UPDATE schools SET activation_status='active', activated_at=? WHERE id=?",
            (datetime.datetime.utcnow().isoformat(timespec="seconds"), school["id"]),
        )
        log_audit(conn, "admin", user["name"], "school_activated", details=f"'{school['name']}' activated", school_id=school["id"])
        conn.commit()
        conn.close()

        session.clear()
        session["user_id"] = user["id"]
        session["name"] = user["name"]
        session["role"] = user["role"]
        session["position"] = user["position"]
        session["school_id"] = user["school_id"]
        session["tenant_id"] = school["tenant_id"] if "tenant_id" in school.keys() else None
        session["school_code"] = school["school_code"] if "school_code" in school.keys() else None
        session["login_time"] = datetime.datetime.utcnow().isoformat(timespec="seconds")
        flash(f"Welcome! '{school['name']}' is now active — let's complete your first-time setup.", "success")
        return redirect(url_for("admin_first_login"))

    return render_template("activate.html")


@app.route("/platform/schools/export")
@platform_admin_required
def platform_schools_export():
    fmt = request.args.get("format", "csv")
    conn = get_db()
    schools = conn.execute(
        "SELECT s.*, "
        "(SELECT COUNT(*) FROM users u WHERE u.school_id=s.id AND u.role IN ('admin','sub_admin')) as admin_count, "
        "(SELECT COUNT(*) FROM users u WHERE u.school_id=s.id AND u.role='teacher') as teacher_count, "
        "(SELECT COUNT(*) FROM classes c WHERE c.school_id=s.id) as class_count, "
        "(SELECT COUNT(*) FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=s.id AND st.is_active=1) as student_count, "
        "(SELECT ac.code FROM activation_codes ac WHERE ac.school_id=s.id ORDER BY ac.id DESC LIMIT 1) as activation_code "
        "FROM schools s ORDER BY s.name"
    ).fetchall()
    conn.close()

    headers = ["School ID", "School", "Registered Email", "Activation Status", "Account Status",
               "Admins", "Teachers", "Classes", "Students", "Date Registered", "Date Activated"]
    rows = [
        [s["id"], s["name"], s["registered_email"] or "-",
         "Active" if s["activation_status"] == "active" else "Pending",
         "Archived" if s["is_archived"] else ("Suspended" if s["is_suspended"] else "Active"),
         s["admin_count"], s["teacher_count"], s["class_count"], s["student_count"],
         format_dmy(s["created_at"]), format_dmy(s["activated_at"]) if s["activated_at"] else "-"]
        for s in schools
    ]
    return _send_report(fmt, "Schools", headers, rows, "platform_schools_summary")


@app.route("/platform/schools/<int:school_id>/suspend", methods=["POST"])
@platform_admin_required
def platform_suspend_school(school_id):
    conn = get_db()
    school = get_school(conn, school_id)
    if school:
        conn.execute("UPDATE schools SET is_suspended=1 WHERE id=?", (school_id,))
        log_audit(conn, "platform_admin", session.get("platform_admin_name"), "suspend_school",
                  details=f"Suspended '{school['name']}'", school_id=school_id)
        conn.commit()
        flash(f"'{school['name']}' has been suspended. Its staff and students can no longer log in.", "success")
    conn.close()
    return redirect(url_for("platform_schools"))


@app.route("/platform/schools/<int:school_id>/activate", methods=["POST"])
@platform_admin_required
def platform_activate_school(school_id):
    conn = get_db()
    school = get_school(conn, school_id)
    if school:
        conn.execute("UPDATE schools SET is_suspended=0 WHERE id=?", (school_id,))
        log_audit(conn, "platform_admin", session.get("platform_admin_name"), "activate_school",
                  details=f"Activated '{school['name']}'", school_id=school_id)
        conn.commit()
        flash(f"'{school['name']}' has been reactivated.", "success")
    conn.close()
    return redirect(url_for("platform_schools"))


@app.route("/platform/schools/<int:school_id>/delete", methods=["POST"])
@platform_admin_required
def platform_delete_school(school_id):
    if request.form.get("confirm_text", "").strip().upper() != "DELETE":
        flash("You must type DELETE exactly to confirm.", "error")
        return redirect(url_for("platform_schools"))

    conn = get_db()
    school = get_school(conn, school_id)
    if not school:
        conn.close()
        flash("School not found.", "error")
        return redirect(url_for("platform_schools"))

    school_name = school["name"]
    class_ids = [r["id"] for r in conn.execute("SELECT id FROM classes WHERE school_id=?", (school_id,)).fetchall()]
    if class_ids:
        placeholders = ",".join("?" * len(class_ids))
        student_ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM students WHERE class_id IN ({placeholders})", class_ids
        ).fetchall()]
        if student_ids:
            sp = ",".join("?" * len(student_ids))
            conn.execute(f"DELETE FROM student_skill_ratings WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM student_term_info WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM score_history WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM scores WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM enrollments WHERE student_id IN ({sp})", student_ids)
            conn.execute(f"DELETE FROM students WHERE id IN ({sp})", student_ids)
        conn.execute(f"DELETE FROM class_subjects WHERE class_id IN ({placeholders})", class_ids)
        conn.execute(f"DELETE FROM timetable_entries WHERE class_id IN ({placeholders})", class_ids)
        conn.execute(f"DELETE FROM timetable_entries_v2 WHERE class_id IN ({placeholders})", class_ids)
        conn.execute(f"DELETE FROM classes WHERE id IN ({placeholders})", class_ids)
    conn.execute("DELETE FROM timetable_periods WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM subjects WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM skill_traits WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM grade_scale WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM grading_config WHERE school_id=?", (school_id,))
    term_ids = [r["id"] for r in conn.execute(
        "SELECT terms.id FROM terms JOIN sessions ON sessions.id=terms.session_id WHERE sessions.school_id=?",
        (school_id,),
    ).fetchall()]
    if term_ids:
        tp = ",".join("?" * len(term_ids))
        conn.execute(f"DELETE FROM terms WHERE id IN ({tp})", term_ids)
    conn.execute("DELETE FROM sessions WHERE school_id=?", (school_id,))
    conn.execute("DELETE FROM users WHERE school_id=?", (school_id,))
    if school["logo_filename"]:
        _storage_delete(NS_LOGOS, school["logo_filename"])
    conn.execute("DELETE FROM schools WHERE id=?", (school_id,))
    log_audit(conn, "platform_admin", session.get("platform_admin_name"), "delete_school",
              details=f"Permanently deleted '{school_name}'", school_id=None)
    conn.commit()
    conn.close()
    flash(f"'{school_name}' and all its data have been permanently deleted.", "success")
    return redirect(url_for("platform_schools"))


@app.route("/platform/users")
@platform_admin_required
def platform_users():
    conn = get_db()
    school_filter = request.args.get("school_id", type=int)
    schools = conn.execute("SELECT * FROM schools ORDER BY name").fetchall()
    query = (
        "SELECT u.*, s.name as school_name FROM users u JOIN schools s ON s.id=u.school_id"
    )
    params = ()
    if school_filter:
        query += " WHERE u.school_id=?"
        params = (school_filter,)
    query += " ORDER BY s.name, u.role, u.name"
    users = conn.execute(query, params).fetchall()
    conn.close()
    return render_template("platform_users.html", users=users, schools=schools, school_filter=school_filter)


@app.route("/platform/users/<int:user_id>/reset_password", methods=["POST"])
@platform_admin_required
def platform_reset_user_password(user_id):
    conn = get_db()
    user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    if not user:
        conn.close()
        flash("User not found.", "error")
        return redirect(url_for("platform_users"))
    new_password = secrets.token_urlsafe(6)
    conn.execute("UPDATE users SET password_hash=? WHERE id=?", (generate_password_hash(new_password), user_id))
    log_audit(conn, "platform_admin", session.get("platform_admin_name"), "reset_user_password",
              details=f"Reset password for {user['name']} ({user['username']})", school_id=user["school_id"])
    conn.commit()
    conn.close()
    flash(f"Password reset for {user['name']} (username: {user['username']}). New temporary password: {new_password}", "success")
    return redirect(url_for("platform_users"))


@app.route("/platform/backups")
@platform_admin_required
def platform_backups():
    """Super Admin backup dashboard. Shows metadata only; never exposes database contents."""
    import os as _os
    import sqlite3 as _sqlite3
    import backup_db as _backup_db
    import backup_routes as _backup_routes
    dest = _backup_db.db.INSTANCE_DIR + "/backups"
    _os.makedirs(dest, exist_ok=True)
    files=[]
    for name in sorted(_os.listdir(dest), reverse=True):
        if not (name.startswith("school-") and name.endswith(".db")): continue
        path=_os.path.join(dest,name)
        try:
            size=_os.path.getsize(path)
            c=_sqlite3.connect(path, timeout=10)
            integrity=c.execute("PRAGMA integrity_check").fetchone()[0]
            schools=c.execute("SELECT COUNT(*) FROM schools").fetchone()[0]
            c.close()
            status="OK" if integrity=="ok" else "FAILED"
        except Exception:
            size=0; schools=0; status="FAILED"
        files.append({"name":name,"size":size,"schools":schools,"status":status})
    return render_template("platform_backups.html", bk=_backup_routes.dashboard_context(), legacy=files)


@app.route("/platform/backups/create", methods=["POST"])
@platform_admin_required
def platform_backup_create():
    """Manual backup: runs in the background (snapshot, verify, upload to R2, confirm) so the request returns at once."""
    import backup_routes as _backup_routes
    try:
        if _backup_routes.start_manual_backup():
            flash("Backup started. It is verified and uploaded in the background; this page shows the result.", "success")
        else:
            flash("A backup or restore is already running.", "error")
    except Exception as exc:
        flash(f"Backup could not be started: {_backup_service.redact(exc)}", "error")
    return redirect(url_for("platform_backups"))


@app.route("/platform/backups/download/<path:name>")
@platform_admin_required
def platform_backup_download(name):
    import os as _os
    from flask import send_from_directory
    import backup_db as _backup_db
    if not (name.startswith("school-") and name.endswith(".db") and _os.path.basename(name)==name):
        abort(404)
    dest=_backup_db.db.INSTANCE_DIR + "/backups"
    path=_os.path.join(dest,name)
    if not _os.path.isfile(path): abort(404)
    log_audit(get_db(), "platform_admin", session.get("platform_admin_name"), "database_backup_downloaded", details="Backup file downloaded")
    return send_from_directory(dest, name, as_attachment=True)


@app.route("/platform/audit")
@platform_admin_required
def platform_audit():
    conn = get_db()
    logs = conn.execute(
        "SELECT audit_log.*, schools.name as school_name FROM audit_log "
        "LEFT JOIN schools ON schools.id = audit_log.school_id "
        "ORDER BY audit_log.id DESC LIMIT 200"
    ).fetchall()
    conn.close()
    return render_template("platform_audit.html", logs=logs)


@app.route("/platform/security-audit")
@platform_admin_required
def platform_security_audit():
    conn = get_db()
    report = run_security_audit(conn)
    conn.close()
    return render_template("platform_security_audit.html", report=report)


@app.route("/admin/roles/<int:assignment_id>/scope", methods=["POST"])
@login_required("admin")
def admin_role_scope(assignment_id):
    conn=get_db(); sid=current_school_id()
    ra=conn.execute("SELECT * FROM role_assignments WHERE id=? AND school_id=?",(assignment_id,sid)).fetchone()
    if not ra:
        conn.close(); flash("Role assignment not found.","error"); return redirect(url_for("admin_roles"))
    level=request.form.get("school_level","All").strip(); department=request.form.get("department","").strip() or None
    class_id=request.form.get("class_id",type=int); class_arm=request.form.get("class_arm","").strip() or None
    subject_id=request.form.get("subject_id",type=int); start_date=request.form.get("start_date","").strip() or None
    end_date=request.form.get("end_date","").strip() or None
    conn.execute("UPDATE role_assignments SET school_level=?,department=?,class_id=?,class_arm=?,subject_id=?,start_date=?,end_date=?,is_temporary=?,updated_at=CURRENT_TIMESTAMP WHERE id=? AND school_id=?",(level,department,class_id,class_arm,subject_id,start_date,end_date,1 if end_date else 0,assignment_id,sid))
    new_scope=f"level={level}; department={department or '*'}; class={class_id or '*'}; arm={class_arm or '*'}; subject={subject_id or '*'}"
    old_scope=f"level={ra['school_level']}; department={ra['department'] or '*'}; class={ra['class_id'] or '*'}; arm={ra['class_arm'] or '*'}; subject={ra['subject_id'] or '*'}"
    conn.execute("INSERT INTO role_assignment_audit (assignment_id,user_id,school_id,actor_user_id,actor_name,action,previous_role,new_role,previous_scope,new_scope,approval_status,reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",(assignment_id,ra['user_id'],sid,session['user_id'],session.get('name'),'scope_changed',ra['role'],ra['role'],old_scope,new_scope,'approved','Scope updated by School Admin'))
    conn.commit(); conn.close(); flash("Role scope updated.","success"); return redirect(url_for("admin_roles"))

@app.route("/admin/roles/<int:assignment_id>/permissions", methods=["POST"])
@login_required("admin")
def admin_role_permissions(assignment_id):
    conn=get_db(); sid=current_school_id()
    ra=conn.execute("SELECT * FROM role_assignments WHERE id=? AND school_id=?",(assignment_id,sid)).fetchone()
    if not ra:
        conn.close(); flash("Role assignment not found.","error"); return redirect(url_for("admin_roles"))
    allowed=set(ROLE_CATALOG.get(ra['role'],[])); requested=set(request.form.getlist('permissions')) & allowed
    conn.execute("DELETE FROM role_assignment_permissions WHERE assignment_id=?",(assignment_id,))
    for perm in sorted(requested): conn.execute("INSERT INTO role_assignment_permissions (assignment_id,permission,granted) VALUES (?,?,1)",(assignment_id,perm))
    conn.execute("INSERT INTO role_assignment_audit (assignment_id,user_id,school_id,actor_user_id,actor_name,action,previous_role,new_role,approval_status,reason) VALUES (?,?,?,?,?,?,?,?,?,?)",(assignment_id,ra['user_id'],sid,session['user_id'],session.get('name'),'permissions_changed',ra['role'],ra['role'],'approved','Permissions updated by School Admin'))
    conn.commit(); conn.close(); flash("Permissions updated.","success"); return redirect(url_for("admin_roles"))

@app.route("/platform/roles")
@platform_admin_required
def platform_roles():
    conn = get_db()
    rows = conn.execute("""
        SELECT ra.*, u.name AS user_name, u.username, s.name AS school_name,
               s.school_code, s.tenant_id
        FROM role_assignments ra
        JOIN users u ON u.id=ra.user_id
        JOIN schools s ON s.id=ra.school_id
        ORDER BY ra.id DESC
    """).fetchall()
    schools = conn.execute("SELECT id,name FROM schools ORDER BY name").fetchall()
    conn.close()
    return render_template("platform_roles.html", assignments=rows, schools=schools,
                           roles=assignable_roles(), levels=SCHOOL_LEVELS, ROLE_CATALOG=ROLE_CATALOG)

@app.route("/platform/roles/new", methods=["GET","POST"])
@platform_admin_required
def platform_role_new():
    conn = get_db()
    if request.method == "POST":
        user_id = request.form.get("user_id", type=int)
        school_id = request.form.get("school_id", type=int)
        role = request.form.get("role","").strip()
        level = request.form.get("school_level","All").strip()
        reason = request.form.get("reason","").strip()
        if not user_id or not school_id or role not in ROLE_CATALOG or role == "School Admin" or level not in SCHOOL_LEVELS:
            flash("Select a valid user, school, role and school level.", "error")
            users = conn.execute("SELECT id,name,username,school_id FROM users WHERE school_id=? ORDER BY name",(school_id or 0,)).fetchall()
            schools = conn.execute("SELECT id,name FROM schools ORDER BY name").fetchall()
            conn.close()
            return render_template("platform_role_form.html", users=users, schools=schools, roles=assignable_roles(), levels=SCHOOL_LEVELS)
        user = conn.execute("SELECT * FROM users WHERE id=? AND school_id=?", (user_id, school_id)).fetchone()
        school = conn.execute("SELECT * FROM schools WHERE id=?", (school_id,)).fetchone()
        if not user or not school:
            flash("User does not belong to the selected school.", "error")
        else:
            cur = insert_execute(conn, """
                INSERT INTO role_assignments
                (user_id, school_id, tenant_id, school_level, role, status, requested_by, approved_by, approved_at, reason)
                VALUES (?,?,?,?,?,'active',?,?,CURRENT_TIMESTAMP,?)
            """, (user_id, school_id, school["tenant_id"], level, role,
                  None, session.get("platform_admin_id"), reason or "Assigned by Super Admin"))
            aid = cur.lastrowid
            for perm in ROLE_CATALOG[role]:
                conn.execute("INSERT INTO role_assignment_permissions (assignment_id,permission) VALUES (?,?)",(aid,perm))
            conn.execute("""
                INSERT INTO role_assignment_audit
                (assignment_id,user_id,school_id,actor_user_id,actor_name,action,new_role,new_scope,approval_status,reason)
                VALUES (?,?,?,?,?,?,?,?,?,?)
            """,(aid,user_id,school_id,None,session.get("platform_admin_name"),"assigned",role,level,"approved",reason))
            log_audit(conn, "platform_admin", session.get("platform_admin_name"), "role_assigned",
                      f"{user['name']} → {role} ({level})", school_id)
            conn.commit()
            flash("Role assigned successfully.", "success")
            conn.close()
            return redirect(url_for("platform_roles"))
    school_id = request.args.get("school_id", type=int)
    schools = conn.execute("SELECT id,name FROM schools ORDER BY name").fetchall()
    users = conn.execute(
        "SELECT id,name,username,school_id FROM users WHERE (? IS NULL OR school_id=?) ORDER BY name",
        (school_id,school_id)
    ).fetchall()
    conn.close()
    return render_template("platform_role_form.html", users=users, schools=schools,
                           roles=assignable_roles(), levels=SCHOOL_LEVELS, selected_school=school_id)

@app.route("/platform/roles/<int:assignment_id>/revoke", methods=["POST"])
@platform_admin_required
def platform_role_revoke(assignment_id):
    conn = get_db()
    ra = conn.execute("SELECT * FROM role_assignments WHERE id=?", (assignment_id,)).fetchone()
    if not ra:
        conn.close(); flash("Role assignment not found.", "error"); return redirect(url_for("platform_roles"))
    conn.execute("UPDATE role_assignments SET status='revoked', updated_at=CURRENT_TIMESTAMP WHERE id=?", (assignment_id,))
    conn.execute("""
        INSERT INTO role_assignment_audit
        (assignment_id,user_id,school_id,actor_name,action,previous_role,previous_scope,approval_status,reason)
        VALUES (?,?,?,?,?,?,?,?,?)
    """,(assignment_id,ra["user_id"],ra["school_id"],session.get("platform_admin_name"),
        "revoked",ra["role"],ra["school_level"],"approved","Revoked by Super Admin"))
    log_audit(conn, "platform_admin", session.get("platform_admin_name"), "role_revoked", ra["role"], ra["school_id"])
    conn.commit(); conn.close()
    flash("Role assignment revoked.", "success")
    return redirect(url_for("platform_roles"))

@app.route("/admin/roles")
@login_required("admin","sub_admin")
def admin_roles():
    conn = get_db()
    sid = current_school_id()
    users = conn.execute("SELECT id,name,username,role FROM users WHERE school_id=? ORDER BY name",(sid,)).fetchall()
    assignments = conn.execute("""
        SELECT ra.*, u.name AS user_name
        FROM role_assignments ra JOIN users u ON u.id=ra.user_id
        WHERE ra.school_id=? ORDER BY ra.id DESC
    """,(sid,)).fetchall()
    conn.close()
    return render_template("admin_roles.html", users=users, assignments=assignments,
                           roles=assignable_roles(), levels=SCHOOL_LEVELS)

@app.route("/admin/roles", methods=["POST"])
@login_required("admin")
def admin_role_assign():
    conn = get_db(); sid = current_school_id()
    user_id = request.form.get("user_id",type=int)
    role = request.form.get("role","").strip()
    level = request.form.get("school_level","All").strip()
    reason = request.form.get("reason","").strip()
    if not user_id or role not in ROLE_CATALOG or level not in SCHOOL_LEVELS:
        conn.close(); flash("Invalid role assignment.", "error"); return redirect(url_for("admin_roles"))
    if role in ("School Admin",):
        conn.close(); flash("School Admin is controlled by the platform and cannot be assigned here.", "error"); return redirect(url_for("admin_roles"))
    user = conn.execute("SELECT * FROM users WHERE id=? AND school_id=?",(user_id,sid)).fetchone()
    school = conn.execute("SELECT * FROM schools WHERE id=?",(sid,)).fetchone()
    if not user:
        conn.close(); flash("User not found in your school.", "error"); return redirect(url_for("admin_roles"))
    cur = insert_execute(conn, """
        INSERT INTO role_assignments
        (user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at,reason)
        VALUES (?,?,?,?,?,'active',?,?,CURRENT_TIMESTAMP,?)
    """,(user_id,sid,school["tenant_id"],level,role,session["user_id"],session["user_id"],reason or "Assigned by School Admin"))
    aid=cur.lastrowid
    for perm in ROLE_CATALOG[role]:
        conn.execute("INSERT INTO role_assignment_permissions (assignment_id,permission) VALUES (?,?)",(aid,perm))
    conn.execute("""
        INSERT INTO role_assignment_audit
        (assignment_id,user_id,school_id,actor_user_id,actor_name,action,new_role,new_scope,approval_status,reason)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """,(aid,user_id,sid,session["user_id"],session.get("name"),"assigned",role,level,"approved",reason))
    conn.commit(); conn.close()
    flash("Role assigned.", "success")
    return redirect(url_for("admin_roles"))

@app.route("/admin/roles/<int:assignment_id>/revoke", methods=["POST"])
@login_required("admin")
def admin_role_revoke(assignment_id):
    conn=get_db(); sid=current_school_id()
    ra=conn.execute("SELECT * FROM role_assignments WHERE id=? AND school_id=?",(assignment_id,sid)).fetchone()
    if not ra:
        conn.close(); flash("Role assignment not found.", "error"); return redirect(url_for("admin_roles"))
    conn.execute("UPDATE role_assignments SET status='revoked',updated_at=CURRENT_TIMESTAMP WHERE id=?",(assignment_id,))
    conn.execute("""
        INSERT INTO role_assignment_audit
        (assignment_id,user_id,school_id,actor_user_id,actor_name,action,previous_role,previous_scope,approval_status,reason)
        VALUES (?,?,?,?,?,?,?,?,?,?)
    """,(assignment_id,ra["user_id"],sid,session["user_id"],session.get("name"),"revoked",ra["role"],ra["school_level"],"approved","Revoked by School Admin"))
    conn.commit(); conn.close()
    flash("Role revoked.", "success"); return redirect(url_for("admin_roles"))


@app.route("/platform/notifications", methods=["GET", "POST"])
@platform_admin_required
def platform_notifications():
    conn = get_db()
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        message = request.form.get("message", "").strip()
        target_role = request.form.get("target_role", "all")
        if target_role not in ("all", "admin", "teacher", "student", "parent"):
            target_role = "all"
        school_id = request.form.get("school_id") or None  # blank = all schools

        if not title or not message:
            flash("Please fill in both a title and a message.", "error")
        else:
            conn.execute(
                "INSERT INTO notifications (sender_label, school_id, target_role, title, message) VALUES (?,?,?,?,?)",
                (f"Platform Admin: {session.get('platform_admin_name')}", school_id, target_role, title, message),
            )
            school_row = get_school(conn, school_id) if school_id else None
            log_audit(
                conn, "platform_admin", session.get("platform_admin_name"), "send_notification",
                details=f"'{title}' to {target_role} in {school_row['name'] if school_row else 'ALL schools'}",
                school_id=school_id,
            )
            conn.commit()
            flash("Notification sent.", "success")
            conn.close()
            return redirect(url_for("platform_notifications"))

    schools = conn.execute("SELECT * FROM schools ORDER BY name").fetchall()
    sent = conn.execute(
        "SELECT n.*, s.name as school_name FROM notifications n LEFT JOIN schools s ON s.id=n.school_id "
        "ORDER BY n.id DESC LIMIT 100"
    ).fetchall()
    conn.close()
    return render_template("platform_notifications.html", schools=schools, sent=sent)


# ---------- AI layer / architecture UI ----------
def _ai_settings(conn, sid):
    row=conn.execute("SELECT * FROM school_ai_settings WHERE school_id=?",(sid,)).fetchone()
    if not row:
        conn.execute("INSERT INTO school_ai_settings(school_id) VALUES (?)",(sid,)); conn.commit(); row=conn.execute("SELECT * FROM school_ai_settings WHERE school_id=?",(sid,)).fetchone()
    return row

def _ai_consent(conn, student_id):
    r=conn.execute("SELECT status FROM student_ai_consent WHERE student_id=? AND school_id=?",(student_id,current_school_id())).fetchone()
    return (r["status"]=="granted" if r else False),(r["status"] if r else "pending")

def _ai_log(conn,feature,action,student_id=None,consent_status=None,scope="minimal",request_summary="",output_summary=""):
    conn.execute("INSERT INTO ai_audit_log(school_id,user_id,feature,student_id,consent_status,data_scope,action,request_summary,output_summary) VALUES (?,?,?,?,?,?,?,?,?)",(current_school_id(),session.get("user_id"),feature,student_id,consent_status,scope,action,request_summary[:500],output_summary[:1000])); conn.commit()


def _ai_teacher_allowed(conn, student_id):
    if session.get("role") != "teacher": return True
    row=conn.execute("SELECT class_id FROM students WHERE id=?",(student_id,)).fetchone()
    return bool(row and can_view_class_results(conn,session.get("role"),session.get("position"),session["user_id"],row["class_id"]))

def _ai_rows(conn,student_id,term_id):
    return conn.execute("SELECT sc.*,sub.name subject_name FROM scores sc JOIN subjects sub ON sub.id=sc.subject_id JOIN students st ON st.id=sc.student_id JOIN classes c ON c.id=st.class_id WHERE sc.student_id=? AND sc.term_id=? AND c.school_id=?",(student_id,term_id,current_school_id())).fetchall()

def _att(conn,student_id,term_id):
    r=conn.execute("SELECT COUNT(*) n,SUM(CASE WHEN status='present' THEN 1 ELSE 0 END) p FROM attendance_records WHERE student_id=? AND term_id=?",(student_id,term_id)).fetchone(); return (r["p"] or 0)/(r["n"] or 1)*100 if r["n"] else None

def _prev_term(conn,term):
    return conn.execute("SELECT t.*,s.name session_name FROM terms t JOIN sessions s ON s.id=t.session_id WHERE t.session_id=? AND t.id<? ORDER BY t.id DESC LIMIT 1",(term["session_id"],term["id"])).fetchone() if term else None

@app.route("/ai")
@login_required("admin","sub_admin","teacher")
def ai_command_center():
    conn=get_db(); sid=current_school_id(); term=current_term(conn); settings=_ai_settings(conn,sid); recent=conn.execute("SELECT * FROM ai_outputs WHERE school_id=? ORDER BY id DESC LIMIT 8",(sid,)).fetchall(); conn.close()
    return render_template("ai_command_center.html",ai_settings=settings,term=term,recent=recent,provider_configured=ai_provider_configured())

@app.route("/ai/settings",methods=["GET","POST"])
@login_required("admin","sub_admin")
def ai_settings_page():
    conn=get_db(); sid=current_school_id(); settings=_ai_settings(conn,sid)
    if request.method=="POST":
        names=["result_analysis","teacher_comments","principal_comments","performance_alerts","ai_tutor","learning_materials","result_assistant"]; vals=[1 if request.form.get(n) else 0 for n in names]
        try: retention=max(30,min(int(request.form.get("retention_days") or 365),3650))
        except ValueError: retention=365
        conn.execute("UPDATE school_ai_settings SET enabled=?,process_student_data=?,result_analysis=?,teacher_comments=?,principal_comments=?,performance_alerts=?,ai_tutor=?,learning_materials=?,result_assistant=?,retention_days=?,updated_by=?,updated_at=CURRENT_TIMESTAMP WHERE school_id=?",(1 if request.form.get("enabled") else 0,1 if request.form.get("process_student_data") else 0,*vals,retention,session["user_id"],sid)); _ai_log(conn,"privacy","settings_updated",scope="school"); conn.close(); flash("AI privacy settings saved.","success"); return redirect(url_for("ai_settings_page"))
    cons=conn.execute("SELECT status,COUNT(*) c FROM student_ai_consent WHERE school_id=? GROUP BY status",(sid,)).fetchall(); audit=conn.execute("SELECT * FROM ai_audit_log WHERE school_id=? ORDER BY id DESC LIMIT 25",(sid,)).fetchall(); conn.close(); return render_template("ai_privacy.html",ai_settings=settings,consent_counts={r["status"]:r["c"] for r in cons},audit=audit,provider_configured=ai_provider_configured())

CONSENT_RELATIONSHIPS = ["Parent", "Guardian", "Student (adult)", "School representative"]


def record_ai_consent(conn, school_id, student_id, status, consenting_name, relationship, notes, actor_type, actor_id, actor_name, policy_version="1.0"):
    """Single writer for AI consent: updates the current record AND appends a history event, in one transaction."""
    prev = conn.execute("SELECT status FROM student_ai_consent WHERE student_id=? AND school_id=?", (student_id, school_id)).fetchone()
    previous = prev["status"] if prev else "pending"
    tenant = conn.execute("SELECT tenant_id FROM schools WHERE id=?", (school_id,)).fetchone()
    conn.execute(
        "INSERT INTO student_ai_consent(student_id,school_id,status,granted_by_type,granted_by_id,policy_version,granted_at,withdrawn_at,notes,granted_by_name,relationship,recorded_by,recorded_at) "
        "VALUES (?,?,?,?,?,?,CASE WHEN ?='granted' THEN CURRENT_TIMESTAMP END,CASE WHEN ?='withdrawn' THEN CURRENT_TIMESTAMP END,?,?,?,?,CURRENT_TIMESTAMP) "
        "ON CONFLICT(student_id) DO UPDATE SET status=excluded.status,granted_by_type=excluded.granted_by_type,granted_by_id=excluded.granted_by_id,"
        "policy_version=excluded.policy_version,granted_at=CASE WHEN excluded.status='granted' THEN excluded.granted_at ELSE student_ai_consent.granted_at END,"
        "withdrawn_at=CASE WHEN excluded.status='withdrawn' THEN excluded.withdrawn_at ELSE student_ai_consent.withdrawn_at END,notes=excluded.notes,"
        "granted_by_name=excluded.granted_by_name,relationship=excluded.relationship,recorded_by=excluded.recorded_by,recorded_at=excluded.recorded_at",
        (student_id, school_id, status, actor_type, actor_id, policy_version, status, status, notes, consenting_name, relationship, actor_id))
    conn.execute(
        "INSERT INTO student_ai_consent_events(school_id,tenant_id,student_id,previous_status,new_status,consenting_name,relationship,policy_version,notes,recorded_by_type,recorded_by_id,recorded_by_name) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (school_id, tenant["tenant_id"] if tenant else None, student_id, previous, status, consenting_name, relationship, policy_version, notes, actor_type, actor_id, actor_name))
    _ai_log(conn, "privacy", "consent_changed", student_id, status, scope="student",
            request_summary=f"{previous} -> {status} by {actor_name or actor_type}" + (f" (consent from {consenting_name}, {relationship})" if consenting_name else ""))
    return previous


def _ai_consent_bulk(conn, sid):
    """Admin-wide consent management: apply one status to many students at once (e.g. a batch
    of paper consent forms collected at the start of term, or a school-wide policy change),
    instead of clicking Save once per student. Every student touched still gets their own
    row in `record_ai_consent`'s history — this is a convenience for applying the SAME change
    to many students in one submit, not a separate/weaker code path."""
    student_ids = [i for i in request.form.getlist("student_ids", type=int) if i]
    status = (request.form.get("bulk_status") or "").strip()
    name = re.sub(r"\s+", " ", (request.form.get("bulk_consenting_name") or "").strip())[:120]
    relationship = (request.form.get("bulk_relationship") or "").strip()
    notes = (request.form.get("bulk_notes") or "").strip()[:300]
    if not student_ids:
        conn.close(); flash("Select at least one student first.", "error")
        return redirect(url_for("ai_consent"))
    if status not in ("pending", "granted", "withdrawn"):
        conn.close(); flash("Choose a valid consent status.", "error")
        return redirect(url_for("ai_consent"))
    if status == "granted" and (not name or relationship not in CONSENT_RELATIONSHIPS):
        conn.close()
        flash("To record consent in bulk, enter who gave it and their relationship "
              "(use 'School representative' for paper forms already collected and being logged together).", "error")
        return redirect(url_for("ai_consent"))
    # Tenant isolation: only student ids that genuinely belong to this school are touched,
    # whatever ids were posted.
    ph = ",".join("?" * len(student_ids))
    valid_ids = [r["id"] for r in conn.execute(
        f"SELECT st.id FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=? AND st.id IN ({ph})",
        (sid, *student_ids)).fetchall()]
    changed = 0
    try:
        for student_id in valid_ids:
            current = conn.execute("SELECT status FROM student_ai_consent WHERE student_id=? AND school_id=?", (student_id, sid)).fetchone()
            if (current["status"] if current else "pending") == status:
                continue  # already that status — not touched, not counted, not re-logged
            record_ai_consent(conn, sid, student_id, status, name if status == "granted" else None,
                               relationship if status == "granted" else None, notes,
                               "school_admin", session["user_id"], session.get("name"))
            changed += 1
        if changed:
            log_audit(conn, session.get("role"), session.get("name"), "ai_consent_bulk_changed",
                       f"{changed} student(s) -> {status}" + (f" ({len(valid_ids) - changed} already '{status}')" if len(valid_ids) > changed else ""),
                       school_id=sid)
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback(); conn.close(); app.logger.exception("Bulk AI consent could not be saved")
        flash("The bulk update could not be saved. Nothing was changed - please try again or contact support.", "error")
        return redirect(url_for("ai_consent"))
    conn.close()
    skipped = len(student_ids) - len(valid_ids)
    msg = f"Consent set to '{status}' for {changed} student(s)." if changed else "No changes were needed — the selected students already had that status."
    if skipped:
        msg += f" ({skipped} selected id(s) were not in your school and were ignored.)"
    flash(msg, "success" if changed else "info")
    return redirect(url_for("ai_consent"))


@app.route("/ai/consent", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def ai_consent():
    conn = get_db(); sid = current_school_id()
    if request.method == "POST":
        if request.form.get("bulk") == "1":
            return _ai_consent_bulk(conn, sid)
        student_id = request.form.get("student_id", type=int)
        status = (request.form.get("status") or "").strip()
        name = re.sub(r"\s+", " ", (request.form.get("consenting_name") or "").strip())[:120]
        relationship = (request.form.get("relationship") or "").strip()
        notes = (request.form.get("notes") or "").strip()[:300]
        student = conn.execute("SELECT st.id, st.first_name, st.last_name FROM students st JOIN classes c ON c.id=st.class_id "
                               "WHERE st.id=? AND c.school_id=?", (student_id, sid)).fetchone() if student_id else None
        error = None
        if not student:
            error = "Student not found in your school."
        elif status not in ("pending", "granted", "withdrawn"):
            error = "Choose a valid consent status."
        elif status == "granted" and (not name or relationship not in CONSENT_RELATIONSHIPS):
            error = "To record consent, enter the name of the person who gave it and choose their relationship to the student."
        if error:
            conn.close(); flash(error, "error"); return redirect(url_for("ai_consent"))
        current = conn.execute("SELECT status FROM student_ai_consent WHERE student_id=? AND school_id=?", (student_id, sid)).fetchone()
        if (current["status"] if current else "pending") == status:
            conn.close(); flash(f"Consent for {student['first_name']} {student['last_name']} is already '{status}'. Nothing was changed.", "info")
            return redirect(url_for("ai_consent"))
        try:
            record_ai_consent(conn, sid, student_id, status, name if status == "granted" else None, relationship if status == "granted" else None,
                              notes, "school_admin", session["user_id"], session.get("name"))
            log_audit(conn, session.get("role"), session.get("name"), "ai_consent_changed", f"student {student_id}: {status}", school_id=sid)
            conn.commit()
        except Exception:
            conn.rollback(); conn.close(); app.logger.exception("AI consent could not be saved")
            flash("The consent could not be saved. Nothing was changed - please try again or contact support.", "error")
            return redirect(url_for("ai_consent"))
        conn.close()
        flash(f"Consent for {student['first_name']} {student['last_name']} saved as '{status}'.", "success")
        return redirect(url_for("ai_consent"))
    students = conn.execute(
        "SELECT st.id,st.first_name,st.last_name,c.name class_name,COALESCE(a.status,'pending') consent_status,a.granted_by_name,a.relationship,a.recorded_at "
        "FROM students st JOIN classes c ON c.id=st.class_id LEFT JOIN student_ai_consent a ON a.student_id=st.id AND a.school_id=? "
        "WHERE c.school_id=? AND st.is_active=1 ORDER BY c.name,st.last_name", (sid, sid)).fetchall()
    history = conn.execute("SELECT e.*, s.first_name, s.last_name FROM student_ai_consent_events e JOIN students s ON s.id=e.student_id "
                           "WHERE e.school_id=? ORDER BY e.id DESC LIMIT 25", (sid,)).fetchall()
    class_names = [r["name"] for r in conn.execute("SELECT DISTINCT name FROM classes WHERE school_id=? ORDER BY name", (sid,)).fetchall()]
    conn.close()
    return render_template("ai_consent.html", students=students, history=history, relationships=CONSENT_RELATIONSHIPS, class_names=class_names)


@app.route("/ai/result-analysis")
@login_required("admin","sub_admin","teacher")
def ai_result_analysis():
    conn=get_db(); sid=current_school_id(); students=conn.execute("SELECT st.id,st.first_name,st.last_name,c.name class_name FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=? AND st.is_active=1 ORDER BY c.name,st.last_name",(sid,)).fetchall(); terms=conn.execute("SELECT t.*,s.name session_name FROM terms t JOIN sessions s ON s.id=t.session_id WHERE s.school_id=? ORDER BY t.id DESC",(sid,)).fetchall(); conn.close(); return render_template("ai_result_analysis.html",students=students,terms=terms)

@app.route("/ai/analyze",methods=["POST"])
@login_required("admin","sub_admin","teacher")
def ai_analyze():
    conn=get_db(); sid=current_school_id(); student_id=request.form.get("student_id",type=int); term=resolve_term(conn,request.form.get("term_id",type=int)); student=conn.execute("SELECT st.*,c.name class_name FROM students st JOIN classes c ON c.id=st.class_id WHERE st.id=? AND c.school_id=?",(student_id,sid)).fetchone(); settings=_ai_settings(conn,sid); allowed,cs=_ai_consent(conn,student_id)
    if not student or not term: conn.close(); flash("Student or term not found.","error"); return redirect(url_for("ai_command_center"))
    if session.get("role")=="teacher" and not can_view_class_results(conn,session.get("role"),session.get("position"),session["user_id"],student["class_id"]): conn.close(); flash("You are not authorized for this student.","error"); return redirect(url_for("ai_command_center"))
    if not(settings["enabled"] and settings["process_student_data"] and settings["result_analysis"] and allowed): _ai_log(conn,"result_analysis","blocked",student_id,cs,scope="student",request_summary="Blocked by settings/consent"); conn.close(); flash("Enable AI processing and grant the required student consent first.","error"); return redirect(url_for("ai_command_center"))
    rows=_ai_rows(conn,student_id,term["id"]); prev=_prev_term(conn,term); old=_ai_rows(conn,student_id,prev["id"]) if prev else []; analysis=compare_analysis(rows,old); att=_att(conn,student_id,term["id"])
    facts={"student_ref":str(student_id),"term":term["id"],"average":round(analysis["average"],1),"trend":analysis["trend"],"strengths":analysis["strengths"],"support_areas":analysis["weaknesses"],"attendance":round(att,1) if att is not None else None}
    provider_text,_=ai_provider_generate("You are a school performance analyst. Use only the supplied facts. Do not infer diagnoses, promotion, exclusion, discipline or sensitive traits. Produce a concise factual analysis with strengths, support areas and trend. Do not include the student's name or invent facts.",json.dumps(facts),max_tokens=450)
    text=provider_text or f"Overall performance: {analysis['average']:.1f}%. Trend: {analysis['trend']}. Strengths: {', '.join(analysis['strengths']) or 'None above 60% yet'}. Areas for support: {', '.join(analysis['weaknesses']) or 'No subject below 50%'}."+(f" Attendance: {att:.0f}%." if att is not None else "")
    out=insert_execute(conn, "INSERT INTO ai_outputs(school_id,feature,student_id,term_id,class_id,status,output_text,generated_by) VALUES (?,?,?,?,?,?,?,?)",(sid,"result_analysis",student_id,term["id"],student["class_id"],"draft",text,session["user_id"])); _ai_log(conn,"result_analysis","generated",student_id,cs,scope="student",request_summary=f"Term {term['id']}",output_summary=text); conn.close(); return redirect(url_for("ai_output_detail",output_id=out.lastrowid))

@app.route("/ai/output/<int:output_id>")
@login_required("admin","sub_admin","teacher")
def ai_output_detail(output_id):
    conn=get_db(); out=conn.execute("SELECT * FROM ai_outputs WHERE id=? AND school_id=?",(output_id,current_school_id())).fetchone();
    if not out:
        conn.close(); flash("AI output not found.","error"); return redirect(url_for("ai_command_center"))
    student=conn.execute("SELECT st.*,c.name class_name FROM students st JOIN classes c ON c.id=st.class_id WHERE st.id=? AND c.school_id=?",(out["student_id"],current_school_id())).fetchone() if out["student_id"] else None
    if out["student_id"] and not _ai_teacher_allowed(conn,out["student_id"]):
        conn.close(); flash("You are not authorized to view this AI output.","error"); return redirect(url_for("ai_command_center"))
    conn.close()
    return render_template("ai_output.html",output=out,student=student)

@app.route("/ai/output/<int:output_id>/review",methods=["POST"])
@login_required("admin","sub_admin","teacher")
def ai_output_review(output_id):
    action=request.form.get("action"); action=action if action in ("approved","rejected") else "rejected"; conn=get_db(); out=conn.execute("SELECT * FROM ai_outputs WHERE id=? AND school_id=?",(output_id,current_school_id())).fetchone()
    if not out: conn.close(); flash("AI output not found.","error"); return redirect(url_for("ai_command_center"))
    if out["student_id"] and not _ai_teacher_allowed(conn,out["student_id"]): conn.close(); flash("You are not authorized to review this AI output.","error"); return redirect(url_for("ai_command_center"))
    text=request.form.get("output_text","").strip() or out["output_text"]; conn.execute("UPDATE ai_outputs SET output_text=?,status=?,reviewed_by=?,reviewed_at=CURRENT_TIMESTAMP,updated_at=CURRENT_TIMESTAMP WHERE id=?",(text,action,session["user_id"],output_id)); _ai_log(conn,out["feature"],f"output_{action}",out["student_id"],None,scope="student",request_summary=f"Review {output_id}",output_summary=text); conn.close(); flash("AI draft reviewed.","success"); return redirect(url_for("ai_output_detail",output_id=output_id))

@app.route("/ai/comments",methods=["GET","POST"])
@login_required("admin","sub_admin","teacher")
def ai_comments():
    conn=get_db(); sid=current_school_id(); term=current_term(conn); students=conn.execute("SELECT st.id,st.first_name,st.last_name,c.name class_name FROM students st JOIN classes c ON c.id=st.class_id WHERE c.school_id=? AND st.is_active=1 ORDER BY c.name,st.last_name",(sid,)).fetchall()
    if request.method=="POST":
        student_id=request.form.get("student_id",type=int); kind=request.form.get("kind","teacher"); settings=_ai_settings(conn,sid); feature="teacher_comments" if kind=="teacher" else "principal_comments"; consent,cs=_ai_consent(conn,student_id); student=conn.execute("SELECT st.*,c.form_teacher_id FROM students st JOIN classes c ON c.id=st.class_id WHERE st.id=? AND c.school_id=?",(student_id,sid)).fetchone()
        if not student or not term or not(settings["enabled"] and settings["process_student_data"] and settings[feature] and consent): flash("AI comments require AI to be enabled and student consent to be granted.","error")
        elif not _ai_teacher_allowed(conn,student_id): flash("You are not authorized for this student.","error")
        else:
            prev=_prev_term(conn,term); analysis=compare_analysis(_ai_rows(conn,student_id,term["id"]),_ai_rows(conn,student_id,prev["id"]) if prev else []); att=_att(conn,student_id,term["id"]); name=f"{student['first_name']} {student['last_name']}"
            facts={"student_ref":str(student_id),"average":round(analysis["average"],1),"trend":analysis["trend"],"strengths":analysis["strengths"],"support_areas":analysis["weaknesses"],"attendance":round(att,1) if att is not None else None}
            role_text="teacher" if kind=="teacher" else "principal"
            provider_text,_=ai_provider_generate("You are a school report-writing assistant. Draft one professional, supportive comment for a student using only the supplied academic facts. Do not mention AI, diagnoses, promotion or exclusion. Do not include a name or invent facts. Return only the comment.",json.dumps({"comment_type":role_text,"facts":facts}),max_tokens=250)
            text=provider_text or (ai_teacher_comment(name,analysis,att) if kind=="teacher" else ai_principal_comment(name,analysis,att)); out=insert_execute(conn, "INSERT INTO ai_outputs(school_id,feature,student_id,term_id,class_id,status,output_text,generated_by) VALUES (?,?,?,?,?,?,?,?)",(sid,feature,student_id,term["id"],student["class_id"],"draft",text,session["user_id"])); _ai_log(conn,feature,"generated",student_id,cs,scope="student",request_summary=f"Generate {kind} comment",output_summary=text); conn.close(); return redirect(url_for("ai_output_detail",output_id=out.lastrowid))
    conn.close(); return render_template("ai_comments.html",students=students,term=term)

@app.route("/ai/alerts")
@login_required("admin","sub_admin","teacher")
def ai_alerts():
    conn=get_db(); sid=current_school_id(); term=current_term(conn); alerts=[]
    if term:
        q="SELECT st.id,st.first_name,st.last_name,c.name class_name,AVG(sc.ca1+sc.ca2+sc.exam) avg_score FROM students st JOIN classes c ON c.id=st.class_id LEFT JOIN scores sc ON sc.student_id=st.id AND sc.term_id=? WHERE c.school_id=? AND st.is_active=1"; params=[term["id"],sid]
        if session.get("role")=="teacher" and not can_view_all_results(session.get("role"),session.get("position")):
            ids=get_accessible_class_ids(conn,session.get("role"),session.get("position"),session["user_id"]); ids=[] if ids == "all" else ids; q += (" AND c.id IN ("+",".join("?"*len(ids))+")" if ids else " AND 1=0"); params += ids
        rows=conn.execute(q+" GROUP BY st.id",tuple(params)).fetchall(); prev=_prev_term(conn,term)
        for r in rows:
            if r["avg_score"] is None: continue
            reasons=[]
            if r["avg_score"]<40: reasons.append("Average below 40%")
            if prev:
                p=conn.execute("SELECT AVG(ca1+ca2+exam) avg FROM scores WHERE student_id=? AND term_id=?",(r["id"],prev["id"])).fetchone()["avg"]
                if p is not None and r["avg_score"]-p<=-10: reasons.append(f"Down {abs(r['avg_score']-p):.1f} points")
            att=_att(conn,r["id"],term["id"]);
            if att is not None and att<75: reasons.append(f"Attendance {att:.0f}%")
            if reasons: alerts.append({"student":r,"reasons":reasons})
    conn.close(); return render_template("ai_alerts.html",alerts=alerts,term=term)

@app.route("/ai/result-assistant",methods=["GET","POST"])
@login_required("admin","sub_admin","teacher")
def ai_result_assistant():
    conn=get_db(); sid=current_school_id(); term=current_term(conn); query=""; answer=None
    if request.method=="POST":
        query=request.form.get("query","").strip(); q=query.lower()
        if not term:
            answer=["No active term is configured."]
        else:
            allowed_ids=None
            if session.get("role")=="teacher" and not can_view_all_results(session.get("role"),session.get("position")):
                allowed_ids=get_accessible_class_ids(conn,session.get("role"),session.get("position"),session["user_id"]); allowed_ids=[] if allowed_ids=="all" else allowed_ids
            def class_filter(alias="c"):
                if allowed_ids is None: return "",[]
                return ((" AND %s.id IN (%s)"%(alias,",".join("?"*len(allowed_ids)))) if allowed_ids else " AND 1=0", list(allowed_ids))
            cf,cp=class_filter()
            if "below" in q and ("40" in q or "threshold" in q):
                import re as _re
                m=_re.search(r"below\s+(\d+(?:\.\d+)?)",q); threshold=float(m.group(1)) if m else 40.0
                subject="mathematics" if "mathematics" in q or "math" in q else None
                sql="SELECT st.first_name,st.last_name,c.name class_name,sub.name subject_name,(sc.ca1+sc.ca2+sc.exam) score FROM scores sc JOIN students st ON st.id=sc.student_id JOIN classes c ON c.id=st.class_id JOIN subjects sub ON sub.id=sc.subject_id WHERE c.school_id=? AND sc.term_id=? AND (sc.ca1+sc.ca2+sc.exam)<?"; params=[sid,term["id"],threshold]
                if subject: sql+=" AND lower(sub.name)=?"; params.append(subject)
                sql+=cf+" ORDER BY score"; params+=cp; rows=conn.execute(sql,tuple(params)).fetchall()
                answer=[f"{r['first_name']} {r['last_name']} ({r['class_name']}) — {r['subject_name']}: {r['score']:.1f}%" for r in rows] or [f"No students scored below {threshold:g}% for that query."]
            elif "poor" in q and "subject" in q:
                sql="SELECT sub.name subject_name,AVG(sc.ca1+sc.ca2+sc.exam) avg_score FROM scores sc JOIN subjects sub ON sub.id=sc.subject_id JOIN students st ON st.id=sc.student_id JOIN classes c ON c.id=st.class_id WHERE c.school_id=? AND sc.term_id=?"; params=[sid,term["id"]]; sql+=cf+" GROUP BY sub.id ORDER BY avg_score LIMIT 10"; params+=cp; rows=conn.execute(sql,tuple(params)).fetchall(); answer=[f"{r['subject_name']} — {r['avg_score']:.1f}% average" for r in rows] or ["No subject results are available."]
            elif "class" in q and "improv" in q:
                prev=_prev_term(conn,term)
                if not prev: answer=["There is no previous term to compare."]
                else:
                    sql="SELECT c.name class_name,AVG(sc.ca1+sc.ca2+sc.exam) current_avg FROM scores sc JOIN students st ON st.id=sc.student_id JOIN classes c ON c.id=st.class_id WHERE c.school_id=? AND sc.term_id=?"; params=[sid,term["id"]]; sql+=cf+" GROUP BY c.id"; params+=cp; current=conn.execute(sql,tuple(params)).fetchall(); answer=[]
                    for r in current:
                        pr=conn.execute("SELECT AVG(sc.ca1+sc.ca2+sc.exam) avg FROM scores sc JOIN students st ON st.id=sc.student_id WHERE st.class_id=(SELECT id FROM classes WHERE school_id=? AND name=? LIMIT 1) AND sc.term_id=?",(sid,r["class_name"],prev["id"])).fetchone()["avg"]
                        if pr is not None: answer.append(f"{r['class_name']} — {r['current_avg']-pr:+.1f} points ({r['current_avg']:.1f}% vs {pr:.1f}%).")
                    answer=answer or ["No comparable class data is available."]
            elif "declin" in q or "drop" in q:
                prev=_prev_term(conn,term)
                if not prev: answer=["There is no previous term to compare."]
                else:
                    sql="SELECT st.id,st.first_name,st.last_name,c.name class_name,AVG(sc.ca1+sc.ca2+sc.exam) current_avg FROM scores sc JOIN students st ON st.id=sc.student_id JOIN classes c ON c.id=st.class_id WHERE c.school_id=? AND sc.term_id=?"; params=[sid,term["id"]]; sql+=cf+" GROUP BY st.id"; params+=cp; rows=conn.execute(sql,tuple(params)).fetchall(); answer=[]
                    for r in rows:
                        pr=conn.execute("SELECT AVG(ca1+ca2+exam) avg FROM scores WHERE student_id=? AND term_id=?",(r["id"],prev["id"])).fetchone()["avg"]
                        if pr is not None and r["current_avg"]-pr<=-10: answer.append(f"{r['first_name']} {r['last_name']} ({r['class_name']}) — down {pr-r['current_avg']:.1f} points.")
                    answer=answer or ["No students met the current decline threshold of 10 points."]
            else:
                answer=["Try: Which subjects performed poorly?","Which classes improved?","Who scored below 40 in Mathematics?","Which students have declining performance?"]
            # Keep audit logs useful without storing the user's full natural-language query.
            query_category=("threshold" if "below" in q else "subject_performance" if "poor" in q and "subject" in q else "class_improvement" if "class" in q and "improv" in q else "decline" if ("declin" in q or "drop" in q) else "unsupported")
            _ai_log(conn,"result_assistant","query",scope="school",request_summary=f"category={query_category}",output_summary="; ".join(answer)[:1500])
    conn.close(); return render_template("ai_result_assistant.html",query=query,answer=answer,term=term)

@app.route("/ai/learning-materials",methods=["GET","POST"])
@login_required("admin","sub_admin","teacher")
def ai_learning_materials():
    conn=get_db(); sid=current_school_id(); settings=_ai_settings(conn,sid); material=None
    if request.method=="POST":
        subject=request.form.get("subject","General").strip(); topic=request.form.get("topic","").strip(); level=request.form.get("level","Secondary").strip()
        if not (settings["enabled"] and settings["learning_materials"]):
            flash("AI Learning Materials is disabled by your school administrator.","error")
        elif topic:
            prompt=json.dumps({"subject":subject,"topic":topic,"level":level,"requirements":["lesson notes","worked examples","5 revision questions","5 MCQs with answers","brief explanations"]})
            generated,_=ai_provider_generate("You are an educational content assistant. Create age-appropriate school learning material. Do not include unsafe or sensitive content. Return structured plain text with headings, examples, revision questions, MCQs, answers and explanations.",prompt,max_tokens=1200)
            text=generated or f"{topic}: key concepts, definitions and worked examples for {level} learners."
            material={"subject":subject,"topic":topic,"level":level,"notes":text,"questions":[],"answers":[]}
            _ai_log(conn,"learning_materials","generated",scope="school",request_summary=f"{subject} / {topic} / {level}",output_summary=text[:1000])
    conn.close(); return render_template("ai_learning_materials.html",material=material,enabled=bool(settings["enabled"] and settings["learning_materials"]))

@app.route("/student/ai-tutor",methods=["GET","POST"])
def student_ai_tutor():
    if "student_id" not in session: return redirect(url_for("student_login"))
    conn=get_db(); settings=_ai_settings(conn,session.get("school_id")); answer=None; question=""; subject="Mathematics"
    if request.method=="POST":
        question=request.form.get("question","").strip(); subject=request.form.get("subject","Mathematics").strip()
        if not(settings["enabled"] and settings["ai_tutor"]): flash("AI Tutor is disabled by your school administrator.","error")
        else:
            answer,_=ai_provider_generate("You are a safe educational tutor. Never expose student records.",f"Subject: {subject}\nQuestion: {question}",max_tokens=600)
            if not answer: answer=local_tutor_answer(subject,question)
    conn.close(); return render_template("ai_tutor.html",answer=answer,question=question,subject=subject,enabled=bool(settings["enabled"] and settings["ai_tutor"]))

@app.route("/admin/theme",methods=["GET","POST"])
@login_required("admin","sub_admin")
def admin_theme():
    conn=get_db(); sid=current_school_id(); school=conn.execute("SELECT * FROM schools WHERE id=?",(sid,)).fetchone(); presets={"default":("#1f6feb","#0b3b75","#7c4dff"),"green":("#138a55","#0b4f36","#16a085"),"purple":("#6d3fc0","#3b1f70","#9c6cff"),"teal":("#0f8b8d","#075e60","#ff8a34"),"orange":("#e67e22","#8a3e0a","#f4b942"),"dark":("#1d2633","#0d1420","#5c8dff"),"custom":("#1f6feb","#0b3b75","#7c4dff")}
    if request.method=="POST":
        # V87: always trust the three color swatches actually submitted with the form -- the page's
        # own JS keeps them in sync with whichever preset is picked (and switches the preset to
        # "custom" the moment any swatch is hand-dragged), so the submitted values ARE the admin's
        # intended colors in every case, preset or custom. The old logic only honored them when
        # preset=="custom" was already selected, which nothing ever set automatically -- so picking
        # a new accent color and saving silently kept whatever the previously-selected preset's
        # hard-coded tuple was instead. presets[preset] now only fills in a sane default on the very
        # first save (no school row/defaults yet), never overrides a color actually submitted.
        preset=request.form.get("theme_preset","default")
        _default=presets.get(preset,presets["default"])
        primary=request.form.get("dashboard_primary_color") or _default[0]
        secondary=request.form.get("dashboard_secondary_color") or _default[1]
        accent=request.form.get("dashboard_accent_color") or _default[2]
        import re as _re
        primary=primary if _re.fullmatch(r"#[0-9a-fA-F]{6}",primary) else "#1f6feb"; secondary=secondary if _re.fullmatch(r"#[0-9a-fA-F]{6}",secondary) else "#0b3b75"; accent=accent if _re.fullmatch(r"#[0-9a-fA-F]{6}",accent) else "#7c4dff"
        try: auth_logo_opacity=max(0.03,min(0.35,float(request.form.get("auth_logo_opacity","0.10"))))
        except (TypeError,ValueError): auth_logo_opacity=0.10
        auth_logo_position=request.form.get("auth_logo_position","center") if request.form.get("auth_logo_position","center") in ("left","center","right") else "center"
        auth_background_style=request.form.get("auth_background_style","watermark") if request.form.get("auth_background_style","watermark") in ("watermark","soft","plain") else "watermark"
        auth_show_school_name=1 if request.form.get("auth_show_school_name","1") == "1" else 0
        auth_branding_enabled=1 if request.form.get("auth_branding_enabled","1") == "1" else 0
        conn.execute("UPDATE schools SET theme_preset=?,dashboard_primary_color=?,dashboard_secondary_color=?,dashboard_accent_color=?,dashboard_sidebar_style=?,dashboard_header_style=?,auth_logo_opacity=?,auth_logo_position=?,auth_background_style=?,auth_show_school_name=?,auth_branding_enabled=? WHERE id=?",(preset,primary,secondary,accent,request.form.get("dashboard_sidebar_style","dark"),request.form.get("dashboard_header_style","solid"),auth_logo_opacity,auth_logo_position,auth_background_style,auth_show_school_name,auth_branding_enabled,sid))
        _m,_p,_c1,_c2,_ang=branding_backgrounds.clean(request.form.get("bg_mode"),request.form.get("bg_preset"),request.form.get("bg_color1"),request.form.get("bg_color2"),request.form.get("bg_angle"))
        conn.execute("UPDATE schools SET bg_mode=?,bg_preset=?,bg_color1=?,bg_color2=?,bg_angle=?,bg_apply_auth=? WHERE id=?",(_m,_p,_c1,_c2,_ang,1 if request.form.get("bg_apply_auth")=="1" else 0,sid))
        conn.commit(); conn.close(); flash("Theme & branding saved.","success"); return redirect(url_for("admin_theme"))
    conn.close(); return render_template("theme_branding.html",school=school,presets=presets,bg_presets_full={k:{"label":v[0],"la":v[1],"lb":v[2],"da":v[3],"db":v[4],"angle":v[5]} for k,v in branding_backgrounds.PRESETS.items()},bg_presets={k:{"label":v[0],"light":branding_backgrounds.build("preset",k)["light"],"dark":branding_backgrounds.build("preset",k)["dark"]} for k,v in branding_backgrounds.PRESETS.items()})


@app.route("/admin/theme/reset",methods=["POST"])
@login_required("admin","sub_admin")
def admin_theme_reset():
    """V107: back to the standard theme - default colours, standard backgrounds, custom background OFF for sign-in pages. Logo, name and fonts are kept."""
    conn=get_db()
    conn.execute("UPDATE schools SET theme_preset='default',dashboard_primary_color='#1f6feb',dashboard_secondary_color='#0b3b75',dashboard_accent_color='#7c4dff',dashboard_sidebar_style='dark',dashboard_header_style='solid',bg_mode='default',bg_preset='sky',bg_color1='#e6f0ff',bg_color2='#ffffff',bg_angle=160,bg_apply_auth=0 WHERE id=?",(current_school_id(),))
    conn.commit(); conn.close(); flash("Theme reset to the standard look.","success"); return redirect(url_for("admin_theme"))


@app.route("/school-dashboard")
@login_required("admin","sub_admin")
def school_dashboard_alias(): return redirect(url_for("dashboard"))

@app.route("/school-setup")
@login_required("admin","sub_admin")
def school_setup_alias(): return redirect(url_for("admin_school"))

@app.route("/platform/activation-requests")
@platform_admin_required
def platform_activation_requests():
    conn=get_db(); rows=conn.execute("""
        SELECT r.*, s.name school_name, s.school_code, s.tenant_id, s.registered_email, s.registered_phone,
               ac.code activation_code, ac.expires_at activation_code_expires_at, ac.status activation_code_status,
               ac.used_at activation_code_used_at, ac.invalidated activation_code_invalidated
        FROM platform_activation_requests r
        JOIN schools s ON s.id=r.school_id
        LEFT JOIN activation_codes ac ON ac.id=(SELECT id FROM activation_codes WHERE school_id=s.id ORDER BY id DESC LIMIT 1)
        ORDER BY r.id DESC LIMIT 200
    """).fetchall(); conn.close(); return render_template('platform_activation_requests.html',requests=rows)

@app.route("/platform/schools/<int:school_id>/approve-activation",methods=["POST"])
@platform_admin_required
def platform_approve_activation(school_id):
    conn=get_db(); school=get_school(conn,school_id)
    if not school or school['activation_status']!='pending': conn.close(); flash('School activation request is not pending.','error'); return redirect(url_for('platform_schools'))
    code,expires=generate_activation_code(conn,school_id,created_by=session.get('platform_admin_name'))
    conn.execute("UPDATE platform_activation_requests SET status='approved',approved_by=?,approved_at=CURRENT_TIMESTAMP,activation_code_delivery_status='pending' WHERE school_id=? AND status='pending'",(session.get('platform_admin_name'),school_id))
    conn.commit()   # short transactions: commit the approval and release the write lock BEFORE the (slow) SMTP call
    sent,msg=(False,'No registered email on file.')
    if school['registered_email']: sent,msg=send_platform_email(school['registered_email'],f"School activation approved — {school['name']}",f"Your school activation has been approved.\n\nActivation code: {code}\nExpires: {format_dmy(expires)}\n\nEnter this code on the secure Activate School page. The code is single-use and must not be shared publicly.")
    delivery='email' if sent else 'not_configured'; conn.execute("UPDATE platform_activation_requests SET activation_code_delivery_channel=?,activation_code_delivery_status=?,activation_code_sent_at=CURRENT_TIMESTAMP WHERE school_id=? AND status='approved'",(delivery,'sent' if sent else 'not_configured',school_id))
    log_audit(conn,'platform_admin',session.get('platform_admin_name'),'school_activation_approved',details=f"Approved activation for {school['name']}; delivery={delivery}",school_id=school_id); conn.commit(); conn.close()
    if sent:
        flash(f"Activation approved and the code was sent. Current activation code: {code}", 'success')
    else:
        flash(f"Activation approved. Delivery is not configured; the protected Super Admin screen shows the activation code: {code}", 'success')
    return redirect(url_for('platform_activation_requests'))


@app.route("/platform/notifications/inbox")
@platform_admin_required
def platform_notification_inbox():
    conn=get_db(); rows=conn.execute("SELECT n.*,s.name school_name FROM platform_notifications n LEFT JOIN schools s ON s.id=n.school_id ORDER BY n.id DESC LIMIT 200").fetchall(); conn.close(); return render_template("platform_notification_inbox.html",notifications=rows)


def AUTO_ADVANCE(conn, term_id):
    return _AUTO_ADVANCE_IMPL(conn, term_id)


# ---------- V61 ----------
from v61_routes import register_v61_routes
_v61_helpers = dict(
    get_db=get_db, login_required=login_required, student_login_required=student_login_required,
    platform_admin_required=platform_admin_required, current_school_id=current_school_id,
    form_teacher_class_ids=form_teacher_class_ids, active_role_assignments=active_role_assignments,
    validate_password_policy=validate_password_policy, student_full_name=student_full_name, security_event=security_event,
    all_terms_for_school=all_terms_for_school, log_audit=log_audit, _actor_role_label=_actor_role_label,
    ensure_school_v61_defaults=ensure_school_v61_defaults, table_exists=table_exists,
    build_result_data=build_result_data, student_in_school=student_in_school, resolve_term=resolve_term,
    student_class_for_term=student_class_for_term, require_class_result_access=require_class_result_access,
    parent_child=parent_child, parent_login_required=parent_login_required, current_term=current_term,
    result_class_published=result_class_published,
    staff_statistics=staff_statistics, enrolment_by_class=enrolment_by_class, enrolment_chart_payload=enrolment_chart_payload, sort_classes=sort_classes,
)
register_v61_routes(app, _v61_helpers)
_AUTO_ADVANCE_IMPL = _v61_helpers["auto_advance_after_publish"]

# ---------- V62 ----------
from v62_routes import register_v62_routes
register_v62_routes(app, dict(
    get_db=get_db, login_required=login_required, log_audit=log_audit, RESULT_BOOL_SETTINGS=RESULT_BOOL_SETTINGS, RESULT_TEMPLATES=RESULT_TEMPLATES,
    get_result_display=get_result_display, result_sheet_settings=result_sheet_settings, student_full_name=student_full_name,
    _actor_role_label=_actor_role_label, PDF_FONT_CHOICES=PDF_FONT_CHOICES, PARENT_PHOTOS_DIR=PARENT_PHOTOS_DIR, grade_for=grade_for, STORAGE=STORAGE, fs_http=fs_http,
    storage_put=_storage_put, storage_delete=_storage_delete,
    PAGE_ORIENTATIONS=PAGE_ORIENTATIONS, FONT_SCALE_CHOICES=FONT_SCALE_CHOICES,
    PAPER_SIZE_CHOICES=PAPER_SIZE_CHOICES, CUSTOM_MM_MIN=CUSTOM_MM_MIN, CUSTOM_MM_MAX=CUSTOM_MM_MAX,
    ordinal_text=ordinal_text, all_terms_for_school=all_terms_for_school, require_class_result_access=require_class_result_access,
    resolve_term=resolve_term, build_broadsheet_data=build_broadsheet_data, parent_login_required=parent_login_required,
    get_grading_config=get_grading_config, paper_dims_mm=paper_dims_mm,
))

# ---------- V63: functional-spec integration ----------
from v63_spec import register_v63
register_v63(app, dict(
    get_db=get_db, login_required=login_required, log_audit=log_audit, current_school_id=current_school_id, resolve_term=resolve_term,
    student_class_for_term=student_class_for_term, class_in_school=class_in_school, form_teacher_class_ids=form_teacher_class_ids,
    student_full_name=student_full_name, _actor_role_label=_actor_role_label, ROLE_CATALOG=ROLE_CATALOG, canonical_rbac_role=canonical_rbac_role,
    active_role_assignments=active_role_assignments, security_event=security_event, get_grading_config=get_grading_config,
    score_range_errors=score_range_errors, compute_total=compute_total, grade_for=grade_for, all_terms_for_school=all_terms_for_school,
    result_sheet_settings=result_sheet_settings, AUTO_ADVANCE=AUTO_ADVANCE, assignable_roles=assignable_roles, plan_limit_check=plan_limit_check, upsert_enrollment=upsert_enrollment,
    staff_statistics=staff_statistics, user_roles_and_position=user_roles_and_position, TEACHING_ONLY_ROLES=TEACHING_ONLY_ROLES,
    FULL_ACCESS_POSITIONS=FULL_ACCESS_POSITIONS, DOWNLOAD_LEADERSHIP_ROLES=DOWNLOAD_LEADERSHIP_ROLES,
    DOWNLOAD_LEADERSHIP_POSITIONS=DOWNLOAD_LEADERSHIP_POSITIONS,
))

from v64_spec import register_v64
_v64_helpers = dict(
    get_db=get_db, login_required=login_required, log_audit=log_audit, current_school_id=current_school_id, current_term=current_term,
    form_teacher_class_ids=form_teacher_class_ids, active_role_assignments=active_role_assignments, canonical_rbac_role=canonical_rbac_role,
    student_full_name=student_full_name, parent_children=parent_children, student_login_required=student_login_required,
    parent_login_required=parent_login_required, get_school=get_school, school_readiness_checks=school_readiness_checks,
)
register_v64(app, _v64_helpers)
auto_activate_school = _v64_helpers["auto_activate"]

# ---------- V60: profiles, custom fields, audit views ----------
from profile_routes import register_profile_routes
register_profile_routes(app, dict(
    get_db=get_db, login_required=login_required, student_login_required=student_login_required,
    platform_admin_required=platform_admin_required, student_full_name=student_full_name,
    STUDENT_PHOTOS_DIR=STUDENT_PHOTOS_DIR, STAFF_PHOTOS_DIR=STAFF_PHOTOS_DIR, SIGNATURES_DIR=SIGNATURES_DIR,
    CUSTOM_FILES_DIR=CUSTOM_FILES_DIR, STORAGE=STORAGE, fs_http=fs_http,
    storage_put=_storage_put, storage_delete=_storage_delete, form_teacher_class_ids=form_teacher_class_ids,
    active_role_assignments=active_role_assignments, security_event=security_event, POSITION_LABELS=POSITION_LABELS,
))


# V104: temporary dashboard announcement banners
from announcements import register_announcements
import v63_core as _v63core
register_announcements(app, dict(get_db=get_db, login_required=login_required, platform_admin_required=platform_admin_required,
                                 log_audit=log_audit, school_tz=_v63core.school_tz))

from result_fields import register_result_fields
register_result_fields(app, dict(get_db=get_db, login_required=login_required, log_audit=log_audit))

# V104: freeze the look of results that were published before snapshots existed (once; only fills NULLs)
freeze_legacy_published_sheets()

@app.route("/admin/school-fees", methods=["GET", "POST"])
@login_required("admin", "sub_admin")
def admin_school_fees():
    """v112: School Fees screen (v106 modern design). Reads/writes the existing school_fee_summary table that feeds the
    dashboard School Fees card -- same figures, one source. There is still no per-student invoice/payment ledger."""
    conn = get_db()
    school_id = current_school_id()
    if request.method == "POST":
        try:
            expected = max(0.0, float((request.form.get("expected_amount") or "0").replace(",", "")))
            collected = max(0.0, float((request.form.get("collected_amount") or "0").replace(",", "")))
        except ValueError:
            conn.close(); flash("Enter valid amounts (numbers only).", "error"); return redirect(url_for("admin_school_fees"))
        if collected > expected:
            conn.close(); flash("Collected cannot be more than expected.", "error"); return redirect(url_for("admin_school_fees"))
        label = (request.form.get("label") or "").strip()[:80]
        conn.execute("INSERT INTO school_fee_summary (school_id, label, expected_amount, collected_amount) VALUES (?,?,?,?)", (school_id, label, expected, collected))
        conn.commit(); conn.close()
        flash("School fees figures saved. The dashboard card now shows them.", "success")
        return redirect(url_for("admin_school_fees"))
    rows = conn.execute("SELECT * FROM school_fee_summary WHERE school_id=? ORDER BY id DESC LIMIT 20", (school_id,)).fetchall()
    conn.close()
    cur = rows[0] if rows else None
    expected = float(cur["expected_amount"]) if cur else 0.0
    collected = float(cur["collected_amount"]) if cur else 0.0
    pct = round(collected * 100 / expected, 1) if expected else 0.0
    return render_template("admin_school_fees.html", cur=cur, rows=rows, expected=expected, collected=collected,
                           outstanding=max(0.0, expected - collected), pct=pct)


# ---------- V113: offline-first sync (idempotent replay, conflict detection, Sync Center) ----------
app.config["OFFLINE_WINDOW_DAYS"] = int(os.environ.get("OFFLINE_WINDOW_DAYS", "7"))
# V152: seamless offline sign-in. 0 = never lock an offline device for being idle (default); set minutes to opt in. The offline window above still applies.
app.config["OFFLINE_IDLE_LOCK_MINUTES"] = int(os.environ.get("OFFLINE_IDLE_LOCK_MINUTES", "0") or 0)
import offline_sync as _offline_sync
app.jinja_env.globals["sh_user_fingerprint"] = _offline_sync.user_fingerprint
_offline_sync.init_offline_sync(app, login_required=login_required, current_term=current_term, get_csrf_token=get_csrf_token,
                                compute_total=compute_total, grade_for=grade_for, student_full_name=student_full_name)


# ---------- V154: online-user monitoring ----------
from presence_routes import register_presence
register_presence(app, dict(get_db=get_db, INSTANCE_DIR=INSTANCE_DIR, login_required=login_required))

# ---------- database health monitoring (runs in a separate process; never per request) ----------
import db_health as _db_health
_db_health.register(app, platform_admin_required)


if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "1") == "1"
    app.run(host="0.0.0.0", port=5050, debug=debug_mode)

