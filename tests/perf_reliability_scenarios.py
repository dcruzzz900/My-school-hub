"""Query batching, settings page weight, the PDF queue with its real worker process, and performance logging.
Runs on a throwaway DATA_DIR:  python tests/perf_reliability_scenarios.py"""
import io, json, logging, os, random, re, signal, subprocess, sys, tempfile, time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]
DATA = tempfile.mkdtemp(prefix="perfrel_")
os.environ.update(DATA_DIR=DATA, SECRET_KEY="perf-test", BACKUP_SCHEDULER="0", DB_HEALTH_INTERVAL_HOURS="0", PDF_JOB_MODE="external")
os.environ.pop("DATABASE_URL", None)

import app as A, db, pdf_jobs, pdf_worker, perf_monitor, html_pdf          # noqa: E402
import legacy_academic_oracle as OLD                                         # noqa: E402
from flask import session                                                    # noqa: E402
from werkzeug.security import generate_password_hash                         # noqa: E402

PASS, FAIL = 0, []


def check(name, ok, extra=""):
    global PASS
    if ok:
        PASS += 1
    else:
        FAIL.append(name)
        print("FAIL:", name, extra)


def wait_for(fn, seconds=120):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return True
        time.sleep(0.2)
    return False


# ---------------------------------------------------------------- data: two schools, ties, gaps, two sessions
rnd = random.Random(3)
c = db.get_db()
first = dict(c.execute("SELECT * FROM schools ORDER BY id LIMIT 1").fetchone())
second = {**first, "id": 2, "name": "Second School", "tenant_id": "tenant-two", "school_code": "TWO2", "subdomain": None}
if "client_uuid" in second:
    second["client_uuid"] = None
c.execute(f"INSERT INTO schools ({','.join(second)}) VALUES ({','.join('?' * len(second))})", list(second.values()))
db.seed_school_defaults(c, 2)
world = {}
for sid in (first["id"], 2):
    c.execute("UPDATE schools SET cumulative_enabled=1, activation_status='active' WHERE id=?", (sid,))
    c.execute("UPDATE terms SET is_active=0 WHERE session_id IN (SELECT id FROM sessions WHERE school_id=?)", (sid,))
    terms, sessions = [], []
    for n in range(2):
        s = c.execute("INSERT INTO sessions (school_id,name,is_active) VALUES (?,?,?)", (sid, f"S{n}-{sid}", n)).lastrowid
        sessions.append(s)
        for i, t in enumerate(("1st Term", "2nd Term", "3rd Term")):
            terms.append((s, c.execute("INSERT INTO terms (session_id,name,is_active) VALUES (?,?,?)", (s, t, int(n == 1 and i == 2))).lastrowid))
    subjects = [c.execute("INSERT INTO subjects (school_id,name) VALUES (?,?)", (sid, f"Perf {i}")).lastrowid for i in range(8)]
    klass = c.execute("INSERT INTO classes (school_id,name) VALUES (?,?)", (sid, f"PERF{sid}")).lastrowid
    for sub in subjects:
        c.execute("INSERT INTO class_subjects (class_id,subject_id) VALUES (?,?)", (klass, sub))
    students = []
    for i in range(20):
        st = c.execute("INSERT INTO students (school_id,class_id,first_name,last_name,admission_no,is_active) VALUES (?,?,?,?,?,?)",
                       (sid, klass, "F", f"L{i:02d}", f"P{sid}-{i}", 0 if i == 9 else 1)).lastrowid
        students.append(st)
        for _s, t in terms:
            for k, sub in enumerate(subjects):
                if i != 11 and (i in (3, 4) or rnd.random() > 0.08):
                    marks = (7.5, 8.25, 41.3) if i in (3, 4) else (round(rnd.uniform(0, 20), 2), rnd.randint(0, 20), round(rnd.uniform(0, 60), 1))
                    c.execute("INSERT INTO scores (student_id,subject_id,term_id,ca1,ca2,exam) VALUES (?,?,?,?,?,?)", (st, sub, t, *marks))
    admin = c.execute("INSERT INTO users (school_id,username,password_hash,name,role,tenant_id,is_active) VALUES (?,?,?,?,?,?,1)",
                      (sid, f"perfadmin{sid}", generate_password_hash("x"), "Perf Admin", "admin",
                       c.execute("SELECT tenant_id FROM schools WHERE id=?", (sid,)).fetchone()[0])).lastrowid
    world[sid] = dict(klass=klass, terms=terms, sessions=sessions, students=students, admin=admin)
c.commit()
c.close()


