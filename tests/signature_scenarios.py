"""Signature rendering on result sheets: shown/hidden, dark and clear, original untouched, sits just above its line, identical on screen,
print and PDF, one shared component. Own process, fresh DB, real HTTP + real Chromium. Run: python tests/signature_scenarios.py"""
import base64, glob, hashlib, io, logging, os, re, shutil, subprocess, sys, tempfile, threading
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="sig_"); os.environ["BACKUP_SCHEDULER"] = "0"
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests")); os.chdir(ROOT)
import app as A, html_pdf, signature_render as SR
from db import get_db
from PIL import Image, ImageDraw, ImageStat
from werkzeug.security import generate_password_hash
A.app.config["TESTING"] = False; logging.disable(logging.CRITICAL)
PASS, FAIL = 0, []
def check(n, c, d=""):
    global PASS
    if c: PASS += 1
    else: FAIL.append(n); print("FAIL:", n, str(d)[:400])
def html(r): return r.get_data(as_text=True)
def tok(c, page):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html(c.get(page)))
    if m: return m.group(1)
    with c.session_transaction() as s: return s.get("_csrf_token")
def login(u):
    A._rate_limit_store.clear(); c = A.app.test_client(); c.post("/login", data={"username": u, "password": "Pass1234", "csrf_token": tok(c, "/login")}); return c
def sha(b): return hashlib.sha256(b).hexdigest()
def png(im): b = io.BytesIO(); im.save(b, "PNG"); return b.getvalue()
def scribble(d, fill, w=3): d.line([(20, 70), (45, 30), (70, 80), (95, 25), (120, 75), (150, 40), (185, 72), (230, 50)], fill=fill, width=w, joint="curve")
def ink(b):
    im = Image.open(io.BytesIO(b)).convert("RGBA"); a = im.getchannel("A"); m = a.point(lambda v: 255 if v > 128 else 0)
    return ImageStat.Stat(im.convert("L"), mask=m).mean[0], a.getextrema()[1], m.histogram()[255], im.size, m

# ---- fixtures: a faint semi-transparent PNG (teacher) and a pale scan on white (principal); both with big empty margins
im = Image.new("RGBA", (500, 300), (0, 0, 0, 0)); scribble(ImageDraw.Draw(im), (150, 150, 150, 90)); FAINT = png(im)
im = Image.new("RGB", (600, 260), (255, 255, 255)); scribble(ImageDraw.Draw(im), (170, 170, 185)); buf = io.BytesIO(); im.save(buf, "JPEG", quality=85); PALE = buf.getvalue()
im = Image.new("RGBA", (300, 120), (0, 0, 0, 0)); scribble(ImageDraw.Draw(im), (10, 10, 40, 255)); DARK = png(im)

c0 = get_db(); c0.execute("UPDATE users SET password_hash=?", (generate_password_hash("Pass1234"),))
for fn, data, ct in (("sig_2.png", FAINT, "image/png"), ("sig_1.jpg", PALE, "image/jpeg")):
    assert A._storage_put(A.NS_SIGNATURES, fn, data, ct) is None
c0.execute("UPDATE users SET signature_filename='sig_2.png', use_digital_signature=1 WHERE id=2")
c0.execute("UPDATE users SET signature_filename='sig_1.jpg', use_digital_signature=1 WHERE id=1")
c0.execute("INSERT INTO student_term_info (student_id, term_id, teacher_signed_by, principal_signed_by, teacher_signed_date, principal_signed_date) VALUES (1,1,2,1,'2026-12-01','2026-12-02')")
c0.execute("INSERT INTO result_publication (school_id, class_id, term_id, status) VALUES (1,1,1,'published')")
c0.commit(); c0.close()
ADMIN = login("admin"); ADMIN.get("/admin/result-display-settings")
def setting(**kw):
    c = get_db()
    for k, v in kw.items(): c.execute(f"UPDATE result_display_settings SET {k}=?", (v,))
    c.commit(); c.close()
def user(**kw):
    c = get_db()
    for k, v in kw.items(): c.execute(f"UPDATE users SET {k}=? WHERE id=2", (v,))
    c.commit(); c.close()
setting(show_teacher_signature=1, show_principal_signature=1, show_teacher_sign_date=1, show_principal_sign_date=1, signature_layout="split")
with A.app.test_request_context():
    PRN, PDF, VIEW = (A.url_for("result_print", student_id=1, term_id=1), A.url_for("result_pdf", student_id=1, term_id=1), A.url_for("result", student_id=1, term_id=1))
