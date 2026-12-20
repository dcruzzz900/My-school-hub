"""Shared building blocks for the PostgreSQL-native migrations.

Nothing here touches SQLite startup. It exists so that two things which were
previously copy-pasted (or only declared in a single migration) have ONE
reviewed definition:

* ``IMMUTABLE_ROW_FUNCTION_SQL`` - the trigger function behind every
  append-only / immutable-record guard.  It was declared only inside migration
  100, so any migration that installed an immutability trigger silently
  depended on 100 having succeeded.  Each dependent migration now (re)declares
  it, idempotently, immediately before it creates its triggers.  The body is
  byte-identical to the one in ``database/postgres/postgres_immutability_triggers.sql``.

* ``TABLE_CONSTRAINTS_SQL`` / ``NOT_NULL_FILTER`` - catalog queries that return
  only *declared* table constraints (PRIMARY KEY / UNIQUE / FOREIGN KEY /
  CHECK).  PostgreSQL also reports NOT NULL columns as constraints:
  ``information_schema.table_constraints`` lists them as ``CHECK`` rows on every
  version, and PostgreSQL 18 additionally stores them in ``pg_constraint`` with
  ``contype = 'n'``.  Validators that compare the *complete* constraint set with
  an expected set therefore rejected correct tables on PostgreSQL 18.
"""
from __future__ import annotations

IMMUTABLE_ROW_FUNCTION_SQL = r'''CREATE OR REPLACE FUNCTION app_reject_immutable_row()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '%', TG_ARGV[0] USING ERRCODE = '55000';
END;
$$'''

# For pg_constraint queries: PostgreSQL 18 stores NOT NULL as contype 'n'
# (the value does not exist on older servers, so the predicate is harmless there).
NOT_NULL_FILTER = " AND contype <> 'n'"

# For information_schema.table_constraints queries.  A CHECK row is a real
# constraint only when pg_constraint has a matching contype 'c' entry; the
# NOT NULL pseudo-rows (any server version) have no such entry.
TABLE_CONSTRAINTS_SQL = (
    "SELECT constraint_name, constraint_type FROM information_schema.table_constraints "
    "WHERE table_schema = current_schema() AND table_name = ? "
    "AND NOT (constraint_type = 'CHECK' AND NOT EXISTS ("
    "SELECT 1 FROM pg_catalog.pg_constraint pc "
    "JOIN pg_catalog.pg_namespace pn ON pn.oid = pc.connamespace "
    "WHERE pc.conname = constraint_name AND pn.nspname = constraint_schema AND pc.contype = 'c'))"
)