def client_for(sid):
    cl = A.app.test_client()
    with cl.session_transaction() as s:
        conn = db.get_db()
        tenant = conn.execute("SELECT tenant_id FROM schools WHERE id=?", (sid,)).fetchone()[0]
        conn.close()
        s.update(user_id=world[sid]["admin"], role="admin", school_id=sid, tenant_id=tenant, name="Perf Admin", _csrf_token="tok")
    return cl


def plain(v):
    if hasattr(v, "keys") and not isinstance(v, dict):
        return {k: plain(v[k]) for k in v.keys()}
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    return repr(v)


# ---------------------------------------------------------------- 1. same academic results as before, far fewer queries
for sid, w in world.items():
    with A.app.test_request_context("/"):
        session["school_id"] = sid
        conn = db.get_db()
        seen = []
        conn.set_trace_callback(seen.append)
        for s, t in w["terms"]:
            new = A.build_broadsheet_data(conn, w["klass"], t)
            check(f"broadsheet school {sid} term {t} equals the old calculation", plain(new) == plain(OLD.build_broadsheet_data(conn, w["klass"], t)))
        for s in w["sessions"]:
            for upto in [None] + [t for ss, t in w["terms"] if ss == s]:
                new = A.build_cumulative_broadsheet_data(conn, w["klass"], s, upto)
                check(f"cumulative school {sid} session {s} upto {upto} equals the old calculation",
                      plain(new) == plain(OLD.build_cumulative_broadsheet_data(conn, w["klass"], s, upto)))
        t = w["terms"][-1][1]
        rows = A.build_broadsheet_data(conn, w["klass"], t)[1]
        tied = [r["position"] for r in rows if r["student"]["id"] in w["students"][3:5]]
        check("tied students share a position", len(tied) == 2 and tied[0] == tied[1], tied)
        check("an inactive student is not ranked", w["students"][9] not in [r["student"]["id"] for r in rows])
        check("only this school's students appear", {r["student"]["id"] for r in rows} <= set(w["students"]))
        for st in (w["students"][0], w["students"][9]):                     # listed student and inactive student
            data = A.build_result_data(conn, st, t)
            old_pos = OLD.compute_subject_positions(conn, [r["student"]["id"] for r in rows],
                                                    [x["id"] for x in A.build_broadsheet_data(conn, w["klass"], t)[0]], t)
            stored = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
                "SELECT s.name, sc.ca1, sc.ca2, sc.exam FROM scores sc JOIN subjects s ON s.id=sc.subject_id WHERE sc.student_id=? AND sc.term_id=?", (st, t))}
            check(f"result sheet marks match the stored scores (student {st})",
                  {d["name"]: (d["ca1"], d["ca2"], d["exam"]) for d in data["subjects"] if d["total"] != "-"} == stored)
            check("grades match db.grade_for", all((d["grade"], d["remark"]) == db.grade_for(d["total"], conn, sid)
                                                   for d in data["subjects"] if d["total"] != "-"))
            if st == w["students"][0]:
                ids = [x["id"] for x in A.build_broadsheet_data(conn, w["klass"], t)[0]]
                check("subject positions match the old ranking",
                      [d["position"] for d in data["subjects"]] == [old_pos[i].get(st) for i in ids])
        seen.clear()
        A.build_broadsheet_data(conn, w["klass"], t)
        check("broadsheet needs at most 6 queries", len(seen) <= 6, len(seen))
        seen.clear()
        with A.reuse_calculations():
            for st in w["students"]:
                A.build_result_data(conn, st, t)
        check("a whole class reads the score table only a few times", sum("FROM scores" in q for q in seen) <= 6,
              sum("FROM scores" in q for q in seen))
        conn.close()

# ---------------------------------------------------------------- 2. result display settings
admin, other = client_for(first["id"]), client_for(2)
from PIL import Image                                                        # noqa: E402
Image.frombytes("RGB", (300, 300), random.Random(1).randbytes(270000)).save(os.path.join(DATA, "perf_logo.png"))
c = db.get_db(); c.execute("UPDATE schools SET logo_filename='perf_logo.png' WHERE id=?", (first["id"],)); c.commit(); c.close()
r = admin.get("/admin/result-display-settings")
page = r.get_data(as_text=True)
keys = [t[0] for t in A.RESULT_TEMPLATES]
check("settings page loads and is small", r.status_code == 200 and len(r.data) < 150_000, len(r.data))
check("all six designs are offered with a thumbnail", len(keys) == 6 and all(f'value="{k}"' in page and f"th-{k}" in page for k in keys))
check("only one full sheet is rendered", page.count('<article class="rs-sheet') == 1)
check("no base64 image in the page", "data:image" not in page)
for key in keys:
    j = admin.post("/api/result-display-settings/preview", json={"values": {"template": key}}, headers={"X-CSRF-Token": "tok"}).get_json()
    check(f"full preview of {key} on demand", j["ok"] and f"rs-style-{key}" in j["html"] and "data:image" not in j["html"])
