"""V62: central Result Display Settings (+ live sample preview), dedicated broadsheet print, school custom information,
parent passports. Registered from app.py with register_v62_routes(app, helpers). School and tenant always come from
the signed-in session, never from the URL or a form."""
from passport_fit import fit_passport   # V107
import datetime
import hashlib
import re
import sqlite3

from flask import abort, flash, redirect, render_template, request, send_from_directory, session, url_for

import profile_core as pc
from file_storage import NS_LOGOS

COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
HEADER_LAYOUTS = [("logo-left", "Logo left of the text"), ("logo-center", "Logo above the text"), ("logo-right", "Logo right of the text"), ("no-logo", "No logo")]
TEXT_ALIGNS = [("auto", "Automatic (follows the style)"), ("left", "Left"), ("center", "Centre"), ("right", "Right")]
SIGNATURE_LAYOUTS = [("split", "Teacher left, Principal right"), ("stacked", "Stacked"), ("right", "Right-aligned")]

# Section grouping for the settings page. Every key here is stored in result_display_settings, nowhere else.
SECTIONS = [
    ("Identity & header", ["show_logo", "show_passport", "show_watermark"]),
    ("School information", ["show_address", "show_email", "show_phone", "show_motto", "show_custom_info"]),
    ("Student details", ["show_admission_no", "show_class", "show_gender", "show_dob", "show_session", "show_term", "show_next_term_resumes"]),
    ("Scores", ["show_score", "show_grade", "show_remarks", "show_overall_position", "show_subject_position", "show_domains", "show_additional_fields", "show_grading_key", "show_promotion"]),
    ("Attendance", ["show_attendance", "show_days_opened", "show_days_present", "show_days_absent", "show_days_late"]),
    ("Comments & signatures", ["show_all_comments", "show_teacher_comment", "show_principal_comment", "show_teacher_signature", "show_teacher_sign_date",
                               "show_teacher_name", "show_principal_signature", "show_principal_sign_date", "show_principal_name"]),
    ("Page & print", ["fit_to_page"]),
]


