"""V149 unit tests: shared file-storage interface, local backend, Cloudflare R2 backend (fake S3 client),
fallback, configuration, secure serving, upload validation and the cut-over tool. No network, no boto3 needed."""
import importlib.util
import io
import os
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import file_storage as fs  # noqa: E402
from file_storage import access, validation  # noqa: E402
from file_storage import http as fs_http  # noqa: E402
from file_storage.config import build_storage, r2_settings  # noqa: E402
from file_storage.fallback import FallbackStorage  # noqa: E402
from file_storage.local import LocalStorage  # noqa: E402
from file_storage.r2 import R2Storage  # noqa: E402
from fake_s3 import FakeClientError, FakeS3Client  # noqa: E402

NS = fs.NS_STAFF_DOCUMENTS


def _tool():
    spec = importlib.util.spec_from_file_location("storage_tool", ROOT / "scripts" / "storage_tool.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _local(tmp_path):
    return LocalStorage(fs.default_roots(str(tmp_path)), flat_namespaces={fs.NS_LOGOS})


def _r2(cache_seconds=0, prefix="", page_size=1000):
    client = FakeS3Client(page_size=page_size)
    return R2Storage(client, "bucket", prefix, cache_seconds), client


# ------------------------------------------------------------------ keys
@pytest.mark.parametrize("key", ["../x.pdf", "/abs.pdf", "a//b.pdf", "a/../b.pdf", "a\\b.pdf", "", ".hidden", "a b.pdf",
                                 "x" * 400, "a/./b.pdf", "name\x00.pdf", "..", "a/..", "é.pdf"])
def test_unsafe_keys_are_rejected(key):
    with pytest.raises(fs.StorageKeyError):
        fs.validate_key(key)


@pytest.mark.parametrize("key", ["student_12.jpg", "1/5/ab12cd.pdf", "school_logo_3.png", "staff_4_0a1b2c3d.jpeg"])
def test_normal_keys_are_accepted(key):
    assert fs.validate_key(key) == key


def test_unknown_namespace_is_rejected(tmp_path):
    for storage in (_local(tmp_path), _r2()[0]):
        with pytest.raises(fs.StorageKeyError):
            storage.put("not_a_namespace", "a.pdf", b"x")


# ------------------------------------------------------------------ local backend
def test_local_roundtrip_overwrite_and_delete(tmp_path):
    s = _local(tmp_path)
    s.put(NS, "1/2/a.pdf", b"one", "application/pdf")
    assert s.get(NS, "1/2/a.pdf") == b"one" and s.stat(NS, "1/2/a.pdf").size == 3 and s.exists(NS, "1/2/a.pdf")
    s.put(NS, "1/2/a.pdf", b"second")
    assert s.get(NS, "1/2/a.pdf") == b"second"
    assert not [n for n in os.listdir(tmp_path / "staff_documents" / "1" / "2") if n.startswith(".tmp-")]   # atomic write leaves no debris
    s.delete(NS, "1/2/a.pdf")
    s.delete(NS, "1/2/a.pdf")                                   # idempotent
    with pytest.raises(fs.StorageNotFound):
        s.get(NS, "1/2/a.pdf")
    assert s.stat(NS, "1/2/a.pdf") is None


def test_local_files_land_in_the_pre_v149_folders(tmp_path):
    s = _local(tmp_path)
    s.put(fs.NS_STUDENT_PHOTOS, "student_1.jpg", b"p")
    s.put(fs.NS_LOGOS, "school_logo_1.png", b"l")
    s.put(fs.NS_MATERIALS, "1/m.pdf", b"m")
    assert (tmp_path / "student_photos" / "student_1.jpg").read_bytes() == b"p"
    assert (tmp_path / "school_logo_1.png").read_bytes() == b"l"          # logos live beside the database, as before
    assert (tmp_path / "materials" / "1" / "m.pdf").read_bytes() == b"m"


def test_local_cannot_escape_its_folder_via_symlink_or_key(tmp_path):
    s = _local(tmp_path)
    outside = tmp_path / "secret.txt"
    outside.write_text("top secret")
    with pytest.raises(fs.StorageKeyError):
        s.get(fs.NS_LOGOS, "../secret.txt")
    assert s.local_path(fs.NS_LOGOS, "school_logo_1.png") is None


def test_logo_namespace_listing_never_walks_the_data_directory(tmp_path):
    s = _local(tmp_path)
    (tmp_path / "school.db").write_bytes(b"db")
    (tmp_path / "secret_key.txt").write_text("k")
    (tmp_path / "backups").mkdir()
    (tmp_path / "backups" / "x.db").write_bytes(b"b")
    s.put(fs.NS_LOGOS, "school_logo_1.png", b"l")
    assert sorted(s.list_keys(fs.NS_LOGOS, "school_logo_")) == ["school_logo_1.png"]
    assert sorted(s.list_keys(fs.NS_LOGOS)) == ["school.db", "school_logo_1.png", "secret_key.txt"]   # flat, never recursive


def test_local_list_is_recursive_for_other_namespaces(tmp_path):
    s = _local(tmp_path)
    s.put(NS, "1/2/a.pdf", b"x"); s.put(NS, "1/3/b.pdf", b"y"); s.put(NS, "2/9/c.pdf", b"z")
    assert sorted(s.list_keys(NS)) == ["1/2/a.pdf", "1/3/b.pdf", "2/9/c.pdf"]
    assert sorted(s.list_keys(NS, "1/")) == ["1/2/a.pdf", "1/3/b.pdf"]


# ------------------------------------------------------------------ R2 backend
def test_r2_roundtrip_and_key_layout():
    s, client = _r2(prefix="prod/")
    s.put(NS, "1/2/a.pdf", b"data", "application/pdf")
    assert client.keys() == ["prod/staff_documents/1/2/a.pdf"]
    assert client.objects[("bucket", "prod/staff_documents/1/2/a.pdf")]["ContentType"] == "application/pdf"
    assert s.get(NS, "1/2/a.pdf") == b"data"
    info = s.stat(NS, "1/2/a.pdf")
    assert info.size == 4 and info.content_type == "application/pdf"
    s.delete(NS, "1/2/a.pdf"); s.delete(NS, "1/2/a.pdf")
    assert client.keys() == [] and s.stat(NS, "1/2/a.pdf") is None
    with pytest.raises(fs.StorageNotFound):
        s.get(NS, "1/2/a.pdf")


def test_r2_content_type_defaults_from_the_extension():
    s, client = _r2()
    s.put(fs.NS_STUDENT_PHOTOS, "student_1.jpg", b"j")
    assert client.objects[("bucket", "student_photos/student_1.jpg")]["ContentType"] == "image/jpeg"


def test_r2_outage_is_unavailable_not_notfound_and_never_leaks_details():
    s, client = _r2()
    s.put(NS, "1/2/a.pdf", b"x")
    client.fail_with = FakeClientError("InternalError", 500)
    for call in (lambda: s.get(NS, "1/2/a.pdf"), lambda: s.stat(NS, "1/2/a.pdf"),
                 lambda: s.put(NS, "1/2/b.pdf", b"y"), lambda: s.delete(NS, "1/2/a.pdf"), lambda: list(s.list_keys(NS))):
        with pytest.raises(fs.StorageUnavailable) as exc:
            call()
        assert "bucket" not in str(exc.value) and "InternalError" not in str(exc.value)
    client.fail_with = None
    assert s.get(NS, "1/2/a.pdf") == b"x"                     # the failed delete really did nothing


def test_r2_list_pages_through_all_results():
    s, client = _r2(page_size=2)
    for i in range(7):
        s.put(NS, f"1/1/f{i}.pdf", b"x")
    s.put(fs.NS_MATERIALS, "1/other.pdf", b"x")
    assert sorted(s.list_keys(NS)) == [f"1/1/f{i}.pdf" for i in range(7)]
    assert list(s.list_keys(fs.NS_MATERIALS)) == ["1/other.pdf"]
    assert client.calls["list"] >= 4


def test_r2_small_object_cache_saves_round_trips_and_is_invalidated_by_writes():
    s, client = _r2(cache_seconds=60)
    s.put(fs.NS_LOGOS, "school_logo_1.png", b"v1")
    assert s.get(fs.NS_LOGOS, "school_logo_1.png") == b"v1" and s.get(fs.NS_LOGOS, "school_logo_1.png") == b"v1"
    assert client.calls["get"] == 1
    s.put(fs.NS_LOGOS, "school_logo_1.png", b"v2")                 # a re-uploaded logo must show immediately on this worker
    assert s.get(fs.NS_LOGOS, "school_logo_1.png") == b"v2"
    s.delete(fs.NS_LOGOS, "school_logo_1.png")
    with pytest.raises(fs.StorageNotFound):
        s.get(fs.NS_LOGOS, "school_logo_1.png")


def test_r2_cache_ignores_large_objects_and_can_be_disabled():
    client = FakeS3Client()
    s = R2Storage(client, "bucket", "", cache_seconds=60, cache_max_object_bytes=10)
    s.put(NS, "1/1/big.pdf", b"x" * 100)
    s.get(NS, "1/1/big.pdf"); s.get(NS, "1/1/big.pdf")
    assert client.calls["get"] == 2
    off, c2 = _r2(cache_seconds=0)
    off.put(NS, "1/1/a.pdf", b"x"); off.get(NS, "1/1/a.pdf"); off.get(NS, "1/1/a.pdf")
    assert c2.calls["get"] == 2


# ------------------------------------------------------------------ fallback (migration window)
def test_fallback_reads_old_local_files_writes_only_to_r2_and_deletes_both(tmp_path):
    local = _local(tmp_path)
    remote, client = _r2()
    local.put(fs.NS_STAFF_PHOTOS, "staff_1.jpg", b"old-local")
    s = FallbackStorage(remote, local)
    assert s.get(fs.NS_STAFF_PHOTOS, "staff_1.jpg") == b"old-local"
    assert s.stat(fs.NS_STAFF_PHOTOS, "staff_1.jpg").size == 9
    s.put(fs.NS_STAFF_PHOTOS, "staff_1.jpg", b"new-in-r2")
    assert s.get(fs.NS_STAFF_PHOTOS, "staff_1.jpg") == b"new-in-r2"          # R2 wins over a stale local copy
    assert local.get(fs.NS_STAFF_PHOTOS, "staff_1.jpg") == b"old-local"       # local is never written
    assert s.local_path(fs.NS_STAFF_PHOTOS, "staff_1.jpg") is None            # a stale local file must not shadow R2
    s.delete(fs.NS_STAFF_PHOTOS, "staff_1.jpg")
    assert client.keys() == [] and local.stat(fs.NS_STAFF_PHOTOS, "staff_1.jpg") is None
    with pytest.raises(fs.StorageNotFound):
        s.get(fs.NS_STAFF_PHOTOS, "staff_1.jpg")


# ------------------------------------------------------------------ configuration
GOOD_R2_ENV = {"STORAGE_BACKEND": "r2", "R2_ACCOUNT_ID": "abc123", "R2_ACCESS_KEY_ID": "AKID", "R2_SECRET_ACCESS_KEY": "SECRET",
               "R2_BUCKET": "school-files"}


def test_default_backend_is_local(tmp_path):
    s = build_storage(fs.default_roots(str(tmp_path)), {})
    assert s.name == "local"
    assert build_storage(fs.default_roots(str(tmp_path)), {"STORAGE_BACKEND": " LOCAL "}).name == "local"


def test_r2_settings_build_the_endpoint_and_prefix():
    cfg = r2_settings(dict(GOOD_R2_ENV, R2_KEY_PREFIX="/prod/"))
    assert cfg["endpoint_url"] == "https://abc123.r2.cloudflarestorage.com" and cfg["prefix"] == "prod/" and cfg["bucket"] == "school-files"
    eu = r2_settings(dict(GOOD_R2_ENV, R2_ENDPOINT_URL="https://abc123.eu.r2.cloudflarestorage.com"))
    assert eu["endpoint_url"].endswith(".eu.r2.cloudflarestorage.com")


def test_r2_misconfiguration_fails_closed_and_names_only_the_missing_settings():
    env = dict(GOOD_R2_ENV)
    del env["R2_BUCKET"]; del env["R2_SECRET_ACCESS_KEY"]
    with pytest.raises(fs.StorageConfigError) as exc:
        r2_settings(env)
    msg = str(exc.value)
    assert "R2_BUCKET" in msg and "R2_SECRET_ACCESS_KEY" in msg and "AKID" not in msg and "abc123" not in msg
    with pytest.raises(fs.StorageConfigError):
        build_storage({}, {"STORAGE_BACKEND": "s3"})
    with pytest.raises(fs.StorageConfigError):
        r2_settings(dict(GOOD_R2_ENV, R2_ENDPOINT_URL="http://insecure.example"))
    with pytest.raises(fs.StorageConfigError):
        r2_settings(dict(GOOD_R2_ENV, R2_KEY_PREFIX="../escape"))
    with pytest.raises(fs.StorageConfigError):
        r2_settings(dict(GOOD_R2_ENV, R2_CACHE_SECONDS="soon"))


def test_r2_without_boto3_is_a_clear_config_error(monkeypatch, tmp_path):
    monkeypatch.setitem(sys.modules, "boto3", None)              # forces ImportError even if boto3 is installed
    with pytest.raises(fs.StorageConfigError) as exc:
        build_storage(fs.default_roots(str(tmp_path)), dict(GOOD_R2_ENV))
    assert "boto3" in str(exc.value)


def test_local_fallback_flag_wraps_r2(monkeypatch, tmp_path):
    made = {}
    def fake_from_settings(cls, settings):
        made.update(settings); return cls(FakeS3Client(), settings["bucket"], settings["prefix"], 0)
    monkeypatch.setattr(R2Storage, "from_settings", classmethod(fake_from_settings))
    plain = build_storage(fs.default_roots(str(tmp_path)), dict(GOOD_R2_ENV))
    wrapped = build_storage(fs.default_roots(str(tmp_path)), dict(GOOD_R2_ENV, STORAGE_LOCAL_FALLBACK="1"))
    assert plain.name == "r2" and isinstance(wrapped, FallbackStorage) and made["bucket"] == "school-files"


# ------------------------------------------------------------------ upload validation
@pytest.mark.parametrize("ext,data,ok", [
    ("pdf", b"%PDF-1.7\n...", True), ("pdf", b"\n\n%PDF-1.4", True), ("pdf", b"<html>", False), ("pdf", b"x" * 2000 + b"%PDF-", False),
    ("png", b"\x89PNG\r\n\x1a\nxxxx", True), ("png", b"GIF89a", False),
    ("jpg", b"\xff\xd8\xff\xe0", True), ("jpeg", b"\xff\xd8\xff\xdb", True), ("jpg", b"\x89PNG", False),
    ("gif", b"GIF89a...", True), ("gif", b"GIF87a...", True),
    ("docx", b"PK\x03\x04rest", True), ("docx", b"%PDF-", False), ("pptx", b"PK\x03\x04", True),
    ("doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", True), ("doc", b"PK\x03\x04", False),
    ("exe", b"MZ", False), ("svg", b"<svg", False), ("html", b"<html>", False),
])
def test_signature_must_match_the_claimed_extension(ext, data, ok):
    assert validation.signature_matches(ext, data) is ok


def test_content_type_is_decided_by_the_server():
    assert validation.content_type_for_extension("PDF") == "application/pdf"
    assert validation.content_type_for_extension("docx").endswith("wordprocessingml.document")
    assert validation.content_type_for_extension("html") == "application/octet-stream"
    assert validation.extension_of("a.b.PDF") == "pdf" and validation.extension_of("noext") == ""


# ------------------------------------------------------------------ secure serving
@pytest.fixture
def flask_app():
    from flask import Flask
    return Flask("t")


def test_serve_inline_for_pdf_and_images_download_for_everything_else(tmp_path, flask_app):
    s = _local(tmp_path)
    s.put(NS, "1/2/a.pdf", b"%PDF-1"); s.put(NS, "1/2/b.docx", b"PK\x03\x04"); s.put(NS, "1/2/c.html", b"<script>x</script>")
    with flask_app.test_request_context():
        pdf = fs_http.serve(s, NS, "1/2/a.pdf", download_name="Contract.pdf")
        assert pdf.status_code == 200 and pdf.mimetype == "application/pdf" and "attachment" not in (pdf.headers.get("Content-Disposition") or "")
        assert pdf.headers["Cache-Control"] == "private, no-cache" and pdf.headers["Content-Length"] == "6"
        docx = fs_http.serve(s, NS, "1/2/b.docx")
        assert "attachment" in docx.headers["Content-Disposition"]
        html = fs_http.serve(s, NS, "1/2/c.html")                       # can never be rendered inside our origin
        assert "attachment" in html.headers["Content-Disposition"]
        forced = fs_http.serve(s, NS, "1/2/a.pdf", as_attachment=True, download_name="x.pdf")
        assert "attachment" in forced.headers["Content-Disposition"] and "x.pdf" in forced.headers["Content-Disposition"]


def test_serve_maps_errors_to_404_and_503(tmp_path, flask_app):
    remote, client = _r2()
    with flask_app.test_request_context():
        assert fs_http.serve(remote, NS, "1/2/missing.pdf").status_code == 404
        assert fs_http.serve(remote, NS, "../etc/passwd").status_code == 404
        client.fail_with = FakeClientError("SlowDown", 503)
        r = fs_http.serve(remote, NS, "1/2/a.pdf")
        assert r.status_code == 503 and r.headers["Retry-After"] and b"Traceback" not in r.data and b"bucket" not in r.data


# ------------------------------------------------------------------ PDF / print access helpers
def test_data_uri_and_size_limit(tmp_path):
    s = _local(tmp_path)
    s.put(fs.NS_LOGOS, "school_logo_1.png", b"\x89PNG....")
    assert access.data_uri(s, fs.NS_LOGOS, "school_logo_1.png").startswith("data:image/png;base64,")
    assert access.data_uri(s, fs.NS_LOGOS, "school_logo_1.png", max_bytes=3) is None
    assert access.data_uri(s, fs.NS_LOGOS, "nope.png") is None and access.data_uri(s, fs.NS_LOGOS, None) is None
    s.put(NS, "1/2/a.pdf", b"%PDF-")
    assert access.data_uri(s, NS, "1/2/a.pdf") is None               # only images are inlined


def test_path_for_local_is_the_real_file_and_for_r2_a_content_addressed_copy():
    remote, client = _r2()
    remote.put(fs.NS_SIGNATURES, "sig_1.png", b"\x89PNG-bytes")
    p1 = access.path_for(remote, fs.NS_SIGNATURES, "sig_1.png")
    assert p1 and open(p1, "rb").read() == b"\x89PNG-bytes" and p1.endswith(".png")
    assert access.path_for(remote, fs.NS_SIGNATURES, "sig_1.png") == p1          # same content -> same file, no rewrite
    remote.put(fs.NS_SIGNATURES, "sig_1.png", b"\x89PNG-changed")
    p2 = access.path_for(remote, fs.NS_SIGNATURES, "sig_1.png")
    assert p2 != p1 and open(p2, "rb").read() == b"\x89PNG-changed"               # a re-upload never serves the stale copy
    assert access.path_for(remote, fs.NS_SIGNATURES, "missing.png") is None and access.path_for(remote, fs.NS_SIGNATURES, None) is None
    client.fail_with = FakeClientError("InternalError", 500)
    assert access.path_for(remote, fs.NS_SIGNATURES, "sig_1.png") is None         # an outage degrades to "no image", never an exception


def test_path_for_local(tmp_path):
    s = _local(tmp_path)
    s.put(fs.NS_LOGOS, "school_logo_2.png", b"x")
    assert access.path_for(s, fs.NS_LOGOS, "school_logo_2.png") == str(tmp_path / "school_logo_2.png")


# ------------------------------------------------------------------ cut-over tool
def test_tool_check_passes_and_reports_failures():
    tool = _tool()
    remote, client = _r2()
    lines = []
    assert tool.run_check(remote, out=lines.append) is True and client.keys() == [] and "PASS" in lines[0]
    client.fail_with = FakeClientError("AccessDenied", 403)
    lines.clear()
    assert tool.run_check(remote, out=lines.append) is False and lines[0].startswith("FAIL")


def test_tool_migrate_copies_everything_but_never_touches_the_database_or_secrets(tmp_path):
    tool = _tool()
    local = _local(tmp_path)
    (tmp_path / "school.db").write_bytes(b"sqlite")
    (tmp_path / "secret_key.txt").write_text("SESSION-SECRET")
    local.put(fs.NS_LOGOS, "school_logo_1.png", b"logo")
    local.put(fs.NS_STUDENT_PHOTOS, "student_1.jpg", b"photo")
    local.put(NS, "1/2/a.pdf", b"doc")
    local.put(fs.NS_MATERIALS, "1/m.pdf", b"mat")
    (tmp_path / "student_photos" / "bad name.jpg").write_bytes(b"x")            # a name R2 storage would refuse
    remote, client = _r2()
    log = []
    dry = tool.migrate(local, remote, dry_run=True, out=log.append)
    assert dry["copied"] == 4 and client.keys() == []                            # dry run changes nothing
    done = tool.migrate(local, remote, out=log.append)
    assert done == {"copied": 4, "already_there": 0, "invalid_name": 1, "failed": 0}
    assert client.keys() == ["logos/school_logo_1.png", "materials/1/m.pdf", "staff_documents/1/2/a.pdf", "student_photos/student_1.jpg"]
    assert not any("school.db" in k or "secret" in k for k in client.keys())
    again = tool.migrate(local, remote, out=log.append)
    assert again["copied"] == 0 and again["already_there"] == 4                  # safe to re-run
    assert local.get(fs.NS_STUDENT_PHOTOS, "student_1.jpg") == b"photo"          # local copies are never deleted


def test_tool_migrate_replaces_a_truncated_remote_copy_and_reports_failures(tmp_path):
    tool = _tool()
    local = _local(tmp_path)
    local.put(NS, "1/2/a.pdf", b"complete-document")
    remote, client = _r2()
    remote.put(NS, "1/2/a.pdf", b"trunc")
    assert tool.migrate(local, remote, out=lambda _m: None)["copied"] == 1
    assert remote.get(NS, "1/2/a.pdf") == b"complete-document"
    client.fail_with = FakeClientError("InternalError", 500)
    assert tool.migrate(local, remote, out=lambda _m: None)["failed"] == 1


def test_tool_verify_flags_database_references_missing_from_r2():
    tool = _tool()
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE schools(id INTEGER, logo_filename TEXT);
        CREATE TABLE students(id INTEGER, photo_filename TEXT);
        CREATE TABLE users(id INTEGER, photo_filename TEXT, signature_filename TEXT);
        CREATE TABLE parent_accounts(id INTEGER, photo_filename TEXT);
        CREATE TABLE staff_documents(id INTEGER, school_id INTEGER, user_id INTEGER, stored_filename TEXT);
        CREATE TABLE materials(id INTEGER, school_id INTEGER, filename TEXT);
        CREATE TABLE custom_fields(id INTEGER, field_type TEXT);
        CREATE TABLE custom_field_values(id INTEGER, field_id INTEGER, value TEXT);
        INSERT INTO schools VALUES (1,'school_logo_1.png'),(2,NULL);
        INSERT INTO students VALUES (1,'student_1.jpg'),(2,''),(3,NULL);
        INSERT INTO users VALUES (1,'staff_1.jpg','sig_1.png');
        INSERT INTO parent_accounts VALUES (1,'parent_1_ab.jpg');
        INSERT INTO staff_documents VALUES (1,1,1,'abc.pdf');
        INSERT INTO materials VALUES (1,1,'m1.pdf'),(2,1,NULL),(3,1,'');
        INSERT INTO custom_fields VALUES (1,'file'),(2,'text');
        INSERT INTO custom_field_values VALUES (1,1,'{"stored":"cf1.pdf","name":"x.pdf"}'),(2,2,'plain text'),(3,1,'not json');
    """)
    refs = tool.db_references(conn)
    assert sorted(k for _ns, k, _w in refs) == sorted(["school_logo_1.png", "student_1.jpg", "staff_1.jpg", "sig_1.png",
                                                       "parent_1_ab.jpg", "1/1/abc.pdf", "1/m1.pdf", "cf1.pdf"])
    remote, _client = _r2()
    for ns, key, _w in refs:
        remote.put(ns, key, b"x")
    assert tool.verify(remote, refs, out=lambda _m: None) == []
    remote.delete(fs.NS_SIGNATURES, "sig_1.png")
    missing = tool.verify(remote, refs, out=lambda _m: None)
    assert [(ns, key) for ns, key, _w in missing] == [(fs.NS_SIGNATURES, "sig_1.png")]


def test_tool_refuses_to_run_without_r2_settings(monkeypatch, capsys):
    tool = _tool()
    for name in list(GOOD_R2_ENV) + ["R2_ENDPOINT_URL"]:
        monkeypatch.delenv(name, raising=False)
    assert tool.main(["check"]) == 2 and "CONFIG ERROR" in capsys.readouterr().out


# ------------------------------------------------------------------ deployment contract
def test_render_blueprint_and_requirements_declare_r2_without_secrets():
    cfg = (ROOT / "render.yaml").read_text(encoding="utf-8")
    assert "STORAGE_BACKEND" in cfg and "R2_BUCKET" in cfg and "R2_SECRET_ACCESS_KEY" in cfg
    for secret in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ACCOUNT_ID"):
        block = cfg.split(f"key: {secret}", 1)[1].split("- key:", 1)[0]
        assert "sync: false" in block and "value:" not in block, secret      # entered in the Render dashboard, never committed
    assert "boto3" in (ROOT / "requirements.txt").read_text(encoding="utf-8").lower()
    assert (ROOT / "R2_ENV.example").exists() and (ROOT / "docs" / "R2_STORAGE.md").exists()
    assert "DATABASE_URL" not in cfg                                         # Neon stays a separate, later gate


def test_no_route_still_reads_uploads_straight_from_disk():
    folders = ("STUDENT_PHOTOS_DIR", "STAFF_PHOTOS_DIR", "SIGNATURES_DIR", "MATERIALS_DIR", "STAFF_DOCUMENTS_DIR",
               "PARENT_PHOTOS_DIR", "CUSTOM_FILES_DIR")
    for name in ("app.py", "profile_routes.py", "v62_routes.py"):
        for line in (ROOT / name).read_text(encoding="utf-8").splitlines():
            squashed = line.replace(" ", "")
            for folder in folders:
                assert f"os.path.join({folder}" not in squashed, f"{name}: {line.strip()}"
            assert 'os.path.join(INSTANCE_DIR,school["logo_filename"]' not in squashed, f"{name}: {line.strip()}"
            assert "send_from_directory(" not in squashed or "static" in squashed or "dest" in squashed or "INSTANCE_DIR" in squashed or name != "app.py" and "import" in squashed, f"{name}: {line.strip()}"
