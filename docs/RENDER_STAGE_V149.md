# V149 - Cloudflare R2 integration

Implemented: shared file-storage interface, local and R2 backends, fallback for migration, all upload/serve/delete/PDF paths converted,
upload content checks, `scripts/storage_tool.py` (check/migrate/verify), Render env wiring (default `local`), tests
(`tests/test_v149_file_storage.py`, `tests/v149_scenarios.py`). See `docs/R2_STORAGE.md`.

Not done: live R2 connection, data migration, Neon PostgreSQL production compatibility, Render production cutover.
Next: V150 - Neon compatibility acceptance, then production cutover.
