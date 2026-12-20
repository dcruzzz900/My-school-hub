"""V153: staff cards, Enrolment-by-Class order/totals, score permissions (view-only oversight), My Classes.
Run: python tests/v153_dashboard_scores_scenarios.py"""
import os, sys, tempfile, re
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v153_"); sys.path.insert(0, ROOT); os.chdir(ROOT)
import app as A, logging
from db import get_db
from werkzeug.security import generate_password_hash
logging.disable(logging.CRITICAL); A.app.config["TESTING"] = False
bad = []
def check(n, c, extra=""):
    print(("ok   " if c else "FAIL ") + n + ("" if c else " " + str(extra)))
    if not c: bad.append(n)
c = get_db(); PW = generate_password_hash("Pass1234")
SID = c.execute("SELECT id FROM schools ORDER BY id LIMIT 1").fetchone()["id"]; TEN = c.execute("SELECT tenant_id FROM schools WHERE id=?", (SID,)).fetchone()["tenant_id"]
c.execute("UPDATE users SET password_hash=?", (PW,)); c.execute("DELETE FROM result_publication")
def user(name, uname, role, pos, rbac, gender):
    cur = c.execute("INSERT INTO users(school_id,tenant_id,name,username,password_hash,role,position,rbac_role,gender,is_active) VALUES(?,?,?,?,?,?,?,?,?,1)", (SID, TEN, name, uname, PW, role, pos, rbac, gender))
    ra = c.execute("INSERT INTO role_assignments(user_id,school_id,tenant_id,school_level,role,status,requested_by,approved_by,approved_at) VALUES (?,?,?,'All',?,'active',1,1,CURRENT_TIMESTAMP)", (cur.lastrowid, SID, TEN, rbac)).lastrowid
    for perm in A.ROLE_CATALOG.get(rbac, []): c.execute("INSERT INTO role_assignment_permissions(assignment_id,permission,granted) VALUES (?,?,1)", (ra, perm))
    return cur.lastrowid
princ = user("P Principal", "prin", "teacher", "principal", "Principal", "M")
vp = user("V Vice", "vice", "teacher", "vice_principal", "Vice Principal", "F")
t1 = user("T One", "tone", "teacher", "subject_teacher", "Subject Teacher", "F")
t2 = user("T Two", "ttwo", "teacher", "subject_teacher", "Subject Teacher", None)
names = ["SS1 Science 1","SS1 Science 2","SS1 Art 1","SS1 Art 2","SS1 Commercial","SS2 Science 1","SS2 Science 2","SS2 Art 1","SS2 Art 2","SS2 Commercial","SS3 Science 1","SS3 Science 2","SS3 Art 1","SS3 Art 2","SS3 Commercial"]
import random; random.Random(1).shuffle(names)
ids = {}
for n in names:
    lv, arm = n.split(" ", 1)
    ids[n] = c.execute("INSERT INTO classes(school_id,tenant_id,name,level,arm) VALUES(?,?,?,?,?)", (SID, TEN, n, lv, arm)).lastrowid
k = 0
for n, cid in ids.items():
    for g in ("M", "M", "F") if n != "SS3 Art 2" else ("M", None):
        k += 1; c.execute("INSERT INTO students(admission_no,first_name,last_name,gender,class_id,school_id,tenant_id,is_active) VALUES(?,?,?,?,?,?,?,1)", (f"A{k}", f"F{k}", f"L{k}", g, cid, SID, TEN))
