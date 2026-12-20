"""V149 end-to-end scenarios: every upload / preview / download / delete path through the REAL app, on the local
backend and on the R2 backend (a fake S3 client stands in for Cloudflare). Run: python tests/v149_scenarios.py [local|r2]"""
import io, logging, os, re, sys, tempfile, zipfile
MODE = (sys.argv[1] if len(sys.argv) > 1 else "local").lower()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix=f"v149_{MODE}_")
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests")); os.chdir(ROOT)
FAKE = None
if MODE == "r2":
    from fake_s3 import FakeS3Client, FakeClientError
    import file_storage.r2 as r2mod
    FAKE = FakeS3Client()
    os.environ.update(STORAGE_BACKEND="r2", R2_ACCOUNT_ID="acct", R2_ACCESS_KEY_ID="k", R2_SECRET_ACCESS_KEY="s",
                      R2_BUCKET="bucket", R2_KEY_PREFIX="prod", R2_CACHE_SECONDS="0")
    r2mod.R2Storage.from_settings = classmethod(lambda cls, s: cls(FAKE, s["bucket"], s["prefix"], s["cache_seconds"]))
import app as A
from db import get_db
from werkzeug.security import generate_password_hash
from PIL import Image
A.app.config["TESTING"] = False; logging.disable(logging.CRITICAL)
PASS, FAIL = 0, []
def check(n, c, d=""):
    global PASS
    if c: PASS += 1
    else: FAIL.append(n); print("FAIL:", n, d)
def html(r): return r.get_data(as_text=True)
def one(sql, *a):
    c = get_db(); r = c.execute(sql, a).fetchone(); c.close(); return r[0] if r else None
def tok(c, page="/login"):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html(c.get(page)))
    if m: return m.group(1)
    with c.session_transaction() as s: return s.get("_csrf_token")
def login(u):
    A._rate_limit_store.clear(); c = A.app.test_client()
    c.post("/login", data={"username": u, "password": "Pass1234", "csrf_token": tok(c)}, follow_redirects=True); return c
def upload(c, path, field, data, name, page, extra=None):
    d = dict(extra or {}); d["csrf_token"] = tok(c, page); d[field] = (io.BytesIO(data), name)
    return c.post(path, data=d, content_type="multipart/form-data", follow_redirects=True)
def post(c, path, page, data=None):
    d = dict(data or {}); d["csrf_token"] = tok(c, page); return c.post(path, data=d, follow_redirects=True)
def flashes(r): return " | ".join(re.findall(r'class="flash flash-\w+[^"]*"[^>]*>([^<]*)<', html(r)))
def png(w=900, h=1200):
    b = io.BytesIO(); Image.new("RGB", (w, h), (30, 90, 160)).save(b, "PNG"); return b.getvalue()
PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF"
def zipbytes():
    b = io.BytesIO()
    with zipfile.ZipFile(b, "w") as z: z.writestr("word/document.xml", "<x/>")
    return b.getvalue()
def on_disk(d): return os.path.isdir(d) and any(os.scandir(d))
def stored(ns): return [k for k in (FAKE.keys() if FAKE else []) if k.startswith(f"prod/{ns}/")]

c0 = get_db(); c0.execute("UPDATE users SET password_hash=?", (generate_password_hash("Pass1234"),)); c0.commit(); c0.close()
ADMIN, FT = login("admin"), login("aokafor")
ADMIN_ID = one("SELECT id FROM users WHERE username='admin'")
print(f"=== backend under test: {A.STORAGE.name} ===")
check("backend selected from the environment", A.STORAGE.name == ("r2" if MODE == "r2" else "local"), A.STORAGE.name)

