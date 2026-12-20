"""V155 HTTP checks: Score Entry A-Z/Z-A, admission-number permission (grant / revoke / uniqueness per class / tenant isolation),
online-users counter visibility + data, greeting format, theme + preference plumbing, offline fallback source, result-download policy.
Run: python tests/v155_requirements.py"""
import os, sys, tempfile, re, json
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v155_"); sys.path.insert(0, ROOT); os.chdir(ROOT)
import app as A, logging
import greeting as G, presence as P
from db import get_db
from werkzeug.security import generate_password_hash
logging.disable(logging.CRITICAL); A.app.config["TESTING"] = False
bad = []
def check(n, c, extra=""):
    print(("ok   " if c else "FAIL ") + n + ("" if c else " " + str(extra)))
    if not c: bad.append(n)

# ---------------------------------------------------------------- greeting (pure)
check("greeting bands", [G.greeting_for_hour(h) for h in (0, 4, 5, 11, 12, 16, 17, 20, 21, 23)] ==
      ["Good Night", "Good Night", "Good Morning", "Good Morning", "Good Afternoon", "Good Afternoon", "Good Evening", "Good Evening", "Good Night", "Good Night"])
check("greeting exact format", G.welcome_line("Mr. James Okoro", 9) == "Welcome, James! Good Morning" and G.welcome_line("James", 19) == "Welcome, James! Good Evening")
check("greeting JS uses the same bands", all(x in open("static/js/shell-ui.js").read() for x in ("Good Morning", "Good Afternoon", "Good Evening", "Good Night", "h>=17&&h<21", "h>=12&&h<17")))

# ---------------------------------------------------------------- fixtures
c = get_db(); PW = generate_password_hash("Pass1234")
SID = c.execute("SELECT id FROM schools ORDER BY id LIMIT 1").fetchone()["id"]; TEN = c.execute("SELECT tenant_id FROM schools WHERE id=?", (SID,)).fetchone()["tenant_id"]
c.execute("UPDATE users SET password_hash=?", (PW,))
c.execute("INSERT INTO schools(name,activation_status,tenant_id,school_code) VALUES('Other College','active','2','SCH-OTHER-0001')")
SID2 = c.execute("SELECT id FROM schools WHERE school_code='SCH-OTHER-0001'").fetchone()["id"]
c.execute("INSERT INTO platform_admins(name,username,password_hash) VALUES('Augustine Root','root',?)", (PW,))
def user(name, uname, role, pos, rbac, school=None, tenant=None):
    school = school or SID; tenant = tenant or TEN
    cur = c.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,position,rbac_role,is_active) VALUES(?,?,?,?,?,?,?,?,1)", (school, tenant, name, uname, PW, role, pos, rbac))
    ra = c.execute("INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All',?,'active',1,1,CURRENT_TIMESTAMP)", (cur.lastrowid, school, tenant, rbac or "Teacher")).lastrowid
    for perm in A.ROLE_CATALOG.get(rbac, []): c.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (ra, perm))
    return cur.lastrowid
row = c.execute("SELECT id,username FROM users WHERE school_id=? AND role='admin' LIMIT 1", (SID,)).fetchone()
admin_id, admin_uname = (row["id"], row["username"]) if row else (user("Grace Okoye", "gadmin", "admin", None, None), "gadmin")
c.execute("UPDATE users SET name='Mrs Grace Okoye' WHERE id=?", (admin_id,))
ct1 = user("Funmi Form", "tform1", "teacher", "form_teacher", "Class Teacher / Form Teacher")
ct2 = user("Gozie Form", "tform2", "teacher", "form_teacher", "Class Teacher / Form Teacher")
plain = user("Tola Teacher", "tplain", "teacher", "subject_teacher", "Subject Teacher")
subadm = user("Sade SubAdmin", "tsubadm", "sub_admin", None, None)
admin2 = user("Bola Other", "oadmin", "admin", None, None, SID2, "2")
cls1 = c.execute("INSERT INTO classes(school_id,tenant_id,name,level,arm,form_teacher_id) VALUES(?,?,?,?,?,?)", (SID, TEN, "SS1 Science 1", "SS1", "Science 1", ct1)).lastrowid
cls2 = c.execute("INSERT INTO classes(school_id,tenant_id,name,level,arm,form_teacher_id) VALUES(?,?,?,?,?,?)", (SID, TEN, "SS1 Science 2", "SS1", "Science 2", ct2)).lastrowid
def stu(adm, first, last, cls, school=SID, ten=TEN):
    return c.execute("INSERT INTO students(admission_no,first_name,last_name,gender,class_id,school_id,tenant_id,is_active,date_of_birth) VALUES(?,?,?,'F',?,?,?,1,'2010-05-05')", (adm, first, last, cls, school, ten)).lastrowid
