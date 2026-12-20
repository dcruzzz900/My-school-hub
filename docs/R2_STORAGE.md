# Cloudflare R2 file storage (V149)

All uploads (logos, student/staff/parent photographs, signatures, staff documents, learning materials,
custom-field files) go through one storage layer (`file_storage/`). The database keeps only file names.

## Backends
- `STORAGE_BACKEND=local` (default): the same folders as before. Use for standalone/offline installs and Render staging.
- `STORAGE_BACKEND=r2`: a **private** Cloudflare R2 bucket. Flask serves every file after its own login and tenant checks.
  Do not enable a public bucket URL or custom public domain.

## Cloudflare setup
1. Create a bucket (private). 2. Create an R2 API token with *Object Read & Write* limited to that bucket.
3. In Render, set `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, and `R2_KEY_PREFIX` (e.g. `prod`).
See `R2_ENV.example`.

## Cut-over (nothing is deleted locally at any step)
1. `python scripts/storage_tool.py check` - proves credentials and bucket.
2. `python scripts/storage_tool.py migrate --dry-run`, then `migrate` - copies local files, read-back verified; safe to re-run.
3. Set `STORAGE_BACKEND=r2` with `STORAGE_LOCAL_FALLBACK=1`, deploy, test.
4. `python scripts/storage_tool.py verify` - every file the database references exists in R2.
5. Set `STORAGE_LOCAL_FALLBACK=0`.

## Behaviour
- Keys: `<prefix>/<namespace>/<file name>`; documents and materials add `<school id>/...` (and user id for staff documents).
- Content types are decided by the server from the extension; only PDFs and images open in the page, everything else downloads.
- Staff documents and materials must match their claimed type (PDF/Word/PowerPoint/image signatures).
- New file is stored before the database changes; the old file is deleted afterwards.
- R2 outage: file requests return 503 (Retry-After); PDFs build without the logo; uploads show an error and change nothing.

## Backups
`local_backup.py` covers local folders only. R2 data needs its own backup plan (for example a scheduled copy to a second bucket or provider) before production.

## Not yet verified
The R2 client was tested against a fake S3 client only. Run `check` against your real bucket first.