print("=== 1) staff passport photograph ===")
r = upload(ADMIN, "/account/photo/upload", "photo", png(), "me.png", f"/staff/{ADMIN_ID}")
fn = one("SELECT photo_filename FROM users WHERE id=?", ADMIN_ID)
check("upload stored and recorded", fn == f"staff_{ADMIN_ID}.jpg", (fn, flashes(r)))
resp = ADMIN.get(f"/staff/{ADMIN_ID}/photo")
check("served as a 4:5 JPEG, private cache", resp.status_code == 200 and resp.mimetype == "image/jpeg" and "private" in resp.headers["Cache-Control"] and Image.open(io.BytesIO(resp.data)).size == (600, 750), (resp.status_code, resp.headers.get("Cache-Control")))
if MODE == "r2":
    check("R2: object is in the bucket under the prefix, NOT on the local disk", stored("staff_photos") == [f"prod/staff_photos/{fn}"] and not on_disk(A.STAFF_PHOTOS_DIR), (stored("staff_photos"), on_disk(A.STAFF_PHOTOS_DIR)))
else:
    check("local: file is on disk", os.path.isfile(os.path.join(A.STAFF_PHOTOS_DIR, fn)))
check("anonymous visitor cannot fetch it", A.app.test_client().get(f"/staff/{ADMIN_ID}/photo").status_code in (302, 401, 403, 404))
bad = upload(ADMIN, "/account/photo/upload", "photo", b"not an image at all", "x.png", f"/staff/{ADMIN_ID}")
check("a non-image is refused and the stored photo is untouched", one("SELECT photo_filename FROM users WHERE id=?", ADMIN_ID) == fn and ADMIN.get(f"/staff/{ADMIN_ID}/photo").status_code == 200)

print("=== 2) signature ===")
upload(ADMIN, "/account/signature/upload", "signature", png(400, 150), "sig.png", f"/staff/{ADMIN_ID}")
sig = one("SELECT signature_filename FROM users WHERE id=?", ADMIN_ID)
check("signature stored", sig == f"sig_{ADMIN_ID}.png", sig)
check("signature served to a logged-in user of the same school", FT.get(f"/staff/{ADMIN_ID}/signature").status_code == 200 and ADMIN.get(f"/staff/{ADMIN_ID}/signature").mimetype == "image/png")
if MODE == "r2": check("R2: signature object present, none on disk", stored("signatures") == [f"prod/signatures/{sig}"] and not on_disk(A.SIGNATURES_DIR))
post(ADMIN, "/account/signature/remove", f"/staff/{ADMIN_ID}")
check("removal clears the record and deletes the stored file", one("SELECT signature_filename FROM users WHERE id=?", ADMIN_ID) is None and ADMIN.get(f"/staff/{ADMIN_ID}/signature").status_code == 404 and (not stored("signatures") if MODE == "r2" else not os.path.exists(os.path.join(A.SIGNATURES_DIR, sig))))

print("=== 3) school logo ===")
school_form = {"school_name": "V149 Test School", "timezone": "Africa/Lagos"}
r = upload(ADMIN, "/admin/school", "logo", png(500, 300), "logo.png", "/admin/school", school_form)
logo = one("SELECT logo_filename FROM schools WHERE id=1")
check("logo normalised to PNG and recorded", logo == "school_logo_1.png", (logo, flashes(r)))
resp = ADMIN.get("/school-logo")
check("served", resp.status_code == 200 and resp.mimetype == "image/png")
if MODE == "r2": check("R2: logo in bucket, not beside the database", stored("logos") == ["prod/logos/school_logo_1.png"] and not os.path.exists(os.path.join(os.environ["DATA_DIR"], "school_logo_1.png")))

print("=== 4) logo flows into PDFs ===")
sid = one("SELECT id FROM students ORDER BY id LIMIT 1")
cls0 = one("SELECT id FROM classes WHERE school_id=1 ORDER BY id LIMIT 1")
def pdf_with_logo():
    return ADMIN.get("/reports/attendance?format=pdf")
