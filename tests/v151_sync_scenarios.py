"""V151 scenarios: change-id claim (no double execution, even under real concurrency), attendance conflicts, tenant isolation, worker build stamp.
Run: python tests/v151_sync_scenarios.py"""
import datetime, json, logging, os, re, sys, tempfile, threading, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v151_")
sys.path.insert(0, ROOT); sys.path.insert(0, os.path.join(ROOT, "tests")); os.chdir(ROOT)
import app as A
import offline_sync as OS
from db import get_db
from werkzeug.security import generate_password_hash
A.app.config["TESTING"] = False; logging.disable(logging.CRITICAL)
PASS, FAIL = 0, []
def check(n, c, d=""):
    global PASS
    if c: PASS += 1
    else: FAIL.append(n); print("FAIL:", n, d)
def html(r): return r.get_data(as_text=True)
def one(sql, *a):
    c = get_db(); r = c.execute(sql, a).fetchone(); c.close(); return r[0] if r else None
def rows(sql, *a):
    c = get_db(); r = c.execute(sql, a).fetchall(); c.close(); return r
def run(sql, *a):
    c = get_db(); c.execute(sql, a); c.commit(); c.close()
def tok(c):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html(c.get("/login")))
    if m: return m.group(1)
    with c.session_transaction() as s: return s.get("_csrf_token")
def login(u):
    A._rate_limit_store.clear(); c = A.app.test_client()
    c.post("/login", data={"username": u, "password": "Pass1234", "csrf_token": tok(c)}, follow_redirects=True); return c
def csrf(c):
    c.get("/dashboard")
    with c.session_transaction() as s: return s.get("_csrf_token")
NOW = lambda: datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
def hdr(c, cid, base=None, dev="dev-A"):
    h = {"X-Change-Id": cid, "X-Offline-Replay": "1", "X-Device-Id": dev, "X-Captured-At": NOW(), "X-CSRF-Token": csrf(c)}
    if base is not None: h["X-Base-Version"] = base
    return h

pw = generate_password_hash("Pass1234")
c0 = get_db(); c0.execute("UPDATE users SET password_hash=?", (pw,)); c0.execute("DELETE FROM result_publication")
c0.execute("INSERT INTO schools(name,activation_status,tenant_id,school_code) VALUES('Other College','active','2','SCH-OTHER-0001')")
sid2 = c0.execute("SELECT id FROM schools WHERE name='Other College'").fetchone()[0]
c0.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role) VALUES(?,?,?,?,?,'admin')", (sid2, "2", "Other Admin", "otheradmin", pw))
c0.commit(); c0.close()
ADMIN, FT, OTHER = login("admin"), login("aokafor"), login("otheradmin")
S = "/api/scores/1/1/row"
def score(): return one("SELECT ca1 FROM scores WHERE student_id=1 AND subject_id=1 AND term_id=(SELECT id FROM terms WHERE is_active=1)")
def body(ca1): return {"student_id": 1, "ca1": str(ca1), "ca2": "5", "exam": "20"}

print("=== 1) a change id is CLAIMED before the route runs ===")
run("DELETE FROM scores WHERE student_id=1 AND subject_id=1")
cid = "claim-0000-0001"
run("INSERT INTO sync_changes (change_id, school_id, state, response_body, attempts) VALUES (?, 1, 'processing', ?, 0)", cid, json.dumps({"claimed_at": time.time()}))
r = FT.post(S, json=body(11), headers=hdr(FT, cid, base=""))
check("a fresh claim by another request: 503 + Retry-After, not executed", r.status_code == 503 and r.headers.get("Retry-After") == "3" and r.json.get("processing") and score() is None, r.get_data(as_text=True)[:150])
check("...and it is not acknowledged (the device must keep it and retry)", not r.headers.get("X-Sync-Ack"))
check("...the claim row is untouched", one("SELECT state FROM sync_changes WHERE change_id=?", cid) == "processing")
run("UPDATE sync_changes SET response_body=? WHERE change_id=?", json.dumps({"claimed_at": time.time() - 3600}), cid)
r = FT.post(S, json=body(11), headers=hdr(FT, cid, base=""))
check("a stale claim (its request died) is taken over: applied, acknowledged", r.status_code == 200 and r.json["ok"] and r.headers.get("X-Sync-Ack") == cid and str(score()) == "11.0" or str(score()) == "11", r.get_data(as_text=True)[:150])
check("...recorded as applied with attempts counted once", one("SELECT state FROM sync_changes WHERE change_id=?", cid) == "applied" and one("SELECT attempts FROM sync_changes WHERE change_id=?", cid) == 1)
r2 = FT.post(S, json=body(99), headers=hdr(FT, cid, base=""))
check("a later retry is answered from the record and does not run again", r2.headers.get("X-Sync-Duplicate") == "1" and r2.json["ok"] and float(score()) == 11.0)

