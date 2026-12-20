"""Content checks for uploads: the bytes must match the extension the user claims."""

_SIGNATURES = {
    "png": (b"\x89PNG\r\n\x1a\n",),
    "jpg": (b"\xff\xd8\xff",),
    "jpeg": (b"\xff\xd8\xff",),
    "gif": (b"GIF87a", b"GIF89a"),
    "docx": (b"PK\x03\x04",),
    "pptx": (b"PK\x03\x04",),
    "doc": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    "ppt": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
}

# Types a browser may display inside the page. Everything else is always delivered as a download.
INLINE_SAFE_TYPES = frozenset({"application/pdf", "image/png", "image/jpeg", "image/gif"})

_EXT_TYPES = {
    "pdf": "application/pdf", "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg", "gif": "image/gif",
    "doc": "application/msword",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "ppt": "application/vnd.ms-powerpoint",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}


def extension_of(filename):
    name = str(filename or "")
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def content_type_for_extension(ext):
    """The server decides the content type from the (allow-listed) extension, never from the browser."""
    return _EXT_TYPES.get(str(ext).lower(), "application/octet-stream")


def signature_matches(ext, data):
    ext = str(ext).lower()
    if ext == "pdf":
        return b"%PDF-" in data[:1024]              # the PDF spec allows a little leading junk
    wanted = _SIGNATURES.get(ext)
    if wanted is None:
        return False
    return any(data.startswith(sig) for sig in wanted)
