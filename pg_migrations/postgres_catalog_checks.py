"""Shared, PostgreSQL-version-safe catalog queries and SQL for PostgreSQL migrations.

Why this module exists
----------------------
Several migrations verify the table they just created by comparing the *complete*
set of constraints with an expected set. Two catalog sources were used for that:

* ``information_schema.table_constraints`` - lists every NOT NULL column as a
  synthetic ``CHECK`` row (``<oid>_<oid>_<attnum>_not_null`` before PostgreSQL 18,
  ``<table>_<column>_not_null`` from PostgreSQL 18).
* ``pg_constraint`` - from PostgreSQL 18 stores NOT NULL constraints as real rows
  with ``contype = 'n'``.

Either way an exact-match comparison fails on a real server for any table that has
a NOT NULL column, although the schema is correct. NOT NULL is verified separately
through ``information_schema.columns.is_nullable`` in every migration, so the
constraint comparison must look only at named table constraints (p, u, f, c, x).
Nothing is weakened: primary, unique, foreign-key, check and exclusion constraints
are still compared exactly.
"""
from __future__ import annotations

# Same output columns as information_schema.table_constraints
# (constraint_name, constraint_type) so existing validation code is unchanged.
# One qmark parameter: the table name in the current schema.
TABLE_CONSTRAINTS_SQL = (
    "SELECT c.conname AS constraint_name, "
    "CASE c.contype WHEN 'p' THEN 'PRIMARY KEY' WHEN 'u' THEN 'UNIQUE' "
    "WHEN 'f' THEN 'FOREIGN KEY' WHEN 'c' THEN 'CHECK' WHEN 'x' THEN 'EXCLUDE' "
    "ELSE c.contype::text END AS constraint_type "
    "FROM pg_constraint c "
    "JOIN pg_class r ON r.oid = c.conrelid "
    "JOIN pg_namespace n ON n.oid = r.relnamespace "
    "WHERE n.nspname = current_schema() AND r.relname = ? AND c.contype <> 'n'"
)

# Canonical definition of the append-only guard used by every *_no_update /
# *_no_delete trigger. The first trigger argument is the error message.
# CREATE OR REPLACE makes it safe for each dependent migration to declare it, so no
# migration depends on another migration having committed first.
IMMUTABLE_ROW_FUNCTION_SQL = r'''CREATE OR REPLACE FUNCTION app_reject_immutable_row()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION '%', TG_ARGV[0] USING ERRCODE = '55000';
END;
$$'''