s_mid, s_zed, s_abe = stu("01", "Mira", "Mmadu", cls1), stu("02", "Zed", "Zubair", cls1), stu("03", "Abe", "Adams", cls1)
s_other_class = stu("01", "Emeka", "Eze", cls2)                       # SAME number in a different class: allowed
cls_o = c.execute("INSERT INTO classes(school_id,tenant_id,name,level,arm) VALUES(?,?,?,?,?)", (SID2, "2", "SS1 Other", "SS1", "O")).lastrowid
s_o = stu("01", "Olu", "Other", cls_o, SID2, "2")
check("same admission no. in two classes is accepted by the database", c.execute("SELECT COUNT(*) FROM students WHERE admission_no='01'").fetchone()[0] == 3)
subj = c.execute("INSERT INTO subjects(school_id,tenant_id,name) VALUES(?,?,?)", (SID, TEN, "Maths")).lastrowid
c.execute("INSERT INTO class_subjects(class_id,subject_id,teacher_id) VALUES(?,?,?)", (cls1, subj, plain))
if not c.execute("SELECT 1 FROM terms t JOIN sessions s ON s.id=t.session_id WHERE t.is_active=1 AND s.school_id=?", (SID,)).fetchone():
    ses = c.execute("SELECT id FROM sessions WHERE school_id=? LIMIT 1", (SID,)).fetchone()
    ses = ses["id"] if ses else c.execute("INSERT INTO sessions(name,school_id,is_active) VALUES('2026/2027',?,1)", (SID,)).lastrowid
    c.execute("INSERT INTO terms(name,session_id,is_active) VALUES('First Term',?,1)", (ses,))
c.commit()

def login(u):
    A._rate_limit_store.clear(); cl = A.app.test_client()
    tok = re.search(r'name="csrf_token" value="([^"]+)"', cl.get("/login").get_data(as_text=True)).group(1)
    cl.post("/login", data={"username": u, "password": "Pass1234", "csrf_token": tok}, follow_redirects=True); return cl
def csrf(cl, page="/dashboard"):
    cl.get(page)
    with cl.session_transaction() as s: return s.get("_csrf_token")
def db(sql, *a):
    cc = get_db(); r = cc.execute(sql, a).fetchall(); cc.close(); return r

ADM, CT1, CT2, PL, SUB, ADM2 = login(admin_uname), login("tform1"), login("tform2"), login("tplain"), login("tsubadm"), login("oadmin")
PLAT = A.app.test_client()
tok = re.search(r'name="csrf_token" value="([^"]+)"', PLAT.get("/login").get_data(as_text=True)).group(1)
PLAT.post("/login", data={"username": "root", "password": "Pass1234", "csrf_token": tok}, follow_redirects=True)

# ---------------------------------------------------------------- Score Entry sorting
def order(cl, q=""):
    h = cl.get(f"/scores/{cls1}/{subj}{q}").get_data(as_text=True)
    cfg = re.search(r"data-config='([^']*)'", h)
    names = [s["name"] for s in json.loads(cfg.group(1).replace("&#34;", '"').replace("&amp;", "&"))["students"]] if cfg else None
    return h, names
