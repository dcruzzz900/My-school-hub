"""Lightweight timing for the slow-prone pages: one JSON log line per monitored request.

Logged: endpoint NAME (never the URL, which carries record ids), method, status, total ms, database ms and query count,
PDF rendering ms, and the exception TYPE (never its message).  No users, students, sessions or scores.

PERF_LOG       "all" (default) every monitored request | "slow" only slow or failed ones | "off"
PERF_SLOW_MS   warning threshold for pages (default 1500); PDF endpoints use PERF_SLOW_PDF_MS (default 15000)

Database time is the time spent in execute() on connections from get_db(); it does not include row fetching.
"""
from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import sqlite3
import time

MONITORED = frozenset({
    "result", "broadsheet", "result_display_settings", "result_display_settings_preview", "score_overview",
    "student_profile", "student_self_profile", "staff_profile", "my_profile",
    "result_pdf", "result_print", "broadsheet_pdf", "broadsheet_print", "class_results_pdf", "cumulative_result_pdf",
    "student_result_pdf", "parent_result_pdf", "pdf_job_page", "pdf_job_status", "pdf_job_download", "pdf_job_retry",
})
QUIET = frozenset({"pdf_job_status"})          # polled every few seconds: only logged when slow or failed
_stats = contextvars.ContextVar("perf_stats", default=None)

log = logging.getLogger("perf")
if not log.handlers:
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s [perf] %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


@contextlib.contextmanager
def timed(field: str, counter: str | None = None):
    stats = _stats.get()
    if stats is None:
        yield
        return
    start = time.perf_counter()
    try:
        yield
    finally:
        stats[field] += (time.perf_counter() - start) * 1000
        if counter:
            stats[counter] += 1


class TimedConnection(sqlite3.Connection):
    def execute(self, *args, **kwargs):
        with timed("db_ms", "queries"):
            return super().execute(*args, **kwargs)

    def executemany(self, *args, **kwargs):
        with timed("db_ms", "queries"):
            return super().executemany(*args, **kwargs)


def instrument(conn):
    """For PostgreSQL adapter connections (SQLite ones use TimedConnection as their factory)."""
    original = conn.execute

    def execute(*args, **kwargs):
        with timed("db_ms", "queries"):
            return original(*args, **kwargs)
    with contextlib.suppress(AttributeError):
        conn.execute = execute
    return conn


def _int(name, default):
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def init(app) -> None:
    from flask import g, got_request_exception, request

    def start():
        g.perf_start = time.perf_counter()
        g.perf_token = _stats.set({"db_ms": 0.0, "queries": 0, "pdf_ms": 0.0} if request.endpoint in MONITORED else None)

    def finish(response):
        stats, begun = _stats.get(), g.get("perf_start")
        mode = (os.environ.get("PERF_LOG") or "all").lower()
        if stats is None or begun is None or mode == "off":
            return response
        ms = (time.perf_counter() - begun) * 1000
        pdf = "pdf" in request.endpoint and not request.endpoint.startswith("pdf_job")
        slow = ms >= (_int("PERF_SLOW_PDF_MS", 15000) if pdf else _int("PERF_SLOW_MS", 1500))
        failed = response.status_code >= 500
        if slow or failed or (mode == "all" and request.endpoint not in QUIET):
            line = {"event": "request", "endpoint": request.endpoint, "method": request.method, "status": response.status_code,
                    "ms": round(ms), "db_ms": round(stats["db_ms"]), "queries": stats["queries"], "pdf_ms": round(stats["pdf_ms"])}
            if slow:
                line["slow"] = True
            log.log(logging.WARNING if slow or failed else logging.INFO, json.dumps(line))
        return response

    def done(_exc):
        token = g.pop("perf_token", None)
        if token is not None:
            with contextlib.suppress(ValueError):
                _stats.reset(token)

    def failed(_sender, exception, **_extra):
        log.error(json.dumps({"event": "exception", "endpoint": request.endpoint, "type": type(exception).__name__}))

    app.before_request(start)
    app.after_request(finish)
    app.teardown_request(done)
    got_request_exception.connect(failed, app, weak=False)
