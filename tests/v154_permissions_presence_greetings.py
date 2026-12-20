"""V154: result-download permissions, copyright footer, online-user presence + tenant isolation, greetings, Super Admin nav routes.
Run: python tests/v154_permissions_presence_greetings.py"""
import os, sys, tempfile, re, json, time
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v154_"); sys.path.insert(0, ROOT); os.chdir(ROOT)
import app as A, logging
import presence as P, greeting as G
from db import get_db
from werkzeug.security import generate_password_hash
logging.disable(logging.CRITICAL); A.app.config["TESTING"] = False
bad = []
def check(n, c, extra=""):
    print(("ok   " if c else "FAIL ") + n + ("" if c else " " + str(extra)))
    if not c: bad.append(n)

# ------------------------------------------------------------------ pure units: greetings
check("greeting bands (V155)", [G.greeting_for_hour(h) for h in (0, 4, 5, 11, 12, 16, 17, 20, 21, 23)] ==
      ["Good Night", "Good Night", "Good Morning", "Good Morning", "Good Afternoon", "Good Afternoon", "Good Evening", "Good Evening", "Good Night", "Good Night"])
check("first name skips titles / takes first given name",
      (G.first_name("Mrs Magdaline Boniface"), G.first_name("Mr. James Augustine Enemona"), G.first_name("Augustine"), G.first_name("  "), G.first_name("Dr", "X"))
      == ("Magdaline", "James", "Augustine", "", "X"))

# ------------------------------------------------------------------ fixtures
c = get_db(); PW = generate_password_hash("Pass1234")
SID = c.execute("SELECT id FROM schools ORDER BY id LIMIT 1").fetchone()["id"]; TEN = c.execute("SELECT tenant_id FROM schools WHERE id=?", (SID,)).fetchone()["tenant_id"]
c.execute("UPDATE users SET password_hash=?", (PW,))
c.execute("INSERT INTO schools(name,activation_status,tenant_id,school_code) VALUES('Other College','active','2','SCH-OTHER-0001')")
SID2 = c.execute("SELECT id FROM schools WHERE school_code='SCH-OTHER-0001'").fetchone()["id"]
def user(name, uname, role, pos, rbac, school=None, tenant=None):
    school = school or SID; tenant = tenant or TEN
    cur = c.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,position,rbac_role,is_active) VALUES(?,?,?,?,?,?,?,?,1)", (school, tenant, name, uname, PW, role, pos, rbac))
    ra = c.execute("INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All',?,'active',1,1,CURRENT_TIMESTAMP)", (cur.lastrowid, school, tenant, rbac or "Teacher")).lastrowid
    for perm in A.ROLE_CATALOG.get(rbac, []): c.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (ra, perm))
    return cur.lastrowid
admin_id = c.execute("SELECT id FROM users WHERE school_id=? AND role='admin' LIMIT 1", (SID,)).fetchone()
if admin_id is None:
    admin_id = user("Grace Okoye", "gadmin", "admin", None, None)
else:
    admin_id = admin_id["id"]; c.execute("UPDATE users SET name='Mrs Grace Okoye' WHERE id=?", (admin_id,))
admin_uname = c.execute("SELECT username FROM users WHERE id=?", (admin_id,)).fetchone()["username"]
princ = user("Mr Peter Principal", "prin", "teacher", "principal", "Principal")
vp = user("Mrs Vera Vice", "vice", "teacher", "vice_principal", "Vice Principal")
subj_t = user("Tola Teacher", "tsub", "teacher", "subject_teacher", "Subject Teacher")
form_t = user("Funmi Form", "tform", "teacher", "form_teacher", "Class Teacher / Form Teacher")
exam_o = user("Emeka Exams", "texam", "teacher", "exam_officer", "Exam Officer")
sub_adm = user("Sade SubAdmin", "tsubadm", "sub_admin", None, None)
admin2 = user("Bola Other", "oadmin", "admin", None, None, SID2, "2")
teach2 = user("Other Teacher", "oteach", "teacher", "subject_teacher", "Subject Teacher", SID2, "2")
cls = c.execute("INSERT INTO classes(school_id,tenant_id,name,level,arm,form_teacher_id) VALUES(?,?,?,?,?,?)", (SID, TEN, "SS1 Science 1", "SS1", "Science 1", form_t)).lastrowid
stu = c.execute("INSERT INTO students(admission_no,first_name,last_name,gender,class_id,school_id,tenant_id,is_active) VALUES('A1','Amina','Bello','F',?,?,?,1)", (cls, SID, TEN)).lastrowid
TERM = (c.execute("SELECT id FROM terms LIMIT 1").fetchone() or {"id": 1})["id"]
SESS = 1
c.commit(); c.close()