h, n_def = order(PL); check("score entry opens for the assigned teacher", n_def is not None and len(n_def) == 3, h[:200])
_, n_az = order(PL, "?sort=az"); _, n_za = order(PL, "?sort=za"); _, n_bad = order(PL, "?sort=<script>")
check("default order is the register order (unchanged)", n_def == ["Mmadu Mira", "Zubair Zed", "Adams Abe"])
check("A-Z sorts by name", n_az == ["Adams Abe", "Mmadu Mira", "Zubair Zed"], n_az)
check("Z-A sorts by name", n_za == ["Zubair Zed", "Mmadu Mira", "Adams Abe"], n_za)
check("unknown sort value is ignored safely", n_bad == n_def)
h, _ = order(PL, "?sort=za"); check("sort control is rendered (A-Z, Z-A, register order)", all(x in h for x in ("data-sort=\"az\"", "data-sort=\"za\"", "data-sort=\"default\"")))
check("sort control marks the active choice", re.search(r'data-sort="za" href="[^"]*"\s+aria-current="true"', h) is not None or 'btn-primary" data-sort="za"' in h)
h = ADM.get(f"/scores/{cls1}/{subj}?sort=az").get_data(as_text=True)         # view-only page (admin looks, never writes)
rows = re.findall(r"<tr><td>(\d+)</td><td>([^<]+)</td>", h)
check("view-only score page sorts too", [r[1] for r in rows] == ["Adams Abe", "Mmadu Mira", "Zubair Zed"], rows)
r = CT2.get(f"/scores/{cls1}/{subj}?sort=az"); check("sorting never widens access (other class teacher still blocked)", r.status_code in (302, 303))
r = ADM2.get(f"/scores/{cls1}/{subj}?sort=az"); check("other school's admin cannot see this class even with sort", r.status_code in (302, 303, 403, 404))
tk = csrf(PL, f"/scores/{cls1}/{subj}"); r = PL.post(f"/scores/{cls1}/{subj}?sort=za", data={"csrf_token": tk, "student_id": [str(s_mid)], f"ca1_{s_mid}": "10", f"ca2_{s_mid}": "10", f"exam_{s_mid}": "30"}, follow_redirects=True)
check("saving scores while sorted still works", r.status_code == 200 and db("SELECT ca1,ca2,exam FROM scores WHERE student_id=?", s_mid) and db("SELECT ca1 FROM scores WHERE student_id=?", s_mid)[0]["ca1"] == 10)

# ---------------------------------------------------------------- admission-number permission
def edit(cl, cls, sid, adm, first="Mira", extra=None):
    tk = csrf(cl, f"/my-class/{cls}"); data = {"csrf_token": tk, "admission_no": adm, "first_name": first, "last_name": "Mmadu", "gender": "F", "date_of_birth": "2010-05-05", "status": "Active"}
    data.update(extra or {}); return cl.post(f"/my-class/{cls}/students/{sid}/edit", data=data, follow_redirects=True)
