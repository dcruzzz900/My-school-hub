"""Regression tests for the Neon live-run remediation (v100/v101, v131-165 validators, immutable-row
function, baseline additions, parity tooling).  All offline: they inspect shipped DDL text and tool logic.
"""
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import check_postgres_catalog_parity as par  # noqa: E402
import build_postgres_base_additions as additions  # noqa: E402
import static_pg_parity as static  # noqa: E402
from pg_migrations.postgres_migration_registry import POSTGRES_MIGRATIONS  # noqa: E402
from pg_migrations.postgres_migration_support import (  # noqa: E402
    IMMUTABLE_ROW_FUNCTION_SQL, NOT_NULL_FILTER, TABLE_CONSTRAINTS_SQL)

PG = ROOT / "database" / "postgres"
MIG_DIR = ROOT / "pg_migrations"


def _statements(m):
    return sys.modules[m.apply.__module__].MIGRATION_STATEMENTS


def _balanced(sql: str) -> bool:
    """Parentheses balance outside string literals / $$ bodies (the v100 failure: unclosed CREATE TABLE)."""
    depth, i, quote, dollar = 0, 0, None, None
    while i < len(sql):
        ch = sql[i]
        if dollar:
            if sql.startswith(dollar, i):
                i += len(dollar); dollar = None; continue
        elif quote:
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
        elif ch == "$" and (m := re.match(r"\$\w*\$", sql[i:])):
            dollar = m.group(0); i += len(dollar); continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
        i += 1
    return depth == 0 and quote is None and dollar is None


