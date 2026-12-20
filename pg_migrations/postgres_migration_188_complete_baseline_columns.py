"""PostgreSQL-native migration 188: complete the baseline tables.

``postgres_schema_base.sql`` is generated from ``schema.sql`` only. The SQLite application later added
columns through in-code migrations, so the PostgreSQL baseline lacked 226 columns that the effective
SQLite schema (``postgres_effective_schema_snapshot.json``) contains (tenant_id, client_uuid, updated_at,
is_deleted, profile/branding settings, ...). This migration adds them additively with the source types
(REAL -> DOUBLE PRECISION) and literal defaults, and makes ``skill_traits.category`` NOT NULL DEFAULT
'affective' exactly as in the source (its existing CHECK constraint is kept).

Nothing is dropped or loosened. Existing columns are accepted only if their type already matches.
Registered only with the standalone PostgreSQL migration runner.
"""
from __future__ import annotations

from pg_migrations.postgres_migration_ops import add_column_if_missing
from pg_migrations.postgres_migrations import PostgresMigration

MIGRATION_VERSION = 188
MIGRATION_NAME = "complete_baseline_columns"

# (table, column, PostgreSQL type, NOT NULL, literal default or None), in SQLite column order.
BASELINE_COLUMNS = (
    ('activation_codes', 'max_usage', 'INTEGER', False, '1'),
    ('activation_codes', 'usage_count', 'INTEGER', False, '0'),
    ('activation_codes', 'status', 'TEXT', False, "'active'"),
    ('activation_codes', 'revoked_at', 'TEXT', False, None),
    ('activation_codes', 'revoked_by', 'INTEGER', False, None),
    ('attendance_records', 'client_uuid', 'TEXT', False, None),
    ('attendance_records', 'updated_at', 'TEXT', False, None),
    ('attendance_records', 'is_deleted', 'INTEGER', False, '0'),
    ('attendance_records', 'source', 'TEXT', True, "'online'"),
    ('attendance_records', 'synced_at', 'TEXT', False, None),
    ('attendance_records', 'detail_status', 'TEXT', False, None),
    ('attendance_records', 'server_recorded_at', 'TEXT', False, None),
    ('attendance_records', 'corrected_at', 'TEXT', False, None),
    ('attendance_records', 'corrected_by', 'INTEGER', False, None),
    ('attendance_records', 'correction_reason', 'TEXT', False, None),
    ('attendance_records', 'attendance_session', 'TEXT', False, "'daily'"),
    ('audit_log', 'request_id', 'TEXT', False, None),
    ('audit_log', 'actor_user_id', 'INTEGER', False, None),
    ('audit_log', 'tenant_id', 'TEXT', False, None),
    ('audit_log', 'event_category', 'TEXT', False, None),
    ('audit_log', 'class_id', 'INTEGER', False, None),
    ('class_subjects', 'client_uuid', 'TEXT', False, None),
    ('class_subjects', 'updated_at', 'TEXT', False, None),
    ('class_subjects', 'is_deleted', 'INTEGER', False, '0'),
    ('classes', 'client_uuid', 'TEXT', False, None),
    ('classes', 'updated_at', 'TEXT', False, None),
    ('classes', 'is_deleted', 'INTEGER', False, '0'),
    ('classes', 'level', 'TEXT', False, None),
    ('classes', 'arm', 'TEXT', False, None),
    ('classes', 'tenant_id', 'TEXT', False, None),
    ('enrollments', 'client_uuid', 'TEXT', False, None),
    ('enrollments', 'updated_at', 'TEXT', False, None),
    ('enrollments', 'is_deleted', 'INTEGER', False, '0'),
    ('enrollments', 'tenant_id', 'TEXT', False, None),
    ('grade_scale', 'client_uuid', 'TEXT', False, None),
    ('grade_scale', 'updated_at', 'TEXT', False, None),
    ('grade_scale', 'is_deleted', 'INTEGER', False, '0'),
    ('grade_scale', 'tenant_id', 'TEXT', False, None),
    ('grading_config', 'ca3_max', 'DOUBLE PRECISION', False, '0'),
    ('grading_config', 'client_uuid', 'TEXT', False, None),
    ('grading_config', 'updated_at', 'TEXT', False, None),
    ('grading_config', 'is_deleted', 'INTEGER', False, '0'),
    ('grading_config', 'tenant_id', 'TEXT', False, None),
    ('materials', 'client_uuid', 'TEXT', False, None),
    ('materials', 'updated_at', 'TEXT', False, None),
    ('materials', 'is_deleted', 'INTEGER', False, '0'),
    ('materials', 'tenant_id', 'TEXT', False, None),
    ('notifications', 'tenant_id', 'TEXT', False, None),
    ('notifications', 'target_user_id', 'INTEGER', False, None),
    ('result_publication', 'sheet_snapshot', 'TEXT', False, None),
    ('schools', 'theme_preset', 'TEXT', True, "'default'"),
    ('schools', 'dashboard_primary_color', 'TEXT', True, "'#1f6feb'"),
    ('schools', 'dashboard_secondary_color', 'TEXT', True, "'#0b3b75'"),
    ('schools', 'dashboard_accent_color', 'TEXT', True, "'#7c4dff'"),
    ('schools', 'dashboard_sidebar_style', 'TEXT', True, "'dark'"),
    ('schools', 'dashboard_header_style', 'TEXT', True, "'solid'"),
    ('schools', 'school_tagline', 'TEXT', False, None),
    ('schools', 'name_align', 'TEXT', True, "'center'"),
    ('schools', 'timezone', 'TEXT', True, "'Africa/Lagos'"),
    ('schools', 'date_format', 'TEXT', True, "'dmy'"),
    ('schools', 'result_accent_color', 'TEXT', True, "'#0b2a6f'"),
    ('schools', 'result_header_layout', 'TEXT', True, "'logo-left'"),
    ('schools', 'tenant_id', 'TEXT', False, None),
    ('schools', 'school_code', 'TEXT', False, None),
    ('schools', 'onboarding_started_at', 'TEXT', False, None),
    ('schools', 'readiness_status', 'TEXT', True, "'pending'"),
    ('schools', 'ready_at', 'TEXT', False, None),
    ('schools', 'ready_by', 'INTEGER', False, None),
    ('schools', 'readiness_version', 'INTEGER', True, '1'),
    ('schools', 'subscription_plan', 'TEXT', True, "'legacy'"),
    ('schools', 'subscription_status', 'TEXT', True, "'legacy'"),
    ('schools', 'trial_started_at', 'TEXT', False, None),
    ('schools', 'trial_ends_at', 'TEXT', False, None),
    ('schools', 'subscription_started_at', 'TEXT', False, None),
    ('schools', 'subscription_ends_at', 'TEXT', False, None),
    ('schools', 'grace_ends_at', 'TEXT', False, None),
    ('schools', 'subscription_reference', 'TEXT', False, None),
    ('schools', 'billing_email_notifications', 'INTEGER', False, '1'),
    ('schools', 'school_id_public', 'TEXT', False, None),
    ('schools', 'registered_phone', 'TEXT', False, None),
    ('schools', 'show_form_teacher_name', 'INTEGER', False, '1'),
    ('schools', 'show_form_teacher_signature', 'INTEGER', False, '1'),
    ('schools', 'show_principal_name', 'INTEGER', False, '1'),
    ('schools', 'show_principal_signature', 'INTEGER', False, '1'),
    ('schools', 'show_overall_position', 'INTEGER', True, '1'),
    ('schools', 'show_subject_position', 'INTEGER', True, '0'),
    ('schools', 'result_template', 'TEXT', True, "'classic'"),
    ('schools', 'result_title', 'TEXT', False, None),
    ('schools', 'result_footer_text', 'TEXT', False, None),
    ('schools', 'result_watermark_text', 'TEXT', False, None),
    ('schools', 'result_show_watermark', 'INTEGER', True, '0'),
    ('schools', 'result_show_passport', 'INTEGER', True, '1'),
    ('schools', 'result_show_contact', 'INTEGER', True, '1'),
    ('schools', 'result_secondary_color', 'TEXT', False, None),
    ('schools', 'result_signature_layout', 'TEXT', True, "'split'"),
    ('schools', 'school_address', 'TEXT', False, None),
    ('schools', 'result_show_grading_key', 'INTEGER', True, '1'),
    ('schools', 'result_show_promotion', 'INTEGER', True, '1'),
    ('schools', 'bg_mode', 'TEXT', True, "'default'"),
    ('schools', 'bg_preset', 'TEXT', True, "'sky'"),
    ('schools', 'bg_color1', 'TEXT', True, "'#e6f0ff'"),
    ('schools', 'bg_color2', 'TEXT', True, "'#ffffff'"),
    ('schools', 'bg_angle', 'INTEGER', True, '160'),
    ('schools', 'bg_apply_auth', 'INTEGER', True, '0'),
    ('score_audit', 'action', 'TEXT', False, None),
    ('score_audit', 'class_arm', 'TEXT', False, None),
    ('score_audit', 'roles_held', 'TEXT', False, None),
    ('score_audit', 'server_timestamp', 'TEXT', False, None),
    ('score_history', 'old_ca3', 'DOUBLE PRECISION', False, None),
    ('score_history', 'new_ca3', 'DOUBLE PRECISION', False, None),
    ('score_history', 'source', 'TEXT', False, "'online'"),
    ('score_history', 'device_id', 'TEXT', False, None),
    ('score_history', 'change_id', 'TEXT', False, None),
    ('score_history', 'tenant_id', 'TEXT', False, None),
    ('scores', 'client_uuid', 'TEXT', False, None),
    ('scores', 'updated_at', 'TEXT', False, None),
    ('scores', 'is_deleted', 'INTEGER', False, '0'),
    ('scores', 'ca3', 'DOUBLE PRECISION', False, '0'),
    ('scores', 'tenant_id', 'TEXT', False, None),
    ('sessions', 'client_uuid', 'TEXT', False, None),
    ('sessions', 'updated_at', 'TEXT', False, None),
    ('sessions', 'is_deleted', 'INTEGER', False, '0'),
    ('sessions', 'tenant_id', 'TEXT', False, None),
    ('sessions', 'start_date', 'TEXT', False, None),
    ('sessions', 'end_date', 'TEXT', False, None),
    ('sessions', 'is_auto_created', 'INTEGER', True, '0'),
    ('sessions', 'created_from_session_id', 'INTEGER', False, None),
    ('skill_traits', 'client_uuid', 'TEXT', False, None),
    ('skill_traits', 'updated_at', 'TEXT', False, None),
    ('skill_traits', 'is_deleted', 'INTEGER', False, '0'),
    ('skill_traits', 'tenant_id', 'TEXT', False, None),
    ('skill_traits', 'is_active', 'INTEGER', True, '1'),
    ('skill_traits', 'sort_order', 'INTEGER', True, '0'),
    ('staff_attendance', 'client_uuid', 'TEXT', False, None),
    ('staff_attendance', 'updated_at', 'TEXT', False, None),
    ('staff_attendance', 'is_deleted', 'INTEGER', False, '0'),
    ('staff_attendance', 'source', 'TEXT', True, "'online'"),
    ('staff_attendance', 'synced_at', 'TEXT', False, None),
    ('staff_attendance', 'tenant_id', 'TEXT', False, None),
    ('staff_attendance', 'check_in_at', 'TEXT', False, None),
    ('staff_attendance', 'check_out_at', 'TEXT', False, None),
    ('staff_attendance', 'server_recorded_at', 'TEXT', False, None),
    ('staff_attendance', 'corrected_at', 'TEXT', False, None),
    ('staff_attendance', 'corrected_by', 'INTEGER', False, None),
    ('staff_attendance', 'correction_reason', 'TEXT', False, None),
    ('staff_attendance', 'attendance_session', 'TEXT', False, "'daily'"),
    ('student_skill_ratings', 'client_uuid', 'TEXT', False, None),
    ('student_skill_ratings', 'updated_at', 'TEXT', False, None),
    ('student_skill_ratings', 'is_deleted', 'INTEGER', False, '0'),
    ('student_term_info', 'client_uuid', 'TEXT', False, None),
    ('student_term_info', 'updated_at', 'TEXT', False, None),
    ('student_term_info', 'is_deleted', 'INTEGER', False, '0'),
    ('student_term_info', 'teacher_signed_by', 'INTEGER', False, None),
    ('student_term_info', 'principal_signed_by', 'INTEGER', False, None),
    ('student_term_info', 'promotion_status', 'TEXT', False, None),
    ('student_term_info', 'result_date', 'TEXT', False, None),
    ('student_term_info', 'attendance_source', 'TEXT', True, "'auto'"),
    ('student_term_info', 'next_term_resumes', 'TEXT', False, None),
    ('students', 'client_uuid', 'TEXT', False, None),
    ('students', 'updated_at', 'TEXT', False, None),
    ('students', 'is_deleted', 'INTEGER', False, '0'),
    ('students', 'status', 'TEXT', True, "'Active'"),
    ('students', 'phone', 'TEXT', False, None),
    ('students', 'tenant_id', 'TEXT', False, None),
    ('students', 'register_no', 'TEXT', False, None),
    ('students', 'account_status', 'TEXT', False, "'active'"),
    ('students', 'signup_status', 'TEXT', False, "'not_started'"),
    ('students', 'user_id', 'INTEGER', False, None),
    ('students', 'school_id', 'INTEGER', False, None),
    ('students', 'email', 'TEXT', False, None),
    ('students', 'state', 'TEXT', False, None),
    ('students', 'lga', 'TEXT', False, None),
    ('students', 'tribe', 'TEXT', False, None),
    ('students', 'date_of_admission', 'TEXT', False, None),
    ('students', 'address', 'TEXT', False, None),
    ('students', 'profile_updated_at', 'TEXT', False, None),
    ('students', 'first_login_completed_at', 'TEXT', False, None),
    ('students', 'failed_logins', 'INTEGER', False, '0'),
    ('students', 'locked_until', 'TEXT', False, None),
    ('students', 'username_changed_at', 'TEXT', False, None),
    ('students', 'last_login_at', 'TEXT', False, None),
    ('students', 'status_changed_at', 'TEXT', False, None),
    ('subjects', 'client_uuid', 'TEXT', False, None),
    ('subjects', 'updated_at', 'TEXT', False, None),
    ('subjects', 'is_deleted', 'INTEGER', False, '0'),
    ('subjects', 'tenant_id', 'TEXT', False, None),
    ('terms', 'client_uuid', 'TEXT', False, None),
    ('terms', 'updated_at', 'TEXT', False, None),
    ('terms', 'is_deleted', 'INTEGER', False, '0'),
    ('terms', 'start_date', 'TEXT', False, None),
    ('terms', 'end_date', 'TEXT', False, None),
    ('terms', 'is_auto_created', 'INTEGER', True, '0'),
    ('terms', 'created_from_term_id', 'INTEGER', False, None),
    ('terms', 'result_date', 'TEXT', False, None),
    ('terms', 'resumption_date', 'TEXT', False, None),
    ('terms', 'activated_at', 'TEXT', False, None),
    ('terms', 'next_term_resumes_date', 'TEXT', False, None),
    ('users', 'client_uuid', 'TEXT', False, None),
    ('users', 'updated_at', 'TEXT', False, None),
    ('users', 'is_deleted', 'INTEGER', False, '0'),
    ('users', 'is_active', 'INTEGER', True, '1'),
    ('users', 'signature_filename', 'TEXT', False, None),
    ('users', 'use_digital_signature', 'INTEGER', True, '0'),
    ('users', 'photo_filename', 'TEXT', False, None),
    ('users', 'tenant_id', 'TEXT', False, None),
    ('users', 'first_login_required', 'INTEGER', False, '0'),
    ('users', 'first_login_completed_at', 'TEXT', False, None),
    ('users', 'address', 'TEXT', False, None),
    ('users', 'date_of_birth', 'TEXT', False, None),
    ('users', 'gender', 'TEXT', False, None),
    ('users', 'qualifications', 'TEXT', False, None),
    ('users', 'phone2', 'TEXT', False, None),
    ('users', 'account_status', 'TEXT', False, "'active'"),
    ('users', 'signup_status', 'TEXT', False, "'approved'"),
    ('users', 'activation_status', 'TEXT', False, "'active'"),
    ('users', 'rbac_role', 'TEXT', False, None),
    ('users', 'first_name', 'TEXT', False, None),
    ('users', 'surname', 'TEXT', False, None),
    ('users', 'other_names', 'TEXT', False, None),
    ('users', 'state', 'TEXT', False, None),
    ('users', 'lga', 'TEXT', False, None),
    ('users', 'staff_id', 'TEXT', False, None),
    ('users', 'subjects_taught', 'TEXT', False, None),
    ('users', 'profile_updated_at', 'TEXT', False, None),
    ('users', 'signup_name', 'TEXT', False, None),
    ('users', 'title', 'TEXT', False, None),
)