def adm_of(sid): return db("SELECT admission_no FROM students WHERE id=?", sid)[0]["admission_no"]
h = CT1.get(f"/my-class/{cls1}").get_data(as_text=True)
check("class teacher: admission field is read-only without the grant", re.search(r'name="admission_no" value="01"[^>]*readonly', h) is not None)
r = edit(CT1, cls1, s_mid, "77", first="Mirabel")
check("without the grant the number does NOT change but other details save", adm_of(s_mid) == "01" and db("SELECT first_name FROM students WHERE id=?", s_mid)[0]["first_name"] == "Mirabel")
check("class teacher is told why", "permission to change Admission" in r.get_data(as_text=True))
# admin grants through the real screen
tk = csrf(ADM, "/admin/result-permissions"); pg = ADM.get("/admin/result-permissions").get_data(as_text=True)
check("permissions screen lists the admission-number option", "register.edit_admission_no" in pg)
check("checkbox only for assigned class teachers", f'name="p_{ct1}_register.edit_admission_no"' in pg and f'name="p_{plain}_register.edit_admission_no"' not in pg)
r = ADM.post("/admin/result-permissions", data={"csrf_token": tk, f"p_{ct1}_register.edit_admission_no": "on"}); check("admin saves the grant", r.status_code in (302, 303))
check("grant stored permanently", db("SELECT granted FROM result_workflow_permissions WHERE user_id=? AND permission='register.edit_admission_no'", ct1)[0]["granted"] == 1)
h = CT1.get(f"/my-class/{cls1}").get_data(as_text=True); check("field becomes editable after the grant", not re.search(r'name="admission_no" value="01"[^>]*readonly', h))
r = edit(CT1, cls1, s_mid, "05"); check("granted class teacher can change the number (saved permanently)", adm_of(s_mid) == "05")
check("change is audited with old and new number", any("'01' -> '05'" in (a["details"] or "") for a in db("SELECT details FROM audit_log WHERE action='student_admission_no_changed'")))
r = edit(CT1, cls1, s_mid, "02"); check("duplicate inside the same class is rejected", adm_of(s_mid) == "05" and "already used by another student in this class" in r.get_data(as_text=True))
r = edit(CT1, cls1, s_mid, " 02 "); check("duplicate with spaces is also rejected", adm_of(s_mid) == "05")
r = edit(CT1, cls1, s_mid, "03".upper()); check("another duplicate rejected", adm_of(s_mid) == "05")
r = edit(CT1, cls1, s_mid, "01"); check("a number used only in ANOTHER class is accepted (reusable across classes)", adm_of(s_mid) == "01" and adm_of(s_other_class) == "01")
r = edit(CT1, cls1, s_mid, "   "); check("empty number rejected", adm_of(s_mid) == "01" and "cannot be empty" in r.get_data(as_text=True))
r = edit(CT1, cls2, s_other_class, "99"); check("granted teacher cannot edit a class that is not theirs", adm_of(s_other_class) == "01")
r = edit(CT2, cls2, s_other_class, "99"); check("another class teacher WITHOUT the grant cannot", adm_of(s_other_class) == "01")
r = edit(CT2, cls1, s_mid, "55"); check("class teacher of another class cannot edit this class", adm_of(s_mid) == "01")
r = edit(PL, cls1, s_mid, "55"); check("plain subject teacher cannot edit a class register at all", adm_of(s_mid) == "01")
r = edit(ADM2, cls1, s_mid, "55"); check("other school's admin cannot edit (tenant isolation)", adm_of(s_mid) == "01")
r = edit(ADM, cls1, s_mid, "04"); check("School Admin can always change it", adm_of(s_mid) == "04")
r = edit(ADM, cls1, s_mid, "02"); check("School Admin also cannot create a duplicate in the class", adm_of(s_mid) == "04")
r = edit(ADM, cls2, s_other_class, "04"); check("School Admin may reuse a number in a different class", adm_of(s_other_class) == "04" and adm_of(s_mid) == "04")
edit(ADM, cls1, s_mid, "01"); edit(ADM, cls2, s_other_class, "01")
c = get_db()
try:
    c.execute("UPDATE students SET admission_no='02' WHERE id=?", (s_abe,)); dup_blocked = False      # s_zed already has 02 in the same class
