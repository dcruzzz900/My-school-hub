"""PostgreSQL-native migration 189: complete the baseline indexes.

Ports the 30 indexes (including unique and partial indexes) that the effective SQLite schema has on
baseline tables but ``postgres_schema_base.sql`` lacks. Statements are the SQLite definitions verbatim, only
made idempotent (IF NOT EXISTS); the predicates are valid PostgreSQL. Runs after migration 188 because several
indexes cover columns that migration adds (client_uuid, tenant_id, ...).

Unique indexes can fail on already-duplicated data, which is the intended protection: they hold in the SQLite
source, so a database imported from it satisfies them.
"""
from __future__ import annotations

from pg_migrations.postgres_migrations import PostgresMigration

MIGRATION_VERSION = 189
MIGRATION_NAME = "complete_baseline_indexes"

MIGRATION_STATEMENTS = (
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_attendance_records_client_uuid ON attendance_records(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE INDEX IF NOT EXISTS idx_audit_log_school_class ON audit_log(school_id, class_id, id)',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_class_subjects_client_uuid ON class_subjects(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_classes_client_uuid ON classes(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_enrollments_client_uuid ON enrollments(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_grade_scale_client_uuid ON grade_scale(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_grading_config_client_uuid ON grading_config(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_materials_client_uuid ON materials(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE INDEX IF NOT EXISTS idx_schools_subscription_ends ON schools(subscription_ends_at)',
    'CREATE INDEX IF NOT EXISTS idx_schools_trial_ends ON schools(trial_ends_at)',
    'CREATE INDEX IF NOT EXISTS idx_schools_subscription_status ON schools(subscription_status)',
    'CREATE INDEX IF NOT EXISTS idx_schools_readiness ON schools(readiness_status)',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_schools_school_code ON schools(school_code)',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_schools_tenant_id ON schools(tenant_id)',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_scores_client_uuid ON scores(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_sessions_client_uuid ON sessions(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE INDEX IF NOT EXISTS idx_staff_attendance_staff_date ON staff_attendance(school_id,user_id,date)',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_staff_attendance_client_uuid ON staff_attendance(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_student_skill_ratings_client_uuid ON student_skill_ratings(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_student_term_info_client_uuid ON student_term_info(client_uuid) WHERE client_uuid IS NOT NULL',
    "CREATE UNIQUE INDEX IF NOT EXISTS ux_students_school_email ON students(school_id, LOWER(email)) WHERE email IS NOT NULL AND email<>'' AND school_id IS NOT NULL",
    'CREATE INDEX IF NOT EXISTS idx_students_tenant_school ON students(school_id,tenant_id)',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_students_one_account ON students(user_id) WHERE user_id IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_students_client_uuid ON students(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_subjects_client_uuid ON subjects(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_terms_client_uuid ON terms(client_uuid) WHERE client_uuid IS NOT NULL',
    'CREATE INDEX IF NOT EXISTS idx_users_tenant_id ON users(tenant_id)',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone ON users(phone) WHERE phone IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email ON users(email) WHERE email IS NOT NULL',
    'CREATE UNIQUE INDEX IF NOT EXISTS idx_users_client_uuid ON users(client_uuid) WHERE client_uuid IS NOT NULL',
)
MIGRATION_SOURCE = ";\n\n".join(MIGRATION_STATEMENTS) + ";"

EXPECTED_INDEXES = (
    'idx_attendance_records_client_uuid',
    'idx_audit_log_school_class',
    'idx_class_subjects_client_uuid',
    'idx_classes_client_uuid',
    'idx_enrollments_client_uuid',
    'idx_grade_scale_client_uuid',
    'idx_grading_config_client_uuid',
    'idx_materials_client_uuid',
    'idx_schools_subscription_ends',
    'idx_schools_trial_ends',
    'idx_schools_subscription_status',
    'idx_schools_readiness',
    'idx_schools_school_code',
    'idx_schools_tenant_id',
    'idx_scores_client_uuid',
    'idx_sessions_client_uuid',
    'idx_staff_attendance_staff_date',
    'idx_staff_attendance_client_uuid',
    'idx_student_skill_ratings_client_uuid',
    'idx_student_term_info_client_uuid',
    'ux_students_school_email',
    'idx_students_tenant_school',
    'idx_students_one_account',
    'idx_students_client_uuid',
    'idx_subjects_client_uuid',
    'idx_terms_client_uuid',
    'idx_users_tenant_id',
    'idx_users_phone',
    'idx_users_email',
    'idx_users_client_uuid',
)


def apply_baseline_indexes(conn) -> None:
    for statement in MIGRATION_STATEMENTS:
        conn.execute(statement)
    found = {
        str(row["indexname"])
        for row in conn.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()"
        ).fetchall()
    }
    missing = sorted(set(EXPECTED_INDEXES) - found)
    if missing:
        raise RuntimeError(f"baseline indexes missing after migration 189: {missing}")


def migration():
    return PostgresMigration(version=MIGRATION_VERSION, name=MIGRATION_NAME,
                             apply=apply_baseline_indexes, source=MIGRATION_SOURCE)
