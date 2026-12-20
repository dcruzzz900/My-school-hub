# V151 - Service Worker / offline hardening

Additive change on top of V113-V118. IndexedDB (`sh-offline-v1`, same stores), the Flask routes and the database schema are unchanged.

## What changed
| Area | Change |
|---|---|
| Versioning | Worker cache version = hash of every `/static` file, stamped by the Flask route (`__SH_BUILD__`). No hand-bumped number. Page caches keep their own format version, so a worker update never drops people's cached pages. |
| Updates | First install activates at once. An UPDATE waits; the page shows a dismissible "new version ready" note; only "Update now" (`SKIP_WAITING`) activates it and reloads once. Closing every tab also activates it. IndexedDB is never touched. |
| Install | Static files are fetched with `cache: 'reload'` so an old HTTP-cached file can't land in the new cache. |
| Strategies | Shell / CSS / JS / fonts / images: cache-first + revalidate. Pages: network-first (4 s) then the person's encrypted copy. Read-only JSON allow-list (`/api/dashboard/analytics`, `/api/preferences`) and tenant images (`/school-logo`, staff/student photos): network-first then the person's encrypted copy. Writes are never handled by the worker. |
| Start URL | `/?source=pwa` and `/` open the cached dashboard offline; tracking params are not part of cache keys. |
| Storage | Per-person page cap (700, oldest evicted), quota-error eviction + retry, `STORAGE_LOW` message, `navigator.storage.persist()`, free-space check before queueing. |
| Background Sync | `sync` tag `sh-sync` (and `periodicsync`) run the same engine as the pages (`importScripts` of `offline-core.js`). Fallback everywhere else: page start, reconnect, focus, `pageshow`, jittered timer that slows while offline. |
| Queue safety | Entries carry a revision; a send only deletes/updates the revision it sent. An edit after an attempt gets a NEW change id. One sender at a time across tabs + worker (IndexedDB lease, atomic). Identical waiting submissions are stored once. |
| Retry | Exponential back-off with jitter (never longer than the documented step), `Retry-After` honoured (capped 15 min). |
| Detection | Connection check needs our server's JSON `{ok:true}` (captive portals are not "online"). |
| Server | A change id is claimed (`processing`) before the route runs: concurrent same-id requests get 503 + `Retry-After`, stale claims expire after 60 s. Attendance replays are compared with the server state: same values auto-resolve, a different state recorded meanwhile becomes an `attendance_conflict` (Sync Center: Keep server / Use mine as an audited correction). Roll-call form carries `base_version`. |
| Isolation | Version bookkeeping is per person; caches/queue/keys already per person+school+tenant fingerprint (unchanged, now covered by tests). |

## Behaviour changes to be aware of
* A roll call replayed when attendance for that class/day already exists used to fail with 422 "already recorded". It now resolves automatically if the values are identical, otherwise it is parked as a conflict. (`v113_offline_scenarios.py` assertions updated accordingly.)
* `OFFLINE_VERSION` is `v151`: every person prepares their pages once more after the upgrade.
* Any change to a static file now produces a new worker and a fresh static cache (full static re-download, ~1 MB).

## Tests
```
node tests/js/offline_core_test.js            # existing engine tests
node tests/js/offline_core_v151_test.js       # engine hardening
node tests/js/service_worker_test.js          # real worker in a sandbox (Cache API, IndexedDB, WebCrypto)
python tests/v151_sync_scenarios.py           # server: claim/race, attendance, tenant isolation, build stamp
python tests/v151_sw_e2e.py                   # real Chromium: restart, lost reply, 2-device conflict, SW upgrade, Background Sync
python tests/v113_offline_scenarios.py ; python tests/v113_offline_e2e.py ; python tests/v118_conflict_scenarios.py
```