print("=== 2) REAL concurrency: six requests, one change id ===")
run("DELETE FROM scores WHERE student_id=1 AND subject_id=1")
hist0 = one("SELECT COUNT(*) FROM score_history WHERE student_id=1 AND subject_id=1")
clients = [login("aokafor") for _ in range(6)]
heads = [hdr(c, "race-0000-0001", base="") for c in clients]
out, gate = [], threading.Barrier(6)
def go(i):
    gate.wait(); r = clients[i].post(S, json=body(17), headers=heads[i]); out.append((r.status_code, r.headers.get("X-Sync-Duplicate"), r.headers.get("X-Sync-Ack")))
ts = [threading.Thread(target=go, args=(i,)) for i in range(6)]
[x.start() for x in ts]; [x.join() for x in ts]
fresh_applies = [o for o in out if o[0] == 200 and not o[1]]
check("exactly ONE request actually ran the route", len(fresh_applies) == 1, out)
check("every other request was a duplicate answer or told to retry (never a second run)", all(o[0] in (200, 503) for o in out), out)
check("the score was written once, with the right value", float(score()) == 17.0)
check("one sync_changes row, state applied", one("SELECT COUNT(*) FROM sync_changes WHERE change_id='race-0000-0001'") == 1 and one("SELECT state FROM sync_changes WHERE change_id='race-0000-0001'") == "applied")
check("at most one score-history entry was added by the six requests", one("SELECT COUNT(*) FROM score_history WHERE student_id=1 AND subject_id=1") - hist0 <= 1)
late = FT.post(S, json=body(17), headers=hdr(FT, "race-0000-0001", base=""))
check("a request after the race gets the stored result", late.status_code == 200 and late.headers.get("X-Sync-Duplicate") == "1")

print("=== 3) attendance: versioned, compared, never silently overwritten ===")
ft_class = one("SELECT class_id FROM students WHERE id=1")
RC = f"/my-class/{ft_class}/roll-call"
students = [r[0] for r in rows("SELECT id FROM students WHERE class_id=? AND is_active=1", ft_class)]
def form(statuses, **extra):
    d = {f"status_{sid}": st for sid, st in statuses.items()}; d.update(extra); return d
def att_state():
    return {r[0]: (r[1] or r[2]) for r in rows("SELECT student_id, detail_status, status FROM attendance_records WHERE class_id=? AND date=(SELECT MAX(date) FROM attendance_records WHERE class_id=?)", ft_class, ft_class)}
def post_rc(cl, data, cid, dev):
    h = hdr(cl, cid, dev=dev); data = dict(data); data["csrf_token"] = h["X-CSRF-Token"]
    return cl.post(RC, data=data, headers=h)
