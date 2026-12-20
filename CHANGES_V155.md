# V155 — sorting, admission-number permission, greeting, online counter, theme + offline fixes

## What changed
- **Offline notice removed for signed-in people.** Opening a page that was never saved now goes to the saved dashboard
  (`static/service-worker.js`, `static/js/offline/offline-login.js`, `templates/offline.html`). The "not opened on this device yet"
  text no longer appears; the offline page footer sits under the box.
- **Result downloads** (V154): unchanged; admin-granted `result.download` permission still applies.
- **Score Entry A–Z / Z–A.** `?sort=az|za|default` (server, works without JavaScript, unknown values ignored) plus a live
  "Sort students" select in the grid that keeps unsaved scores. Sorts by the on-screen name; default stays register order.
- **Admission / Register No. permission.** New grant `register.edit_admission_no` (stored in `result_workflow_permissions`,
  no migration). School Admin ticks it per assigned Class Teacher on *Admin → Result workflow permissions*; unticking revokes at
  once. Without it the field is read-only and other edits still save. Numbers must be unique **within a class**; the same number
  may exist in different classes (DB triggers already enforce this; friendly pre-checks added). Changes are audited
  (`student_admission_no_changed`). School Admin / Sub-Admin keep their existing right.
- **Greeting** is exactly `Welcome, James! Good Morning|Afternoon|Evening|Night` (no full stop), from the account's first name and
  the device's local time. Bands: Morning 05–11, Afternoon 12–16, Evening 17–20, Night 21–04.
- **Online-users counter.** Small circular button in the top bar (`partials/online_bubble.html`), Super Admin and School Admin only
  (Sub-Admins no longer see it). Click/tap opens the list of people online; refreshes live. Super Admin sees all schools (with school
  names); School Admin sees only their own school. Others get 403 from `/api/presence/online`.
- **Themes.** Fixed surfaces that ignored dark mode: result-style picker, billing-audit page (now theme-aware), roll-call / promote /
  notification / school-settings inline colours, and the Online/Offline connection chip (contrast was ~1.5:1, now >10:1). Super Admin's
  theme and text size are now saved to the account like everyone else's.

## Tests
`python tests/v155_requirements.py` (80 checks) and `python tests/v155_browser.py` (desktop + phone, greeting at 5 device times, live
counter, grid sorting, dark-theme persistence). The browser test serves React from a local bundle when the machine has no internet.
Old greeting-format assertions in V62 / V107 / V154 tests were updated. `v112_dark_audit`: 0 low-contrast pages (admin 109, teacher 104,
platform 35).

## Known, pre-existing (same failures on the V154 zip)
test_v149_behavior, test_v149_file_storage, v105, v107 (registrar enrolment), v112_enhancements, v112_browser, v113, v151, v61, v64, v71, v95, v96.
