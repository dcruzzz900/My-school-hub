# V154 - Super Admin navigation, result-download permissions, footer, online users, greetings

Built on v153. Existing features, data, authentication and permissions are unchanged. No database migrations and no new tables in
school.db / PostgreSQL.

## 1. Super Admin sidebar
Cause: on tablets/phones the dimmed overlay (z-index 1000) sat above the Super Admin sidebar (z-index 50), so every tap hit the overlay.
Fixed in `static/css/platform-nav.css`. New collapsible submenus (`templates/partials/platform_nav.html`, `static/js/platform-nav.js`) link only to
existing pages, plus the new Online Users page. Active item highlighted; Escape / tap-outside close the drawer; drawer reset on back/forward.

## 2. Result downloads
Allowed: School Admin, Principal, Vice Principal (always) and other key office holders ONLY when the School Admin ticks
"Download / print results" on /admin/result-permissions (stored as the `result.download` grant in the existing permissions table).
Teachers with only teaching roles can never download, even if ticked. Sub-Admins need the explicit grant.
Enforced centrally in `app.py::_guard_result_downloads` (403 + `X-Download-Policy: denied`) on 13 routes; buttons hidden in templates;
print stylesheet hides result pages for users who may not download. Teachers keep result entry and on-screen viewing.
Emailing results is unchanged (not a download).

## 3. Copyright footer
"© 2026 GOVERNMENT SECONDARY SCHOOL GONIN GORA. All rights reserved" - `partials/copyright_footer.html` in `base.html` (all pages that extend it),
inside the fitted result sheets (`_result_sheet.html`, `_cumulative_sheet.html`, so the one-page layout engine accounts for it),
broadsheet print, offline and billing-audit pages.

## 4. Online users
`presence.py` / `presence_routes.py`: one row per person in `presence.sqlite` (in the data directory), heartbeat every ~30 s from `static/js/presence.js`
plus throttled page-view activity; timeout `ONLINE_TIMEOUT_SECONDS` (default 120, 30..3600). Super Admin: platform total + per-school counts
(`/platform/online-users`, dashboard card). School Admin / Sub-Admin: own school only (school taken from the session). Live updates without reload.
Limitation: shared by workers on one server; multi-server deployments need a shared store.

## 5. Greetings
`greeting.py`: morning 05:00-11:59, afternoon 12:00-17:59, night 18:00-04:59. "Welcome, <first name>! Good morning." Name from the signed-in account
(titles skipped); the browser applies the device's local time (works offline).

## Tests
New: `tests/v154_permissions_presence_greetings.py` (HTTP, 94 checks), `tests/v154_browser_scenarios.py` (Chromium, 33 checks).
Updated to the new contract: v61 (nav), v62 (form-teacher print blocked, greeting), v107 (greeting), v116 (online list shows staff names).
All other existing scripts give the same results as v153 (a number of scripts already fail on v153; none newly).
