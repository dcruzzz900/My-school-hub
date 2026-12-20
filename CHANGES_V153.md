# V153 – dashboards, charts, score permissions, My Classes

**Staff statistics** – `staff_statistics()` is the single definition (active, not deleted, account active; admin / sub-admin / teacher roles; one school). Total Staff + male + female (and "no gender recorded") on Admin, Principal, Vice Principal, Exam Officer, Registrar (and Super Admin, platform-wide). Reports → Analytics now uses the same definition.

**Charts** – `static/js/sh-charts.js` rewritten as one measured-layout engine (line / bars / grouped): wrapped labels, never truncated; value labels get their own width; scrolls inside the panel with a fixed Y axis; HTML legend; redraws on resize / text-size change; "View as table". `chart-kit.js` brings the same label wrapping, value labels, scroll and count-bearing legends to the Chart.js charts; `charts.py` (server SVG) sizes from content and no longer slices labels. Styles in `static/css/charts.css`.

**Enrolment by Class** – grouped Boys / Girls / Total per class, in school order (`class_order.py`: SS1 Science 1 … SS3 Commercial; other schools' classes sort sensibly). Total = Boys + Girls; students without a recorded gender are reported, not hidden. Used on Admin, Principal/VP/teacher dashboards, Reports → Analytics, Admin Analytics, Registrar.

**Score permissions** – `score_write_denial()` is the one rule: only the teacher assigned to the subject in that class can write. Enforced in `save_score`, the form POST, the JSON row API and CSV import. Admin / Sub-Admin / Principal / VP / Exam Officer are view-only unless assigned. `/scores/overview` (new) lists every class × subject for the term; rows open a read-only score page. Lock / approval rules unchanged.
  An admin or sub-admin can still approve "apply offline version" for an open score conflict, even for a subject they are not assigned: the replay carries a server-side, per-conflict stamp honoured only for that exact class, subject and student (`_approved_conflict_override`). It grants nothing else.

**My Classes** – new Teacher Quick Access tile → existing `/my-class`. The page now lists the classes assigned to the signed-in teacher (Form Teacher and/or subject teacher), live from the database, with Register / Roll Call (form classes) and Enter-scores links (assigned subjects). No new page.

Tests: `tests/v153_dashboard_scores_scenarios.py`, `tests/v153_browser.py` (Chromium at 1366 / 820 / 390 px).