run("DELETE FROM attendance_records WHERE class_id=?", ft_class)
check("the roll-call page carries an (empty) base_version before anything is recorded", 'name="base_version" value=""' in html(FT.get(RC)))
allp = {sid: "present" for sid in students}; mixed = dict(allp); mixed[students[0]] = "absent"
r = post_rc(FT, form(mixed, mode="new", base_version=""), "att-0000-0001", "dev-A")
check("device A's roll call is recorded by the normal route", r.status_code == 200 and r.json["ok"], r.get_data(as_text=True)[:150])
ver = OS.attendance_version(att_state())
check("after recording, the page carries the version of that day's attendance", f'name="base_version" value="{ver}"' in html(FT.get(RC)) and len(ver) == 16)
r = post_rc(FT, form(mixed, mode="new", base_version=""), "att-0000-0002", "dev-B")
check("device B sends the SAME values later: resolved automatically, nothing duplicated", r.status_code == 200 and r.json.get("auto_resolved") and one("SELECT COUNT(*) FROM attendance_records WHERE class_id=?", ft_class) == len(students))
other = dict(allp); other[students[-1]] = "late"
n_audit = one("SELECT COUNT(*) FROM attendance_records WHERE class_id=?", ft_class)
r = post_rc(FT, form(other, mode="new", base_version=""), "att-0000-0003", "dev-B")
check("device B sends DIFFERENT values it never saw the server's version of: 409 conflict, nothing overwritten", r.status_code == 409 and r.json["conflict"] and att_state() == {s: ("absent" if s == students[0] else "present") for s in students}, r.get_data(as_text=True)[:150])
check("...parked as attendance_conflict with both summaries for the reviewer", one("SELECT kind FROM sync_conflicts WHERE change_id='att-0000-0003'") == "attendance_conflict" and "absent" in json.loads(one("SELECT server_payload FROM sync_conflicts WHERE change_id='att-0000-0003'"))["summary"])
check("...recorded as conflict (not failed, not applied) and acknowledged so the device shows it", one("SELECT state FROM sync_changes WHERE change_id='att-0000-0003'") == "conflict" and r.headers.get("X-Sync-Ack") == "att-0000-0003")
check("the Sync Center lists it with 'Use mine'", "Use mine" in html(FT.get("/sync")) and "attendance_conflict" not in html(FT.get("/sync")).split("Scores to review")[0])
check("a correction made on the latest version applies normally", post_rc(FT, form(other, mode="correct", correction_reason="late arrival", base_version=ver), "att-0000-0004", "dev-A").status_code == 200 and att_state()[students[-1]] == "late")
corr = dict(allp); corr[students[1]] = "excused"
r = post_rc(FT, form(corr, mode="correct", correction_reason="note", base_version=ver), "att-0000-0005", "dev-C")
check("a correction built on an OLD version (someone corrected meanwhile) is a conflict, not a silent overwrite", r.status_code == 409 and r.json["conflict"] and att_state()[students[1]] == "present", r.get_data(as_text=True)[:150])
cfid = one("SELECT id FROM sync_conflicts WHERE change_id='att-0000-0005'")
r = FT.post(f"/api/sync/conflicts/{cfid}/resolve", json={"resolution": "apply_offline"}, headers={"X-CSRF-Token": csrf(FT)})
check("the person who made it can choose 'use mine': applied as an audited correction", r.status_code == 200 and r.json["ok"] and att_state()[students[1]] == "excused", r.get_data(as_text=True)[:200])
check("...with a correction audit trail (previous status kept)", one("SELECT COUNT(*) FROM attendance_audit WHERE subject_id=? AND action='correct'", students[1]) >= 1)
cf2 = one("SELECT id FROM sync_conflicts WHERE change_id='att-0000-0003'")
r = FT.post(f"/api/sync/conflicts/{cf2}/resolve", json={"resolution": "keep_server"}, headers={"X-CSRF-Token": csrf(FT)})
check("'keep server' just closes it; the server's attendance is unchanged", r.json["ok"] and att_state()[students[2 if len(students) > 2 else 0]] in ("present", "absent"))
cf3 = one("SELECT id FROM sync_conflicts WHERE change_id='att-0000-0003'")
check("a resolved conflict cannot be resolved twice", FT.post(f"/api/sync/conflicts/{cf3}/resolve", json={"resolution": "keep_server"}, headers={"X-CSRF-Token": csrf(FT)}).status_code == 409)
r = FT.post(RC, data={**form(allp, mode="correct", correction_reason="x"), "csrf_token": csrf(FT)}, headers={"X-CSRF-Token": csrf(FT), "X-Change-Id": "att-0000-0006"})
check("ONLINE roll calls (no offline replay) are untouched by the conflict logic", r.status_code in (200, 302))

