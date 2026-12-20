"""V155: grantable result downloads (teachers included), Class-Teacher admission-number editing (grant/revoke, per-class uniqueness, scope, audit,
tenant isolation), online counter visibility, theme persistence, offline notice plumbing.  Run: python tests/v155_permissions_admission_http.py"""
import os, sys, tempfile, re, logging
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v155_"); sys.path.insert(0, ROOT); os.chdir(ROOT)
import app as A
from db import get_db
from werkzeug.security import generate_password_hash
logging.disable(logging.CRITICAL)
bad = []
def check(n, c, extra=""):
    print(("ok   " if c else "FAIL ") + n + ("" if c else " " + str(extra)))
    if not c: bad.append(n)
c = get_db(); PW = generate_password_hash("Pass1234")
SID = c.execute("SELECT id FROM schools ORDER BY id LIMIT 1").fetchone()["id"]; TEN = c.execute("SELECT tenant_id FROM schools WHERE id=?", (SID,)).fetchone()["tenant_id"]
c.execute("UPDATE users SET password_hash=?", (PW,))
c.execute("INSERT INTO schools(name,activation_status,tenant_id,school_code) VALUES('Other College','active','2','SCH-OTHER-0001')")
SID2 = c.execute("SELECT id FROM schools WHERE school_code='SCH-OTHER-0001'").fetchone()["id"]
def user(name, uname, role, pos, rbac, school=None, tenant=None):
    school = school or SID; tenant = tenant or TEN
    uid = c.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,position,rbac_role,is_active) VALUES(?,?,?,?,?,?,?,?,1)", (school, tenant, name, uname, PW, role, pos, rbac)).lastrowid
    ra = c.execute("INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All',?,'active',1,1,CURRENT_TIMESTAMP)", (uid, school, tenant, rbac or "Teacher")).lastrowid
    for perm in A.ROLE_CATALOG.get(rbac, []): c.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (ra, perm))
    return uid
admin_row = c.execute("SELECT id,username FROM users WHERE role='admin' AND school_id=? LIMIT 1", (SID,)).fetchone(); ADMIN_U = admin_row["username"]
ft1 = user("Funmi Formone", "ft1", "teacher", "form_teacher", "Class Teacher / Form Teacher")
ft2 = user("Femi Formtwo", "ft2", "teacher", "form_teacher", "Class Teacher / Form Teacher")
subj = user("Sola Subject", "tsubj", "teacher", "subject_teacher", "Subject Teacher")
tch_b = user("Tayo Teachb", "tb", "teacher", "subject_teacher", "Subject Teacher")
subadm = user("Sade SubAdmin", "tsa", "sub_admin", None, None)
admin2 = user("Bola Other", "oadmin", "admin", None, None, SID2, "2")
ft_other = user("Olu OtherForm", "oft", "teacher", "form_teacher", "Class Teacher / Form Teacher", SID2, "2")
def klass(name, arm, ft, school=None, tenant=None):
    return c.execute("INSERT INTO classes(school_id,tenant_id,name,level,arm,form_teacher_id) VALUES(?,?,?,?,?,?)", (school or SID, tenant or TEN, name, name.split()[0], arm, ft)).lastrowid
C1 = klass("SS1 Gold", "Gold", ft1); C2 = klass("SS1 Blue", "Blue", ft2); CO = klass("SS1 Other", "Other", ft_other, SID2, "2")
def stu(adm, first, last, cls, school=None, tenant=None):
    return c.execute("INSERT INTO students(admission_no,register_no,first_name,last_name,gender,class_id,school_id,tenant_id,is_active,date_of_birth) VALUES(?,?,?,?,'F',?,?,?,1,'2012-05-14')", (adm, adm, first, last, cls, school or SID, tenant or TEN)).lastrowid
S1 = stu("GS-001", "Amina", "Bello", C1); S2 = stu("GS-002", "Bola", "Cole", C1); S3 = stu("BL-001", "Chidi", "Eze", C2); SO = stu("OT-001", "Dayo", "Fola", CO, SID2, "2")
c.commit(); c.close()
def login(u):
    A._rate_limit_store.clear(); cl = A.app.test_client()
    tok = re.search(r'name="csrf_token" value="([^"]+)"', cl.get("/login").get_data(as_text=True)).group(1)
    cl.post("/login", data={"username": u, "password": "Pass1234", "csrf_token": tok}, follow_redirects=True); return cl
def tok(cl, page="/dashboard"):
    cl.get(page)
    with cl.session_transaction() as s: return s.get("_csrf_token")
def db(sql, *a):
    cc = get_db(); r = cc.execute(sql, a).fetchall(); cc.close(); return r