logo = re.search(r'src="(/admin/result-display-settings/logo[^"]*)"', page)
check("preview logo loads", logo and admin.get(logo.group(1)).status_code == 200)
check("another school never receives this logo", other.get(logo.group(1)).status_code == 404)
check("anonymous cannot fetch it", A.app.test_client().get(logo.group(1)).status_code in (302, 401, 403))
r = admin.post("/admin/result-display-settings", data={"csrf_token": "tok", "template": "bold_banner", "show_logo": "1", "cumulative_enabled": "1"})
c = db.get_db()
saved = c.execute("SELECT template FROM result_display_settings WHERE school_id=?", (first["id"],)).fetchone()[0]
c.close()
check("chosen design is saved", r.status_code == 302 and saved == "bold_banner", (r.status_code, saved))
with A.app.test_request_context("/"):
    c = db.get_db()
    check("print/PDF still embeds the logo", A.result_sheet_settings(c, first["id"])["logo"].startswith("data:image"))
    c.close()

# ---------------------------------------------------------------- 3. the queue and the REAL worker process
store, _local = A._pdf_job_runtime()
os.makedirs(store.dir, exist_ok=True)
open(pdf_worker.heartbeat_path(store), "w").close()                          # pretend a worker is alive: web must only queue
w = world[first["id"]]
term = w["terms"][-1][1]
CLASS = f"/class/{w['klass']}/results_pdf?term_id={term}"
SHEET = f"/broadsheet/{w['klass']}/pdf?term_id={term}"
job_id = lambda r: re.search(r"/pdf-jobs/([A-Za-z0-9_-]+)", r.headers.get("Location", "")).group(1)
r = admin.get(CLASS)
check("unpublished results still cannot be downloaded", r.status_code == 403, r.status_code)
c = db.get_db()
c.execute("INSERT INTO result_publication(school_id,tenant_id,class_id,term_id,status,published_at) VALUES (?,?,?,?,'published',CURRENT_TIMESTAMP)",
          (first["id"], first["tenant_id"], w["klass"], term))
c.commit(); c.close()
r = admin.get(CLASS)
check("a large class download is queued automatically", r.status_code == 302 and "/pdf-jobs/" in r.headers["Location"])
a = job_id(r)
check("submitting it again returns the same job", job_id(admin.get(CLASS + "&background=1")) == a)
b = job_id(admin.get(SHEET + "&background=1"))
check("the web process did not render", [store.read(x)["status"] for x in (a, b)] == ["queued", "queued"])
job_text = open(store._json(a)).read()
check("job file has no CSRF token and is private", '"tok"' not in job_text and os.stat(store._json(a)).st_mode & 0o077 == 0)
c = db.get_db(); c.commit(); c.close()


