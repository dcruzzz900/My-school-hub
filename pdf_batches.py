"""Whole-class PDFs rendered a few students at a time, so memory does not grow with the size of the class.

For each batch: build the result data, render the sheets (same template and renderer as before), merge them storing
repeated logos/signatures once, and keep that small "part".  In a background job the parts are saved beside the job, so
a retry or a restart continues from the last finished batch.  A part is reused only if the sheets' HTML is unchanged,
so a corrected mark or a changed setting is never mixed with old pages.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import os
import re

from pypdf import PdfReader, PdfWriter

DEFAULT_BATCH = 20


SMALL_INSTANCE_BYTES = 900 * 1024 * 1024
MEMORY_LIMIT_FILES = ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes")


def small_instance(paths=MEMORY_LIMIT_FILES) -> bool:
    for path in paths:
        try:
            with open(path) as fh:
                raw = fh.read().strip()
        except OSError:
            continue
        return raw.isdigit() and int(raw) < SMALL_INSTANCE_BYTES       # "max" means no limit
    return False


def use_simple_renderer(students: int) -> bool:
    """Whether a class PDF should be drawn by ReportLab (pdf_sheet.py, all six designs) instead of Chromium.

    PDF_CLASS_ENGINE   "auto" (default): ReportLab for PDF_SIMPLE_MIN_STUDENTS (20) or more on an instance under 900 MB;
                       "simple": always for that many or more;  "browser": never.
    """
    engine = (os.environ.get("PDF_CLASS_ENGINE") or "auto").strip().lower()
    try:
        minimum = int(os.environ.get("PDF_SIMPLE_MIN_STUDENTS") or 20)
    except ValueError:
        minimum = 20
    if engine == "browser" or students < minimum:
        return False
    return engine == "simple" or small_instance()


def batch_size() -> int:
    try:
        return max(1, min(50, int(os.environ.get("PDF_BATCH_SIZE") or DEFAULT_BATCH)))
    except ValueError:
        return DEFAULT_BATCH


class ClassSheets:
    """Behaves like the list of per-student result data, but builds only the slice that is asked for."""

    def __init__(self, student_ids, load):
        self.ids, self.load = list(student_ids), load

    def __len__(self):
        return len(self.ids)

    def __getitem__(self, index):
        ids = self.ids[index]
        return self.load(ids) if isinstance(index, slice) else self.load([ids])[0]

    def __iter__(self):
        for start in range(0, len(self), batch_size()):
            yield from self[start:start + batch_size()]


def join(pdfs) -> bytes:
    """Merge PDFs page for page; identical images and resources (the school logo on every sheet) are stored once."""
    writer = PdfWriter()
    for data in pdfs:
        for page in PdfReader(io.BytesIO(data)).pages:
            writer.add_page(page)
    if hasattr(writer, "compress_identical_objects"):
        for _ in range(3):                       # an image and its transparency mask match only on a later pass
            writer.compress_identical_objects()
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _fingerprint(documents) -> str:
    digest = hashlib.sha256()
    for html in documents:
        digest.update(re.sub(r"\b[0-9a-f]{64}\b", "", html).encode("utf-8"))     # ignore per-session CSRF tokens
        digest.update(b"\0")
    return digest.hexdigest()[:20]


def render(data_list, *, html_for, render_documents, parts_dir=None, job_id=None, progress=None):
    """-> BytesIO with every sheet, or None if the HTML renderer is unavailable (the caller then uses its fallback)."""
    total, size, parts, saved = len(data_list), batch_size(), [], []
    for start in range(0, total, size):
        documents = html_for(data_list[start:start + size])
        path = os.path.join(parts_dir, f"{job_id}.part-{_fingerprint(documents)}.pdf") if parts_dir and job_id else None
        if path and os.path.exists(path):
            with open(path, "rb") as fh:
                part = fh.read()
        else:
            pdfs = render_documents(documents)
            if not pdfs:
                return None
            part = join(pdfs)
            if path:
                with os.fdopen(os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as fh:
                    fh.write(part)
                os.replace(path + ".tmp", path)
        parts.append(part)
        if path:
            saved.append(path)
        if progress:
            progress(min(start + size, total), total)
    result = io.BytesIO(join(parts) if len(parts) > 1 else parts[0]) if parts else None
    for path in saved:
        with contextlib.suppress(OSError):
            os.remove(path)
    return result