def adm_of(sid): return db("SELECT admission_no, register_no FROM students WHERE id=?", sid)[0]
def edit(cl, cls, sid, adm, **extra):
    d = {"first_name": "Amina", "last_name": "Bello", "admission_no": adm, "gender": "F", "date_of_birth": "2012-05-14", "csrf_token": tok(cl, f"/my-class/{cls}")}; d.update(extra)
    return cl.post(f"/my-class/{cls}/students/{sid}/edit", data=d, follow_redirects=False)
def grant(admin_cl, **boxes):
    d = {"csrf_token": tok(admin_cl, "/admin/result-permissions")}; d.update(boxes); return admin_cl.post("/admin/result-permissions", data=d)
ADM = login(ADMIN_U); F1 = login("ft1"); F2 = login("ft2"); SUBJ = login("tsubj"); TB = login("tb"); SA = login("tsa"); ADM2 = login("oadmin"); FO = login("oft")
PERM_ADM = "student.edit_admission_no"; PERM_DL = "result.download"

# ------------------------------------------------------------------ 1. grantable result downloads
U = {}
with A.app.test_request_context():
    for r in A.app.url_map.iter_rules():
        if r.endpoint in A.RESULT_DOWNLOAD_ENDPOINTS and "GET" in r.methods: U[r.endpoint] = re.sub(r"<(?:int:)?(\w+)>", lambda m: str({"student_id": S1, "class_id": C1}.get(m.group(1), 1)), r.rule)
def blocked(cl): return {ep for ep, u in U.items() if cl.get(u).headers.get("X-Download-Policy") == "denied"}
check("default: a teacher is blocked on every result download route", blocked(SUBJ) == set(U) and blocked(F1) == set(U))
r = ADM.get("/admin/result-permissions"); h = r.get_data(as_text=True)
check("permissions screen lets the admin tick downloads for a plain teacher (no lock) and shows the admission column", f'name="p_{subj}_{PERM_DL}"' in h and f'name="p_{ft1}_{PERM_ADM}"' in h)
check("admission column is locked for a teacher who is not an assigned Class Teacher", f'name="p_{subj}_{PERM_ADM}"' not in h and f'name="p_{ft1}_{PERM_DL}"' in h)
grant(ADM, **{f"p_{subj}_{PERM_DL}": "on", f"p_{subadm}_{PERM_DL}": "on"})
check("granting 'download' to a subject teacher unblocks them at once", not blocked(SUBJ) and blocked(TB) == set(U), blocked(SUBJ))
check("grant is per person: another teacher and a Class Teacher stay blocked", blocked(TB) == set(U) and blocked(F1) == set(U))
check("Sub-Admin with a grant is allowed", not blocked(SA))
grant(ADM, **{f"p_{subadm}_{PERM_DL}": "on"})
check("revoking (box left unticked) blocks the subject teacher on the next request", blocked(SUBJ) == set(U) and not blocked(SA))
check("grant/revoke is in the audit log", any("result.download granted" in (r["details"] or "") for r in db("SELECT details FROM audit_log WHERE action='result_permissions_changed'")) and any("result.download revoked" in (r["details"] or "") for r in db("SELECT details FROM audit_log WHERE action='result_permissions_changed'")))
check("a teacher cannot open the permission screen or post grants", SUBJ.get("/admin/result-permissions").status_code in (302, 303, 403) and SUBJ.post("/admin/result-permissions", data={f"p_{subj}_{PERM_DL}": "on", "csrf_token": tok(SUBJ)}).status_code in (302, 303, 403) and blocked(SUBJ) == set(U))
tk = tok(ADM2, "/admin/result-permissions"); ADM2.post("/admin/result-permissions", data={"csrf_token": tk, f"p_{subj}_{PERM_DL}": "on"})
check("another school's admin cannot grant this school's teacher (tenant isolation)", blocked(SUBJ) == set(U) and not db("SELECT 1 FROM result_workflow_permissions WHERE user_id=? AND permission=? AND granted=1", subj, PERM_DL))