def start_worker():
    return subprocess.Popen([sys.executable, os.path.join(ROOT, "pdf_worker.py")], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop_worker(p):
    p.send_signal(signal.SIGTERM)
    p.wait(40)


worker = start_worker()
check("the dedicated worker completes both jobs", wait_for(lambda: all(store.read(x)["status"] == "completed" for x in (a, b))),
      [store.read(x) for x in (a, b)])
check("downloads are PDFs", all(admin.get(f"/pdf-jobs/{x}/download").data[:4] == b"%PDF" for x in (a, b)))
check("session copy is discarded afterwards", store.read(a)["session"] is None)
check("another school cannot download", other.get(f"/pdf-jobs/{a}/download").status_code == 404)
stop_worker(worker)
check("the worker exits cleanly on SIGTERM", worker.returncode == 0, worker.returncode)

# a renderer killed mid-job: the job is not lost, and the next worker finishes it
job = store.create(kind="broadsheet", school_id=first["id"], user_id=w["admin"], filename="k.pdf", path=SHEET + "&scale=1.1",
                   session={**dict(user_id=w["admin"], role="admin", school_id=first["id"], tenant_id=first["tenant_id"])})
code = ("import sys,time; sys.path.insert(0,%r); import pdf_jobs,pdf_worker\n"
        "s=pdf_worker.make_store(%r)\n"
        "pdf_jobs.drain(s, lambda j: time.sleep(600))" % (ROOT, DATA))
dead = subprocess.Popen([sys.executable, "-c", code])
check("job is processing", wait_for(lambda: store.read(job["id"])["status"] == "processing", 30))
dead.kill(); dead.wait()
check("after a crash the job file is intact", store.read(job["id"])["status"] == "processing")
worker = start_worker()
check("a restarted worker picks it up and completes it", wait_for(lambda: store.read(job["id"])["status"] == "completed"), store.read(job["id"]))
check("it took two attempts", store.read(job["id"])["attempts"] == 2)
stop_worker(worker)

# permission is checked again at render time; a failed job can be retried
r = admin.get(SHEET + "&background=1&scale=0.9")
f = job_id(r)
c = db.get_db(); c.execute("UPDATE users SET is_active=0 WHERE id=?", (w["admin"],)); c.commit(); c.close()
worker = start_worker()
check("a deactivated account's queued job fails", wait_for(lambda: store.read(f)["status"] == "failed"), store.read(f))
check("nothing was produced", not os.path.exists(store.pdf_path(f)))
c = db.get_db(); c.execute("UPDATE users SET is_active=1 WHERE id=?", (w["admin"],)); c.commit(); c.close()
admin = client_for(first["id"])
check("retry needs the CSRF token", admin.post(f"/pdf-jobs/{f}/retry").status_code == 302 and store.read(f)["status"] == "failed")
check("another school cannot retry it", other.post(f"/pdf-jobs/{f}/retry", data={"csrf_token": "tok"}).status_code == 404)
admin.post(f"/pdf-jobs/{f}/retry", data={"csrf_token": "tok"})
check("retry completes", wait_for(lambda: store.read(f)["status"] == "completed"), store.read(f))
stop_worker(worker)

# thread mode (small instances): a job orphaned by a web-worker restart is picked up again by the status poll
os.environ["PDF_JOB_MODE"] = "thread"
job = store.create(kind="broadsheet", school_id=first["id"], user_id=w["admin"], filename="t.pdf", path=SHEET + "&scale=1.2",
                   session=dict(user_id=w["admin"], role="admin", school_id=first["id"], tenant_id=first["tenant_id"]))
store.claim_next()                                                            # "processing", but nobody is rendering it
admin = client_for(first["id"])
check("status poll restarts an orphaned job", wait_for(lambda: admin.get(f"/pdf-jobs/{job['id']}/status").get_json()["status"] == "completed"),
      store.read(job["id"]))
os.environ["PDF_JOB_MODE"] = "external"

# a large class is rendered in batches: progress, one page per student, repeated logo stored once, resume after failure
import pdf_batches                                                           # noqa: E402
from pypdf import PdfReader                                                  # noqa: E402
os.environ.update(PDF_JOB_MODE="external", PDF_BATCH_SIZE="6")
open(pdf_worker.heartbeat_path(store), "w").close()
real_render, calls, seen_progress = html_pdf.render_documents, [], []


def flaky(app_, sess, docs, probe=None):
    calls.append(len(docs))
    if len(calls) == 3:
        raise RuntimeError("renderer crashed")
    return real_render(app_, sess, docs, probe)


real_update = store.update


def spy(job_id_, **fields):
    if "progress" in fields:
        seen_progress.append(fields["progress"]["done"])
    return real_update(job_id_, **fields)


html_pdf.render_documents, store.update = flaky, spy
admin = client_for(first["id"])
big = job_id(admin.get(CLASS + "&background=1&scale=1.05"))
job = store.claim_next()
pdf_jobs.run_job(store, job, A.render_pdf_job)
parts = [f for f in os.listdir(store.dir) if f.startswith(big + ".part-")]
check("a failure keeps the finished batches", store.read(big)["status"] == "failed" and len(parts) == 2, (store.read(big), parts))
check("progress was reported per batch", seen_progress == [6, 12], seen_progress)
calls.clear(); seen_progress.clear()
html_pdf.render_documents = lambda app_, sess, docs, probe=None: (calls.append(len(docs)), real_render(app_, sess, docs, probe))[1]
admin.post(f"/pdf-jobs/{big}/retry", data={"csrf_token": "tok"})
job = store.claim_next()
pdf_jobs.run_job(store, job, A.render_pdf_job)
done = store.read(big)
listed = 19
check("retry completes", done["status"] == "completed", done)
check("retry renders only the unfinished batches", calls == [6, 1], calls)
pages = PdfReader(store.pdf_path(big)).pages
check("one page per listed student", len(pages) == listed, len(pages))
order = [re.search(rf"P{first['id']}-(\d+)", p.extract_text()) for p in pages]
names = [re.search(r"L(\d\d)", p.extract_text()) for p in pages]
check("pages follow the class order", [int(m.group(1)) for m in names if m] == [i for i in range(20) if i != 9], ([m and m.group(0) for m in names], pages[0].extract_text()[:300]))
images = {o.indirect_reference.idnum for p in pages for o in p["/Resources"].get("/XObject", {}).values()
          if o.get("/Subtype") == "/Image"}
check("the repeated logo is stored once, not once per page", 0 < len(images) <= 3, len(images))
check("batch files are removed afterwards", not [f for f in os.listdir(store.dir) if ".part-" in f])
html_pdf.render_documents, store.update = real_render, real_update
os.environ.pop("PDF_BATCH_SIZE")

# small instance: a large class is drawn without the browser, in whichever of the six designs was chosen
limit = os.path.join(DATA, "limit")
for value, small in ((str(512 << 20), True), (str(2048 << 20), False), ("max", False)):
    open(limit, "w").write(value)
    check(f"memory limit {value}: small instance is {small}", pdf_batches.small_instance((limit,)) is small)
os.environ.update(PDF_CLASS_ENGINE="simple", PDF_SIMPLE_MIN_STUDENTS="15")
browser_calls, real_render = [], html_pdf.render_documents
html_pdf.render_documents = lambda *a, **k: browser_calls.append(1)
for key in [t[0] for t in A.RESULT_TEMPLATES]:
    c = db.get_db()
    c.execute("UPDATE result_display_settings SET template=? WHERE school_id=?", (key, first["id"]))
    c.execute("UPDATE result_publication SET sheet_snapshot=NULL WHERE school_id=?", (first["id"],))
    c.commit(); c.close()
    r = admin.get(CLASS + "&background=1&scale=1.0" + str(len(key)))
    check("the status page says which maker is used", "simple=1" in r.headers["Location"])
    j = store.claim_next()
    pdf_jobs.run_job(store, j, A.render_pdf_job)
    done = store.read(j["id"])
    check(f"{key}: ReportLab PDF with one page per student",
          done["status"] == "completed" and len(PdfReader(store.pdf_path(j["id"])).pages) == 19, done)
check("the browser was not used", not browser_calls)
os.environ["PDF_CLASS_ENGINE"] = "browser"
check("browser can be forced", not pdf_batches.use_simple_renderer(150))
html_pdf.render_documents = real_render
os.environ.pop("PDF_CLASS_ENGINE"); os.environ.pop("PDF_SIMPLE_MIN_STUDENTS")

# ---------------------------------------------------------------- 4. gunicorn hooks: one worker per master
import runpy                                                                 # noqa: E402
hooks = runpy.run_path(os.path.join(ROOT, "gunicorn.conf.py"))


class Server:
    log = logging.getLogger("fake-gunicorn")


limit = os.path.join(DATA, "memory.max")
for value, mode in ((str(512 * 1024 * 1024), "thread"), (str(2048 * 1024 * 1024), "external"), ("max", "external")):
    open(limit, "w").write(value)
    check(f"memory limit {value} selects {mode} mode", hooks["default_pdf_mode"]((limit,)) == mode)
server = Server()
hooks["when_ready"](server)
pid = server.pdf_worker.pid
time.sleep(1.5)
check("master hook starts the worker", server.pdf_worker.poll() is None and pid)
check("there is no per-web-worker start hook", "post_fork" not in hooks and "pdf_worker" not in hooks["post_worker_init"].__code__.co_names)
hooks["on_exit"](server)
check("master shutdown stops it", server.pdf_worker.poll() == 0, server.pdf_worker.poll())

# ---------------------------------------------------------------- 5. performance logging
lines = io.StringIO()
perf_monitor.log.addHandler(logging.StreamHandler(lines))
admin.get(f"/broadsheet/{w['klass']}?term_id={term}")
admin.get(f"/result/{w['students'][0]}?term_id={term}")
entries = [json.loads(x) for x in lines.getvalue().splitlines() if x.startswith("{")]
check("monitored pages are logged with timing", {e["endpoint"] for e in entries} == {"broadsheet", "result"}
      and all(e["ms"] >= 0 and e["queries"] > 0 and e["status"] == 200 for e in entries), entries)
check("no names, ids in URLs or scores are logged", not re.search(r"L00|Perf Admin|P1-0|/result/", lines.getvalue()))
lines.seek(0); lines.truncate()
os.environ["PERF_SLOW_MS"] = "0"
admin.get("/scores/overview")
check("slow requests are warnings", '"slow": true' in lines.getvalue())
r = A.app.test_client().get("/healthz")
check("health check responds", r.status_code == 200)

print(f"\n{PASS} checks passed, {len(FAIL)} failed")
sys.exit(1 if FAIL else 0)
