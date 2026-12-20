#!/usr/bin/env python3
"""Offline structural pre-check: predict the live catalog from the DDL, then run the real parity comparison.

NO database is used. The tool reads the PostgreSQL DDL the live runner would execute (baseline SQL,
every registered migration's MIGRATION_STATEMENTS, and the generated defaults/uniqueness/trigger SQL
files), builds a catalog in the shape of ``check_postgres_catalog_parity.read_catalog`` and feeds it
to the SAME ``compare`` function used by the live run. It catches missing tables/columns/indexes,
wrong type families and nullability, missing FKs, defaults and trigger names *before* spending a
Neon run.

It is a prediction, not proof: it does not execute SQL, so it cannot find syntax errors or
server-version behaviour (for example PostgreSQL 18's NOT NULL rows in pg_constraint). The live run
remains the acceptance test.

    python tools/static_schema_precheck.py [--json-out precheck.json] [--fail-on error]
"""
from __future__ import annotations

import argparse
import importlib
import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

import check_postgres_catalog_parity as parity  # noqa: E402

PG_DIR = ROOT / "database" / "postgres"
SQL_FILES = (
    "postgres_timestamp_defaults.sql", "postgres_uniqueness.sql", "postgres_tenant_triggers.sql",
    "postgres_immutability_triggers.sql", "postgres_sync_timestamp_triggers.sql",
    "postgres_tombstone_triggers.sql", "postgres_audit_history.sql", "postgres_business_rule_triggers.sql",
)
_STOP = {"NOT", "NULL", "DEFAULT", "PRIMARY", "UNIQUE", "REFERENCES", "CHECK", "CONSTRAINT", "GENERATED", "COLLATE"}
_TYPES = {"INTEGER": "integer", "INT": "integer", "BIGINT": "bigint", "SMALLINT": "smallint", "TEXT": "text",
          "DOUBLE PRECISION": "double precision", "REAL": "real", "NUMERIC": "numeric", "BOOLEAN": "boolean",
          "BYTEA": "bytea", "JSONB": "jsonb", "DATE": "date",
          "TIMESTAMP WITHOUT TIME ZONE": "timestamp without time zone", "TIMESTAMP": "timestamp without time zone",
          "TIMESTAMPTZ": "timestamp with time zone", "TIMESTAMP WITH TIME ZONE": "timestamp with time zone"}


def strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*", "", sql)


def split_statements(sql: str) -> list[str]:
    """Split on ';' outside quotes and dollar-quoted bodies."""
    out, cur, i, n = [], [], 0, len(sql)
    state, tag = "n", None
    while i < n:
        ch = sql[i]
        if state == "n":
            if ch == "'":
                state = "s"
            elif ch == "$":
                m = re.match(r"\$[A-Za-z_]*\$", sql[i:])
                if m:
                    tag, state = m.group(0), "d"
                    cur.append(tag)
                    i += len(tag)
                    continue
            elif ch == ";":
                s = "".join(cur).strip()
                if s:
                    out.append(s)
                cur = []
                i += 1
                continue
        elif state == "s":
            if ch == "'":
                state = "n"
        elif state == "d" and sql.startswith(tag, i):
            cur.append(tag)
            i += len(tag)
            state = "n"
            continue
        cur.append(ch)
        i += 1
    s = "".join(cur).strip()
    if s:
        out.append(s)
    return out


def _paren_body(sql: str, start: int) -> tuple[str, int]:
    depth, i = 0, start
    while i < len(sql):
        if sql[i] == "(":
            depth += 1
        elif sql[i] == ")":
            depth -= 1
            if depth == 0:
                return sql[start + 1:i], i
        i += 1
    raise ValueError("unbalanced parentheses in CREATE TABLE")


def _ident(s: str) -> str:
    return s.strip().strip('"').lower()


def _cols(s: str) -> list[str]:
    return [_ident(c) for c in parity.split_top_level(s)]


def _tokens_depth0(text: str) -> list[str]:
    """Split on whitespace outside parentheses and single quotes."""
    toks, depth, cur, quoted = [], 0, [], False
    for ch in text:
        if ch == "'":
            quoted = not quoted
        elif not quoted:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
        if ch.isspace() and depth == 0 and not quoted:
            if cur:
                toks.append("".join(cur))
                cur = []
        else:
            cur.append(ch)
    if cur:
        toks.append("".join(cur))
    return toks


def new_table() -> dict[str, Any]:
    return {"columns": {}, "pk": [], "fks": [], "uniques": [], "indexes": {}, "_checks": 0}