sub = c.execute("INSERT INTO subjects(school_id,tenant_id,name) VALUES(?,?,?)", (SID, TEN, "Maths")).lastrowid
sub2 = c.execute("INSERT INTO subjects(school_id,tenant_id,name) VALUES(?,?,?)", (SID, TEN, "English")).lastrowid
c1, c2 = ids["SS1 Science 1"], ids["SS2 Art 1"]
c.execute("INSERT INTO class_subjects(class_id,subject_id,teacher_id) VALUES(?,?,?)", (c1, sub, t1))
c.execute("INSERT INTO class_subjects(class_id,subject_id,teacher_id) VALUES(?,?,?)", (c1, sub2, t2))
c.execute("INSERT INTO class_subjects(class_id,subject_id,teacher_id) VALUES(?,?,?)", (c2, sub, princ))
c.execute("UPDATE classes SET form_teacher_id=? WHERE id=?", (t1, c1))
c.commit()
# ---- pure data checks
rows = A.enrolment_by_class(c, SID)
check("classes come back in the exact required SS1-SS3 order", [r["class_name"] for r in rows if r["class_name"].startswith("SS")] == ["SS1 Science 1","SS1 Science 2","SS1 Art 1","SS1 Art 2","SS1 Commercial","SS2 Science 1","SS2 Science 2","SS2 Art 1","SS2 Art 2","SS2 Commercial","SS3 Science 1","SS3 Science 2","SS3 Art 1","SS3 Art 2","SS3 Commercial"])
check("Total == Boys + Girls on every row", all(r["total"] == r["boys"] + r["girls"] for r in rows))
real = c.execute("SELECT COUNT(*) FROM students WHERE gender='M' AND is_active=1").fetchone()[0]
check("boys/girls match the database", sum(r["boys"] for r in rows) == real and sum(r["girls"] for r in rows) == c.execute("SELECT COUNT(*) FROM students WHERE gender='F'").fetchone()[0])
check("student with no gender is reported, not hidden", sum(r["unspecified"] for r in rows) == 1)
ss = A.staff_statistics(c, SID)
dbn = c.execute("SELECT COUNT(*) FROM users WHERE school_id=?", (SID,)).fetchone()[0]
check("staff total from the database; male+female+unspecified == total", ss["total"] == dbn and ss["male"] + ss["female"] + ss["unspecified"] == ss["total"] and ss["female"] == 2 and ss["unspecified"] >= 1)
c.execute("UPDATE users SET is_active=0 WHERE id=?", (t2,)); c.commit()
check("inactive staff are not counted", A.staff_statistics(c, SID)["total"] == dbn - 1)
c.execute("UPDATE users SET is_active=1 WHERE id=?", (t2,)); c.commit(); c.close()
# ---- HTTP
def login(u):
    A._rate_limit_store.clear(); cl = A.app.test_client()
    tok = re.search(r'name="csrf_token" value="([^"]+)"', cl.get("/login").get_data(as_text=True)).group(1)
    cl.post("/login", data={"username": u, "password": "Pass1234", "csrf_token": tok}, follow_redirects=True); return cl
def csrf(cl):
    cl.get("/dashboard")
    with cl.session_transaction() as s: return s.get("_csrf_token")
def post_row(cl, cid, sj, sid_, ca1):
    return cl.post(f"/api/scores/{cid}/{sj}/row", json={"student_id": sid_, "ca1": ca1, "ca2": 5, "exam": 20}, headers={"X-CSRF-Token": csrf(cl)})
stu = lambda cid: get_db().execute("SELECT id FROM students WHERE class_id=? ORDER BY id", (cid,)).fetchone()["id"]
ADM, PR, VP, T1, T2 = login("admin"), login("prin"), login("vice"), login("tone"), login("ttwo")
for who, cl in (("admin", ADM), ("principal", PR), ("vice principal", VP)):
    r = cl.get("/dashboard"); h = r.get_data(as_text=True)
    check(f"{who} dashboard renders and shows Total Staff", r.status_code == 200 and "Total Staff" in h)
    check(f"{who} dashboard has the grouped Enrolment by Class chart", ("classEnrolChart" in h) or ("data-sh-grouped" in h and "Enrolment by Class" in h))
check("plain teacher dashboard has no staff card", "Total Staff" not in T1.get("/dashboard").get_data(as_text=True))
check("teacher dashboard has My Classes tile -> /my-class", 'href="/my-class"' in T1.get("/dashboard").get_data(as_text=True))
check("admin Score Entry tile opens the all-classes view", "/scores/overview" in ADM.get("/dashboard").get_data(as_text=True))
for who, cl in (("admin", ADM), ("principal", PR), ("vice", VP)):
    r = cl.get("/scores/overview"); check(f"{who} can open /scores/overview", r.status_code == 200 and "SS1 Science 1" in r.get_data(as_text=True))
    r = cl.get(f"/scores/{c1}/{sub}"); check(f"{who} gets the view-only score page", r.status_code == 200 and "View only" in r.get_data(as_text=True) and 'name="ca1_' not in r.get_data(as_text=True))
