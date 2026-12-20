# V148 — Render staging deployment scaffold

## Implemented

- Added `render.yaml` Blueprint for a Render Python web service.
- Added persistent disk mounted at `/var/data` and mapped through the existing `DATA_DIR` support.
- Added production cookie/security environment settings and Render-generated `SECRET_KEY`.
- Configured Gunicorn with one worker/eight threads for SQLite staging and `/healthz` health checks.
- Disabled automatic deploys by default so a reviewed commit is required.
- Added `docs/RENDER_DEPLOYMENT.md` with deployment, bootstrap, validation, rollback, Neon and R2 go-live gates.
- Added a focused contract test for the Blueprint and deployment guide.

## Explicitly not enabled

- Neon PostgreSQL runtime: withheld because the project's own PostgreSQL migration guide says full application compatibility and acceptance testing remain incomplete.
- Cloudflare R2: not wired into upload/download routes in this stage. Current local file paths remain in use and are protected by the Render persistent disk for staging only.
- Production data migration: not performed; no external database credentials or service access were supplied.

## Validation

- `python -m pytest -q tests/test_render_deployment_contract.py` — 2 passed.

## Next stage

Build the common file-storage interface and inventory/convert all application upload, download, delete, preview and PDF image access paths to support Cloudflare R2 while preserving local storage for offline/standalone installations. Then continue the PostgreSQL compatibility and live Neon acceptance work before production cutover.