def add_index(t: dict, tname: str, iname: str, cols: list[str], unique: bool, partial: bool = False, raw: str = "") -> None:
    t["indexes"][iname] = {"unique": unique, "cols": cols, "plain": all(re.fullmatch(r"[a-z_][a-z0-9_]*", c) for c in cols),
                           "partial": partial, "def": raw}


def parse_create_table(sql: str, catalog: dict[str, dict]) -> None:
    m = re.match(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?([A-Za-z0-9_]+)\"?\s*\(", sql, re.I)
    if not m:
        return
    tname = m.group(1).lower()
    if tname in catalog:
        return  # IF NOT EXISTS on an existing table: no-op, exactly like PostgreSQL
    body, _ = _paren_body(sql, m.end() - 1)
    t = catalog[tname] = new_table()
    pending_pk: list[str] = []
    auto_idx = 0

    def fk(cols, ref_table, ref_cols, on_delete, name=None):
        t["fks"].append({"name": name or f"{tname}_{cols[0]}_fkey", "from": cols, "table": ref_table, "to": ref_cols,
                         "on_delete": on_delete})

    for part in parity.split_top_level(body):
        up = part.strip().upper()
        cname = None
        if up.startswith("CONSTRAINT "):
            toks = part.split(None, 2)
            cname, part = _ident(toks[1]), toks[2]
            up = part.strip().upper()
        if re.match(r"PRIMARY KEY\b", up):
            pending_pk = _cols(re.search(r"\((.*)\)", part, re.S).group(1))
            continue
        if re.match(r"UNIQUE\b", up):
            cols = _cols(re.search(r"\((.*?)\)", part, re.S).group(1))
            name = cname or f"{tname}_{'_'.join(cols)}_key"
            t["uniques"].append({"name": name, "cols": cols})
            add_index(t, tname, name, cols, True)
            continue
        if re.match(r"FOREIGN KEY\b", up):
            fm = re.match(r"FOREIGN\s+KEY\s*\((.*?)\)\s*REFERENCES\s+\"?([A-Za-z0-9_]+)\"?\s*(?:\((.*?)\))?(.*)$", part, re.I | re.S)
            cols = _cols(fm.group(1))
            od = re.search(r"ON\s+DELETE\s+(CASCADE|SET\s+NULL|SET\s+DEFAULT|RESTRICT|NO\s+ACTION)", fm.group(4), re.I)
            fk(cols, fm.group(2).lower(), _cols(fm.group(3)) if fm.group(3) else ["id"],
               re.sub(r"\s+", " ", od.group(1).upper()) if od else "NO ACTION", cname or f"{tname}_{cols[0]}_fkey")
            continue
        if re.match(r"CHECK\b", up):
            t["_checks"] += 1
            continue
        toks = _tokens_depth0(part)
        col = _ident(toks[0])
        j, type_toks = 1, []
        while j < len(toks) and toks[j].upper() not in _STOP and not toks[j].upper().startswith("CHECK("):
            type_toks.append(toks[j])
            j += 1
        raw_type = re.sub(r"\(.*\)", "", " ".join(type_toks)).upper().strip()
        dtype = _TYPES.get(raw_type, raw_type.lower())
        rest = toks[j:]
        notnull, default, identity, is_pk = False, None, False, False
        k = 0
        while k < len(rest):
            tk = rest[k].upper()
            if tk == "CONSTRAINT":
                k += 2
                continue
            if tk == "NOT" and k + 1 < len(rest) and rest[k + 1].upper() == "NULL":
                notnull = True
                k += 2
            elif tk == "DEFAULT":
                default = rest[k + 1]
                k += 2
            elif tk == "GENERATED":
                identity = True
                while k < len(rest) and rest[k].upper() != "IDENTITY":
                    k += 1
                k += 1
            elif tk == "PRIMARY":
                is_pk = True
                k += 2
            elif tk == "UNIQUE":
                nm = f"{tname}_{col}_key"
                for q in range(k - 2, -1, -1):  # CONSTRAINT <name> UNIQUE
                    if rest[q].upper() == "CONSTRAINT":
                        nm = _ident(rest[q + 1])
                        break
                    if q < k - 2:
                        break
                t["uniques"].append({"name": nm, "cols": [col]})
                add_index(t, tname, nm, [col], True)
                k += 1
            elif tk == "REFERENCES":
                rm = re.match(r"\"?([A-Za-z0-9_]+)\"?(?:\((.*?)\))?", rest[k + 1])
                od = None
                if k + 2 < len(rest) and rest[k + 2].upper() == "ON" and rest[k + 3].upper() == "DELETE":
                    od = " ".join(x.upper() for x in rest[k + 4:k + 6] if x.upper() in ("CASCADE", "SET", "NULL", "RESTRICT", "NO", "ACTION", "DEFAULT"))
                fk([col], rm.group(1).lower(), _cols(rm.group(2)) if rm.group(2) else ["id"], od or "NO ACTION")
                k += 2
            elif tk == "CHECK" or tk.startswith("CHECK("):
                t["_checks"] += 1
                k += 2 if tk == "CHECK" else 1
            else:
                k += 1
        if is_pk:
            pending_pk = [col]
        t["columns"][col] = {"type": dtype, "nullable": not (notnull or is_pk), "default": default,
                             "identity": identity, "pos": len(t["columns"]) + 1}
    if pending_pk:
        t["pk"] = pending_pk
        for c in pending_pk:
            t["columns"][c]["nullable"] = False
        add_index(t, tname, f"{tname}_pkey", pending_pk, True)