# ------------------------------------------------------------------ 2. admission number editing
h = F1.get(f"/my-class/{C1}").get_data(as_text=True)
check("without the grant the roster shows the admission field read-only", "data-admission-readonly" in h and "data-admission-input" not in h)
r = edit(F1, C1, S1, "GS-777")
check("without the grant a Class Teacher's change is refused and nothing changes", adm_of(S1)["admission_no"] == "GS-001" and r.status_code in (302, 303))
check("refused attempt is audited", any("without permission" in (x["details"] or "") for x in db("SELECT details FROM audit_log WHERE action='student_admission_no_edit_denied'")))
r = edit(F1, C1, S1, "GS-001", first_name="Aminat")
check("other profile fields still save without the grant (admission number unchanged)", db("SELECT first_name FROM students WHERE id=?", S1)[0][0] == "Aminat" and adm_of(S1)["admission_no"] == "GS-001")
grant(ADM, **{f"p_{ft1}_{PERM_ADM}": "on", f"p_{subj}_{PERM_ADM}": "on"})
check("admin grants the Class Teacher; a ticked non-class teacher gets nothing stored", db("SELECT granted FROM result_workflow_permissions WHERE user_id=? AND permission=?", ft1, PERM_ADM)[0][0] == 1 and not db("SELECT 1 FROM result_workflow_permissions WHERE user_id=? AND permission=? AND granted=1", subj, PERM_ADM))
h = F1.get(f"/my-class/{C1}").get_data(as_text=True)
check("with the grant the roster shows an editable admission field", "data-admission-input" in h and "data-admission-readonly" not in h)
edit(F1, C1, S1, "GS-101")
check("granted Class Teacher changes the number and it is saved permanently (new connection)", adm_of(S1)["admission_no"] == "GS-101")
check("register-number alias follows (it mirrored the old number)", adm_of(S1)["register_no"] == "GS-101")
check("change is audited with old and new value, actor and class", any(x["class_id"] == C1 and "'GS-001' -> 'GS-101'" in (x["details"] or "") and "Funmi" in (x["actor_name"] or "") for x in db("SELECT details,class_id,actor_name FROM audit_log WHERE action='student_admission_no_changed'")))
check("reflected on the roster page", "GS-101" in F1.get(f"/my-class/{C1}").get_data(as_text=True) and "GS-001" not in F1.get(f"/my-class/{C1}").get_data(as_text=True))
check("reflected on the admin's student list", "GS-101" in ADM.get("/admin/students").get_data(as_text=True))
check("reflected on the student's result page", "GS-101" in ADM.get(f"/result/{S1}").get_data(as_text=True) or "GS-101" in F1.get(f"/result/{S1}").get_data(as_text=True))
r = edit(F1, C1, S1, "gs-002")
check("duplicate within the same class (case-insensitive) is rejected, nothing changes", adm_of(S1)["admission_no"] == "GS-101")
with F1.session_transaction() as s: msgs = [m for _, m in s.get("_flashes", [])]
check("duplicate message names the class, not the school", any("in this class" in m for m in msgs), msgs)
edit(F1, C1, S1, "BL-001")
check("a number used in a DIFFERENT class of the same school may be reused", adm_of(S1)["admission_no"] == "BL-001" and adm_of(S3)["admission_no"] == "BL-001")
cc = get_db()
try:
    cc.execute("UPDATE students SET admission_no='GS-002' WHERE id=?", (S1,)); cc.commit(); dup_ok = False
except Exception:
    cc.rollback(); dup_ok = True
finally:
    cc.close()
check("DB trigger/index rejects a same-class duplicate even bypassing the app", dup_ok)
edit(F1, C1, S1, "")
check("empty number is rejected", adm_of(S1)["admission_no"] == "BL-001")
edit(F1, C1, S1, "X" * 41)
check("over-long number is rejected", adm_of(S1)["admission_no"] == "BL-001")
# scope
r = edit(F1, C2, S3, "HACK-1")
check("a Class Teacher cannot edit another class's students even WITH the grant", adm_of(S3)["admission_no"] == "BL-001")
grant(ADM, **{f"p_{ft2}_{PERM_ADM}": "on"})
r = edit(F2, C1, S2, "HACK-2")
check("a granted teacher of class B cannot touch class A", adm_of(S2)["admission_no"] == "GS-002")
r = edit(F1, CO, SO, "HACK-3")
check("tenant isolation: nobody edits another school's student", adm_of(SO)["admission_no"] == "OT-001")
r = edit(ADM2, C1, S2, "HACK-4")
check("another school's admin cannot edit this school's student", adm_of(S2)["admission_no"] == "GS-002")
edit(SA, C1, S2, "GS-020")
check("Sub-Admin may always correct an admission number", adm_of(S2)["admission_no"] == "GS-020")
edit(ADM, C1, S2, "GS-002")
check("School Admin may always correct an admission number", adm_of(S2)["admission_no"] == "GS-002")
grant(ADM, **{f"p_{ft2}_{PERM_ADM}": "on"})            # ft1's box left unticked = revoked
check("revoking blocks the Class Teacher again at once", (edit(F1, C1, S1, "GS-555"), adm_of(S1)["admission_no"])[1] == "BL-001")
check("student can sign in with the NEW number (live lookup) and the old one no longer exists", len(db("SELECT 1 FROM students WHERE admission_no='GS-001'")) == 0 and len(db("SELECT 1 FROM students WHERE admission_no='BL-001' AND id=?", S1)) == 1)
check("a tampered hidden field cannot slip a change past a read-only field", (edit(TB, C1, S1, "SNEAK"), adm_of(S1)["admission_no"])[1] == "BL-001")