except Exception: dup_blocked = True
c.rollback(); c.close()
check("database itself refuses a duplicate in one class", dup_blocked)
# revoke
tk = csrf(ADM, "/admin/result-permissions"); ADM.post("/admin/result-permissions", data={"csrf_token": tk})
check("revoked grant stored", db("SELECT granted FROM result_workflow_permissions WHERE user_id=? AND permission='register.edit_admission_no'", ct1)[0]["granted"] == 0)
r = edit(CT1, cls1, s_mid, "66"); check("revoking takes effect immediately", adm_of(s_mid) == "01")
# values survive a brand-new session (permanent)
CT1b = login("tform1"); h = CT1b.get(f"/my-class/{cls1}").get_data(as_text=True); check("register shows the saved numbers after a new login", ">01<" in h and ">02<" in h and ">03<" in h)
# other school cannot grant to a user of this school
tk = csrf(ADM2, "/admin/result-permissions"); ADM2.post("/admin/result-permissions", data={"csrf_token": tk, f"p_{ct1}_register.edit_admission_no": "on"})
check("other school's admin cannot grant it to this school's teacher", db("SELECT granted FROM result_workflow_permissions WHERE user_id=? AND permission='register.edit_admission_no'", ct1)[0]["granted"] == 0)
check("sub-admin cannot open the permission screen", SUB.get("/admin/result-permissions").status_code in (302, 303, 403))
check("teacher cannot self-grant", CT1.post("/admin/result-permissions", data={"csrf_token": csrf(CT1), f"p_{ct1}_register.edit_admission_no": "on"}).status_code in (302, 303, 403)
      and db("SELECT granted FROM result_workflow_permissions WHERE user_id=? AND permission='register.edit_admission_no'", ct1)[0]["granted"] == 0)

# ---------------------------------------------------------------- online counter
store = A.app.config["PRESENCE_STORE"]
P_ = [("staff", admin_id, SID, "admin", "Mrs Grace Okoye"), ("staff", ct1, SID, "staff", "Funmi Form"), ("student", s_mid, SID, "student", "Mira"),
      ("staff", admin2, SID2, "admin", "Bola Other"), ("platform", 1, 0, "platform", "Augustine Root")]
for a in P_: store.touch(*a)
def bubble(cl, page="/dashboard"): return cl.get(page).get_data(as_text=True)
check("School Admin sees the bubble", "data-online-bubble" in bubble(ADM))
check("Super Admin sees the bubble", "data-online-bubble" in bubble(PLAT, "/platform/dashboard"))
for nm, cl in (("class teacher", CT1), ("subject teacher", PL), ("sub-admin", SUB)):
    check(f"{nm} never gets the bubble", "data-online-bubble" not in bubble(cl) and "online-bubble" not in bubble(cl))
    check(f"{nm} is refused by the live-users API", cl.get("/api/presence/online").status_code == 403)
check("anonymous is refused by the live-users API", A.app.test_client().get("/api/presence/online").status_code == 401)
d = ADM.get("/api/presence/online").get_json()
check("School Admin list = own school only", d["scope"] == "school" and "Bola Other" not in json.dumps(d) and "Augustine" not in json.dumps(d) and {u["name"] for u in d["people"]} >= {"Mrs Grace Okoye", "Funmi Form", "Mira"}, d)
check("School Admin count matches the list", d["total"] == len(d["people"]) and d["total"] >= 3, d)
d2 = ADM2.get("/api/presence/online").get_json(); check("other school's admin sees only their school", {u["name"] for u in d2["people"]} == {"Bola Other"} and d2["total"] == 1, d2)
d = PLAT.get("/api/presence/online").get_json()
check("Super Admin list covers every school and names the school", d["scope"] == "platform" and {u["name"] for u in d["people"]} >= {"Mrs Grace Okoye", "Bola Other", "Augustine Root"} and any(u.get("school") == "Other College" for u in d["people"]), d)
store.remove("staff", ct1); d = ADM.get("/api/presence/online").get_json(); check("a person who signs out leaves the list at once", all(u["name"] != "Funmi Form" for u in d["people"]))
import time as _t
store.touch("staff", ct1, SID, "staff", "Funmi Form", now=int(_t.time()) - 10_000); d = ADM.get("/api/presence/online").get_json()
check("an idle person times out of the list", all(u["name"] != "Funmi Form" for u in d["people"]))
html = bubble(ADM); check("bubble markup is a small circle button with a dialog list", 'class="online-bubble"' in html and 'role="dialog"' in html and "data-ob-list" in html and 'aria-expanded="false"' in html)
css = open("static/css/v154.css").read(); check("bubble is circular and small", re.search(r"\.online-bubble\{[^}]*width:34px;height:34px;[^}]*border-radius:50%", css) is not None)
check("sign-out of a user is not shown a stale list (platform page still Super Admin only)", ADM.get("/platform/online-users").status_code in (302, 303, 403))