def login(u):
    A._rate_limit_store.clear(); cl = A.app.test_client()
    tok = re.search(r'name="csrf_token" value="([^"]+)"', cl.get("/login").get_data(as_text=True)).group(1)
    cl.post("/login", data={"username": u, "password": "Pass1234", "csrf_token": tok}, follow_redirects=True); return cl
def csrf(cl, page="/dashboard"):
    cl.get(page)
    with cl.session_transaction() as s: return s.get("_csrf_token")
def urls():
    out = {}
    with A.app.test_request_context():
        for r in A.app.url_map.iter_rules():
            if r.endpoint in A.RESULT_DOWNLOAD_ENDPOINTS and "GET" in r.methods:
                out[r.endpoint] = re.sub(r"<(?:int:)?(\w+)>", lambda m: str({"student_id": stu, "class_id": cls, "term_id": TERM, "session_id": SESS}.get(m.group(1), 1)), r.rule)
    return out
U = urls()
check("every download endpoint is covered by a route", set(U) == set(A.RESULT_DOWNLOAD_ENDPOINTS), set(A.RESULT_DOWNLOAD_ENDPOINTS) ^ set(U))

# ------------------------------------------------------------------ download permissions
def statuses(cl):
    """endpoint -> 403 only when OUR policy blocked it (X-Download-Policy header); otherwise the view's own status"""
    out = {}
    for ep, u in U.items():
        r = cl.get(u); out[ep] = "BLOCKED" if r.headers.get("X-Download-Policy") == "denied" else r.status_code
    return out
ADM, PR, VP = login(admin_uname), login("prin"), login("vice")
TS, TF, EO, SA = login("tsub"), login("tform"), login("texam"), login("tsubadm")
for nm, cl in (("School Admin", ADM), ("Principal", PR), ("Vice Principal", VP)):
    st = statuses(cl); check(f"{nm} is never blocked from result downloads", "BLOCKED" not in st.values(), st)
for nm, cl in (("subject teacher", TS), ("form teacher", TF)):
    st = statuses(cl); check(f"{nm} is blocked on every download route", set(st.values()) == {"BLOCKED"}, st)
