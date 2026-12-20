# Persistent disk: fresh SQLite database on `/var/data`

## What changed (v150h)
* `persistent_storage.py` (new): on Render (`RENDER=true`) or with `REQUIRE_PERSISTENT_DISK=1` the app **refuses to start**
  unless `DATA_DIR` is on the mounted disk (`PERSISTENT_MOUNT_PATH`, default `/var/data`), the mount is a real mount point,
  and the directory is writable. It never creates the mount path itself.
* `db.py`: `INSTANCE_DIR` comes from that guard; refuses `init_db(reset=True)` while persistence is required; refuses to
  silently create an empty `school.db` if an earlier run had initialised one that is now missing (override: `ALLOW_DB_REINIT=1`
  for one boot); logs the DB path, table count and boot number at startup.
* `db_failover.py`: the PostgreSQL-to-SQLite automatic fallback is **off by default** where persistence is required.
* `/readyz` also reports `storage.persistent_required`, `db_present`, `boot_count` (no paths).
* `render.yaml`: `REQUIRE_PERSISTENT_DISK=1`, `PERSISTENT_MOUNT_PATH=/var/data`, disk `sizeGB: 2` (matches the live disk).
* `scripts/verify_persistent_disk.py`, `tests/test_persistent_storage.py`, `production_check.py` and `.gitignore` (new/updated).
* Schema and migrations are untouched: a fresh database is built by the app's existing migrations.

## Deploy
1. Dashboard > service > **Environment**: confirm `DATA_DIR=/var/data`, `SKIP_DEMO_SEED=1`, `STORAGE_BACKEND=local`,
   `SQLITE_WAL=1`, `REQUIRE_PERSISTENT_DISK=1`. Do **not** set `DATABASE_URL`. Dashboard > **Disks**: disk mounted at `/var/data`.
2. Remove `instance/` from the repository before pushing (the original zip contained `instance/secret_key.txt` and an old
   backup). The new `.gitignore` keeps it out. If you pushed the old one, set a `SECRET_KEY` env var (the blueprint already
   generates one) and treat the committed key as burned.
3. Push the code and deploy. First boot creates `/var/data/school.db` with the full schema. Look in **Logs** for
   `SQLite ready at /var/data/school.db (new, 113 tables, boot #1)`.
4. Open **Shell** and run:
   ```
   python production_check.py
   python scripts/verify_persistent_disk.py preflight
   python scripts/verify_persistent_disk.py init
   python scripts/verify_persistent_disk.py write
   ```
5. **Restart** the service (Manual Deploy > Restart service, or any deploy), then in Shell:
   ```
   python scripts/verify_persistent_disk.py verify
   python scripts/verify_persistent_disk.py cleanup
   ```
   Every line must say `PASS`.
6. Create the first Super Admin (demo seeding is off, so there are no default accounts):
   `python create_super_admin.py`, then log in at `/platform/login`.
7. `https://<your-service>/readyz` should show `"database":"ok"` and `"persistent_required":true`.

## If the service will not start
Logs show `PersistentStorageError: ...` with the fix:
* *DATA_DIR is not set* / *not on the persistent disk mount*: set `DATA_DIR=/var/data`.
* *`/var/data` is not a mounted disk*: attach the disk (Dashboard > Disks, mount path `/var/data`).
* *existed on an earlier run but is now missing*: the disk came back without `school.db`. Restore from `/var/data/backups`
  or the Render disk snapshot; set `ALLOW_DB_REINIT=1` for one boot only if you really want an empty database, then remove it.

## Notes
* A service with a disk runs a single instance and has a short downtime during each deploy (Render limitation).
* Disks cannot be shrunk. Keep `sizeGB: 2` unless you intend to grow it.
* WAL files (`school.db-wal`, `-shm`) live beside the database on the disk. Back up with the app's backup tools, not by copying `school.db` alone.
