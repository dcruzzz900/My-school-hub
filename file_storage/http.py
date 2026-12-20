"""Flask response helper: one place that decides how stored files are delivered."""
import io
import logging

from flask import Response, send_file

from .base import StorageError, StorageKeyError, StorageNotFound, guess_content_type
from .validation import INLINE_SAFE_TYPES

log = logging.getLogger("file_storage")


def serve(storage, namespace, key, *, download_name=None, as_attachment=False, mimetype=None):
    """Stream a stored file to an already-authorised user.

    The caller MUST do its own login / tenant / ownership check first; this only delivers bytes.
    * Content type comes from the server (stored extension), never from the browser's upload header.
    * Only PDFs and plain images may open inside the page; every other type is forced to download.
    * Responses are private and revalidated, so a shared proxy never keeps a student's photograph.
    """
    try:
        data = storage.get(namespace, key)
    except (StorageNotFound, StorageKeyError):
        return Response("", status=404)
    except StorageError as exc:
        log.error("file storage failure while serving %s/%s: %s", namespace, key, exc)
        return Response("File storage is temporarily unavailable. Please try again shortly.", status=503,
                        headers={"Retry-After": "10"})
    ctype = mimetype or guess_content_type(key)
    if ctype not in INLINE_SAFE_TYPES:
        as_attachment = True
    response = send_file(io.BytesIO(data), mimetype=ctype, as_attachment=as_attachment,
                         download_name=download_name or key.rsplit("/", 1)[-1], max_age=0)
    response.headers["Cache-Control"] = "private, no-cache"
    response.headers["Content-Length"] = str(len(data))
    return response