def parse_index(sql: str, catalog: dict) -> None:
    m = re.match(r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?\"?([A-Za-z0-9_]+)\"?\s+ON\s+(?:ONLY\s+)?\"?([A-Za-z0-9_]+)\"?"
                 r"(?:\s+USING\s+\w+)?\s*\(", sql, re.I | re.S)
    if not m:
        return
    unique, iname, tname = bool(m.group(1)), m.group(2).lower(), m.group(3).lower()
    cols_raw, close = _paren_body(sql, m.end() - 1)
    where = sql[close + 1:].strip()
    where = where if where.upper().startswith("WHERE") else None
    t = catalog.get(tname)
    if t is None:
        raise LookupError(f"CREATE INDEX {iname}: table {tname} does not exist at that point")
    if iname in t["indexes"]:
        return
    cols, plain = parity.index_columns(cols_raw)
    t["indexes"][iname] = {"unique": unique, "cols": cols, "plain": plain, "partial": bool(where), "def": sql}


def apply_statement(sql: str, catalog: dict, triggers: dict, problems: list[str], origin: str) -> None:
    head = re.sub(r"\s+", " ", sql.strip()[:200]).upper()
    try:
        if head.startswith("CREATE TABLE"):
            parse_create_table(sql, catalog)
        elif head.startswith("CREATE INDEX") or head.startswith("CREATE UNIQUE INDEX"):
            parse_index(sql, catalog)
        elif head.startswith("CREATE TRIGGER") or head.startswith("CREATE OR REPLACE TRIGGER"):
            m = re.match(r"CREATE\s+(?:OR\s+REPLACE\s+)?TRIGGER\s+\"?([A-Za-z0-9_]+)\"?.*?\sON\s+\"?([A-Za-z0-9_]+)\"?", sql, re.I | re.S)
            if m:
                tbl = m.group(2).lower()
                if tbl not in catalog:
                    problems.append(f"{origin}: trigger {m.group(1)} on missing table {tbl}")
                triggers[m.group(1).lower()] = tbl
        elif head.startswith("DROP TRIGGER"):
            m = re.match(r"DROP\s+TRIGGER\s+(?:IF\s+EXISTS\s+)?\"?([A-Za-z0-9_]+)\"?", sql, re.I)
            if m:
                triggers.pop(m.group(1).lower(), None)
        elif head.startswith("ALTER TABLE") and " ADD COLUMN " in head:
            m = re.match(r"ALTER\s+TABLE\s+\"?([A-Za-z0-9_]+)\"?\s+ADD\s+COLUMN\s+(?:IF\s+NOT\s+EXISTS\s+)?(.*)$", sql, re.I | re.S)
            tbl = m.group(1).lower()
            if tbl not in catalog:
                problems.append(f"{origin}: ADD COLUMN on missing table {tbl}")
            else:
                scratch: dict[str, dict] = {}
                parse_create_table(f"CREATE TABLE scratch ({m.group(2)})", scratch)
                for cname, cdef in scratch["scratch"]["columns"].items():
                    if cname not in catalog[tbl]["columns"]:
                        cdef["pos"] = len(catalog[tbl]["columns"]) + 1
                        catalog[tbl]["columns"][cname] = cdef
        elif head.startswith("ALTER TABLE") and re.search(r"ALTER COLUMN \S+ SET NOT NULL", head):
            m = re.match(r"ALTER\s+TABLE\s+\"?([A-Za-z0-9_]+)\"?\s+ALTER\s+COLUMN\s+\"?([A-Za-z0-9_]+)\"?", sql, re.I)
            catalog[m.group(1).lower()]["columns"][m.group(2).lower()]["nullable"] = False
        elif head.startswith("ALTER TABLE"):
            m = re.match(r"ALTER\s+TABLE\s+(?:ONLY\s+)?\"?([A-Za-z0-9_]+)\"?\s+ALTER\s+COLUMN\s+\"?([A-Za-z0-9_]+)\"?\s+SET\s+DEFAULT\s+(.*)$", sql, re.I | re.S)
            if m:
                tbl, col = m.group(1).lower(), m.group(2).lower()
                if tbl not in catalog or col not in catalog[tbl]["columns"]:
                    problems.append(f"{origin}: ALTER {tbl}.{col} - table/column missing")
                else:
                    catalog[tbl]["columns"][col]["default"] = m.group(3).strip()
    except Exception as exc:  # noqa: BLE001 - report, do not hide
        problems.append(f"{origin}: {type(exc).__name__}: {exc}")