before = FAKE.calls["get"] if FAKE else 0
resp = pdf_with_logo()
check("attendance-report PDF builds with the stored logo", resp.status_code == 200 and resp.data[:5] == b"%PDF-", (resp.status_code, resp.data[:80]))
if MODE == "r2": check("R2: the PDF engine fetched the logo through storage", FAKE.calls["get"] > before)
import file_storage.access as _acc
lp = A._stored_path("logos", "school_logo_1.png")
check("PDF/print code gets a real readable image path", lp and os.path.isfile(lp) and Image.open(lp).format == "PNG", lp)
check("inline (data URI) access works for the print sheet", (A._file_data_uri("logos", "school_logo_1.png") or "").startswith("data:image/png;base64,"))

print("=== 5) staff documents: secure upload, preview, download, delete ===")
r = upload(ADMIN, "/account/staff-document/upload", "document", PDF, "contract.pdf", f"/staff/{ADMIN_ID}")
doc = one("SELECT id FROM staff_documents WHERE user_id=?", ADMIN_ID)
check("PDF accepted", doc is not None, flashes(r))
resp = ADMIN.get(f"/staff-document/{doc}")
check("preview: inline PDF with a server-decided type", resp.status_code == 200 and resp.mimetype == "application/pdf" and "attachment" not in resp.headers.get("Content-Disposition", "") and resp.data == PDF)
resp = ADMIN.get(f"/staff-document/{doc}?download=1")
check("download: attachment with the original name", "attachment" in resp.headers.get("Content-Disposition", "") and "contract.pdf" in resp.headers.get("Content-Disposition", ""))
check("stored content type is the server's, not the browser's", one("SELECT mime_type FROM staff_documents WHERE id=?", doc) == "application/pdf")
check("another staff member cannot open it", FT.get(f"/staff-document/{doc}").status_code == 403)
upload(ADMIN, "/account/staff-document/upload", "document", b"<html><script>alert(1)</script></html>", "evil.pdf", f"/staff/{ADMIN_ID}")
check("HTML disguised as a PDF is refused", one("SELECT COUNT(*) FROM staff_documents WHERE user_id=?", ADMIN_ID) == 1)
upload(ADMIN, "/account/staff-document/upload", "document", zipbytes(), "cv.docx", f"/staff/{ADMIN_ID}")
dx = one("SELECT id FROM staff_documents WHERE original_filename='cv.docx'")
resp = ADMIN.get(f"/staff-document/{dx}")
check("Word files are always downloaded, never rendered in the page", resp.status_code == 200 and "attachment" in resp.headers.get("Content-Disposition", ""))
if MODE == "r2": check("R2: both documents are in the bucket, tenant/user scoped", len(stored("staff_documents")) == 2 and all(re.fullmatch(rf"prod/staff_documents/1/{ADMIN_ID}/[0-9a-f]{{24}}\.(pdf|docx)", k) for k in stored("staff_documents")), stored("staff_documents"))
post(ADMIN, f"/staff-document/{doc}/delete", f"/staff/{ADMIN_ID}"); post(ADMIN, f"/staff-document/{dx}/delete", f"/staff/{ADMIN_ID}")
check("delete removes the record AND the stored object", ADMIN.get(f"/staff-document/{doc}").status_code == 404 and (not stored("staff_documents") if MODE == "r2" else not on_disk(A.STAFF_DOCUMENTS_DIR + f"/1/{ADMIN_ID}")))

print("=== 6) student passport photograph ===")
if sid:
    upload(ADMIN, f"/students/{sid}/photo/upload", "photo", png(1600, 900), "wide.png", f"/students/{sid}/profile")
    sf = one("SELECT photo_filename FROM students WHERE id=?", sid)
    check("stored as a normalised JPEG", sf == f"student_{sid}.jpg", sf)
    resp = ADMIN.get(f"/students/{sid}/photo")
    check("served", resp.status_code == 200 and Image.open(io.BytesIO(resp.data)).size == (600, 750))
    if MODE == "r2": check("R2: student photo in bucket only", stored("student_photos") == [f"prod/student_photos/{sf}"] and not on_disk(A.STUDENT_PHOTOS_DIR))
    post(ADMIN, f"/students/{sid}/photo/remove", f"/students/{sid}/profile")
    check("removal clears record and object", one("SELECT photo_filename FROM students WHERE id=?", sid) is None and ADMIN.get(f"/students/{sid}/photo").status_code == 404 and (not stored("student_photos") if MODE == "r2" else not os.path.exists(os.path.join(A.STUDENT_PHOTOS_DIR, sf))))

