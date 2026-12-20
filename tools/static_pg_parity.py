#!/usr/bin/env python3
"""Offline (no database) parity gate: parse the PostgreSQL DDL the project actually ships and feed it to the
same compare() the live run uses.

Inputs: postgres_schema_base.sql + postgres_schema_base_additions.sql + every migration's MIGRATION_STATEMENTS
+ the generated SQL files (indexes/defaults/triggers).  It is a *static* check of the DDL text (types,
nullability, defaults, PK/FK/UNIQUE, indexes, trigger names).  It does NOT replace the live Neon run: it cannot
see server behaviour, catalog quirks, permissions or plpgsql runtime errors.

    python tools/static_pg_parity.py          # exit 1 on any ERROR finding
"""
import re, sys, json
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]; sys.path.insert(0, str(ROOT)); sys.path.insert(0, str(ROOT/"tools"))
import check_postgres_catalog_parity as par

TYPEMAP = [("bigint","bigint"),("smallint","smallint"),("integer","integer"),("int","integer"),("text","text"),
 ("double precision","double precision"),("real","real"),("numeric","numeric"),("bytea","bytea"),("boolean","boolean"),
 ("timestamptz","timestamp with time zone"),("timestamp","timestamp without time zone"),("varchar","character varying")]

def strip_comments(s): return re.sub(r"--[^\n]*", "", s)

def stmts(sql):
    """split on ; outside quotes/dollar bodies"""
    sql = strip_comments(sql); out=[]; cur=[]; i=0; q=None; dollar=None
    while i < len(sql):
        ch = sql[i]
        if dollar:
            if sql.startswith(dollar, i): cur.append(dollar); i+=len(dollar); dollar=None; continue
        elif q:
            if ch==q: q=None
        elif ch in "'\"": q=ch
        elif ch=="$":
            m=re.match(r"\$\w*\$", sql[i:])
            if m: dollar=m.group(0); cur.append(dollar); i+=len(dollar); continue
        elif ch==";":
            s="".join(cur).strip()
            if s: out.append(s)
            cur=[]; i+=1; continue
        cur.append(ch); i+=1
    s="".join(cur).strip()
    if s: out.append(s)
    return out

def cols_of(s): return [c.strip().strip('"').lower() for c in par.split_top_level(s)]