check("exam officer without a grant is blocked", set(statuses(EO).values()) == {"BLOCKED"})
check("sub-admin without a grant is blocked", set(statuses(SA).values()) == {"BLOCKED"})
r = TS.get(U["result_pdf"]); check("blocked response is not a file", r.status_code == 403 and r.headers.get("X-Download-Policy") == "denied" and "pdf" not in (r.mimetype or "") and b"%PDF" not in r.data[:8])
r = TS.get(U["broadsheet_pdf"], headers={"Accept": "application/json"}); check("API-style request gets JSON 403", r.status_code == 403 and r.get_json()["error"] == "download_not_permitted")
check("background PDF job download blocked for teachers", TS.get(U["pdf_job_download"]).headers.get("X-Download-Policy") == "denied")
# explicit grant through the real screen
check("teacher cannot open the permissions screen", TS.get("/admin/result-permissions").status_code in (302, 303, 403))
tok = csrf(ADM, "/admin/result-permissions")
r = ADM.post("/admin/result-permissions", data={"csrf_token": tok, f"p_{exam_o}_result.download": "on", f"p_{subj_t}_result.download": "on", f"p_{form_t}_result.download": "on"})
check("admin saves permissions", r.status_code in (302, 303))
check("exam officer WITH explicit grant is allowed", "BLOCKED" not in statuses(EO).values(), statuses(EO))
check("teacher ticked by mistake is still blocked (grants never unlock teachers)", set(statuses(TS).values()) == {"BLOCKED"} and set(statuses(TF).values()) == {"BLOCKED"})
tok = csrf(ADM, "/admin/result-permissions"); ADM.post("/admin/result-permissions", data={"csrf_token": tok})
check("revoking the grant blocks the exam officer again at once", set(statuses(EO).values()) == {"BLOCKED"})
# teachers keep viewing; buttons hidden
r = TF.get(f"/result/{stu}"); h = r.get_data(as_text=True)
check("form teacher can still view the result page", r.status_code == 200, r.status_code)
check("download/print buttons hidden from the teacher", f"/result/{stu}/pdf" not in h and f"/result/{stu}/print" not in h)
check("teacher result page carries the print guard", "no-result-print" in h)
h2 = ADM.get(f"/result/{stu}").get_data(as_text=True)
check("School Admin still sees the download button (or the publish-state notice)", f"/result/{stu}/pdf" in h2 or "preview only" in h2)
_rh = TF.get("/reports"); check("reports hub opens for teachers but hides result reports", _rh.status_code == 200 and "Class Broadsheet" not in _rh.get_data(as_text=True) and "Student Academic History" not in _rh.get_data(as_text=True), _rh.status_code)
_ra = ADM.get("/reports"); check("reports hub shows result reports to the School Admin", _ra.status_code == 200 and "Class Broadsheet" in _ra.get_data(as_text=True), _ra.status_code)
_r = TF.get("/my-class", follow_redirects=True); check("teacher result entry page still opens", _r.status_code == 200, (_r.status_code, _r.headers.get("Location")))

# ------------------------------------------------------------------ footer
FOOT = "© 2026 GOVERNMENT SECONDARY SCHOOL GONIN GORA. All rights reserved"
pages = {"login": A.app.test_client().get("/login"), "platform login": A.app.test_client().get("/platform/login"),
         "student login": A.app.test_client().get("/student/login"), "offline": A.app.test_client().get("/offline"),
         "admin dashboard": ADM.get("/dashboard"), "teacher dashboard": TF.get("/dashboard"), "reports hub": ADM.get("/reports")}
for n, r in pages.items(): check(f"footer text exact on {n}", r.status_code == 200 and r.get_data(as_text=True).count(FOOT) == 1, (r.status_code, r.get_data(as_text=True).count(FOOT)))
for tpl in ("offline", "platform_billing_audit"):
    check(f"footer in standalone template {tpl}", FOOT in open(f"templates/{tpl}.html", encoding="utf-8").read())
for tpl in ("_result_sheet", "_cumulative_sheet", "broadsheet_print"):
    check(f"no copyright footer on report sheet {tpl}", "All rights reserved" not in open(f"templates/{tpl}.html", encoding="utf-8").read())
check("admin dashboard shows the copyright once, not twice", ADM.get("/dashboard").get_data(as_text=True).count("All rights reserved") == 1)
SM = A.app.test_client()
with SM.session_transaction() as s: pass