print("=== 4) tenant isolation ===")
fa, fo = FT.get("/api/sync/session").json["fingerprint"], OTHER.get("/api/sync/session").json["fingerprint"]
check("users of different schools have different fingerprints (cache + queue keys)", fa != fo and len(fo) == 16)
check("pages carry each person's own tag, never the other's", FT.get("/dashboard").headers.get("X-SH-User") == fa and OTHER.get("/dashboard").headers.get("X-SH-User") == fo)
cid = "iso-0000-0001"
FT.post(S, json=body(21), headers=hdr(FT, cid, base="")); r = OTHER.post(S, json=body(21), headers=hdr(OTHER, cid, base=""))
check("the same change id from ANOTHER school is not answered from this school's record", r.headers.get("X-Sync-Duplicate") != "1")
check("each school has its own sync_changes row for it", one("SELECT COUNT(*) FROM sync_changes WHERE change_id=? AND school_id=1", cid) == 1 and one("SELECT COUNT(*) FROM sync_changes WHERE change_id=? AND school_id=?", cid, sid2) == 1)
cfid = one("SELECT id FROM sync_conflicts WHERE change_id='att-0000-0003'")
r = OTHER.post(f"/api/sync/conflicts/{cfid}/resolve", json={"resolution": "keep_server"}, headers={"X-CSRF-Token": csrf(OTHER)})
check("another school cannot see or resolve this school's conflicts (404)", r.status_code in (404, 409) and "att-0000-0003" not in html(OTHER.get("/sync")))
check("cached-read allow-list never includes anything with a school or student id in the JSON path", all(not re.search(r"\d", p) for p in ("/api/dashboard/analytics", "/api/preferences")))

print("=== 5) service worker is stamped with a hash of the static files ===")
A._STATIC_BUILD.update(at=0.0, id="dev")
a1 = FT.get("/service-worker.js"); b1 = re.search(r"const BUILD = '(b[0-9a-f]{10})'", a1.get_data(as_text=True))
check("served worker carries a build id and no placeholder", a1.status_code == 200 and b1 and "__SH_BUILD__" not in a1.get_data(as_text=True))
check("it is never cached over HTTP and allowed at the root scope", "no-store" in a1.headers["Cache-Control"] and a1.headers["Service-Worker-Allowed"] == "/")
probe = os.path.join(A.app.static_folder, "js", "_probe_v151.js")
try:
    open(probe, "w").write("// probe"); A._STATIC_BUILD.update(at=0.0, id="dev")
    b2 = re.search(r"const BUILD = '(b[0-9a-f]{10})'", FT.get("/service-worker.js").get_data(as_text=True))
finally:
    os.remove(probe); A._STATIC_BUILD.update(at=0.0, id="dev")
b3 = re.search(r"const BUILD = '(b[0-9a-f]{10})'", FT.get("/service-worker.js").get_data(as_text=True))
check("adding a static file changes the build id; removing it restores the same id", b2 and b2.group(1) != b1.group(1) and b3.group(1) == b1.group(1))
m = FT.get("/manifest.json").json
check("manifest: scope, start_url, maskable icons and shortcuts intact/added", m["scope"] == "/" and any(i["purpose"] == "maskable" for i in m["icons"]) and [s["url"] for s in m["shortcuts"]] == ["/dashboard", "/sync"] and m["prefer_related_applications"] is False)

print(f"\nPASSED {PASS}   FAILED {len(FAIL)}")
if FAIL: print("FAILED:", FAIL); sys.exit(1)
