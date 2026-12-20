"""PostgreSQL migrations: the engine (``postgres_migrations``, ``postgres_migration_ops``,
``postgres_migration_registry``) plus the numbered migrations (100-187).

One module per migration, each exposing ``migration()``. They are registered, in order,
in ``postgres_migration_registry`` (project root). Migration *checksums* are derived from
each module's ``MIGRATION_SOURCE`` string, never from its path or module name, so moving
these files does not affect databases where they were already applied.
"""