# ------------------------------------------------------------------ presence store (units)
store = P.PresenceStore(os.path.join(tempfile.mkdtemp(), "p.sqlite")); t0 = 1_000_000
for _ in range(3): store.touch("staff", 7, 1, "teacher" and "staff", "Ada", now=t0)       # three tabs/devices of ONE person
store.touch("staff", 8, 1, "admin", "Bo", now=t0); store.touch("student", 7, 1, "student", "S", now=t0)   # same id, different type = different person
store.touch("staff", 9, 2, "staff", "Cy", now=t0)
check("no duplicate counting (3 devices = 1 person)", P.school_summary(store, 1, now=t0, timeout=120)["total"] == 3)
check("school summary sees only its school", P.school_summary(store, 2, now=t0, timeout=120)["total"] == 1 and all(u["name"] == "Cy" for u in P.school_summary(store, 2, now=t0)["users"]))
check("expires after the inactivity timeout", P.school_summary(store, 1, now=t0 + 119, timeout=120)["total"] == 3 and P.school_summary(store, 1, now=t0 + 121, timeout=120)["total"] == 0)
check("a heartbeat revives an expired person", (store.touch("staff", 7, 1, "staff", "Ada", now=t0 + 200), P.school_summary(store, 1, now=t0 + 201, timeout=120)["total"])[1] == 1)
check("timeout is configurable and clamped", (P.timeout_seconds({"ONLINE_TIMEOUT_SECONDS": "300"}), P.timeout_seconds({"ONLINE_TIMEOUT_SECONDS": "1"}), P.timeout_seconds({"ONLINE_TIMEOUT_SECONDS": "x"}), P.timeout_seconds({})) == (300, 30, 120, 120))
ps = P.platform_summary(store, [(1, "A"), (2, "B"), (3, "C")], now=t0 + 201, timeout=120)
check("platform summary zero-fills schools and totals them", [s["total"] for s in sorted(ps["schools"], key=lambda s: s["id"])] == [1, 0, 0] and ps["total"] == 1)
store.remove("staff", 7); check("sign-out removes the person", P.school_summary(store, 1, now=t0 + 201, timeout=120)["total"] == 0)

# ------------------------------------------------------------------ presence over HTTP + tenant isolation
def beat(cl, page="/dashboard"):
    return cl.post("/api/presence/heartbeat", json={}, headers={"X-CSRF-Token": csrf(cl, page)})
check("heartbeat requires a signed-in session", A.app.test_client().post("/api/presence/heartbeat", json={}).status_code in (401, 403))
check("heartbeat without CSRF token is rejected", ADM.post("/api/presence/heartbeat", json={}).status_code == 403)
ADM_B, T2 = login("oadmin"), login("oteach")
for cl in (ADM, ADM, TS, TF, T2, ADM_B): r = beat(cl); assert r.status_code == 200, r.status_code
check("heartbeat answers with interval and timeout", {"interval", "timeout"} <= set(beat(ADM).get_json()))
# a student of school 1
SC = A.app.test_client()
with SC.session_transaction() as s: s.update(student_id=stu, school_id=SID, tenant_id=TEN, role="student")
r = SC.get("/student/dashboard"); check("student portal opens", r.status_code == 200, r.status_code)
tokS = None
with SC.session_transaction() as s: tokS = s.get("_csrf_token")
check("student heartbeat accepted", SC.post("/api/presence/heartbeat", json={}, headers={"X-CSRF-Token": tokS}).status_code == 200)
d = ADM.get("/api/presence/online").get_json()
check("School Admin sees only own school (2 admins, 5 staff, 1 student: page views count as activity)", d["scope"] == "school" and d["school_id"] == SID and d["total"] == 8 and d["admins"] == 2 and d["staff"] == 5 and d["students"] == 1, d)
names = {u["name"] for u in d["users"]}
check("other school's staff never appear", "Other Teacher" not in names and "Bola Other" not in names)
d2 = ADM.get(f"/api/presence/online?school_id={SID2}").get_json()
check("school_id in the request is ignored (no tenant hopping)", d2["school_id"] == SID and d2["total"] == 8)
dB = ADM_B.get("/api/presence/online").get_json(); check("other school's admin sees only their school", dB["school_id"] == SID2 and dB["total"] == 2, dB)
check("teachers cannot read online counts", TS.get("/api/presence/online").status_code == 403)
check("students cannot read online counts", SC.get("/api/presence/online").status_code == 403)
check("dashboard embeds the school card", 'data-online-widget' in ADM.get("/dashboard").get_data(as_text=True))
check("teacher dashboard has no online card", 'data-online-widget' not in TF.get("/dashboard").get_data(as_text=True))
# Super Admin
c = get_db(); c.execute("INSERT INTO platform_admins(name,username,password_hash) VALUES('Root Admin','root',?)", (PW,)); c.commit(); c.close()
SU = A.app.test_client(); tok = re.search(r'name="csrf_token" value="([^"]+)"', SU.get("/login").get_data(as_text=True)).group(1)
SU.post("/login", data={"username": "root", "password": "Pass1234", "csrf_token": tok})
check("super admin heartbeat", beat(SU, "/platform/dashboard").status_code == 200)
dp = SU.get("/api/presence/online").get_json()
per = {s["id"]: s for s in dp["schools"]}
check("super admin: platform total with per-school breakdown", dp["scope"] == "platform" and per[SID]["total"] == 8 and per[SID2]["total"] == 2 and dp["platform_admins"] == 1 and dp["total"] == 11, dp)
check("super admin page + dashboard widget render", SU.get("/platform/online-users").status_code == 200 and "data-online-widget" in SU.get("/platform/dashboard").get_data(as_text=True))
check("school admin cannot open the platform page", ADM.get("/platform/online-users").status_code in (302, 303))
ADM.get("/logout"); d = SU.get("/api/presence/online").get_json(); check("logout removes the person from the count at once", {s["id"]: s for s in d["schools"]}[SID]["total"] == 7, d)
c = get_db(); c.execute("UPDATE users SET is_active=0 WHERE id=?", (subj_t,)); c.commit(); c.close()
check("deactivated account cannot heartbeat", TS.post("/api/presence/heartbeat", json={}, headers={"X-CSRF-Token": csrf(TS, "/api/presence/online")}).status_code in (401, 403))