def referenced_tables_exist(catalog: dict, problems: list[str]) -> None:
    for tname, t in catalog.items():
        for f in t["fks"]:
            parent = catalog.get(f["table"])
            if parent is None:
                problems.append(f"{tname}: FK to missing table {f['table']}")
            elif f["to"] != parent["pk"] and not any(u["cols"] == f["to"] for u in parent["uniques"]):
                problems.append(f"{tname}: FK target {f['table']}{f['to']} is neither PK nor UNIQUE")
            else:
                for fc, pc in zip(f["from"], f["to"]):
                    a, b = t["columns"].get(fc), parent["columns"].get(pc)
                    if a is None or b is None:
                        problems.append(f"{tname}: FK column {fc}/{f['table']}.{pc} missing")
                    elif {a["type"], b["type"]} - {"integer", "bigint", "smallint"} and a["type"] != b["type"]:
                        problems.append(f"{tname}.{fc} ({a['type']}) -> {f['table']}.{pc} ({b['type']}): incompatible types")


def build_predicted_catalog(skip_sql: bool = False) -> tuple[dict, list[str], list[str]]:
    from pg_migrations.postgres_migration_registry import POSTGRES_MIGRATIONS
    catalog: dict[str, dict] = {}
    triggers: dict[str, str] = {}
    problems: list[str] = []
    base = strip_comments((PG_DIR / "postgres_schema_base.sql").read_text(encoding="utf-8"))
    for st in split_statements(base):
        apply_statement(st, catalog, triggers, problems, "base")
    orders: list[str] = []
    for m in sorted(POSTGRES_MIGRATIONS, key=lambda x: x.version):
        mod = importlib.import_module(m.apply.__module__)
        for st in getattr(mod, "MIGRATION_STATEMENTS"):
            apply_statement(st, catalog, triggers, problems, f"v{m.version}")
        orders.append(f"v{m.version}")
    if not skip_sql:
        for name in SQL_FILES:
            for st in split_statements(strip_comments((PG_DIR / name).read_text(encoding="utf-8"))):
                apply_statement(st, catalog, triggers, problems, name)
    catalog["app_schema_migrations"] = {**new_table(), "columns": {"version": {"type": "bigint", "nullable": False, "default": None, "identity": False, "pos": 1}}, "pk": ["version"]}
    referenced_tables_exist(catalog, problems)
    for t in catalog.values():
        t.pop("_checks", None)
    return {"schema": "predicted", "server_version": "n/a (static)", "tables": catalog, "triggers": triggers}, problems, orders


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json-out")
    ap.add_argument("--fail-on", choices=("error", "warn"), default="error")
    ap.add_argument("--kinds", action="store_true", help="print the count per finding kind")
    args = ap.parse_args(argv)
    actual, problems, _ = build_predicted_catalog()
    expected = parity.load_expected(PG_DIR / "postgres_effective_schema_snapshot.json")
    report = parity.build_report(expected, actual)
    report["static_problems"] = problems
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(report, indent=1), encoding="utf-8")
    s = report["summary"]
    print(f"predicted parity: ERROR {s['ERROR']}  WARN {s['WARN']}  INFO {s['INFO']}  static problems {len(problems)}")
    for p in problems:
        print("  PROBLEM", p)
    if args.kinds or s["ERROR"] or s["WARN"]:
        from collections import Counter
        for sev in ("ERROR", "WARN"):
            c = Counter(f["kind"] for f in report["findings"] if f["severity"] == sev)
            for k, v in c.most_common():
                print(f"  {sev:5} {k}: {v}")
    bad = s["ERROR"] or problems or (args.fail_on == "warn" and s["WARN"])
    return 2 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