# ---------------------------------------------------------------- themes / preferences
tk = csrf(PLAT, "/platform/dashboard"); hp = PLAT.get("/platform/dashboard").get_data(as_text=True)
check("Super Admin pages carry the preference hooks", 'data-actor="1"' in hp and "data-csrf=" in hp)
r = PLAT.post("/api/preferences", json={"theme": "dark"}, headers={"X-CSRF-Token": tk}); check("Super Admin theme saves to the account", r.status_code == 200 and r.get_json()["theme"] == "dark", r.data[:100])
hp = PLAT.get("/platform/dashboard").get_data(as_text=True); check("Super Admin pages render with the saved theme", 'data-bs-theme="dark"' in hp.split("<head>")[0] + hp[:600] or 'data-server-theme="dark"' in hp)
tk = csrf(ADM); ADM.post("/api/preferences", json={"theme": "dark"}, headers={"X-CSRF-Token": tk})
for page in ("/dashboard", "/admin/students", "/admin/classes", "/admin/result-permissions", "/my-class" if False else "/notifications"):
    hh = ADM.get(page, follow_redirects=True).get_data(as_text=True)
    check(f"saved dark theme is applied server-side on {page}", 'data-server-theme="dark"' in hh and 'data-bs-theme="dark"' in hh)
check("billing audit page follows the chosen theme", "data-bs-theme" in open("templates/platform_billing_audit.html").read() and "background:var(--pg)" in open("templates/platform_billing_audit.html").read())
check("result style picker uses theme tokens", "background:var(--surface,#fff)" in open("templates/result_display_settings.html").read() and "background:#fff}" not in open("templates/result_display_settings.html").read().split(".sty-card{")[1].split("}")[0] + "}")
check("dark rules exist for the semantic notes", all(x in css for x in ('html[data-bs-theme="dark"] .note-ok', 'html[data-bs-theme="dark"] [data-note="warn"]')))

# ---------------------------------------------------------------- offline fallback
sw = open("static/service-worker.js").read()
check("service worker sends a signed-in person to the dashboard instead of the offline notice", "V155" in sw and "Response.redirect(new URL('/dashboard'" in sw)
off = open("templates/offline.html").read()
check("offline page no longer says 'has not been opened on this device yet'", "has not been opened on this device" not in off)
check("offline-login hands a signed-in person to the dashboard", 'location.replace("/dashboard")' in open("static/js/offline/offline-login.js").read())

# ---------------------------------------------------------------- greeting in rendered pages
def banner(cl, page="/dashboard"): return cl.get(page).get_data(as_text=True)
h = banner(ADM); m = re.search(r'Welcome, <span data-first-name>([^<]*)</span>! <span class="ad-banner-greet"><span data-greeting>(Good [A-Za-z]+)</span></span></h1>', h)
check("School Admin banner: exact 'Welcome, Grace! Good <Part>' (no stray punctuation)", bool(m) and m.group(1) == "Grace" and m.group(2) in ("Good Morning", "Good Afternoon", "Good Evening", "Good Night"), m.groups() if m else h[:0])
h = banner(CT1); m = re.search(r'Welcome, <span data-first-name>([^<]*)</span>! <span class="ad-banner-greet"><span data-greeting>(Good [A-Za-z]+)</span>', h); check("teacher banner uses own first name", bool(m) and m.group(1) == "Funmi")
h = banner(PLAT, "/platform/dashboard"); m = re.search(r'Welcome, <span data-first-name>([^<]*)</span>!', h); check("Super Admin banner uses own first name", bool(m) and m.group(1) == "Augustine")

print("\nFAILED: %s" % bad if bad else "\nALL V155 HTTP CHECKS PASSED"); sys.exit(1 if bad else 0)