# ------------------------------------------------------------------ greetings in rendered pages
c = get_db(); c.execute("UPDATE users SET name='Mr. Augustine Danladi' WHERE id=?", (form_t,)); c.commit(); c.close()
TF2 = login("tform")
def banner(cl, path): return cl.get(path).get_data(as_text=True)
h = banner(TF2, "/dashboard"); m = re.search(r'Welcome, <span data-first-name>([^<]*)</span>! <span class="ad-banner-greet"><span data-greeting>(Good [A-Za-z]+)</span></span>', h)
check("teacher greeting uses the account's first name and a greeting", bool(m) and m.group(1) == "Augustine" and m.group(2) in ("Good Morning", "Good Afternoon", "Good Evening", "Good Night"), (m.groups() if m else h[:0]))
h = banner(SU, "/platform/dashboard"); m = re.search(r'Welcome, <span data-first-name>([^<]*)</span>!', h)
check("super admin greeting uses their first name", bool(m) and m.group(1) == "Root", m.groups() if m else None)
check("school admin greeting uses their first name", "Welcome, <span data-first-name>Grace</span>!" in banner(login(admin_uname), "/dashboard"))
h = SC.get("/student/dashboard").get_data(as_text=True)
check("student greeting uses the student's first name", "Welcome, <span data-first-name>Amina</span>!" in h)
check("no hard-coded name in the shared banner", "Augustine" not in open("templates/partials/v106_banner.html", encoding="utf-8").read())

# ------------------------------------------------------------------ Super Admin sidebar routes
h = SU.get("/platform/dashboard").get_data(as_text=True)
nav = re.search(r'<nav id="platformNav".*?</nav>', h, re.S).group(0)
links = sorted({l for l in re.findall(r'href="([^"]+)"', nav) if "logout" not in l})
check("sidebar lists the expected pages", len(links) >= 20 and "/platform/online-users" in links, len(links))
for l in links: 
    r = SU.get(l); check(f"sidebar route {l} opens", r.status_code == 200, r.status_code)
check("sidebar has collapsible groups with aria wiring", nav.count('class="nav-toggle"') >= 6 and 'aria-controls="sub-schools"' in nav)
h = SU.get("/platform/schools").get_data(as_text=True); nav = re.search(r'<nav id="platformNav".*?</nav>', h, re.S).group(0)
check("current page is highlighted and its submenu is open", 'class="nav-item active"' in nav and 'id="sub-schools" role="group" aria-label="Schools">' in nav)
check("new static files are precached for offline use", all(f in open("static/service-worker.js").read() for f in ("platform-nav.js", "presence.js", "v154.css", "platform-nav.css")))
print("\nPASSED" if not bad else "\nFAILED: %s" % bad); sys.exit(1 if bad else 0)