def sheet(url=PRN):
    r = ADMIN.get(url); assert r.status_code == 200, (url, r.status_code); return html(r)
IMG = re.compile(r'<img class="result-signature-img" src="(data:image/[a-z]+;base64,[^"]+)" alt="([^"]+)"')
def sigs(h): return [(base64.b64decode(u.split(",", 1)[1]), alt) for u, alt in IMG.findall(h)]
def stored(fn): return A.fs_access.read_bytes(A.STORAGE, A.NS_SIGNATURES, fn)

# ============ 1. displays correctly when enabled ============
h = sheet(); found = sigs(h)
check("signature ON: both signatures render as real <img> elements", len(found) == 2 and [a for _, a in found] == ["Class Teacher signature", "Principal signature"], found[:1])
check("...as embedded image data, never a file path or placeholder", 'src="data:image/png;base64,' in h and "/signatures/" not in h and "sig_2.png" not in h and "sig_1.jpg" not in h)
check("...and every one decodes as a real image", all(Image.open(io.BytesIO(b)).size[0] > 0 for b, _ in found))
check("names and dates stay under their lines", "Class Teacher: Mrs. Ada Okafor" in h and "Principal: Administrator" in h and "Date: 01/12/2026" in h or "Date: 01-12-2026" in h or "01/12/2026" in h, re.findall(r"Date: [^<]*", h))
# ============ 2. darkness, proportions, not thickened ============
t_lum, t_alpha, t_px, t_size, t_mask = ink(found[0][0]); p_lum, p_alpha, p_px, p_size, p_mask = ink(found[1][0])
check("a faint semi-transparent signature is rendered dark (mean ink luminance <= 60)", t_lum <= 60, t_lum)
check("...and near-solid instead of washed out (peak opacity >= 240)", t_alpha >= 240, t_alpha)
check("a pale scan on white is also rendered dark and solid", p_lum <= 60 and p_alpha >= 240, (p_lum, p_alpha))
# shape: compare the stroke mask of the ORIGINAL with the displayed one (same bbox + padding): same handwriting, not thicker
def orig_mask(data, faint):
    im = Image.open(io.BytesIO(data)).convert("RGBA")
    if faint: return im.getchannel("A").point(lambda v: 255 if v >= 40 else 0)
    return im.convert("L").point(lambda v: 255 if v < 215 else 0)
for name, data, faint, shown in (("teacher", FAINT, True, found[0][0]), ("principal", PALE, False, found[1][0])):
    om = orig_mask(data, faint); om = om.crop(om.getbbox())
    sm = Image.open(io.BytesIO(shown)).getchannel("A").point(lambda v: 255 if v > 128 else 0); sm = sm.crop(sm.getbbox())
    w, h = min(om.width, sm.width), min(om.height, sm.height)
    oc, sc = list(om.crop((0, 0, w, h)).getdata()), list(sm.crop((0, 0, w, h)).getdata())
    iou = sum(1 for x, y in zip(oc, sc) if x and y) / max(1, sum(1 for x, y in zip(oc, sc) if x or y))
    check(f"{name}: same handwriting (IoU >= 0.9), same proportions (within 2 px)", iou >= 0.9 and abs(om.width - sm.width) <= 2 and abs(om.height - sm.height) <= 2, (om.size, sm.size, iou))
    check(f"{name}: strokes not thickened (ink area within +10%)", sm.histogram()[255] <= om.histogram()[255] * 1.10, (sm.histogram()[255], om.histogram()[255]))