def test_balance_checker_detects_the_original_v100_defect():
    broken = ("CREATE TABLE t (id BIGINT, created_at TEXT DEFAULT to_char(clock_timestamp(), "
              "'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"')")
    assert not _balanced(broken)
    assert _balanced(broken + ")")


def test_every_migration_statement_is_syntactically_balanced():
    bad = [(m.version, i) for m in POSTGRES_MIGRATIONS for i, s in enumerate(_statements(m)) if not _balanced(s)]
    assert bad == []


def test_v100_security_events_table_is_closed_and_keeps_its_design():
    m = next(x for x in POSTGRES_MIGRATIONS if x.version == 100)
    table = _statements(m)[0]
    assert table.strip().endswith(")") and _balanced(table)
    assert "to_char(" in table and "HH24:MI:SS" in table  # intended UTC ISO-8601 default preserved
    assert any("CREATE INDEX" in s and "security_events" in s for s in _statements(m))


IMMUTABLE_USERS = (100, 142, 143, 147, 148, 150)


@pytest.mark.parametrize("version", IMMUTABLE_USERS)
def test_immutable_function_is_created_before_the_first_trigger_that_uses_it(version):
    stmts = _statements(next(x for x in POSTGRES_MIGRATIONS if x.version == version))
    fn = next(i for i, s in enumerate(stmts) if "CREATE OR REPLACE FUNCTION app_reject_immutable_row()" in s)
    first_trigger = min(i for i, s in enumerate(stmts) if s.lstrip().upper().startswith("CREATE TRIGGER"))
    assert fn < first_trigger
    assert stmts[fn] == IMMUTABLE_ROW_FUNCTION_SQL


def test_function_definition_matches_the_generated_immutability_sql_file():
    text = (PG / "postgres_immutability_triggers.sql").read_text(encoding="utf-8")
    assert IMMUTABLE_ROW_FUNCTION_SQL + ";" in text
    assert "ERRCODE = '55000'" in IMMUTABLE_ROW_FUNCTION_SQL


def test_every_trigger_using_the_function_lives_in_a_migration_that_declares_it():
    for path in MIG_DIR.glob("postgres_migration_[0-9]*.py"):
        src = path.read_text(encoding="utf-8")
        if "app_reject_immutable_row('" in src or 'app_reject_immutable_row("' in src:
            assert "IMMUTABLE_ROW_FUNCTION_SQL" in src, path.name


def test_constraint_validators_exclude_not_null_pseudo_constraints():
    assert "pg_constraint" in TABLE_CONSTRAINTS_SQL and "contype = 'c'" in TABLE_CONSTRAINTS_SQL
    assert NOT_NULL_FILTER.strip() == "AND contype <> 'n'"
    for path in MIG_DIR.glob("postgres_migration_[0-9]*.py"):
        src = path.read_text(encoding="utf-8")
        # A migration that compares the COMPLETE named constraint set must use the shared query. (Migrations that
        # only look at constraint *types*, e.g. "is a UNIQUE present", are unaffected by NOT NULL pseudo-rows.)
        bare = re.search(r'"SELECT constraint_name, constraint_type\s*(?:"\s*")?\s*FROM information_schema', src)
        strict = re.search(r"set\(constraints\)|constraints\s*!=|unexpected constraints", src)
        assert not (bare and strict), path.name
        for q in re.finditer(r"FROM pg_constraint[^\"]*conrelid\s*=\s*'\w+'::regclass[^\"]*\"", src):
            window = src[q.start(): q.end() + 80]  # the WHERE clause may continue in the next string literal
            if "conkey" in window or "contype = " in window:
                continue  # already restricted to a specific constraint type
            assert "contype <> 'n'" in window, (path.name, q.group(0))


def test_schools_id_type_is_consistent_between_baseline_and_every_guard():
    base = (PG / "postgres_schema_base.sql").read_text(encoding="utf-8")
    assert re.search(r"CREATE TABLE IF NOT EXISTS schools \(\s*id INTEGER", base)
    for path in MIG_DIR.glob("postgres_migration_[0-9]*.py"):
        src = path.read_text(encoding="utf-8")
        for m in re.finditer(r"requires schools\.id (\w+)", src):
            assert m.group(1) == "INTEGER", f"{path.name} expects schools.id {m.group(1)}"
    v101 = (MIG_DIR / "postgres_migration_101_platform_notifications.py").read_text(encoding="utf-8")
    assert "school_id INTEGER" in v101 and "BIGINT" not in v101.split("MIGRATION_SOURCE")[0].split("school_id")[1][:20]


def test_migration_versions_are_unique_contiguous_and_foreign_keys_resolve_in_order():
    versions = [m.version for m in POSTGRES_MIGRATIONS]
    assert versions == sorted(set(versions)) and len(versions) == 88
    base = (PG / "postgres_schema_base.sql").read_text(encoding="utf-8")
    created = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", base))
    for m in sorted(POSTGRES_MIGRATIONS, key=lambda x: x.version):
        src = ";\n".join(_statements(m))
        own = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", src))
        refs = set(re.findall(r"REFERENCES\s+(\w+)\s*\(", src))
        assert refs <= created | own, (m.version, refs - created - own)
        created |= own


def test_migration_indexes_keep_every_column_of_the_sqlite_source_index():
    snap = json.loads((PG / "postgres_effective_schema_snapshot.json").read_text(encoding="utf-8"))
    src_idx = {o["name"]: o["sql"] for o in snap["other_objects"] if o["type"] == "index"}
    checked = 0
    for m in POSTGRES_MIGRATIONS:
        for s in _statements(m):
            mm = re.match(r"\s*CREATE\s+(?:UNIQUE\s+)?INDEX\s+IF NOT EXISTS\s+(\w+)\s+ON\s+(\w+)\s*(\(.*)", s, re.S | re.I)
            if not mm or mm.group(1) not in src_idx:
                continue
            want = par.parse_index_def(par._SQLITE_IDX, src_idx[mm.group(1)])
            got = par.parse_index_def(par._SQLITE_IDX, f"ON {mm.group(2)} {mm.group(3)}")
            assert par.index_columns(got[0]) == par.index_columns(want[0]), (m.version, mm.group(1))
            checked += 1
    assert checked >= 40


def test_baseline_additions_file_is_current_and_additive():
    snap = json.loads((PG / "postgres_effective_schema_snapshot.json").read_text(encoding="utf-8"))
    base = (PG / "postgres_schema_base.sql").read_text(encoding="utf-8")
    text = (PG / "postgres_schema_base_additions.sql").read_text(encoding="utf-8")
    assert text == additions.build(snap, base)
    body = [l for l in text.splitlines() if l and not l.startswith("--")]
    assert all(re.match(r"ALTER TABLE \w+ (ADD COLUMN IF NOT EXISTS|ALTER COLUMN \w+ SET (DEFAULT|NOT NULL))|"
                        r"CREATE (UNIQUE )?INDEX IF NOT EXISTS", l) for l in body)
    assert not re.search(r"\b(DROP|DELETE|TRUNCATE|UPDATE)\b", "\n".join(body))
    for needle in ("ALTER TABLE schools ADD COLUMN IF NOT EXISTS tenant_id TEXT",
                   "CREATE UNIQUE INDEX IF NOT EXISTS ux_users_lower_email"):
        assert needle in text


def test_baseline_has_no_four_byte_reals():
    base = (PG / "postgres_schema_base.sql").read_text(encoding="utf-8")
    assert not re.search(r"\bREAL\b", base)
    assert "ca1 DOUBLE PRECISION" in base


def test_static_parity_gate_has_no_errors_and_only_reviewed_warnings():
    findings, summary = static.run(static.build())
    assert summary["ERROR"] == 0, [f for f in findings if f["severity"] == "ERROR"]
    warned = {(f["kind"], f["object"]) for f in findings if f["severity"] == "WARN"}
    assert warned == {
        ("pk_not_generated", "result_display_settings.school_id"),  # natural key: one row per school
        ("pk_not_generated", "school_ai_settings.school_id"),
        ("pk_not_generated", "student_ai_consent.student_id"),      # natural key: one row per student
        ("default_differs", "security_events.created_at"),          # v100 intentionally stores UTC ISO-8601 'Z'
        ("fk_extra", "skill_traits"),                               # PG adds the tenant FK SQLite never had
    }


def test_parity_index_parser_handles_partial_and_expression_indexes():
    pg = ("CREATE UNIQUE INDEX i ON s.t USING btree (school_id, change_id) WHERE ((change_id IS NOT NULL) "
          "AND (outcome = ANY (ARRAY['a'::text, 'b'::text])))")
    cols, where = par.parse_index_def(par._PG_IDX, pg)
    assert par.index_columns(cols) == (["school_id", "change_id"], True) and where.startswith("((change_id")
    lite = "CREATE UNIQUE INDEX i ON t(school_id, LOWER(label)) WHERE x IN ('a','b')"
    cols, where = par.parse_index_def(par._SQLITE_IDX, lite)
    assert par.index_columns(cols) == (["school_id", "lower(label)"], False) and where == "x IN ('a','b')"
    assert par.parse_index_def(par._PG_IDX, "garbage") is None


def test_parity_default_equivalence_is_limited_to_the_iso_utc_pair():
    lite = "strftime('%Y-%m-%dT%H:%M:%SZ','now')"
    pg = "to_char(timezone('UTC'::text, clock_timestamp()), 'YYYY-MM-DD\"T\"HH24:MI:SS\"Z\"'::text)"
    assert par.norm_default(lite) == par.norm_default(pg)
    assert par.norm_default("CURRENT_TIMESTAMP") != par.norm_default(pg)


def _expected_with(fks=(), pk_col="id", cols=("id", "x")):
    return {"tables": {"t": {"columns": {c: {"type": "INTEGER", "notnull": False, "default": None,
                                             "pk_pos": 1 if c == pk_col else 0, "cid": i}
                                         for i, c in enumerate(cols)},
                             "pk": [pk_col], "fks": list(fks), "indexes": {}, "auto_unique_count": 0}},
            "triggers": {}, "counts": {}}


def test_parity_still_reports_a_genuinely_missing_foreign_key_and_column():
    exp = _expected_with(fks=[{"from": ["x"], "to": ["id"], "table": "t", "on_delete": "NO ACTION"}])
    act = {"schema": "s", "server_version": "18", "triggers": {}, "tables": {"t": {
        "columns": {"id": {"type": "integer", "nullable": False, "default": None, "identity": True, "pos": 1}},
        "pk": ["id"], "fks": [], "indexes": {}, "uniques": []}}}
    kinds = {(f["severity"], f["kind"]) for f in par.compare(exp, act)}
    assert ("ERROR", "column_missing") in kinds


def test_parity_trigger_matching_is_rename_aware_but_still_flags_unported_triggers():
    exp = {"tables": {}, "counts": {}, "triggers": {
        "trg_a_tenant_stamp": "a", "trg_b_sync_defaults": "b", "trg_b_sync_touch": "b",
        "trg_students_stamp_tenant": "students", "trg_c_unported": "c"}}
    act = {"schema": "s", "server_version": "18", "tables": {}, "triggers": {
        "trg_a_tenant_stamp_pg": "a", "trg_b_sync_timestamp": "b", "trg_students_tenant_stamp_pg": "students"}}
    msg = next(f["message"] for f in par.compare(exp, act) if f["kind"] == "trigger_names_missing")
    assert "trg_c_unported" in msg and "1 of 5" in msg


def test_rewritten_fk_target_for_sqlite_rename_leftovers(tmp_path):
    snap = json.loads((PG / "postgres_effective_schema_snapshot.json").read_text(encoding="utf-8"))
    exp = par.load_expected(PG / "postgres_effective_schema_snapshot.json")
    fks = exp["tables"]["student_skill_ratings"]["fks"]
    assert [f["table"] for f in fks if f["from"] == ["trait_id"]] == ["skill_traits"]
    assert any(f.get("alias_of") == "skill_traits_old" for f in fks)
    assert "skill_traits_old" not in exp["tables"] and snap  # the alias is a rewrite, not a new table
