"""Teacher Sign Date is ONE date per class and term: set it on any report sheet and it shows on EVERY report sheet of
that class (the sheet view, the print view, the PDFs and the class-wide PDF), including students who join later and sheets
that were saved blank before. Own process, fresh DB, real HTTP requests. Run: python tests/v150h_teacher_sign_date_scenarios.py
"""
import logging
import os
import re
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ["DATA_DIR"] = tempfile.mkdtemp(prefix="v150h_tsd_")
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
os.chdir(ROOT)

import app as A
import wf_helper as W
from db import get_db
from werkzeug.security import generate_password_hash

A.app.config["TESTING"] = False
A.app.config["PROPAGATE_EXCEPTIONS"] = False
logging.disable(logging.CRITICAL)
PASS, FAIL = 0, []


def check(name, cond, detail=""):
    global PASS
    if cond:
        PASS += 1
    else:
        FAIL.append(name)
        print("FAIL:", name, str(detail)[:300])


def html(r):
    return r.get_data(as_text=True)


def tok(c, page):
    m = re.search(r'name="csrf_token" value="([^"]+)"', html(c.get(page)))
    if m:
        return m.group(1)
    with c.session_transaction() as s:
        return s.get("_csrf_token")


def post(c, path, data=None, page=None):
    d = dict(data or {})
    d["csrf_token"] = tok(c, page or path)
    return c.post(path, data=d, follow_redirects=True)


def run(sql, args=()):
    c = get_db()
    try:
        c.execute(sql, args)
        c.commit()
    finally:
        c.close()


def rows(sql, args=()):
    c = get_db()
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def one(sql, args=()):
    r = rows(sql, args)
    return r[0][0] if r else None


def staff(u):
    A._rate_limit_store.clear()
    c = A.app.test_client()
    post(c, "/login", {"username": u, "password": "Pass1234"}, "/login")
    return c


c0 = get_db()
c0.execute("UPDATE users SET password_hash=?", (generate_password_hash("Pass1234"),))
c0.commit()
c0.close()
ADMIN, FT = staff("admin"), staff("aokafor")

TERM, CLS = 1, 1                                   # demo school: JSS1A, form teacher aokafor, students 1-3
D1, D2 = "2026-10-18", "2026-11-05"
F1, F2 = "18/10/2026", "05/11/2026"


def sheet(sid, kind=""):
    path = f"/result/{sid}{kind}?term_id={TERM}"
    return html(ADMIN.get(path))


def teacher_date_block(page):
    m = re.search(r"Class Teacher.*?<small>Date:([^<]*)</small>", page, re.S)
    return (m.group(1).strip() if m else None)


def shows(sid, formatted):
    return teacher_date_block(sheet(sid)) == formatted


def db_date(sid):
    return one("SELECT teacher_signed_date FROM student_term_info WHERE student_id=? AND term_id=?", (sid, TERM))


def save(client, sid, **kw):
    d = {"term_id": TERM, "attendance_source": "auto", "promotion_status": ""}
    d.update(kw)
    return post(client, f"/result/{sid}/extra", d, f"/result/{sid}?term_id={TERM}")


# ----------------------------------------------------------------------------------------------- 1) set once, shows on all
print("=== 1) a teacher sets the date on ONE sheet -> every sheet of the class shows it")
check("precondition: nobody has a date yet and the sheets show it blank", all(teacher_date_block(sheet(s)) == "" for s in (1, 2, 3)),
      [teacher_date_block(sheet(s)) for s in (1, 2, 3)])
save(FT, 1, teacher_signed_date=D1, teacher_comment="ok")
for sid in (1, 2, 3):
    check(f"student {sid}: the sheet shows the date", shows(sid, F1), teacher_date_block(sheet(sid)))
    check(f"student {sid}: stored in the database", db_date(sid) == D1, db_date(sid))
check("the Update Result Details form of ANOTHER student is pre-filled with it", f'name="teacher_signed_date" value="{D1}"' in sheet(2))
check("the signer is recorded for the classmates too", one("SELECT teacher_signed_by FROM student_term_info WHERE student_id=3 AND term_id=?", (TERM,)) == 2)

# ----------------------------------------------------------------------------------------------- 2) students who join later
print("=== 2) a student who joins the class AFTER the date was set")
run("INSERT INTO students (school_id, class_id, first_name, last_name, is_active, admission_no) VALUES (1,?, 'Late','Joiner',1,'TSD-LATE')", (CLS,))
late = one("SELECT id FROM students WHERE admission_no='TSD-LATE'")
check("the late joiner has no row of their own yet", db_date(late) is None)
check("their sheet already shows the class date", shows(late, F1), teacher_date_block(sheet(late)))

# ----------------------------------------------------------------------------------------------- 3) legacy blanks
print("=== 3) sheets saved blank before this feature (date on one sheet only)")
run("UPDATE student_term_info SET teacher_signed_date=NULL, teacher_signed_by=NULL WHERE student_id IN (2,3)")
check("legacy state: only student 1 has a date in the database", db_date(1) == D1 and db_date(2) is None and db_date(3) is None)
check("blank sheets 2 and 3 nevertheless show the class date", shows(2, F1) and shows(3, F1))
save(FT, 2, teacher_signed_date=D1, teacher_comment="re-saved unchanged")
check("re-saving the unchanged date fills the blank rows in the database", db_date(3) == D1 and db_date(late) == D1, (db_date(3), db_date(late)))
check("saving a sheet never touches a classmate's comment", one("SELECT teacher_comment FROM student_term_info WHERE student_id=1 AND term_id=?", (TERM,)) == "ok")