SR_dark = SR.optimised_png(DARK); d_lum = ink(SR_dark)[0]
check("an already dark signature is never made lighter", d_lum <= ink(DARK)[0] + 3, (d_lum, ink(DARK)[0]))
big = Image.new("RGBA", (3000, 900), (0, 0, 0, 0)); scribble(ImageDraw.Draw(big), (0, 0, 0, 255), 20)
bo = Image.open(io.BytesIO(SR.optimised_png(png(big)))); ob = big.getchannel("A").getbbox()
check("large images are scaled down only (<= max width) with the aspect ratio kept", bo.width <= SR.MAX_WIDTH and abs(bo.width / bo.height - (ob[2] - ob[0] + 4) / (ob[3] - ob[1] + 4)) < 0.05, (bo.size, ob))
tiny = Image.new("RGBA", (60, 30), (0, 0, 0, 0)); ImageDraw.Draw(tiny).line([(2, 25), (30, 3), (57, 20)], fill=(0, 0, 0, 255), width=2); to = Image.open(io.BytesIO(SR.optimised_png(png(tiny))))
check("small images are never enlarged", to.width <= 60 and to.height <= 30, to.size)
check("an unreadable or blank upload falls back safely instead of failing", SR.optimised_png(b"junk") is None and SR.data_uri(b"junk").startswith("data:image/") and SR.optimised_png(png(Image.new("RGBA", (40, 40), (0, 0, 0, 0)))) is None)
# ============ 3. the uploaded file and the records are untouched ============
check("the stored originals are byte-for-byte unchanged after rendering", sha(stored("sig_2.png")) == sha(FAINT) and sha(stored("sig_1.jpg")) == sha(PALE))
disk = [p for p in glob.glob(os.path.join(os.environ["DATA_DIR"], "signatures", "*"))]
check("...also on disk", {os.path.basename(p): sha(open(p, "rb").read()) for p in disk} == {"sig_2.png": sha(FAINT), "sig_1.jpg": sha(PALE)})
c = get_db(); rows = c.execute("SELECT id, signature_filename, use_digital_signature FROM users WHERE id IN (1,2) ORDER BY id").fetchall(); c.close()
check("...and the stored signature records are unchanged", [tuple(r) for r in rows] == [(1, "sig_1.jpg", 1), (2, "sig_2.png", 1)])
# ============ 4. OFF / no image: no blank space, no leftovers ============
setting(show_teacher_signature=0, show_principal_signature=0)
h = sheet()
check("signature OFF: no signature image, line, space or signer name at all (dates still shown)", not any(x in h for x in ("result-signature-img", "result-signature-line", "result-signature-space", "result-signature-name", "Class Teacher:", "Principal:")) and h.count("<small>Date:") >= 2)
setting(show_teacher_sign_date=0, show_principal_sign_date=0); h = sheet()
check("signature AND date OFF: the whole signature section disappears (no blank block)", "class=\"rs-sign" not in h and "result-signature" not in h.split("</style>")[-1])
setting(show_teacher_signature=1, show_principal_signature=1, show_teacher_sign_date=1, show_principal_sign_date=1)
user(use_digital_signature=0); h = sheet()
check("option ON but this signer's digital signature is off: an empty line to sign by hand (no broken image)", h.count("result-signature-space") == 1 and "alt=\"Class Teacher signature\"" not in h and "alt=\"Principal signature\"" in h)
user(use_digital_signature=1)
A._storage_put(A.NS_SIGNATURES, "sig_2.png", b"not really an image", "image/png"); r = ADMIN.get(PRN)
check("a corrupt stored signature never breaks the result sheet", r.status_code == 200 and "Class Teacher" in html(r))
A._storage_put(A.NS_SIGNATURES, "sig_2.png", FAINT, "image/png")
# ============ 5. ONE shared component ============
tpls = {p: open(p, encoding="utf-8").read() for p in glob.glob(os.path.join(ROOT, "templates", "**", "*.html"), recursive=True)}
check("the signature <img> exists in exactly one template (the shared macro)", [os.path.basename(p) for p, t in tpls.items() if "result-signature-img" in t] == ["result_signature.html"])
check("the result sheet calls the macro once per signer and has no signature markup of its own", tpls[os.path.join(ROOT, "templates/_result_sheet.html")].count("result_signature(") == 2 and not any("rs-line-img" in t for t in tpls.values()))
# ============ 6. real browser: geometry on screen and in print, every signature placement ============
from werkzeug.serving import make_server
from playwright.sync_api import sync_playwright
srv = make_server("127.0.0.1", 0, A.app, threaded=True); port = srv.server_port; threading.Thread(target=srv.serve_forever, daemon=True).start()
GEO = """() => [...document.querySelectorAll('.result-signature-sign')].map(s => { const i = s.querySelector('.result-signature-img'), l = s.querySelector('.result-signature-line'), n = s.querySelector('.result-signature-name');
  const ib = i.getBoundingClientRect(), lb = l.getBoundingClientRect(), nb = n.getBoundingClientRect(); const box = s.closest('.result-signature').getBoundingClientRect();
  return {w: ib.width, h: ib.height, nw: i.naturalWidth, nh: i.naturalHeight, gap: lb.top - ib.bottom, cx: (ib.left + ib.right) / 2, lcx: (lb.left + lb.right) / 2, lineTop: lb.top, lineW: lb.width,
          nameGap: nb.top - lb.bottom, nameH: nb.height, nameInBox: nb.bottom <= box.bottom + 0.5 && nb.top >= box.top, loaded: i.complete && i.naturalWidth > 0, op: getComputedStyle(i).opacity, filter: getComputedStyle(i).filter, fit: getComputedStyle(i).objectFit} }) """