print("=== 7) learning materials ===")
sess, cls, sub = one("SELECT id FROM sessions WHERE school_id=1 ORDER BY id DESC LIMIT 1"), one("SELECT id FROM classes WHERE school_id=1 ORDER BY id LIMIT 1"), one("SELECT id FROM subjects WHERE school_id=1 ORDER BY id LIMIT 1")
form = {"session_id": sess, "class_id": cls, "subject_id": sub, "title": "Week 1 notes", "kind": "Notes"}
upload(ADMIN, "/materials", "file", PDF, "notes.pdf", "/materials", form)
mid = one("SELECT id FROM materials WHERE title='Week 1 notes'")
check("material uploaded", mid is not None)
if mid:
    mf = one("SELECT filename FROM materials WHERE id=?", mid)
    resp = ADMIN.get(f"/materials/{mid}/download")
    check("download delivers the original bytes under the original name", resp.status_code == 200 and resp.data == PDF and "notes.pdf" in resp.headers.get("Content-Disposition", ""))
    if MODE == "r2": check("R2: key is school-scoped", stored("materials") == [f"prod/materials/1/{mf}"] and not on_disk(A.MATERIALS_DIR))
    upload(ADMIN, "/materials", "file", b"MZ-not-a-document", "tool.pdf", "/materials", {**form, "title": "Fake"})
    check("disguised file refused", one("SELECT COUNT(*) FROM materials WHERE title='Fake'") == 0)
    post(ADMIN, f"/materials/{mid}/delete", "/materials")
    check("delete removes record and object", one("SELECT COUNT(*) FROM materials WHERE id=?", mid) == 0 and (not stored("materials") if MODE == "r2" else not os.path.exists(os.path.join(A.MATERIALS_DIR, "1", mf))))

if MODE == "r2":
    print("=== 8) Cloudflare outage handling ===")
    upload(ADMIN, "/account/photo/upload", "photo", png(), "me.png", f"/staff/{ADMIN_ID}")
    FAKE.fail_with = FakeClientError("InternalError", 500)
    resp = ADMIN.get(f"/staff/{ADMIN_ID}/photo")
    check("a read outage is a clean 503 (not a 500 or a stack trace)", resp.status_code == 503 and b"Traceback" not in resp.data and resp.headers.get("Retry-After"), resp.status_code)
    r = upload(ADMIN, "/account/signature/upload", "signature", png(400, 150), "sig.png", f"/staff/{ADMIN_ID}")
    check("a write outage keeps the old data and tells the user", one("SELECT signature_filename FROM users WHERE id=?", ADMIN_ID) is None and "unavailable" in flashes(r).lower(), flashes(r))
    pdf_resp = pdf_with_logo()
    check("a PDF still builds without the logo during an outage", pdf_resp.status_code == 200 and pdf_resp.data[:5] == b"%PDF-", pdf_resp.status_code)
    FAKE.fail_with = None
    check("service recovers when R2 returns", ADMIN.get(f"/staff/{ADMIN_ID}/photo").status_code == 200)

print("=== school deletion cleans the logo ===")
post(ADMIN, "/admin/school/remove_logo", "/admin/school")
check("logo removal deletes the stored file", one("SELECT logo_filename FROM schools WHERE id=1") is None and (not stored("logos") if MODE == "r2" else not os.path.exists(os.path.join(os.environ["DATA_DIR"], "school_logo_1.png"))))

print(f"\n{PASS} passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