class Cat:
    def __init__(self): self.tables={}; self.triggers={}
    def table(self,n): return self.tables[n]
    def create_table(self, stmt):
        m=re.match(r"CREATE TABLE IF NOT EXISTS\s+(\w+)\s*\((.*)\)\s*$", stmt, re.S|re.I)
        if not m: return
        name, body = m.group(1).lower(), m.group(2)
        if name in self.tables: return
        t={"columns":{}, "pk":[], "fks":[], "uniques":[], "indexes":{}}; pos=0
        for part in par.split_top_level(body):
            p=" ".join(part.split())
            mc=re.match(r"(?:CONSTRAINT\s+(\w+)\s+)?(PRIMARY KEY|UNIQUE|FOREIGN KEY|CHECK)\b\s*(.*)", p, re.I)
            if mc:
                cn, kind, rest = mc.group(1), mc.group(2).upper(), mc.group(3)
                if kind=="PRIMARY KEY":
                    t["pk"]=cols_of(re.match(r"\((.*?)\)",rest).group(1))
                elif kind=="UNIQUE":
                    cl=cols_of(re.match(r"\((.*?)\)",rest).group(1))
                    t["uniques"].append({"name":cn or f"{name}_{'_'.join(cl)}_key","cols":cl})
                elif kind=="FOREIGN KEY":
                    mf=re.match(r"\((.*?)\)\s*REFERENCES\s+(\w+)\s*\((.*?)\)\s*(.*)",rest,re.I)
                    od=re.search(r"ON DELETE (CASCADE|SET NULL|RESTRICT|SET DEFAULT|NO ACTION)",mf.group(4),re.I)
                    t["fks"].append({"name":cn or "fk","from":cols_of(mf.group(1)),"table":mf.group(2).lower(),
                                     "to":cols_of(mf.group(3)),"on_delete":(od.group(1).upper() if od else "NO ACTION")})
                continue
            mcol=re.match(r'"?(\w+)"?\s+(.*)',p)
            cname=mcol.group(1).lower(); rest=mcol.group(2)
            ty=None
            for k,v in sorted(TYPEMAP,key=lambda kv:-len(kv[0])):
                if re.match(re.escape(k)+r"\b",rest,re.I): ty=v; break
            if ty is None: ty="??"+rest.split()[0]
            pos+=1
            notnull=bool(re.search(r"\bNOT NULL\b",rest,re.I))
            ident=bool(re.search(r"GENERATED (BY DEFAULT|ALWAYS) AS IDENTITY",rest,re.I))
            inline_pk=bool(re.search(r"\bPRIMARY KEY\b",rest,re.I))
            md=re.search(r"\bDEFAULT\s+(.+?)(?=\s+(?:NOT NULL|NULL|CONSTRAINT|CHECK|UNIQUE|REFERENCES|PRIMARY KEY|GENERATED)\b|$)",rest,re.I)
            default=md.group(1).strip() if md else None
            mr=re.search(r"\bREFERENCES\s+(\w+)\s*\((\w+)\)(?:\s+ON DELETE (CASCADE|SET NULL|RESTRICT|SET DEFAULT|NO ACTION))?",rest,re.I)
            if mr: t["fks"].append({"name":"fk","from":[cname],"table":mr.group(1).lower(),"to":[mr.group(2).lower()],"on_delete":(mr.group(3) or "NO ACTION").upper()})
            if re.search(r"\bUNIQUE\b",rest,re.I) and not re.match(r"\s*UNIQUE",rest) :
                mu=re.search(r"CONSTRAINT\s+(\w+)\s+UNIQUE",rest,re.I)
                t["uniques"].append({"name":mu.group(1) if mu else f"{name}_{cname}_key","cols":[cname]})
            if inline_pk: t["pk"]=[cname]
            t["columns"][cname]={"type":ty,"nullable":not(notnull or inline_pk or cname in t["pk"]),"default":default,"identity":ident,"pos":pos}
        for c in t["pk"]: t["columns"][c]["nullable"]=False
        self.tables[name]=t
    def create_index(self, stmt):
        m=re.match(r"CREATE\s+(UNIQUE\s+)?INDEX\s+(?:IF NOT EXISTS\s+)?(\w+)\s+ON\s+(\w+)\s*(.*)$",stmt,re.S|re.I)
        if not m: print("UNPARSED INDEX",stmt[:80]); return
        u,iname,tname,rest=m.groups()
        pr=par.parse_index_def(par._SQLITE_IDX,"ON "+tname+" "+rest)
        cl,plain=par.index_columns(pr[0])
        self.tables[tname]["indexes"][iname]={"unique":bool(u),"cols":cl,"plain":plain,"partial":bool(pr[1])}
    def alter(self, stmt):
        m=re.match(r"ALTER TABLE\s+(\w+)\s+ALTER COLUMN\s+(\w+)\s+SET DEFAULT\s+(.*)$",stmt,re.S|re.I)
        if m: self.tables[m.group(1)]["columns"][m.group(2)]["default"]=m.group(3).strip(); return True
        m=re.match(r"ALTER TABLE\s+(\w+)\s+ALTER COLUMN\s+(\w+)\s+SET NOT NULL",stmt,re.I)
        if m: self.tables[m.group(1)]["columns"][m.group(2)]["nullable"]=False; return True
        m=re.match(r"ALTER TABLE\s+(\w+)\s+ADD COLUMN\s+(.*)$",stmt,re.S|re.I)
        if m:
            mm=re.match(r"(?:IF NOT EXISTS\s+)?(\w+)\s+(INTEGER|TEXT|DOUBLE PRECISION|BIGINT)(.*)$",m.group(2),re.S|re.I)
            t=self.tables[m.group(1)]; cn=mm.group(1); rest=mm.group(3)
            if cn in t["columns"]: return True
            ty={"integer":"integer","text":"text","double precision":"double precision","bigint":"bigint"}[mm.group(2).lower()]
            d=re.search(r"DEFAULT\s+(\S+)",rest,re.I)
            t["columns"][cn]={"type":ty,"nullable":"NOT NULL" not in rest.upper(),"default":d.group(1) if d else None,"identity":False,"pos":len(t["columns"])+1}
            return True
    def feed(self, stmt):
        u=stmt.lstrip().upper()
        if u.startswith("CREATE TABLE"): self.create_table(stmt)
        elif u.startswith("CREATE UNIQUE INDEX") or u.startswith("CREATE INDEX"): self.create_index(stmt)
        elif u.startswith("ALTER TABLE"): self.alter(stmt)
        elif u.startswith("CREATE TRIGGER") or u.startswith("CREATE CONSTRAINT TRIGGER"):
            m=re.match(r'CREATE (?:CONSTRAINT )?TRIGGER\s+"?(\w+)"?\s+.*?\bON\s+"?(\w+)"?',stmt,re.S|re.I)
            self.triggers[m.group(1)]=m.group(2)
    def as_actual(self):
        for t in self.tables.values():
            # PK index is not an 'explicit' index in parity; unique-constraint indexes aren't either
            pass
        return {"schema":"emulated","server_version":"static","tables":self.tables,"triggers":self.triggers}

def build(include_sql_files=True, migrations=True, only_versions=None):
    from pg_migrations.postgres_migration_registry import POSTGRES_MIGRATIONS as M
    c=Cat()
    for s in stmts((ROOT/"database/postgres/postgres_schema_base.sql").read_text()): c.feed(s)
    for st in stmts((ROOT/"database/postgres/postgres_schema_base_additions.sql").read_text()): c.feed(st)
    if migrations:
        for m in sorted(M,key=lambda x:x.version):
            if only_versions is not None and m.version not in only_versions: continue
            mod=sys.modules[m.apply.__module__]
            for s in mod.MIGRATION_STATEMENTS: c.feed(s)
            for s in getattr(mod,"EXTRA_STATEMENTS",()): c.feed(s)
    if include_sql_files:
        from run_postgres_migrations_live import DEFAULT_SQL_FILES
        for f in DEFAULT_SQL_FILES:
            for s in stmts((ROOT/"database/postgres"/f).read_text()):
                if s.upper().startswith(("CREATE TRIGGER","CREATE UNIQUE INDEX","ALTER TABLE","CREATE INDEX")): c.feed(s)
    return c

def run(c):
    exp=par.load_expected(ROOT/"database/postgres/postgres_effective_schema_snapshot.json")
    f=par.compare(exp,c.as_actual()); return f, par.summarise(f)

def main():
    from collections import Counter
    f, summary = run(build())
    print("static parity:", summary)
    for x in f:
        if x["severity"] != "INFO":
            print(f"  {x['severity']:5} {x['kind']:18} {x['object']}  {x['message'][:140]}")
    return 1 if summary["ERROR"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