def register_v62_routes(app, h):
    get_db = h["get_db"]
    login_required = h["login_required"]
    log_audit = h["log_audit"]
    RESULT_BOOL_SETTINGS = h["RESULT_BOOL_SETTINGS"]
    RESULT_TEMPLATES = h["RESULT_TEMPLATES"]
    get_result_display = h["get_result_display"]
    result_sheet_settings = h["result_sheet_settings"]
    student_full_name = h["student_full_name"]
    actor_role_label = h["_actor_role_label"]
    PDF_FONT_CHOICES = h["PDF_FONT_CHOICES"]
    PARENT_PHOTOS_DIR = h["PARENT_PHOTOS_DIR"]
    STORAGE = h["STORAGE"]
    fs_http = h["fs_http"]
    PAGE_ORIENTATIONS = h["PAGE_ORIENTATIONS"]
    FONT_SCALE_CHOICES = h["FONT_SCALE_CHOICES"]
    PAPER_SIZE_CHOICES = h["PAPER_SIZE_CHOICES"]
    CUSTOM_MM_MIN, CUSTOM_MM_MAX = h["CUSTOM_MM_MIN"], h["CUSTOM_MM_MAX"]
    labels = {k: l for k, l, _d in RESULT_BOOL_SETTINGS}

    def sid():
        return session.get("school_id")

    def actor():
        return {"type": "staff", "id": session.get("user_id"), "name": session.get("name"), "role": actor_role_label(),
                "school_id": sid(), "tenant_id": session.get("tenant_id")}

    def ip():
        return (request.headers.get("X-Forwarded-For", request.remote_addr or "")[:64].split(",")[0]).strip()

    # ===================================================================== RESULT DISPLAY SETTINGS (the one place)
    def preview_logo_url():
        """The preview links to the logo instead of repeating it as base64 in the page and in every live-preview answer."""
        conn_ = get_db()
        try:
            row = conn_.execute("SELECT logo_filename FROM schools WHERE id=?", (sid(),)).fetchone()
        finally:
            conn_.close()
        if not row or not row["logo_filename"]:
            return None
        version = hashlib.sha1(row["logo_filename"].encode()).hexdigest()[:8]
        return url_for("result_display_logo", v=version)

    @app.route("/admin/result-display-settings/logo")
    @login_required("admin", "sub_admin")
    def result_display_logo():
        conn = get_db()
        try:
            row = conn.execute("SELECT logo_filename FROM schools WHERE id=?", (sid(),)).fetchone()     # own school only, from the session
        finally:
            conn.close()
        if not row or not row["logo_filename"]:
            abort(404)
        response = fs_http.serve(STORAGE, NS_LOGOS, row["logo_filename"])
        response.headers["Cache-Control"] = "private, max-age=300"
        return response

    def sample_result(conn, cfg_rs, cumulative_enabled=False):
        """Realistic fake data rendered through the SAME sheet component, so the preview always matches print/PDF.
        V99: when the school has Cumulative/Annual Results switched on, the preview now builds a fake
        `cumulative`/`cum_summary` payload (two sample terms) too, so toggling it on and saving actually
        shows what the cumulative/annual state looks like here -- previously this always hardcoded
        cumulative=None, so the preview could never reflect that state at all."""
        school = conn.execute("SELECT * FROM schools WHERE id=?", (sid(),)).fetchone()
        subjects = [("Mathematics", 14, 13, 58), ("English Language", 12, 14, 55), ("Basic Science", 15, 12, 52), ("Social Studies", 11, 12, 49), ("Civic Education", 13, 15, 60)]
        details, tot_all = [], 0
        for i, (n, a, b, e) in enumerate(subjects, 1):
            total = a + b + e
            tot_all += total
            grade, remark = h["grade_for"](total, conn, sid())
            details.append({"name": n, "ca1": a, "ca2": b, "ca3": 0, "exam": e, "total": total, "grade": grade, "remark": remark,
                            "position": i, "position_text": h["ordinal_text"](i)})
        today = datetime.date.today()
        info = {"days_school_opened": 60, "days_present": 56, "days_absent": 4, "days_late": 2, "teacher_comment": "A focused and well-behaved pupil. Keep it up.",
                "principal_comment": "An excellent result. Congratulations.", "teacher_signed_date": today.isoformat(), "principal_signed_date": today.isoformat(),
                "promotion_status": "Promoted to the next class", "attendance_from": "register"}
        from db import SAMPLE_AFFECTIVE_TRAITS, SAMPLE_PSYCHOMOTOR_TRAITS   # V100: the preview shows every sample item
        domain_groups = [{"label": "Affective Domain", "items": [(n, (5, 4, 4, 3, 3, 3, 4, 5)[i % 8]) for i, n in enumerate(SAMPLE_AFFECTIVE_TRAITS)]},
                         {"label": "Psychomotor Domain", "items": [(n, (2, 3, 3, 3, 4, 3, 4)[i % 7]) for i, n in enumerate(SAMPLE_PSYCHOMOTOR_TRAITS)]}]
        student = {"first_name": "Sample", "last_name": "Student", "other_names": "", "admission_no": "ADM/001", "status": "Active", "gender": "F", "date_of_birth": "2012-05-14"}
        term = {"name": "First Term", "session_name": "2025/2026"}
        rs = dict(cfg_rs)
        rs["passport"] = None
        rs["teacher_sig"] = None
        rs["principal_sig"] = None
        rs["grading_scale"] = conn.execute("SELECT grade,min_score,max_score,remark FROM grade_scale WHERE school_id=? ORDER BY min_score DESC", (sid(),)).fetchall()
        # The preview uses fake data throughout, so "Next Term Resumes" is a sample date too, shown only when the toggle is on.
        rs["next_term_resumes"] = today.strftime("%d/%m/%Y") if cfg_rs.get("show_next_term_resumes") else None
        average = round(tot_all / len(details), 1)
        overall_grade, overall_remark = h["grade_for"](average, conn, sid())
        gc = h["get_grading_config"](conn)
        try:
            max_each = sum((gc[k] or 0) for k in ("ca1_max", "ca2_max", "ca3_max", "exam_max")) or 100
        except (KeyError, IndexError, TypeError):
            max_each = 100
        cumulative = cum_summary = None
        if cumulative_enabled:
            # A second sample term, each subject a little different from term 1, so the cumulative
            # table genuinely shows two distinct columns rather than the same figures twice.
            term2_deltas = [(2, -1, 3), (0, 2, -2), (-1, 1, 4), (3, 0, 1), (1, -2, 2)]
            by_subject, term_totals_acc, cum_grand_total = {}, [{"ca1": 0, "ca2": 0, "exam": 0, "total": 0} for _ in range(2)], 0
            for i, ((n, a, b, e), (da, db, de)) in enumerate(zip(subjects, term2_deltas), 1):
                t1 = {"ca1": a, "ca2": b, "ca3": None, "exam": e, "total": a + b + e}
                a2, b2, e2 = a + da, b + db, e + de
                t2 = {"ca1": a2, "ca2": b2, "ca3": None, "exam": e2, "total": a2 + b2 + e2}
                cum_total = t1["total"] + t2["total"]
                cum_grand_total += cum_total
                cum_avg = round(cum_total / 2, 1)
                grade, remark = h["grade_for"](cum_avg, conn, sid())
                for idx, t in enumerate((t1, t2)):
                    term_totals_acc[idx]["ca1"] += t["ca1"]; term_totals_acc[idx]["ca2"] += t["ca2"]
                    term_totals_acc[idx]["exam"] += t["exam"]; term_totals_acc[idx]["total"] += t["total"]
                by_subject[n] = {"term_components": [t1, t2], "term_positions": [i, i], "cum_total": cum_total,
                                  "average": cum_avg, "position": i, "grade": grade, "remark": remark}
            n_subj = len(subjects)
            term_averages_acc = [{"ca1": round(tt["ca1"] / n_subj, 1), "ca2": round(tt["ca2"] / n_subj, 1),
                                   "exam": round(tt["exam"] / n_subj, 1), "total": round(tt["total"] / n_subj, 1)} for tt in term_totals_acc]
            cum_grand_average = round(cum_grand_total / n_subj, 1)
            cumulative = {"terms": ["First Term", "Second Term"], "show_ca3": False, "by_subject": by_subject,
                          "term_totals": term_totals_acc, "term_averages": term_averages_acc,
                          "cum_grand_total": cum_grand_total, "cum_grand_average": cum_grand_average}
            cum_average = round(sum(s["cum_total"] for s in by_subject.values()) / (n_subj * 2), 1)
            cg, cr = h["grade_for"](cum_average, conn, sid())
            cum_summary = {"subjects_written": n_subj, "total": cum_grand_total, "average": cum_average,
                           "grade": cg, "remark": cr, "max_each": max_each}
        return dict(rs=rs, term=term, student=student, class_row={"name": "JSS 1A"}, subjects=details, total=tot_all, average=average,
                    position=1, position_text="1st", class_size=30, subjects_written=len(details), show_ca3=False, info=info, domain_groups=domain_groups,
                    promotion_status=info["promotion_status"], overall_grade=overall_grade, overall_remark=overall_remark,
                    total_obtainable=len(details) * max_each, max_each=max_each, cumulative=cumulative, cum_summary=cum_summary,
                    teacher_name=None, principal_name=None, student_full_name=lambda s: f"{s['last_name']} {s['first_name']}")

    @app.route("/admin/result-display-settings", methods=["GET", "POST"])
    @login_required("admin", "sub_admin")
    def result_display_settings():
        conn = get_db()
        try:
            cfg = get_result_display(conn, sid())
            school = conn.execute("SELECT * FROM schools WHERE id=?", (sid(),)).fetchone()
            errors = {}
            terms = h["all_terms_for_school"](conn)
            if request.method == "POST":
                f = request.form
                # V97: there is only one result sheet design now (the "Result sheet style" picker
                # was removed from the page), so this is no longer a user choice to validate --
                # every school's `template` column just stays at the one key every row already
                # defaults to, kept only so old rows and fixtures never need a migration.
                tmpl = f.get("template") if f.get("template") in {t[0] for t in RESULT_TEMPLATES} else (cfg.get("template") or RESULT_TEMPLATES[0][0])   # V101: school admin picks one of the six designs
                prim, sec = (f.get("accent_color") or "").strip(), (f.get("secondary_color") or "").strip()
                if prim and not COLOR_RE.match(prim):
                    errors["accent_color"] = "Use a colour like #0b2a6f."
                if sec and not COLOR_RE.match(sec):
                    errors["secondary_color"] = "Use a colour like #29a9e0."
                title = pc.clean(f.get("title"))[:80]
                footer = pc.clean_multiline(f.get("footer_text"))[:300]
                wm = pc.clean(f.get("watermark_text"))[:40]
                if any(c in (title + footer + wm) for c in "<>"):
                    errors["title"] = "Angle brackets are not allowed."
                layout = f.get("header_layout", "logo-left")
                sig = f.get("signature_layout", "split")
                text_align = f.get("text_align", "auto")
                if text_align not in {x[0] for x in TEXT_ALIGNS}:
                    errors["text_align"] = "Choose a text alignment."
                if layout not in {x[0] for x in HEADER_LAYOUTS}:
                    errors["header_layout"] = "Choose a header arrangement."
                if sig not in {x[0] for x in SIGNATURE_LAYOUTS}:
                    errors["signature_layout"] = "Choose a signature placement."
                pdf_font = f.get("pdf_font", school["pdf_font"] or "Helvetica")
                if pdf_font not in PDF_FONT_CHOICES:
                    errors["pdf_font"] = "Choose one of the listed fonts."
                page_orientation = f.get("page_orientation", "portrait")
                if page_orientation not in {x[0] for x in PAGE_ORIENTATIONS}:
                    errors["page_orientation"] = "Choose a page orientation."
                font_scale = f.get("font_scale", "normal")
                if font_scale not in {x[0] for x in FONT_SCALE_CHOICES}:
                    errors["font_scale"] = "Choose a font size."
                paper_size = f.get("paper_size", "A4")
                if paper_size not in {x[0] for x in PAPER_SIZE_CHOICES}:
                    errors["paper_size"] = "Choose a paper size."
                custom_width_mm = custom_height_mm = None
                if paper_size == "Custom" and not errors.get("paper_size"):
                    raw_w, raw_h = (f.get("custom_width_mm") or "").strip(), (f.get("custom_height_mm") or "").strip()
                    try:
                        custom_width_mm, custom_height_mm = float(raw_w), float(raw_h)
                        if not (CUSTOM_MM_MIN <= custom_width_mm <= CUSTOM_MM_MAX and CUSTOM_MM_MIN <= custom_height_mm <= CUSTOM_MM_MAX):
                            raise ValueError
                        # Stored as the PORTRAIT dimensions (narrower side first), the same
                        # convention every built-in size already follows -- orientation swaps
                        # them at render time, so a school that types them the "wrong" way round
                        # still gets a correct page, not a silently sideways one.
                        if custom_width_mm > custom_height_mm:
                            custom_width_mm, custom_height_mm = custom_height_mm, custom_width_mm
                    except ValueError:
                        errors["paper_size"] = f"Enter a custom width and height between {CUSTOM_MM_MIN:g}mm and {CUSTOM_MM_MAX:g}mm."
                if not errors:
                    vals = {k: (1 if f.get(k) else 0) for k, _l, _d in RESULT_BOOL_SETTINGS}
                    vals.update(template=tmpl, title=title or None, footer_text=footer or None, watermark_text=wm or None,
                                accent_color=prim or None, secondary_color=sec or None, header_layout=layout, signature_layout=sig, text_align=text_align,
                                page_orientation=page_orientation, font_scale=font_scale,
                                paper_size=paper_size, custom_width_mm=custom_width_mm, custom_height_mm=custom_height_mm)
                    before = dict(cfg)
                    before["cumulative_enabled"] = school["cumulative_enabled"]
                    try:
                        conn.execute("BEGIN IMMEDIATE")
                        conn.execute("UPDATE result_display_settings SET " + ",".join(f"{k}=?" for k in vals) + ", updated_at=CURRENT_TIMESTAMP, updated_by=? WHERE school_id=?",
                                     [*vals.values(), session.get("name"), sid()])
                        conn.execute("UPDATE schools SET pdf_font=?, auto_teacher_comment=?, auto_principal_comment=?, cumulative_enabled=? WHERE id=?",
                                     (pdf_font, 1 if f.get("auto_teacher_comment") else 0, 1 if f.get("auto_principal_comment") else 0,
                                      1 if f.get("cumulative_enabled") else 0, sid()))
                        vals["cumulative_enabled"] = 1 if f.get("cumulative_enabled") else 0
                        ch = pc.diff(before, vals, list(vals))
                        if (school["pdf_font"] or "Helvetica") != pdf_font:
                            ch["pdf_font"] = [school["pdf_font"], pdf_font]
                        pc.audit(conn, actor(), "result_display_settings_changed", "school", sid(), ch, ip=ip())
                        conn.commit()
                        flash("Result Display Settings saved. They now apply to the preview, printed results and PDFs.", "success")
                        return redirect(url_for("result_display_settings"))
                    except Exception:
                        conn.rollback()
                        app.logger.exception("Result display settings save failed")
                        errors["_form"] = "The settings could not be saved. Please try again."
                cfg = {**cfg, **{k: (1 if f.get(k) else 0) for k, _l, _d in RESULT_BOOL_SETTINGS}, "template": tmpl, "title": title, "footer_text": footer,
                       "watermark_text": wm, "accent_color": prim, "secondary_color": sec, "header_layout": layout, "signature_layout": sig, "text_align": text_align,
                       "page_orientation": page_orientation, "font_scale": font_scale,
                       "paper_size": paper_size, "custom_width_mm": custom_width_mm if custom_width_mm is not None else cfg.get("custom_width_mm"),
                       "custom_height_mm": custom_height_mm if custom_height_mm is not None else cfg.get("custom_height_mm")}
                school = {**dict(school), "pdf_font": pdf_font, "auto_teacher_comment": 1 if f.get("auto_teacher_comment") else 0,
                          "auto_principal_comment": 1 if f.get("auto_principal_comment") else 0, "cumulative_enabled": 1 if f.get("cumulative_enabled") else 0}
            # live sample through the real sheet component
            preview_rs = result_sheet_settings(conn, sid(), logo_url=preview_logo_url())
            if request.method == "POST" and errors:
                preview = None
            else:
                preview = sample_result(conn, preview_rs, cumulative_enabled=bool(school["cumulative_enabled"]))
            return render_template("result_display_settings.html", cfg=cfg, school=school, sections=SECTIONS, labels=labels, templates=RESULT_TEMPLATES,
                                   header_layouts=HEADER_LAYOUTS, text_aligns=TEXT_ALIGNS, signature_layouts=SIGNATURE_LAYOUTS, pdf_fonts=PDF_FONT_CHOICES, errors=errors,
                                   page_orientations=PAGE_ORIENTATIONS, font_scales=FONT_SCALE_CHOICES,
                                   paper_sizes=PAPER_SIZE_CHOICES, custom_mm_min=CUSTOM_MM_MIN, custom_mm_max=CUSTOM_MM_MAX,
                                   preview=preview, terms=terms,
                                   paper_dims={name: list(h["paper_dims_mm"]({"paper_size": name, "custom_width_mm": cfg.get("custom_width_mm"), "custom_height_mm": cfg.get("custom_height_mm")})) for name, _l in PAPER_SIZE_CHOICES},
                                   resumption_dates={t["id"]: t["resumption_date"] for t in terms}), (422 if errors else 200)
        finally:
            conn.close()

    @app.route("/api/result-display-settings/preview", methods=["POST"])
    @login_required("admin", "sub_admin")
    def result_display_settings_preview():
        """V106: the React live preview posts the CURRENT (unsaved) form values here and gets the sample sheet back, rendered by the
        very same _result_sheet.html used for print and PDF. Nothing is saved. Values are validated like the real save; anything
        invalid falls back to the saved value (and is reported in `invalid`), so a half-typed colour never breaks the preview."""
        body = request.get_json(silent=True) or {}
        v = body.get("values") or {}
        conn = get_db()
        try:
            saved = get_result_display(conn, sid())
            school = conn.execute("SELECT * FROM schools WHERE id=?", (sid(),)).fetchone()
            over, invalid = {}, []
            for k, _l, _d in RESULT_BOOL_SETTINGS:
                if k in v:
                    over[k] = 1 if v.get(k) in (1, "1", True, "on", "true") else 0
            for k in ("accent_color", "secondary_color"):
                if k in v:
                    val = (v.get(k) or "").strip()
                    if not val or COLOR_RE.match(val):
                        over[k] = val or None
                    else:
                        invalid.append(k)
            enums = {"header_layout": HEADER_LAYOUTS, "signature_layout": SIGNATURE_LAYOUTS, "text_align": TEXT_ALIGNS,
                     "page_orientation": PAGE_ORIENTATIONS, "font_scale": FONT_SCALE_CHOICES, "paper_size": PAPER_SIZE_CHOICES,
                     "template": RESULT_TEMPLATES}
            for k, opts in enums.items():
                if k in v:
                    if v.get(k) in {o[0] for o in opts}:
                        over[k] = v[k]
                    else:
                        invalid.append(k)
            for k, mx in (("title", 80), ("watermark_text", 40), ("footer_text", 300)):
                if k in v:
                    txt = pc.clean(v.get(k))[:mx] if k != "footer_text" else pc.clean_multiline(v.get(k))[:mx]
                    if any(c in txt for c in "<>"):
                        invalid.append(k)
                    else:
                        over[k] = txt or None
            if over.get("paper_size") == "Custom":
                try:
                    w, hh = float(v.get("custom_width_mm")), float(v.get("custom_height_mm"))
                    if not (CUSTOM_MM_MIN <= w <= CUSTOM_MM_MAX and CUSTOM_MM_MIN <= hh <= CUSTOM_MM_MAX):
                        raise ValueError
                    over["custom_width_mm"], over["custom_height_mm"] = min(w, hh), max(w, hh)
                except (TypeError, ValueError):
                    invalid.append("paper_size"); over["paper_size"] = saved.get("paper_size") if hasattr(saved, "get") else saved["paper_size"]
            rs = result_sheet_settings(conn, sid(), cfg_override=over, logo_url=preview_logo_url())
            if v.get("pdf_font") in PDF_FONT_CHOICES:
                rs["pdf_font"] = v["pdf_font"]
            cum = v.get("cumulative_enabled") in (1, "1", True, "on", "true") if "cumulative_enabled" in v else bool(school["cumulative_enabled"])
            pv = sample_result(conn, rs, cumulative_enabled=cum)
            html = render_template("partials/result_preview_fragment.html", pv=pv)
            return {"ok": True, "html": html, "invalid": invalid,
                    "paper": {"w_mm": (max if rs["page_orientation"] == "landscape" else min)(rs["page_w_mm"], rs["page_h_mm"]),
                      "h_mm": (min if rs["page_orientation"] == "landscape" else max)(rs["page_w_mm"], rs["page_h_mm"]),
                      "orientation": rs["page_orientation"], "size": rs["paper_size"]}}
        finally:
            conn.close()

    # Old URLs keep working but lead to the single settings page (no duplicate controls anywhere else).
    @app.route("/admin/result-settings")
    @login_required("admin", "sub_admin")
    def legacy_result_settings():
        return redirect(url_for("result_display_settings"))

    @app.route("/admin/result-design-preview")
    @login_required("admin", "sub_admin")
    def result_design_preview_v62():
        return redirect(url_for("result_display_settings") + "#preview")

    # ===================================================================== BROADSHEET PRINT
    @app.route("/broadsheet/<int:class_id>/print")
    @login_required()
    def broadsheet_print(class_id):
        conn = get_db()
        try:
            denied = h["require_class_result_access"](conn, class_id)
            if denied:
                return denied
            term = h["resolve_term"](conn, request.args.get("term_id", type=int))
            if not term:
                flash("No term set yet.", "error")
                return redirect(url_for("dashboard"))
            subjects, rows = h["build_broadsheet_data"](conn, class_id, term["id"])
            class_row = conn.execute("SELECT * FROM classes WHERE id=? AND school_id=?", (class_id, sid())).fetchone()
            if not class_row:
                abort(404)
            rs = result_sheet_settings(conn, sid())
            return render_template("broadsheet_print.html", subjects=subjects, rows=rows, class_row=class_row, term=term, rs=rs,
                                   student_full_name=student_full_name, autoprint=request.args.get("auto") == "1",
                                   pdf_url=url_for("broadsheet_pdf", class_id=class_id, term_id=term["id"]),
                                   back_url=url_for("broadsheet", class_id=class_id, term_id=term["id"]))
        finally:
            conn.close()

    # ===================================================================== SCHOOL CUSTOM INFORMATION
    @app.route("/admin/school-info", methods=["GET", "POST"])
    @login_required("admin", "sub_admin")
    def admin_school_info():
        conn = get_db()
        try:
            if request.method == "POST":
                act = request.form.get("action")
                label = pc.clean(request.form.get("label"))
                value = pc.clean_multiline(request.form.get("value"))[:500]
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    if act == "add":
                        if not 2 <= len(label) <= 60 or any(c in label + value for c in "<>"):
                            raise ValueError("Give the field a name of 2-60 characters (no < or >).")
                        order = conn.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM school_custom_info WHERE school_id=?", (sid(),)).fetchone()[0]
                        conn.execute("INSERT INTO school_custom_info(school_id,tenant_id,label,value,sort_order,created_by,show_on_result) VALUES(?,?,?,?,?,?,?)",
                                     (sid(), session.get("tenant_id"), label, value, order, session.get("name"), 1 if request.form.get("show_on_result") else 0))
                        pc.audit(conn, actor(), "school_info_added", "school_custom_info", label, {"label": label, "value": value}, ip=ip())
                        msg = "Field added."
                    elif act in ("update", "delete"):
                        row = conn.execute("SELECT * FROM school_custom_info WHERE id=? AND school_id=?", (request.form.get("info_id", type=int), sid())).fetchone()
                        if not row:
                            raise ValueError("That field was not found.")
                        if act == "delete":
                            conn.execute("DELETE FROM school_custom_info WHERE id=?", (row["id"],))
                            pc.audit(conn, actor(), "school_info_removed", "school_custom_info", row["label"], {"label": row["label"], "value": row["value"]}, ip=ip())
                            msg = "Field removed."
                        else:
                            if not 2 <= len(label) <= 60 or any(c in label + value for c in "<>"):
                                raise ValueError("Give the field a name of 2-60 characters (no < or >).")
                            conn.execute("UPDATE school_custom_info SET label=?, value=?, show_on_result=?, updated_at=CURRENT_TIMESTAMP WHERE id=?", (label, value, 1 if request.form.get("show_on_result") else 0, row["id"]))
                            pc.audit(conn, actor(), "school_info_updated", "school_custom_info", row["id"], pc.diff(row, {"label": label, "value": value}, ["label", "value"]), ip=ip())
                            msg = "Field updated."
                    else:
                        raise ValueError("Unknown action.")
                    conn.commit()
                    flash(msg, "success")
                except ValueError as exc:
                    conn.rollback()
                    flash(str(exc), "error")
                except sqlite3.IntegrityError:
                    conn.rollback()
                    flash("A field with that name already exists.", "error")
                return redirect(url_for("admin_school_info"))
            rows = conn.execute("SELECT * FROM school_custom_info WHERE school_id=? ORDER BY sort_order, id", (sid(),)).fetchall()
        finally:
            conn.close()
        return render_template("admin_school_info.html", rows=rows)

    # ===================================================================== PASSPORT VISIBILITY (parents)
    @app.route("/admin/parents/<int:parent_id>")
    @login_required("admin", "sub_admin")
    def admin_parent_detail(parent_id):
        conn = get_db()
        try:
            p = conn.execute("SELECT * FROM parent_accounts WHERE id=? AND school_id=?", (parent_id, sid())).fetchone()
            if not p:
                abort(404)
            kids = conn.execute(
                "SELECT st.id, st.first_name, st.last_name, st.other_names, st.admission_no, c.name AS class_name FROM parent_students ps "
                "JOIN students st ON st.id=ps.student_id JOIN classes c ON c.id=st.class_id WHERE ps.parent_id=? AND ps.school_id=? AND ps.status='verified' AND c.school_id=?",
                (parent_id, sid(), sid())).fetchall()
        finally:
            conn.close()
        return render_template("admin_parent_detail.html", p=p, kids=kids, student_full_name=student_full_name)

    @app.route("/admin/parents/<int:parent_id>/photo")
    @login_required("admin", "sub_admin")
    def admin_parent_photo(parent_id):
        conn = get_db()
        try:
            p = conn.execute("SELECT photo_filename FROM parent_accounts WHERE id=? AND school_id=?", (parent_id, sid())).fetchone()
        finally:
            conn.close()
        if not p or not p["photo_filename"]:
            return "", 404
        return fs_http.serve(STORAGE, "parent_photos", p["photo_filename"])

    @app.route("/parent/profile", methods=["GET", "POST"])
    @h["parent_login_required"]
    def parent_self_profile():
        import os
        import uuid
        conn = get_db()
        try:
            p = conn.execute("SELECT * FROM parent_accounts WHERE id=? AND school_id=?", (session["parent_id"], sid())).fetchone()
            if not p:
                session.clear()
                return redirect(url_for("login"))
            error = None
            if request.method == "POST":
                blob, ext, error = pc.read_image_upload(request.files.get("photo"), pc.PASSPORT_MAX, "Passport photograph")
                if not error and blob is None and not request.form.get("remove_photo"):
                    error = "Choose a photograph to upload."
                if not error:
                    old = p["photo_filename"]
                    new_name = None
                    if blob is not None:
                        new_name = f"parent_{p['id']}_{uuid.uuid4().hex[:8]}.jpg"
                        try:
                            STORAGE.put("parent_photos", new_name, fit_passport(blob), "image/jpeg")      # V107: same 4:5 passport frame as students and staff
                        except Exception:
                            return render_template("parent_profile_self.html", p=p, error="The photograph could not be saved right now. Please try again."), 503
                    conn.execute("UPDATE parent_accounts SET photo_filename=? WHERE id=? AND school_id=?", (new_name, p["id"], sid()))
                    conn.commit()
                    if old:
                        try:
                            STORAGE.delete("parent_photos", old)
                        except Exception:
                            pass
                    flash("Profile saved successfully.", "success")
                    return redirect(url_for("parent_self_profile"))
            return render_template("parent_profile_self.html", p=p, error=error), (422 if error else 200)
        finally:
            conn.close()

    @app.route("/parent/profile/photo")
    @h["parent_login_required"]
    def parent_self_photo():
        conn = get_db()
        try:
            p = conn.execute("SELECT photo_filename FROM parent_accounts WHERE id=? AND school_id=?", (session["parent_id"], sid())).fetchone()
        finally:
            conn.close()
        if not p or not p["photo_filename"]:
            return "", 404
        return fs_http.serve(STORAGE, "parent_photos", p["photo_filename"])