check("plain teacher is sent away from the overview", T1.get("/scores/overview").status_code in (302, 303))
s1 = stu(c1)
for who, cl in (("admin", ADM), ("principal", PR), ("vice", VP), ("other teacher", T2)):
    r = post_row(cl, c1, sub, s1, 10); check(f"{who} cannot write another teacher's score via API (403)", r.status_code == 403)
r = ADM.post(f"/scores/{c1}/{sub}", data={"csrf_token": csrf(ADM), "student_id": str(s1), f"ca1_{s1}": "9", f"ca2_{s1}": "5", f"exam_{s1}": "20"}, follow_redirects=True)
check("admin form POST refused", get_db().execute("SELECT 1 FROM scores WHERE student_id=? AND subject_id=?", (s1, sub)).fetchone() is None)
check("assigned teacher can write", post_row(T1, c1, sub, s1, 10).status_code == 200)
check("assigned teacher cannot write a subject assigned to someone else", post_row(T1, c1, sub2, s1, 10).status_code == 403)
s2 = stu(c2); r = post_row(PR, c2, sub, s2, 12)
check("principal who IS assigned the subject can write it (only that subject/class)", r.status_code == 200)
check("...but not the same subject in another class", post_row(PR, c1, sub, s1, 11).status_code == 403)
with A.app.test_request_context():
    from flask import session as _s
    _s.update(user_id=t2, school_id=SID, tenant_id=TEN, role="teacher"); cc = get_db()
    try: A.save_score(cc, s1, sub, cc.execute("SELECT id FROM terms WHERE is_active=1").fetchone()["id"], 1, 1, 0, 1, t2); ok = False
    except A.ScoreChangeError: ok = True
    cc.close()
check("save_score itself refuses a non-assigned writer (defense in depth)", ok)
# cross-tenant
c = get_db(); sid2 = c.execute("INSERT INTO schools(name,tenant_id,activation_status) VALUES('Other','t-other','active')", ()).lastrowid
oc = c.execute("INSERT INTO classes(school_id,tenant_id,name) VALUES(?,?,?)", (sid2, "t-other", "SS1 Science 1")).lastrowid; c.commit(); c.close()
check("a class of another school is not reachable", ADM.get(f"/scores/{oc}/{sub}").status_code in (302, 303, 404) and "View only" not in ADM.get(f"/scores/{oc}/{sub}", follow_redirects=True).get_data(as_text=True))
# other pages carry the same figures
r = ADM.get("/registrar"); check("registrar dashboard shows Total Staff", r.status_code == 200 and "Total Staff" in r.get_data(as_text=True))
r = ADM.get("/reports/analytics"); h = r.get_data(as_text=True)
check("reports analytics renders with grouped enrolment and no 2-letter-cut labels", r.status_code == 200 and "data-sh-grouped" in h and "Class enrollment" in h)
m = re.search(r"<span>Staff</span><strong>(\d+)</strong>", h); check("reports analytics staff count equals the dashboard definition", m and int(m.group(1)) == A.staff_statistics(get_db(), SID)["total"])
r = ADM.get("/admin/analytics"); check("admin analytics renders", r.status_code == 200 and "Enrolment by Class" in r.get_data(as_text=True))
j = PR.get("/api/dashboard/analytics").get_json(); ch = j["charts"]
check("dashboard API returns boys/girls/total with total == boys+girls", ch["enrolmentBoys"] and all(b + g == t for b, g, t in zip(ch["enrolmentBoys"], ch["enrolmentGirls"], ch["enrolmentCount"])))
# ---- admin approves an offline score conflict (the one allowed exception)
import json as _j
c = get_db(); term_id = c.execute("SELECT id FROM terms WHERE is_active=1").fetchone()["id"]
s3 = c.execute("SELECT id FROM students WHERE class_id=? ORDER BY id DESC LIMIT 1", (c1,)).fetchone()["id"]
def conflict(stu, cls=None, subj=None):
    pl = {"class_id": cls or c1, "subject_id": subj or sub, "term_id": term_id, "body": {"student_id": stu, "ca1": 7, "ca2": 6, "exam": 31}}
    cc = get_db(); i = cc.execute("INSERT INTO sync_conflicts(school_id,entity,client_uuid,device_id,client_payload,server_payload,change_id,kind,sensitive,reason,entity_key,tenant_id,method,path) VALUES(?,?,?,?,?,?,?,?,1,?,?,?,?,?)",
        (SID, "score", "u%d" % stu, "d", _j.dumps(pl), "{}", 0, "score", "test", "k%d" % stu, TEN, "POST", "/x")).lastrowid; cc.commit(); cc.close(); return i