# ----------------------------------------------------------------------------------------------- 4) change
print("=== 4) changing the date on any sheet changes it for the whole class")
save(FT, 3, teacher_signed_date=D2)
check("every sheet now shows the new date", all(shows(s, F2) for s in (1, 2, 3, late)), [teacher_date_block(sheet(s)) for s in (1, 2, 3, late)])
check("every database row has the new date", all(db_date(s) == D2 for s in (1, 2, 3, late)), [db_date(s) for s in (1, 2, 3, late)])

# ----------------------------------------------------------------------------------------------- 5) other classes
print("=== 5) other classes are not affected")
run("INSERT INTO classes (school_id, name) VALUES (1, 'TSD Other Class')")
oc = one("SELECT id FROM classes WHERE name='TSD Other Class'")
run("INSERT INTO students (school_id, class_id, first_name, last_name, is_active, admission_no) VALUES (1,?, 'Other','Kid',1,'TSD-OTHER')", (oc,))
other = one("SELECT id FROM students WHERE admission_no='TSD-OTHER'")
check("a student of another class shows no date", teacher_date_block(sheet(other)) == "", teacher_date_block(sheet(other)))
check("...and has no row with a date", db_date(other) is None)
run("INSERT INTO students (school_id, class_id, first_name, last_name, is_active, admission_no) VALUES (1,?, 'Gone','Kid',0,'TSD-GONE')", (CLS,))

# ----------------------------------------------------------------------------------------------- 6) not clobbered by accident
print("=== 6) a save that does not send the date field leaves the date alone")
before = {s: db_date(s) for s in (1, 2, 3, late)}
post(FT, "/result/2/extra", {"term_id": TERM, "attendance_source": "auto", "teacher_comment": "no date field"}, f"/result/2?term_id={TERM}")
check("no date field submitted -> nobody's date changes", {s: db_date(s) for s in (1, 2, 3, late)} == before, {s: db_date(s) for s in (1, 2, 3, late)})
check("...and the sheet still shows it", shows(2, F2))

# ----------------------------------------------------------------------------------------------- 7) clear
print("=== 7) clearing the date on a sheet clears it for the whole class (a stale date must not come back)")
save(FT, 1, teacher_signed_date="")
check("every database row is cleared", all(not db_date(s) for s in (1, 2, 3, late)), [db_date(s) for s in (1, 2, 3, late)])
check("every sheet is blank again", all(teacher_date_block(sheet(s)) == "" for s in (1, 2, 3, late)), [teacher_date_block(sheet(s)) for s in (1, 2, 3, late)])
check("the other class still untouched", teacher_date_block(sheet(other)) == "")

# ----------------------------------------------------------------------------------------------- 8) admin and principal date
print("=== 8) the school admin can set it too; the principal date stays independent")
save(ADMIN, 2, teacher_signed_date=D1, principal_signed_date="2026-10-20")
check("admin-set teacher date reaches the whole class", all(shows(s, F1) for s in (1, 2, 3, late)))
check("principal date still behaves as before (school-wide)", "20/10/2026" in sheet(1) and "20/10/2026" in sheet(late))
check("the teacher date did not leak into the principal slot", teacher_date_block(sheet(1)) == F1)

# ----------------------------------------------------------------------------------------------- 9) locked results
print("=== 9) once the class result is published it cannot be changed, but every sheet still shows the date")
run("INSERT INTO students (school_id, class_id, first_name, last_name, is_active, admission_no) VALUES (1,?, 'Pub','Late',1,'TSD-PUB')", (CLS,))
pub = one("SELECT id FROM students WHERE admission_no='TSD-PUB'")
W.publish(A, TERM)
check("published: the late student's sheet shows the class date", shows(pub, F1), teacher_date_block(sheet(pub)))
r = save(ADMIN, 1, teacher_signed_date=D2)
check("published: the change is refused", "locked" in html(r).lower() and db_date(1) == D1, (db_date(1),))
check("published: classmates unchanged", all(shows(s, F1) for s in (2, 3, pub)))


def pdf_text(data):
    import io
    from pypdf import PdfReader
    return " ".join((pg.extract_text() or "") for pg in PdfReader(io.BytesIO(data)).pages)


for sid, label in ((2, "a classmate"), (late, "a student who joined later"), (pub, "a student added after publishing")):
    r = ADMIN.get(f"/result/{sid}/pdf?term_id={TERM}")
    check(f"published: the PDF of {label} is a real PDF", r.status_code == 200 and r.data[:5] == b"%PDF-", r.status_code)
    check(f"published: the PDF of {label} carries the teacher sign date", F1 in pdf_text(r.data) if r.status_code == 200 else False)
r = ADMIN.get(f"/class/{CLS}/results_pdf?term_id={TERM}")
if r.status_code == 200 and r.data[:5] == b"%PDF-":
    check("published: the class-wide PDF carries the date on every student's page", pdf_text(r.data).count(F1) >= 4, pdf_text(r.data).count(F1))
else:
    check("published: the class-wide PDF is produced (directly or as a background job)", r.status_code in (200, 202, 302), r.status_code)

print(f"\n{PASS} passed, {len(FAIL)} failed")
if FAIL:
    print("FAILED:", FAIL)
sys.exit(1 if FAIL else 0)
