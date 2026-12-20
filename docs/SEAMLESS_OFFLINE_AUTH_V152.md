# V152 - Seamless offline authentication

Sign in once, online. After that the device remembers the person: the app opens offline without a sign-in screen, and when the connection
returns the session is validated by the school server and waiting changes are sent - no password prompts, no offline-mode banners.

## How it works
| Piece | What it is | Where |
|---|---|---|
| Remembered server session | The existing signed, **HttpOnly**, persistent (30-day, sliding) Flask session cookie. Page scripts cannot read it. | `app.py` (unchanged) |
| Offline key | A random AES-GCM key **made on the device**, `extractable: false` (JavaScript can use it, never read or export it), kept in IndexedDB. Encrypts waiting changes and saved pages. No password is derived from or stored. | `offline-core.js` `deviceEnroll` |
| Password at sign-in | Never stored or carried to the next page. The sign-in page prepares the key bundle (key wrapped with the password + a non-extractable copy) straight into IndexedDB; after the **server confirms who signed in**, that person adopts it (single use, 2 min). This keeps shared-device offline password sign-in working without any plain-text password in browser storage. | `prepareEnrollment` / `adoptEnrollment` |
| Offline access stamp | `verifiedAt:<fingerprint>` is written each time the server says "signed in". The worker and the page serve a person's data offline only while it is within `OFFLINE_WINDOW_DAYS` (default 7). | `service-worker.js` `accessOk` |
| Opening offline | A remembered person with valid access is taken straight to their dashboard: the start URL and `/login` itself never show a sign-in form. | `service-worker.js` |
| Back online | The server is the judge. `/api/sync/session` applies the same rules as every protected page (account active, school active/not suspended/archived, tenant matches). If it says the person is no longer allowed - or a protected page redirects to sign-in and the session is gone - their offline access ends: stamp cleared, saved pages deleted. | `offline_sync.py`, `app.py`, `service-worker.js` |
| Waiting changes | Never thrown away when access ends. They stay encrypted and are sent after the person signs in again (same fingerprint = same key). | `forgetAccess` |
| Sign-out | Ends offline access. Offline sign-out is remembered and completed on the server as soon as it is reachable (single-flight, before any new sign-in). | `flushSignout` |
| Tenant isolation | Keys, saved pages, queue entries and access stamps are per person-and-school fingerprint; the worker serves only the active person's data and checks the server's tenant tag. Unchanged and now covered by more tests. | |

## What is intentionally still possible
* **Password-protected profiles** (created by signing in with a password) still lock on sign-out; on a shared device the same person can sign in offline with their password, exactly as before - just with no banner and no prompt. A *revoked* person loses that route too.
* A rare **recovery prompt** remains for one situation only: an older password-protected key is locked **and** changes made with it are still waiting. Opening them needs that password; replacing the key would destroy them.
* `OFFLINE_IDLE_LOCK_MINUTES` (default `0` = off) lets a school opt in to locking idle offline devices.

## Trade-off to be aware of
Without a password gate, anyone who can use the unlocked phone/browser profile can open that person's remembered offline data until the offline window
ends or the person signs out - the same property as any "stay signed in" app. Mitigations: non-extractable keys, HttpOnly cookie, 7-day offline window,
server-side revocation applied the moment the device reconnects, and sign-out ending access. Use the device screen lock, and lower
`OFFLINE_WINDOW_DAYS` for stricter schools.

## Tests
```
node tests/js/seamless_auth_test.js            # key, hand-off (no password stored), access ending, sign-out
node tests/js/service_worker_test.js           # offline entry, window expiry, revocation, tenant isolation
python tests/v152_seamless_auth_scenarios.py   # cookie properties, server-side revocation rules, isolation
python tests/v152_seamless_e2e.py              # real Chromium: one sign-in -> closed browser -> offline -> auto-sync -> revoke -> sign-out
python tests/test_seamless_auth_contract.py    # no password in storage, no password dialog in the normal flow
```

## Fix: "You don't have access to that teacher timetable" appearing on unrelated pages
The silent offline download follows every link of every page it saves, including pages a teacher may not open (other teachers' timetables).
The server refused those with a flashed message stored in the session cookie, which then appeared on the next page the person actually opened; the crawl's
parallel responses could also overwrite the cookie and change a form's security token ("That page was open too long or changed").
Crawl requests now carry `X-SH-Prepare: 1` and the server never sets the session cookie on a response to such a request
(`_PrepareLeavesSessionAlone` in `app.py`). Covered by `tests/v152_seamless_auth_scenarios.py` (section 4) and `tests/js/service_worker_test.js`.
