# Commit series on top of v150c (5 commits)

| # | Patch | What it contains | Tested on its own |
|---|---|---|---|
| 1 | 0001 | `.gitignore` (instance/, *.db, WAL files, reports, caches) | n/a |
| 2 | 0002 | Neon live-run remediation: 28 migrations, baseline additions, parity tooling, 10 tests, notes (48 files) | PG tests 831 pass |
| 3 | 0003 | Four PostgreSQL runtime fixes: `BEGIN IMMEDIATE`, `close()` rollback, `last_insert_rowid`, `COLLATE NOCASE` + integration report | PG tests 846 pass, v64/v65 SQLite scenarios pass |
| 4 | 0004 | `tools/provision_postgres.py`, tests, `PROVISIONING.md`, examples, `db.py` message | PG tests 892 pass, v64/v65 pass |
| 5 | 0005 | SQLite WAL/busy_timeout, lock retry, indexes, atomic backups, background PDFs, docs, tests | PG 892 pass, 33 unit + 66 end-to-end checks pass |

Applying all five reproduces the delivered v150f tree byte for byte (checked with `git am` on a clean v150c, then `diff -r`).

## Apply

Your working tree must be exactly v150c (the uploaded zip) at the starting commit. If you already committed files
from my earlier v150d / v150e / v150f zips, first `git reset --hard <the v150c commit>`.

```bash
git checkout -b neon-provisioning-and-sqlite-hardening
git am 0001-*.patch 0002-*.patch 0003-*.patch 0004-*.patch 0005-*.patch
git log --oneline
```

The patches carry a placeholder author (`My School Hub <dev@myschoolhub.invalid>`). To commit as yourself:
`git am --committer-date-is-author-date ...` then `git rebase -r <v150c commit> --exec 'git commit --amend --reset-author --no-edit'`,
or simply `git am` and later `git filter-branch`/`git rebase` as you prefer.

`git am` prints two harmless whitespace warnings (a trailing space in a docs table header, a blank line at the end of one file).

## Never commit
`instance/` (school.db, secret_key.txt, backups/, pdf_jobs/), `provisioning_reports/`, `*.db`, `-wal`/`-shm` files, `__pycache__/`.
Commit 1 ignores all of these.
