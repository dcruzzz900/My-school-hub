#!/usr/bin/env python3
"""Read-only production configuration checks. Does not modify the database."""
import os, sys

errors=[]; warnings=[]
if not os.environ.get('SECRET_KEY'):
    warnings.append('SECRET_KEY is not explicitly set; configure a stable Railway SECRET_KEY before production.')
if os.environ.get('SKIP_DEMO_SEED','0') != '1':
    warnings.append('SKIP_DEMO_SEED is not 1; verify that demo seeding is intentionally disabled in production.')
try:
    import persistent_storage
    if persistent_storage.persistence_required():
        persistent_storage.validate_data_dir()
        print('Persistent disk: OK (%s is a mounted, writable disk)' % os.environ.get('DATA_DIR'))
except Exception as exc:      # PersistentStorageError, or an import problem
    errors.append('Persistent disk check failed: %s' % exc)
if os.environ.get('DATA_DIR') and not os.path.isdir(os.environ['DATA_DIR']):
    warnings.append(f"DATA_DIR does not currently exist: {os.environ['DATA_DIR']}")
if os.environ.get('FLASK_ENV') == 'development':
    warnings.append('FLASK_ENV=development; do not use development settings in production.')
backend = (os.environ.get('STORAGE_BACKEND') or 'local').strip().lower()
if backend == 'r2':
    missing = [n for n in ('R2_ACCESS_KEY_ID','R2_SECRET_ACCESS_KEY','R2_BUCKET') if not os.environ.get(n)]
    if not (os.environ.get('R2_ACCOUNT_ID') or os.environ.get('R2_ENDPOINT_URL')): missing.append('R2_ACCOUNT_ID')
    if missing: errors.append('STORAGE_BACKEND=r2 but missing: ' + ', '.join(missing))
    if os.environ.get('STORAGE_LOCAL_FALLBACK') == '1': warnings.append('STORAGE_LOCAL_FALLBACK=1: turn it off once storage_tool.py verify passes.')
elif backend == 'local':
    warnings.append('STORAGE_BACKEND=local: uploads live on this server disk only (fine for staging/standalone; use r2 for production).')
else:
    errors.append('STORAGE_BACKEND must be local or r2.')
print('PRODUCTION CONFIG CHECK')
for x in errors: print('ERROR:', x)
for x in warnings: print('WARNING:', x)
print('Status:', 'FAIL' if errors else ('WARNING' if warnings else 'PASS'))
raise SystemExit(1 if errors else 0)
