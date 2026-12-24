"""The academic calculations exactly as they were BEFORE query batching (one query per student and subject), copied
unchanged from that version of app.py. tests/perf_reliability_scenarios.py compares the current results against these."""
import app as A
from app import compute_total, rank_with_ties, terms_for_session, term_sort_key, current_school_id, grade_for


def build_broadsheet_data(conn, class_id, term_id):
    school_id = current_school_id()
    subjects = conn.execute(
        "SELECT s.* FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id "
        "WHERE cs.class_id=? ORDER BY s.name", (class_id,)
    ).fetchall()
    # Use the enrollment record for this term's session if one exists (so a
    # later promotion doesn't rewrite which class a student appears under
    # for a past term); fall back to their current class otherwise.
    term_row = conn.execute("SELECT session_id FROM terms WHERE id=?", (term_id,)).fetchone()
    session_id = term_row["session_id"] if term_row else None
    students = conn.execute(
        "SELECT s.* FROM students s "
        "LEFT JOIN enrollments e ON e.student_id = s.id AND e.session_id = ? "
        "WHERE COALESCE(e.class_id, s.class_id) = ? AND s.is_active=1 ORDER BY s.last_name",
        (session_id, class_id),
    ).fetchall()

    rows = []
    for st in students:
        subj_scores = {}
        total = 0
        count = 0
        for subj in subjects:
            score = conn.execute(
                "SELECT * FROM scores WHERE student_id=? AND subject_id=? AND term_id=?",
                (st["id"], subj["id"], term_id),
            ).fetchone()
            if score:
                t = compute_total(score["ca1"], score["ca2"], score["exam"], score["ca3"])
                grade, remark = grade_for(t, conn, school_id)
                subj_scores[subj["id"]] = {"total": t, "grade": grade, "ca1": score["ca1"], "ca2": score["ca2"], "ca3": score["ca3"], "exam": score["exam"]}
                total += t
                count += 1
            else:
                subj_scores[subj["id"]] = {"total": "-", "grade": "-", "ca1": "-", "ca2": "-", "ca3": "-", "exam": "-"}
        average = round(total / count, 2) if count else 0
        rows.append({
            "student": st, "scores": subj_scores, "total": total, "average": average
        })

    rows = rank_with_ties(rows, lambda r: r["total"])

    return subjects, rows


def only_activated_terms(conn, terms, keep_term_id=None):
    """V104: result sheets/broadsheets show a term only once the School Admin has activated it (or it is published / has
    recorded scores, which can only follow activation). A never-activated Second/Third Term is not displayed as an empty column."""
    used = {r[0] for r in conn.execute("SELECT DISTINCT term_id FROM scores")}
    out = []
    for t in terms:
        keys = t.keys()
        if (t["id"] == keep_term_id or ("activated_at" in keys and t["activated_at"]) or t["is_active"] or ("is_published" in keys and t["is_published"]) or t["id"] in used):
            out.append(t)
    return out