def geo_ok(label, g, level=True):
    check(f"{label}: two signatures loaded, fully opaque, unfiltered", len(g) == 2 and all(x["loaded"] and x["op"] == "1" and x["filter"] == "none" for x in g), g)
    check(f"{label}: within the 130 x 48 px box, proportions exact (no stretch)", all(x["w"] <= 131 and x["h"] <= 49 and abs(x["w"] / x["h"] - x["nw"] / x["nh"]) / (x["nw"] / x["nh"]) < 0.02 for x in g), g)
    check(f"{label}: sits just above its line (0-4 px gap, same for both)", all(-0.5 <= x["gap"] <= 4 for x in g) and abs(g[0]["gap"] - g[1]["gap"]) <= 1, [x["gap"] for x in g])
    check(f"{label}: centred on its line", all(abs(x["cx"] - x["lcx"]) <= 1.5 for x in g), [(x["cx"], x["lcx"]) for x in g])
    if level and abs(g[0]["nameH"] - g[1]["nameH"]) < 1:      # side by side and both names on the same number of lines
        check(f"{label}: both lines level with each other", abs(g[0]["lineTop"] - g[1]["lineTop"]) <= 1.5, [x["lineTop"] for x in g])
    check(f"{label}: name stays directly under its line, inside the same block", all(0 <= x["nameGap"] <= 6 and x["nameInBox"] for x in g), [(x["nameGap"], x["nameInBox"]) for x in g])
results = {}
with sync_playwright() as p:
    b = p.chromium.launch(args=["--no-sandbox"]); ctx = b.new_context(viewport={"width": 1100, "height": 1400}); pg = ctx.new_page()
    pg.goto(f"http://127.0.0.1:{port}/login"); pg.fill("input[name=username]", "admin"); pg.fill("input[name=password]", "Pass1234"); pg.click("button[type=submit]"); pg.wait_for_load_state("networkidle")
    for layout in ("split", "stacked", "right"):
        setting(signature_layout=layout)
        pg.goto(f"http://127.0.0.1:{port}{PRN}"); pg.wait_for_selector(".result-signature-img"); pg.wait_for_timeout(300)
        pg.emulate_media(media="screen"); screen = pg.evaluate(GEO)
        pg.emulate_media(media="print"); pg.evaluate("window.dispatchEvent(new Event('beforeprint'))"); pg.wait_for_timeout(200); prt = pg.evaluate(GEO)
        geo_ok(f"[{layout}] screen", screen, layout != "stacked"); geo_ok(f"[{layout}] print", prt, layout != "stacked")
        check(f"[{layout}] screen and print match (image size and gap)", all(abs(a["w"] - b_["w"]) <= max(2, a["w"] * .08) and abs(a["h"] - b_["h"]) <= max(2, a["h"] * .08) and abs(a["gap"] - b_["gap"]) <= 2 for a, b_ in zip(screen, prt)), (screen[0], prt[0]))
        results[layout] = prt
    pg.emulate_media(media="screen"); pg.set_viewport_size({"width": 390, "height": 800}); pg.goto(f"http://127.0.0.1:{port}{VIEW}"); pg.wait_for_selector(".result-signature-img"); pg.wait_for_timeout(300)
    mob = pg.evaluate(GEO); check("phone-width browser view: signatures loaded, proportional, on their lines", len(mob) == 2 and all(x["loaded"] and abs(x["w"] / x["h"] - x["nw"] / x["nh"]) / (x["nw"] / x["nh"]) < 0.02 and -0.5 <= x["gap"] <= 4 for x in mob), mob)
    check("images are fully decoded before printing (print/PDF wait for them)", pg.evaluate(html_pdf.IMAGES_READY_JS) is not None and pg.evaluate("() => [...document.images].every(i => i.complete && i.naturalWidth > 0)"))
    b.close()