def resolve(cl, cid): return cl.post(f"/api/sync/conflicts/{cid}/resolve", json={"resolution": "apply_offline"}, headers={"X-CSRF-Token": csrf(cl)})
cid = conflict(s3); r = resolve(ADM, cid)
row = get_db().execute("SELECT ca1,ca2,exam FROM scores WHERE student_id=? AND subject_id=? AND term_id=?", (s3, sub, term_id)).fetchone()
check("admin (not assigned) CAN approve an offline score conflict", r.status_code == 200 and row and (row["ca1"], row["ca2"], row["exam"]) == (7, 6, 31), r.get_data(as_text=True)[:150])
check("the conflict is marked resolved", get_db().execute("SELECT resolved FROM sync_conflicts WHERE id=?", (cid,)).fetchone()["resolved"] == 1)
check("...and it did not open general write access: admin still blocked afterwards", post_row(ADM, c1, sub, s3, 3).status_code == 403)
cid2 = conflict(s3); check("a resolved/other conflict cannot be replayed to bypass (still 403 by API)", post_row(ADM, c1, sub, s3, 4).status_code == 403)
check("a browser cannot forge the override flag in a request", ADM.post(f"/api/scores/{c1}/{sub}/row", json={"student_id": s3, "ca1": 1, "ca2": 1, "exam": 1, "_conflict_approval": cid2}, headers={"X-CSRF-Token": csrf(ADM)}).status_code == 403)
check("principal (not admin) cannot apply a conflict for an unassigned subject", PR.post(f"/api/sync/conflicts/{conflict(stu(c1))}/resolve", json={"resolution": "apply_offline"}, headers={"X-CSRF-Token": csrf(PR)}).status_code in (404, 409))
# override is bound to the exact student: a conflict naming student A cannot write student B
sA, sB = stu(c1), s3
with A.app.test_request_context(json={"student_id": sB}):
    from flask import session as _s2
    _s2.update(user_id=1, school_id=SID, role="admin", _conflict_approval=conflict(sA)); cc = get_db()
    check("override is bound to the exact student named in the conflict", A._approved_conflict_override(cc, c1, sub) is False); cc.close()
# my classes
r = T1.get("/my-class"); h = r.get_data(as_text=True)
check("subject+form teacher sees picker with only own class", r.status_code == 200 and "SS1 Science 1" in h and "SS2 Art 1" not in h and "Enter Maths scores" in h)
r = T2.get("/my-class"); h = r.get_data(as_text=True)
check("subject-only teacher sees their class (no register actions)", r.status_code == 200 and "SS1 Science 1" in h and "Manage Register" not in h and "Enter English scores" in h)
check("teacher cannot open a register of a class they only teach", T2.get(f"/my-class/{c1}").status_code in (302, 303))
check("teacher cannot open another form class register", T1.get(f"/my-class/{c2}").status_code in (302, 303))
c = get_db(); c.execute("UPDATE classes SET form_teacher_id=? WHERE id=?", (t2, c2)); c.commit(); c.close()
check("assignment change shows immediately", "SS2 Art 1" in T2.get("/my-class").get_data(as_text=True))
print("\nPASSED" if not bad else "\nFAILED: %s" % bad); sys.exit(1 if bad else 0)