def build_cumulative_broadsheet_data(conn, class_id, session_id, upto_term_id=None):
    """Annual/Cumulative broadsheet: for each subject, averages the totals
    from every term UP TO AND INCLUDING upto_term_id (chronologically -- 1st/2nd/3rd
    Term order, via term_sort_key) that has a score recorded (a term with no score for
    that subject simply isn't counted — it doesn't drag the average down to 0, and a
    term AFTER upto_term_id is excluded entirely rather than shown as a blank/zero
    column, so a Second Term cumulative never leaks a preview of Third Term work),
    then ranks students by their overall cumulative average. upto_term_id=None keeps
    the old "every term in the session" behaviour, for callers that haven't resolved
    a specific term (e.g. resolve_term_in_session found none)."""
    school_id = current_school_id()
    subjects = conn.execute(
        "SELECT s.* FROM subjects s JOIN class_subjects cs ON cs.subject_id=s.id "
        "WHERE cs.class_id=? ORDER BY s.name", (class_id,)
    ).fetchall()
    terms = terms_for_session(conn, session_id)
    if upto_term_id:
        upto_term = next((t for t in terms if t["id"] == upto_term_id), None)
        if upto_term:
            cutoff = term_sort_key(upto_term)
            terms = [t for t in terms if term_sort_key(t) <= cutoff]
    terms = only_activated_terms(conn, terms, upto_term_id)
    students = conn.execute(
        "SELECT s.* FROM students s "
        "LEFT JOIN enrollments e ON e.student_id = s.id AND e.session_id = ? "
        "WHERE COALESCE(e.class_id, s.class_id) = ? AND s.is_active=1 ORDER BY s.last_name",
        (session_id, class_id),
    ).fetchall()

    # V97: the new Cumulative/Annual result sheet shows, per subject, a position for EACH term
    # (not just the overall cumulative one) -- exactly the same per-term/per-subject ranking the
    # regular single-term sheet already shows via compute_subject_positions, just run once per
    # term here so every term column on the cumulative table gets its own "Pos." figure.
    cohort_ids = [s["id"] for s in students]
    subject_ids = [s["id"] for s in subjects]
    term_subj_pos = {t["id"]: compute_subject_positions(conn, cohort_ids, subject_ids, t["id"]) for t in terms}

    rows = []
    for st in students:
        subj_cumulative = {}
        overall_total = 0
        overall_count = 0
        for subj in subjects:
            term_values = []
            term_positions = []
            term_components = []   # V103: every term's CA1/CA2/(CA3)/Exam/Total, so the broadsheet can show them all
            present_totals = []
            for term in terms:
                score = conn.execute(
                    "SELECT * FROM scores WHERE student_id=? AND subject_id=? AND term_id=?",
                    (st["id"], subj["id"], term["id"]),
                ).fetchone()
                if score:
                    t = compute_total(score["ca1"], score["ca2"], score["exam"], score["ca3"])
                    term_values.append(t)
                    present_totals.append(t)
                    term_components.append({"ca1": score["ca1"], "ca2": score["ca2"], "ca3": score["ca3"], "exam": score["exam"], "total": t})
                else:
                    term_values.append(None)
                    term_components.append(None)
                term_positions.append(term_subj_pos[term["id"]].get(subj["id"], {}).get(st["id"]))
            if present_totals:
                cum_avg = round(sum(present_totals) / len(present_totals), 2)
                grade, remark = grade_for(cum_avg, conn, school_id)
                overall_total += cum_avg
                overall_count += 1
                cum_total = sum(present_totals)
            else:
                cum_avg, grade, remark, cum_total = "-", "-", "-", None
            subj_cumulative[subj["id"]] = {
                "term_values": term_values, "term_positions": term_positions, "term_components": term_components,
                "average": cum_avg, "grade": grade, "remark": remark, "cum_total": cum_total,
            }
        overall_average = round(overall_total / overall_count, 2) if overall_count else 0
        rows.append({"student": st, "subjects": subj_cumulative, "average": overall_average})

    rows = rank_with_ties(rows, lambda r: r["average"])

    # Overall Cumulative "Pos." per subject -- this student's rank, among their classmates, on
    # that subject's cum_total (same competition-ranking convention as compute_subject_positions;
    # ranking by cum_total rather than the rounded cum_avg keeps ties resolved on the real figure).
    for subj in subjects:
        ranked = sorted(
            ((r["student"]["id"], r["subjects"][subj["id"]]["cum_total"]) for r in rows if r["subjects"][subj["id"]]["cum_total"] is not None),
            key=lambda x: -x[1],
        )
        pos, prev, rank = 0, None, 0
        positions = {}
        for i, (stu, tot) in enumerate(ranked, 1):
            if tot != prev:
                rank = i
                prev = tot
            positions[stu] = rank
        for r in rows:
            r["subjects"][subj["id"]]["position"] = positions.get(r["student"]["id"])

    return subjects, terms, rows


def compute_subject_positions(conn, student_ids, subject_ids, term_id):
    """{subject_id: {student_id: position}} using standard competition ranking (1,2,2,4): equal totals share a
    position. Only students with a recorded score in that subject are ranked. Calculated on every render, so the
    school can switch the display on later without recalculating anything."""
    out = {sj: {} for sj in subject_ids}
    if not student_ids or not subject_ids:
        return out
    ph_s, ph_j = ",".join("?" * len(student_ids)), ",".join("?" * len(subject_ids))
    rows = conn.execute(
        f"SELECT student_id, subject_id, ca1, ca2, ca3, exam FROM scores WHERE term_id=? AND student_id IN ({ph_s}) AND subject_id IN ({ph_j})",
        (term_id, *student_ids, *subject_ids)).fetchall()
    per = {}
    for r in rows:
        per.setdefault(r["subject_id"], []).append((r["student_id"], compute_total(r["ca1"], r["ca2"], r["exam"], r["ca3"])))
    for sj, lst in per.items():
        lst.sort(key=lambda x: -x[1])
        pos, prev, rank = 0, None, 0
        for i, (stu, tot) in enumerate(lst, 1):
            if tot != prev:
                rank = i
                prev = tot
            out[sj][stu] = rank
    return out