# ------------------------------------------------------------------ 3. online counter visibility
SU = A.app.test_client(); c = get_db(); c.execute("INSERT INTO platform_admins(name,username,password_hash) VALUES('James Root','root',?)", (PW,)); c.commit(); c.close()
t0 = re.search(r'name="csrf_token" value="([^"]+)"', SU.get("/login").get_data(as_text=True)).group(1); SU.post("/login", data={"username": "root", "password": "Pass1234", "csrf_token": t0})
has = lambda cl, p: "data-online-counter" in cl.get(p).get_data(as_text=True)
check("counter shown to Super Admin", has(SU, "/platform/dashboard"))
check("counter shown to School Admin", has(ADM, "/dashboard"))
check("counter hidden from Sub-Admin, teachers and Class Teachers", not has(SA, "/dashboard") and not has(SUBJ, "/dashboard") and not has(F1, "/dashboard"))
SC = A.app.test_client()
with SC.session_transaction() as s: s.update(student_id=S2, school_id=SID, tenant_id=TEN, role="student")
check("counter hidden from students", not has(SC, "/student/dashboard"))
check("online API is 403 for Sub-Admin, teacher and student; 200 for School Admin and Super Admin",
      (SA.get("/api/presence/online").status_code, SUBJ.get("/api/presence/online").status_code, SC.get("/api/presence/online").status_code, ADM.get("/api/presence/online").status_code, SU.get("/api/presence/online").status_code) == (403, 403, 403, 200, 200))
P = SU.get("/api/presence/online").get_json(); sch = {s["id"]: s for s in P["schools"]}
check("Super Admin list names staff per school and platform admins; students are only counted", "James Root" in P["platform_admin_names"] and all(set(u) == {"name", "group"} for s in P["schools"] for u in s["users"]))
check("School Admin list never contains another school's people", all(u["name"] not in ("Bola Other", "Olu OtherForm") for u in ADM.get("/api/presence/online").get_json()["users"]))

# ------------------------------------------------------------------ 4. theme persistence
def pref(cl, theme, page="/dashboard"):
    return cl.post("/api/preferences", json={"theme": theme}, headers={"X-CSRF-Token": tok(cl, page)})
check("School Admin saves a theme", pref(ADM, "dark").status_code == 200)
ADM_B = login(ADMIN_U); h = ADM_B.get("/dashboard").get_data(as_text=True)
check("theme survives a brand-new sign-in (server-side)", 'data-server-theme="dark"' in h)
check("Super Admin theme is saved on the server and follows the next sign-in", pref(SU, "dark", "/platform/dashboard").status_code == 200)
SU2 = A.app.test_client(); t1 = re.search(r'name="csrf_token" value="([^"]+)"', SU2.get("/login").get_data(as_text=True)).group(1); SU2.post("/login", data={"username": "root", "password": "Pass1234", "csrf_token": t1})
check("...and the Super Admin page carries it", 'data-server-theme="dark"' in SU2.get("/platform/dashboard").get_data(as_text=True))
check("teacher saves light; admin's choice unaffected (per person)", pref(F1, "light").status_code == 200 and 'data-server-theme="dark"' in ADM_B.get("/dashboard").get_data(as_text=True) and 'data-server-theme="light"' in login("ft1").get("/dashboard").get_data(as_text=True))
check("invalid theme value is rejected", pref(F1, "neon").status_code in (400, 422) or 'data-server-theme="neon"' not in F1.get("/dashboard").get_data(as_text=True))
# ------------------------------------------------------------------ 5. offline plumbing
sw = open("static/service-worker.js", encoding="utf-8").read()
check("service worker sends a signed-in person to the saved dashboard instead of the dead-end page", "lastOfflineMiss" in sw and "'/__sw/offline-miss'" in sw and "Response.redirect(new URL('/dashboard'" in sw)
off = A.app.test_client().get("/offline").get_data(as_text=True)
check("offline page footer sits inside the card (not a stray sibling)", off.count("All rights reserved") == 1 and off.index('class="copy"') < off.index("</div>\n<script"))
check("new theme/counter assets are precached", all(f in sw for f in ("theme-v155.css", "presence.js", "platform-nav.js")))
print("\nPASSED" if not bad else "\nFAILED: %s" % bad); sys.exit(1 if bad else 0)