_SKILL_TRAITS_STATEMENTS = (
    "UPDATE skill_traits SET category = 'affective' WHERE category IS NULL",
    "ALTER TABLE skill_traits ALTER COLUMN category SET DEFAULT 'affective'",
    "ALTER TABLE skill_traits ALTER COLUMN category SET NOT NULL",
)

MIGRATION_STATEMENTS = tuple(
    "ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} {}{}{}".format(
        t, c, ty, f" DEFAULT {d}" if d is not None else "", " NOT NULL" if nn else "")
    for t, c, ty, nn, d in BASELINE_COLUMNS
) + _SKILL_TRAITS_STATEMENTS
MIGRATION_SOURCE = ";\n\n".join(MIGRATION_STATEMENTS) + ";"

_PG_TYPE = {"INTEGER": "integer", "TEXT": "text", "DOUBLE PRECISION": "double precision"}


def apply_baseline_columns(conn) -> None:
    """Add every missing column, then verify type, nullability and default of each one."""
    for table, column, pg_type, not_null, default in BASELINE_COLUMNS:
        add_column_if_missing(conn, table, column, pg_type, nullable=not not_null, default_sql=default)
    for statement in _SKILL_TRAITS_STATEMENTS:
        conn.execute(statement)

    tables = sorted({row[0] for row in BASELINE_COLUMNS} | {"skill_traits"})
    actual: dict[tuple[str, str], dict] = {}
    for table in tables:
        for row in conn.execute(
            "SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns "
            "WHERE table_schema = current_schema() AND table_name = ?", (table,)
        ).fetchall():
            actual[(table, str(row["column_name"]))] = row
    problems = []
    for table, column, pg_type, not_null, default in BASELINE_COLUMNS:
        row = actual.get((table, column))
        if row is None:
            problems.append(f"{table}.{column} missing")
            continue
        if str(row["data_type"]).lower() != _PG_TYPE[pg_type]:
            problems.append(f"{table}.{column} type {row['data_type']}")
        if not_null and str(row["is_nullable"]).upper() != "NO":
            problems.append(f"{table}.{column} should be NOT NULL")
        if default is not None and row["column_default"] is None:
            problems.append(f"{table}.{column} default missing")
    cat = actual.get(("skill_traits", "category"))
    if cat is None or str(cat["is_nullable"]).upper() != "NO" or cat["column_default"] is None:
        problems.append("skill_traits.category must be NOT NULL with a default")
    if problems:
        raise RuntimeError("baseline column completion is incompatible: " + "; ".join(problems[:20]))


def migration():
    return PostgresMigration(version=MIGRATION_VERSION, name=MIGRATION_NAME,
                             apply=apply_baseline_columns, source=MIGRATION_SOURCE)