setting(signature_layout="split")
pt = open(os.path.join(ROOT, "templates/result_print.html"), encoding="utf-8").read()
check("the print page waits for images (imagesReady) before window.print()", "function imagesReady()" in pt and "imagesReady().then(function(){fit();window.print();" in pt)
css = open(os.path.join(ROOT, "static/css/result-sheet.css"), encoding="utf-8").read()
check("signature + name kept together across page breaks (break-inside: avoid)", ".result-signature{" in css and "break-inside:avoid" in css.split(".result-signature{")[1].split("}")[0] and "page-break-inside:avoid" in css.split(".result-signature-sign{")[1].split("}")[0])
# ============ 7. downloaded PDFs: Chromium engine ============
def pdfimages(pdf):
    path = os.path.join(os.environ["DATA_DIR"], "x.pdf"); open(path, "wb").write(pdf)
    out = subprocess.run(["pdfimages", "-list", path], capture_output=True, text=True).stdout.splitlines()[2:]
    return [(r.split()[2], int(r.split()[3]), int(r.split()[4])) for r in out if r.split()]
t_png, p_png = Image.open(io.BytesIO(found[0][0])).size, Image.open(io.BytesIO(found[1][0])).size
html_pdf._state.update(checked=False)
if html_pdf.engine_available():
    r = ADMIN.get(PDF); pdf = r.data
    check("PDF (Chromium): downloads as a PDF", r.status_code == 200 and pdf[:4] == b"%PDF")
    imgs = pdfimages(pdf)
    check("PDF (Chromium): signatures embedded at FULL resolution (not downscaled)", {(w, h) for k, w, h in imgs if k == "image"} >= {t_png, p_png}, imgs)
    check("PDF (Chromium): transparency kept (soft mask present)", sum(1 for k, w, h in imgs if k == "smask" and (w, h) in (t_png, p_png)) >= 2, imgs)
    # where exactly are the signatures in the PDF page, and are they dark and just above the line?
    state = {}
    with ADMIN.session_transaction() as s: sess = dict(s)
    doc = html(ADMIN.get(PRN))
    rect = html_pdf.render_documents(A.app, sess, [doc], probe="() => [...document.querySelectorAll('.result-signature-sign')].map(s => { const i = s.querySelector('.result-signature-img').getBoundingClientRect(), l = s.querySelector('.result-signature-line').getBoundingClientRect(); return {x: i.left, y: i.top, w: i.width, h: i.height, ly: l.top, lx: l.left, lw: l.width}; })")[0]
    pdf2 = html_pdf.render_documents(A.app, sess, [doc])[0]
    path = os.path.join(os.environ["DATA_DIR"], "page"); open(path + ".pdf", "wb").write(pdf2)
    subprocess.run(["pdftoppm", "-r", "192", "-png", "-f", "1", "-l", "1", path + ".pdf", path], check=True)
    page = Image.open(glob.glob(path + "*.png")[0]).convert("L"); S = 2.0
    for i, r_ in enumerate(rect):
        box = page.crop((int(r_["x"] * S), int(r_["y"] * S), int((r_["x"] + r_["w"]) * S), int((r_["y"] + r_["h"]) * S)))
        darks = box.point(lambda v: 255 if v < 110 else 0).histogram()[255]
        line_row = page.crop((int(r_["lx"] * S), int(r_["ly"] * S) - 1, int((r_["lx"] + r_["lw"]) * S), int(r_["ly"] * S) + 4))
        line_dark = min(line_row.getdata()) < 120
        check(f"PDF (Chromium) signature {i + 1}: dark, clearly visible ink in the page (>= 150 dark px)", darks >= 150, darks)
        check(f"PDF (Chromium) signature {i + 1}: the line is drawn right under it", line_dark)
else:
    print("SKIP: Chromium PDF engine unavailable")
# ============ 8. downloaded PDFs: reportlab fallback engine ============
html_pdf._state.update(checked=True, ok=False); r = ADMIN.get(PDF); html_pdf._state.update(checked=False)
imgs = pdfimages(r.data)
check("PDF (fallback engine): valid PDF with both prepared signatures embedded", r.status_code == 200 and r.data[:4] == b"%PDF" and {(w, h) for k, w, h in imgs if k == "image"} >= {t_png, p_png}, imgs)
check("PDF (fallback engine): signer names printed under the lines", "Class Teacher" in " ".join(pg.extract_text() for pg in __import__("pypdf").PdfReader(io.BytesIO(r.data)).pages))
srv.shutdown()
print(f"\n{PASS} passed, {len(FAIL)} failed"); sys.exit(1 if FAIL else 0)
