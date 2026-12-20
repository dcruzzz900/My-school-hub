"""Automated SQLite backup + recovery: snapshots, WAL consistency, verification, R2 upload, retention, restore/rollback,
maintenance gate, and the single-instance scheduler.  unittest-based (pytest runs it too):

    python -m unittest tests.test_backup_recovery -v
"""
import datetime as dt
import hashlib
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import backup_restore as br          # noqa: E402
import backup_scheduler as sched     # noqa: E402
import backup_service as bs          # noqa: E402
from fake_r2_backup import FakeR2    # noqa: E402

KEY_ID, SECRET = "AKIAFAKEKEYID123456", "s3cr3t-ValUe-do-not-leak-9876"
UTC = dt.timezone.utc
CODE_SCHEMA = (10, {"step_a", "step_b", "step_c"})


# ---------------------------------------------------------------------------------------------- helpers
def make_db(path, rows=40, wal=True, version=5, steps=("step_a", "step_b")):
    c = sqlite3.connect(path)
    if wal:
        c.execute("PRAGMA journal_mode=WAL")
    c.execute("CREATE TABLE schools (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("CREATE TABLE students (id INTEGER PRIMARY KEY, name TEXT)")
    c.execute("CREATE TABLE marks (id INTEGER PRIMARY KEY, v TEXT)")
    c.execute("CREATE TABLE schema_version (version INTEGER)")
    c.execute("CREATE TABLE schema_steps (name TEXT PRIMARY KEY)")
    c.execute("INSERT INTO schema_version VALUES (?)", (version,))
    c.executemany("INSERT INTO schema_steps VALUES (?)", [(s,) for s in steps])
    c.execute("INSERT INTO schools (name) VALUES ('Alpha'), ('Beta')")
    c.execute("INSERT INTO users (name) VALUES ('u1')")
    c.executemany("INSERT INTO students (name) VALUES (?)", [(f"s{i}",) for i in range(rows)])
    c.executemany("INSERT INTO marks (v) VALUES (?)", [(os.urandom(200).hex(),) for _ in range(rows)])
    c.commit()
    c.close()


def count(path, table="students"):
    c = sqlite3.connect(path)
    try:
        return c.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    finally:
        c.close()


def file_sha(path):
    return hashlib.sha256(open(path, "rb").read()).hexdigest()


class Clock:
    """Deterministic clock; every call moves one second so same-second names never collide."""
    def __init__(self, start=dt.datetime(2026, 3, 1, 2, 0, 0, tzinfo=UTC)):
        self.now = start

    def __call__(self):
        self.now += dt.timedelta(seconds=1)
        return self.now


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="bk_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = os.path.join(self.tmp, "school.db")
        make_db(self.db)
        self.fake = FakeR2()
        br.GATE.release()
        self.addCleanup(br.GATE.release)

    def manager(self, remote=True, clock=None, **cfg):
        r2 = bs.R2Settings("https://abc123.r2.cloudflarestorage.com", "bkt", "db-backups/", KEY_ID, SECRET) if remote else None
        bs.register_secrets(KEY_ID, SECRET)
        config = bs.BackupConfig(db_path=self.db, backup_dir=os.path.join(self.tmp, "backups", "sqlite"), r2=r2, min_free_bytes=0, **cfg)
        store = bs.R2BackupStore(self.fake, "bkt", "db-backups/") if remote else None
        return bs.BackupManager(config, store=store, clock=clock or Clock(), sleep=lambda s: None)

    def run_ok(self, m, kind="manual"):
        r = m.run_backup(kind)
        self.assertTrue(r["ok"], r)
        return r


# ---------------------------------------------------------------------------------------------- 1. creation + verification
class SnapshotTests(Base):
    def test_backup_is_named_timestamped_verified_and_checksummed(self):
        m = self.manager(remote=False)
        r = self.run_ok(m)
        self.assertRegex(r["name"], r"^school_backup_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}\.sqlite$")
        path = m.path(r["name"])
        man = json.load(open(path + ".json"))
        self.assertEqual(man["sha256"], file_sha(path))                       # independent hash agrees
        self.assertEqual(man["size_bytes"], os.path.getsize(path))
        self.assertEqual(man["integrity"], "ok")
        self.assertEqual(man["page_size"] * man["page_count"], man["size_bytes"])
        self.assertEqual(man["counts"], {"schools": 2, "users": 1, "students": 40})
        self.assertEqual(count(path), 40)
        self.assertEqual(sqlite3.connect(path).execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual([f for f in os.listdir(m.cfg.backup_dir) if f.endswith(".partial")], [])

    def test_wal_content_is_included_but_a_plain_file_copy_misses_it(self):
        w = sqlite3.connect(self.db)
        w.execute("PRAGMA journal_mode=WAL")
        w.execute("PRAGMA wal_autocheckpoint=0")                # keep everything in the -wal file
        w.executemany("INSERT INTO students (name) VALUES (?)", [(f"wal{i}",) for i in range(500)])
        w.commit()
        self.assertGreater(os.path.getsize(self.db + "-wal"), 0, "the test needs uncheckpointed WAL frames")
        naive = os.path.join(self.tmp, "naive.db")
        shutil.copyfile(self.db, naive)                         # what a careless backup does
        self.assertLess(count(naive), 540, "a plain copy of the main file must lose WAL-only data (this is why we use the backup API)")
        m = self.manager(remote=False)
        r = self.run_ok(m)
        self.assertEqual(count(m.path(r["name"])), 540)         # the online backup has every committed row
        self.assertEqual(sqlite3.connect(m.path(r["name"])).execute("PRAGMA journal_mode").fetchone()[0], "delete")   # one self-contained file
        w.close()

    def test_backup_is_a_consistent_snapshot_while_writers_keep_committing(self):
        c = sqlite3.connect(self.db)
        c.execute("CREATE TABLE a (id INTEGER PRIMARY KEY)")
        c.execute("CREATE TABLE b (id INTEGER PRIMARY KEY)")
        c.commit()
        c.close()
        stop, latencies, committed = threading.Event(), [], [0]

        def writer():
            w = sqlite3.connect(self.db, timeout=30, isolation_level=None)
            while not stop.is_set():
                t = time.monotonic()
                w.execute("BEGIN IMMEDIATE")
                w.execute("INSERT INTO a DEFAULT VALUES")
                w.execute("INSERT INTO b DEFAULT VALUES")        # both rows or neither: a torn snapshot would show a != b
                w.execute("COMMIT")
                latencies.append(time.monotonic() - t)
                committed[0] += 1
                time.sleep(0.001)
        th = threading.Thread(target=writer, daemon=True)
        th.start()
        time.sleep(0.2)
        m = self.manager(remote=False)
        try:
            for _ in range(6):
                before = committed[0]
                r = self.run_ok(m)
                path = m.path(r["name"])
                self.assertEqual(count(path, "a"), count(path, "b"), "snapshot split a transaction")
                self.assertGreaterEqual(count(path, "a"), before, "snapshot missed rows committed before it started")
        finally:
            stop.set()
            th.join(5)
        self.assertGreater(committed[0], 50, "writer made no progress during the backups")
        self.assertLess(max(latencies), 5.0, "a backup blocked the writer")

    def test_corrupt_live_database_never_produces_a_backup(self):
        c = sqlite3.connect(self.db)
        c.execute("PRAGMA journal_mode=DELETE")
        c.executemany("INSERT INTO marks (v) VALUES (?)", [(os.urandom(900).hex(),) for _ in range(1500)])
        c.commit()
        c.close()
        with open(self.db, "r+b") as fh:                         # trash a page in the middle of the table
            fh.seek(4096 * 40)
            fh.write(b"\xff" * 4096)
        m = self.manager(remote=False)
        r = m.run_backup("manual")
        self.assertFalse(r["ok"], r)
        self.assertEqual([f for f in os.listdir(m.cfg.backup_dir) if f.startswith("school_backup_")], [], "a bad backup was kept")
        self.assertEqual(m.status.read()["last_failure"]["stage"], "snapshot")

    def test_low_disk_space_aborts_before_touching_anything(self):
        m = self.manager(remote=False)
        m.cfg.min_free_bytes = 10 ** 18
        before = file_sha(self.db)
        r = m.run_backup("manual")
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "preflight")
        self.assertEqual(file_sha(self.db), before)
        self.assertEqual([f for f in os.listdir(m.cfg.backup_dir) if f.startswith("school_backup_")], [])

    def test_missing_database_is_reported_not_created(self):
        os.remove(self.db)
        for ext in ("-wal", "-shm"):
            if os.path.exists(self.db + ext):
                os.remove(self.db + ext)
        m = self.manager(remote=False)
        self.assertEqual(m.run_backup("manual")["stage"], "preflight")
        self.assertFalse(os.path.exists(self.db), "a backup must never create an empty database")

    def test_concurrent_backups_do_not_overlap(self):
        m1, m2 = self.manager(remote=False), self.manager(remote=False)
        lock = m1.operation().__enter__()
        try:
            self.assertEqual(m2.run_backup("manual")["stage"], "busy")
        finally:
            lock.__exit__(None, None, None)
        self.assertTrue(m2.run_backup("manual")["ok"])


class VerificationTests(Base):
    def snap(self):
        m = self.manager(remote=False)
        return m, m.path(self.run_ok(m)["name"])

    def test_truncated_zero_garbage_and_flipped_files_are_rejected(self):
        m, good = self.snap()
        good_report = bs.inspect_backup(good)
        self.assertEqual(good_report["problems"], [])
        cases = {}
        cases["truncated"] = good + ".t"
        data = open(good, "rb").read()
        open(cases["truncated"], "wb").write(data[: len(data) // 2])
        cases["zero"] = good + ".z"
        open(cases["zero"], "wb").close()
        cases["garbage"] = good + ".g"
        open(cases["garbage"], "wb").write(os.urandom(20000))
        cases["flipped"] = good + ".f"
        flipped = bytearray(data)
        for i in range(4096 * 2, 4096 * 2 + 200):
            flipped[i] ^= 0xFF
        open(cases["flipped"], "wb").write(bytes(flipped))
        for name, p in cases.items():
            rep = bs.inspect_backup(p, expected_sha256=good_report["sha256"], expected_size=good_report["size_bytes"])
            self.assertTrue(rep["problems"], f"{name} was accepted")

    def test_checksum_size_and_required_table_checks(self):
        m, good = self.snap()
        self.assertTrue(bs.inspect_backup(good, expected_sha256="0" * 64)["problems"])
        self.assertTrue(bs.inspect_backup(good, expected_size=1)["problems"])
        self.assertTrue(any("missing required tables" in p for p in bs.inspect_backup(good, required_tables=("schools", "nope"))["problems"]))


# ---------------------------------------------------------------------------------------------- 2. R2 upload
class UploadTests(Base):
    def test_backup_is_uploaded_and_confirmed_with_checksum_metadata(self):
        m = self.manager()
        r = self.run_ok(m)
        self.assertEqual(self.fake.names(), [r["name"]])
        obj = self.fake.objects[("bkt", "db-backups/" + r["name"])]
        man = json.load(open(m.manifest_path(r["name"])))
        self.assertEqual(obj["Metadata"]["sha256"], man["sha256"])
        self.assertEqual(man["upload_status"], "confirmed")
        self.assertEqual(man["status"], "verified")
        self.assertEqual(man["r2_key"], "db-backups/" + r["name"])
        self.assertIn(("bkt", "db-backups/" + r["name"] + ".json"), self.fake.objects)        # manifest copy in R2
        self.assertEqual(hashlib.sha256(obj["Body"]).hexdigest(), man["sha256"])
        self.assertIn("head", self.fake.calls)                                                # the upload was confirmed, not assumed

    def test_every_object_name_stays_under_the_configured_prefix(self):
        m = self.manager()
        self.run_ok(m)
        self.assertTrue(all(k.startswith("db-backups/") for (_, k) in self.fake.objects))

    def test_upload_failure_keeps_the_verified_local_copy_and_is_retried_next_run(self):
        m = self.manager()
        self.fake.fail_uploads = 3
        r = m.run_backup("daily")
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "upload")
        man = json.load(open(m.manifest_path(r["name"])))
        self.assertEqual((man["upload_status"], man["status"]), ("failed", "upload_failed"))
        self.assertTrue(os.path.exists(m.path(r["name"])), "the only copy must be kept")
        self.assertEqual(self.fake.names(), [])
        r2 = self.run_ok(m)                                                      # next run: retries the stuck one first
        self.assertEqual(sorted(self.fake.names()), sorted([r["name"], r2["name"]]))
        self.assertEqual(json.load(open(m.manifest_path(r["name"])))["upload_status"], "confirmed")

    def test_transient_error_is_retried_inside_one_run(self):
        m = self.manager()
        self.fake.fail_uploads = 2
        self.run_ok(m)
        self.assertEqual(len(self.fake.names()), 1)

    def test_a_damaged_upload_is_not_confirmed(self):
        for damage in ("truncate_uploads", "drop_metadata"):
            with self.subTest(damage):
                fake = self.fake = FakeR2()
                setattr(fake, damage, True)
                m = self.manager()
                r = m.run_backup("manual")
                self.assertFalse(r["ok"], r)
                self.assertEqual(r["stage"], "upload")
                self.assertNotEqual(json.load(open(m.manifest_path(r["name"])))["upload_status"], "confirmed")
                shutil.rmtree(m.cfg.backup_dir)

    def test_same_size_corruption_is_caught_by_redownload_verification(self):
        self.fake.corrupt_uploads = True
        m = self.manager(verify_download=True)
        r = m.run_backup("manual")
        self.assertFalse(r["ok"])
        self.assertIn("checksum", r["message"])

    def test_r2_not_configured_still_backs_up_locally_and_says_so(self):
        m = self.manager(remote=False)
        r = self.run_ok(m)
        self.assertFalse(r["uploaded"])
        self.assertEqual(json.load(open(m.manifest_path(r["name"])))["upload_status"], "not_configured")
        self.assertEqual(m.catalogue()["remote_configured"], False)

    def test_a_locally_rotted_backup_is_never_uploaded(self):
        m = self.manager()
        man = m.snapshot("manual")
        with open(m.path(man["name"]), "r+b") as fh:
            fh.seek(5000)
            fh.write(b"\xab" * 3000)
        with self.assertRaises(bs.BackupError):
            m.upload(man)
        self.assertEqual(self.fake.names(), [])


class UnusableR2Tests(Base):
    def test_configured_but_unusable_r2_keeps_local_backups_and_reports_the_problem(self):
        original = bs.R2BackupStore.from_settings
        bs.R2BackupStore.from_settings = classmethod(lambda cls, s: (_ for _ in ()).throw(bs.BackupError("config", "boto3 is not installed")))
        self.addCleanup(setattr, bs.R2BackupStore, "from_settings", original)
        config = bs.BackupConfig(db_path=self.db, backup_dir=os.path.join(self.tmp, "bk"), min_free_bytes=0,
                                 r2=bs.R2Settings("https://x.r2.cloudflarestorage.com", "bkt", "db-backups/", KEY_ID, SECRET))
        m = bs.BackupManager(config)                                         # must not raise
        r = m.run_backup("manual")
        self.assertFalse(r["ok"])
        self.assertEqual(r["stage"], "upload")
        self.assertIn("boto3", r["message"])
        self.assertTrue(os.path.exists(m.path(r["name"])), "the verified backup must still be kept on the disk")


class CredentialTests(Base):
    def test_credentials_come_from_the_environment_with_fallback_and_are_never_printed(self):
        env = {"BACKUP_R2_ACCOUNT_ID": "acct1", "BACKUP_R2_ACCESS_KEY_ID": KEY_ID, "BACKUP_R2_SECRET_ACCESS_KEY": SECRET, "BACKUP_R2_BUCKET": "bk"}
        cfg = bs.BackupConfig.from_env(self.db, self.tmp, env)
        self.assertEqual(cfg.r2.endpoint_url, "https://acct1.r2.cloudflarestorage.com")
        self.assertEqual(cfg.r2.prefix, "db-backups/")
        for text in (repr(cfg), repr(cfg.r2), str(cfg.r2)):
            self.assertNotIn(SECRET, text)
            self.assertNotIn(KEY_ID, text)
        fallback = bs.BackupConfig.from_env(self.db, self.tmp, {"R2_ACCOUNT_ID": "a", "R2_ACCESS_KEY_ID": "k" * 8, "R2_SECRET_ACCESS_KEY": "s" * 8, "R2_BUCKET": "files"})
        self.assertEqual(fallback.r2.bucket, "files")
        self.assertIsNone(bs.BackupConfig.from_env(self.db, self.tmp, {}).r2)
        self.assertIsNone(bs.BackupConfig.from_env(self.db, self.tmp, {"BACKUP_R2_BUCKET": "x"}).r2, "partial configuration must not half-enable R2")
        with self.assertRaises(bs.BackupError):
            bs.BackupConfig.from_env(self.db, self.tmp, dict(env, BACKUP_R2_PREFIX="../escape"))

    def test_no_source_file_contains_a_hardcoded_credential(self):
        for name in ("backup_service.py", "backup_restore.py", "backup_scheduler.py", "backup_routes.py", "render.yaml"):
            text = open(os.path.join(ROOT, name), encoding="utf-8").read()
            self.assertNotRegex(text, r"AKIA[0-9A-Z]{12,}", name)
            self.assertNotRegex(text, r"(?i)secret_access_key\s*[:=]\s*['\"][^'\"\s]{8,}", name)

    def test_secrets_never_reach_logs_results_status_manifests_or_history(self):
        self.fake = FakeR2(secret_in_errors=KEY_ID + " / " + SECRET)
        self.fake.fail_uploads = 99
        m = self.manager()
        with self.assertLogs("school.backup", level="DEBUG") as logs:
            r = m.run_backup("manual")
            bs.LOGGER.error("direct log with %s and token=%s", SECRET, "abcdef123456")
        self.assertFalse(r["ok"])
        blobs = [" ".join(logs.output), json.dumps(r)]
        for root, _, files in os.walk(m.cfg.backup_dir):
            for f in files:
                if f.endswith((".json", ".jsonl")):
                    blobs.append(open(os.path.join(root, f)).read())
        everything = "\n".join(blobs)
        self.assertIn("upload", everything)                                      # the failure WAS recorded...
        for secret in (KEY_ID, SECRET, "abcdef123456", "abc123.r2.cloudflarestorage.com"):
            self.assertNotIn(secret, everything)                                 # ...without exposing anything sensitive

    def test_success_is_logged_without_secrets_too(self):
        m = self.manager()
        with self.assertLogs("school.backup", level="INFO") as logs:
            self.run_ok(m)
        text = " ".join(logs.output)
        self.assertIn("backup verified", text)
        self.assertIn("uploaded and confirmed", text)
        self.assertNotIn(SECRET, text)


# ---------------------------------------------------------------------------------------------- 3. retention
def names_for(days, hour=3, start=dt.datetime(2025, 1, 1, tzinfo=UTC)):
    return [bs.make_name(start + dt.timedelta(days=d, hours=hour)) for d in range(days)]


class RetentionPlanTests(unittest.TestCase):
    def test_keeps_30_daily_and_12_monthly_and_nothing_else(self):
        names = names_for(500)
        keep, delete = bs.plan_retention(names, 30, 12)
        self.assertEqual(set(keep) | delete, set(names))
        self.assertTrue(set(names[-30:]) <= set(keep), "the 30 newest days must all be kept")
        monthly = [n for n, why in keep.items() if "monthly" in why]
        self.assertEqual(len(monthly), 12)
        for n in monthly:                                           # first backup of its month
            when = bs.parse_name(n)
            self.assertEqual(sorted(x for x in names if bs.parse_name(x).month == when.month and bs.parse_name(x).year == when.year)[0], n)
        self.assertLessEqual(len(keep), 42)
        self.assertGreaterEqual(len(keep), 30 + 10)
        self.assertEqual(max(bs.parse_name(n) for n in keep), max(bs.parse_name(n) for n in names), "the newest backup is always kept")

    def test_one_backup_per_day_is_kept_the_newest(self):
        day = dt.datetime(2026, 5, 5, tzinfo=UTC)
        names = [bs.make_name(day + dt.timedelta(hours=h)) for h in (1, 9, 22)]
        keep, delete = bs.plan_retention(names, 30, 0)
        self.assertEqual(set(keep), {names[2]})

    def test_fewer_backups_than_the_limits_deletes_nothing(self):
        names = names_for(10)
        keep, delete = bs.plan_retention(names, 30, 12)
        self.assertEqual(delete, set())

    def test_an_outage_does_not_erode_history(self):
        old = names_for(20)
        new = names_for(5, start=dt.datetime(2026, 1, 1, tzinfo=UTC))
        keep, delete = bs.plan_retention(old + new, 30, 12)
        self.assertEqual(delete, set(), "25 backup days exist, so all must stay even though calendar time passed")

    def test_only_strict_backup_names_are_considered(self):
        junk = ["readme.txt", "school_backup_2026-1-1.sqlite", "school_backup_2026-02-30_00-00-00.sqlite", "../school_backup_2026-01-01_00-00-00.sqlite", "notes.sqlite"]
        keep, delete = bs.plan_retention(junk + names_for(3), 30, 12)
        self.assertEqual(delete & set(junk), set())
        self.assertEqual(len(keep), 3)

    def test_wall_clock_is_irrelevant(self):
        names = names_for(60, start=dt.datetime(2030, 1, 1, tzinfo=UTC))       # "future" dates must not look old or new
        keep, delete = bs.plan_retention(names, 30, 12)
        self.assertTrue(set(names[-30:]) <= set(keep))


class RetentionApplyTests(Base):
    def plant(self, m, names, confirmed=True, remote=True):
        for n in names:
            shutil.copyfile(self.src, m.path(n))
            man = {"name": n, "sha256": "ab" * 32, "size_bytes": os.path.getsize(m.path(n)), "integrity": "ok",
                   "upload_status": "confirmed" if confirmed else "failed", "status": "verified" if confirmed else "upload_failed", "counts": {}}
            json.dump(man, open(m.manifest_path(n), "w"))
            if remote:
                self.fake.objects[("bkt", "db-backups/" + n)] = {"Body": b"x", "Metadata": {}, "ContentType": None, "LastModified": dt.datetime.now(UTC)}
                self.fake.objects[("bkt", "db-backups/" + n + ".json")] = {"Body": b"{}", "Metadata": {}, "ContentType": None, "LastModified": dt.datetime.now(UTC)}

    def setUp(self):
        super().setUp()
        self.src = os.path.join(self.tmp, "src.sqlite")
        shutil.copyfile(self.db, self.src)

    def test_remote_retention_enforces_the_policy_and_leaves_foreign_objects_alone(self):
        m = self.manager(max_deletes_per_run=10 ** 6)
        names = names_for(400)
        self.plant(m, names[:0])                                              # nothing local
        for n in names:
            self.fake.objects[("bkt", "db-backups/" + n)] = {"Body": b"x", "Metadata": {}, "ContentType": None, "LastModified": dt.datetime.now(UTC)}
            self.fake.objects[("bkt", "db-backups/" + n + ".json")] = {"Body": b"{}", "Metadata": {}, "ContentType": None, "LastModified": dt.datetime.now(UTC)}
        foreign = [("bkt", "db-backups/readme.txt"), ("bkt", "db-backups/school_backup_bad.sqlite"), ("bkt", "other/school_backup_2025-01-01_03-00-00.sqlite")]
        for k in foreign:
            self.fake.objects[k] = {"Body": b"keep me", "Metadata": {}, "ContentType": None, "LastModified": dt.datetime.now(UTC)}
        report = m.apply_retention()
        keep, delete = bs.plan_retention(names, 30, 12)
        self.assertEqual(set(self.fake.names()) - {"school_backup_bad.sqlite"}, set(keep))
        self.assertEqual(len(report["remote_deleted"]), len(delete))
        for n in delete:
            self.assertNotIn(("bkt", "db-backups/" + n + ".json"), self.fake.objects, "its manifest must go with it")
        for k in foreign:
            self.assertIn(k, self.fake.objects)

    def test_remote_deletes_are_capped_per_run_and_never_touch_the_newest(self):
        m = self.manager()                                                    # max_deletes_per_run = 10
        names = names_for(100)
        for n in names:
            self.fake.objects[("bkt", "db-backups/" + n)] = {"Body": b"x", "Metadata": {}, "ContentType": None, "LastModified": dt.datetime.now(UTC)}
        report = m.apply_retention()
        self.assertEqual(len(report["remote_deleted"]), 10)
        self.assertIn(names[-1], self.fake.names())

    def test_a_failed_listing_deletes_nothing(self):
        m = self.manager()
        self.plant(m, names_for(50))
        before = len(self.fake.objects)
        self.fake.fail_with = ConnectionError("outage")
        with self.assertRaises(ConnectionError):
            m.apply_retention()
        self.fake.fail_with = None
        self.assertEqual(len(self.fake.objects), before)
        self.assertEqual(len(m.local_entries()), 50)

    def test_run_survives_a_retention_problem(self):
        m = self.manager()
        orig = m.apply_retention
        m.apply_retention = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
        self.assertTrue(m.run_backup("manual")["ok"])
        m.apply_retention = orig

    def test_local_copies_are_trimmed_to_local_keep_but_the_only_copy_is_never_deleted(self):
        m = self.manager(local_keep=3)
        confirmed, stuck = names_for(10), names_for(2, start=dt.datetime(2024, 6, 1, tzinfo=UTC))
        self.plant(m, confirmed, confirmed=True, remote=True)
        self.plant(m, stuck, confirmed=False, remote=False)                   # never reached R2: only copy
        m.apply_retention()
        left = {e["name"] for e in m.local_entries()}
        self.assertEqual(left & set(confirmed), set(confirmed[-3:]))
        self.assertTrue(set(stuck) <= left, "an un-uploaded backup is the only copy and must be kept")

    def test_without_r2_the_full_policy_applies_locally(self):
        m = self.manager(remote=False)
        names = names_for(120)
        self.plant(m, names, remote=False)
        m.apply_retention()
        keep, _ = bs.plan_retention(names, 30, 12)
        self.assertEqual({e["name"] for e in m.local_entries()}, set(keep))

    def test_safety_copies_have_their_own_short_retention(self):
        m = self.manager(remote=False, prerestore_keep=2)
        pre = [bs.make_name(dt.datetime(2026, 4, d, tzinfo=UTC), bs.PRERESTORE_PREFIX) for d in range(1, 6)]
        self.plant(m, pre, remote=False)
        self.plant(m, names_for(3), remote=False)
        m.apply_retention()
        left = {e["name"] for e in m.local_entries()}
        self.assertEqual({n for n in left if n.startswith(bs.PRERESTORE_PREFIX)}, set(pre[-2:]))
        self.assertEqual(len({n for n in left if n.startswith(bs.BACKUP_PREFIX)}), 3)

    def test_each_run_applies_retention_automatically(self):
        m = self.manager(remote=False, daily_keep=2, monthly_keep=0)
        for _ in range(4):
            self.run_ok(m)
            m.clock.now += dt.timedelta(days=1)
        self.assertEqual(len([e for e in m.local_entries() if e["kind"] == "backup"]), 2)


# ---------------------------------------------------------------------------------------------- 4. restore
class RestoreTests(Base):
    def state_a_then_b(self, m):
        r = self.run_ok(m)                                      # backup of state A (40 students)
        c = sqlite3.connect(self.db)
        c.executemany("INSERT INTO students (name) VALUES (?)", [(f"new{i}",) for i in range(25)])
        c.commit()
        c.close()
        self.assertEqual(count(self.db), 65)                    # state B
        return r["name"]

    def restore(self, m, name, **kw):
        kw.setdefault("schema", CODE_SCHEMA)
        kw.setdefault("migrate", False)
        kw.setdefault("drain_timeout", 5)
        return br.restore_backup(m, name, kw.pop("source", "local"), actor="tester", **kw)

    def test_restore_replaces_data_keeps_wal_and_takes_a_safety_backup(self):
        m = self.manager()
        name = self.state_a_then_b(m)
        reader = sqlite3.connect(self.db)                       # a connection that is open during the restore
        reader.execute("SELECT COUNT(*) FROM students").fetchone()
        res = self.restore(m, name)
        self.assertTrue(res["ok"], res)
        self.assertEqual(count(self.db), 40)
        self.assertEqual(reader.execute("SELECT COUNT(*) FROM students").fetchone()[0], 40, "open connections must see the restored data")
        reader.close()
        c = sqlite3.connect(self.db)
        self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        c.close()
        safety = m.path(res["safety_backup"])
        self.assertTrue(res["safety_backup"].startswith("school_prerestore_"))
        self.assertEqual(count(safety), 65, "the safety copy holds the data that was replaced")
        self.assertIn(res["safety_backup"], self.fake.names(), "the safety copy is also sent to R2")
        self.assertFalse(br.GATE.is_engaged())
        self.assertEqual(m.status.read()["last_restore"]["ok"], True)

    def test_restore_from_r2_when_the_local_copy_is_gone(self):
        m = self.manager()
        name = self.state_a_then_b(m)
        os.remove(m.path(name))
        os.remove(m.manifest_path(name))
        res = self.restore(m, name, source="r2")
        self.assertTrue(res["ok"], res)
        self.assertEqual(count(self.db), 40)
        self.assertEqual(os.listdir(os.path.join(m.cfg.backup_dir, "staging")), [], "staged download must be cleaned up")

    def test_nothing_is_changed_when_validation_fails(self):
        m = self.manager()
        name = self.state_a_then_b(m)
        live_before = count(self.db)
        before = file_sha(self.db)
        man = json.load(open(m.manifest_path(name)))

        def fresh_copy(label):
            n = bs.make_name(dt.datetime(2026, 2, 1, 1, 1, {"a": 1, "b": 2, "c": 3, "d": 4, "e": 5, "f": 6}[label], tzinfo=UTC))
            shutil.copyfile(m.path(name), m.path(n))
            json.dump(man | {"name": n}, open(m.manifest_path(n), "w"))
            return n
        # a) bit-rot (checksum no longer matches)
        n = fresh_copy("a")
        with open(m.path(n), "r+b") as fh:
            fh.seek(8000); fh.write(b"\x01\x02\x03")
        # b) truncated
        n2 = fresh_copy("b")
        open(m.path(n2), "wb").write(open(m.path(name), "rb").read()[:5000])
        # c) not a database at all
        n3 = fresh_copy("c")
        open(m.path(n3), "wb").write(os.urandom(30000))
        # d) no checksum recorded
        n4 = fresh_copy("d")
        os.remove(m.manifest_path(n4))
        # e) made by a NEWER application version (unknown migration step)
        n5 = bs.make_name(dt.datetime(2026, 2, 1, 1, 1, 5, tzinfo=UTC))
        newer = os.path.join(self.tmp, "newer.db"); make_db(newer, steps=("step_a", "step_from_the_future"))
        shutil.copyfile(newer, m.path(n5)); sqlite3.connect(m.path(n5)).execute("PRAGMA journal_mode=DELETE").close()
        m5 = bs.inspect_backup(m.path(n5)); json.dump({"sha256": m5["sha256"], "size_bytes": m5["size_bytes"]}, open(m.manifest_path(n5), "w"))
        # f) schema version above what this code knows
        n6 = bs.make_name(dt.datetime(2026, 2, 1, 1, 1, 6, tzinfo=UTC))
        newer2 = os.path.join(self.tmp, "newer2.db"); make_db(newer2, version=99)
        shutil.copyfile(newer2, m.path(n6)); sqlite3.connect(m.path(n6)).execute("PRAGMA journal_mode=DELETE").close()
        m6 = bs.inspect_backup(m.path(n6)); json.dump({"sha256": m6["sha256"], "size_bytes": m6["size_bytes"]}, open(m.manifest_path(n6), "w"))
        for label, bad in (("bit-rot", n), ("truncated", n2), ("garbage", n3), ("no checksum", n4), ("newer steps", n5), ("newer version", n6)):
            with self.subTest(label):
                res = self.restore(m, bad)
                self.assertFalse(res["ok"], res)
                self.assertEqual(res["stage"], "validate", res)
                self.assertIsNone(res["safety_backup"], "validation failures must not even reach the safety-backup step")
                self.assertEqual(file_sha(self.db), before, "the live database file was touched")
                self.assertEqual(count(self.db), live_before)
        self.assertFalse(br.GATE.is_engaged())

    def test_corrupt_object_in_r2_is_refused(self):
        m = self.manager()
        name = self.state_a_then_b(m)
        os.remove(m.path(name))
        key = ("bkt", "db-backups/" + name)
        body = bytearray(self.fake.objects[key]["Body"])
        body[9000] ^= 0xFF
        self.fake.objects[key]["Body"] = bytes(body)
        res = self.restore(m, name, source="r2")
        self.assertFalse(res["ok"])
        self.assertEqual(res["stage"], "validate")
        self.assertEqual(count(self.db), 65)

    def test_failure_after_apply_rolls_back_to_the_previous_data(self):
        for hook in ("after_apply", "after_migrate"):
            with self.subTest(hook):
                shutil.rmtree(os.path.join(self.tmp, "backups"), True)
                self.fake = FakeR2()
                make_db(self.db + ".new"); os.replace(self.db + ".new", self.db)
                for ext in ("-wal", "-shm"):
                    if os.path.exists(self.db + ext): os.remove(self.db + ext)
                m = self.manager()
                name = self.state_a_then_b(m)

                def boom():
                    raise RuntimeError("simulated crash mid-restore")
                res = self.restore(m, name, hooks={hook: boom}, migrate=(hook == "after_migrate"))
                if hook == "after_migrate":
                    self.assertTrue(res["rolled_back"] or not res["ok"])
                self.assertFalse(res["ok"])
                self.assertTrue(res["rolled_back"], res)
                self.assertEqual(count(self.db), 65, "rollback must restore the pre-restore data exactly")
                c = sqlite3.connect(self.db)
                self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                c.close()
                self.assertFalse(br.GATE.is_engaged(), "the site must reopen after a successful rollback")
                self.assertIn("put back automatically", res["message"])

    def test_post_restore_verification_failure_also_rolls_back(self):
        m = self.manager()
        name = self.state_a_then_b(m)

        def tamper():                                            # something changes the data between apply and verify
            c = sqlite3.connect(self.db); c.execute("DELETE FROM students WHERE id < 5"); c.commit(); c.close()
        res = self.restore(m, name, hooks={"after_apply": tamper})
        self.assertFalse(res["ok"])
        self.assertEqual(res["stage"], "rolled_back")
        self.assertEqual(count(self.db), 65)

    def test_if_rollback_itself_fails_the_site_stays_closed_and_names_the_safety_file(self):
        m = self.manager()
        name = self.state_a_then_b(m)

        def sabotage():
            for f in os.listdir(m.cfg.backup_dir):
                if f.startswith("school_prerestore_") and f.endswith(".sqlite"):
                    os.remove(os.path.join(m.cfg.backup_dir, f))
            raise RuntimeError("fail after the safety copy vanished")
        with self.assertLogs("school.backup", level="CRITICAL"):
            res = self.restore(m, name, hooks={"after_apply": sabotage})
        self.assertEqual(res["stage"], "rollback_failed")
        self.assertTrue(br.GATE.is_engaged(), "never reopen on a possibly damaged database")
        self.assertIn("school_prerestore_", res["message"])

    def test_two_restores_cannot_overlap(self):
        m = self.manager()
        name = self.state_a_then_b(m)
        lock = m.operation().__enter__()
        try:
            self.assertEqual(self.restore(m, name)["stage"], "busy")
        finally:
            lock.__exit__(None, None, None)
        self.assertEqual(count(self.db), 65)

    def test_a_writer_hammering_the_database_cannot_tear_a_restore(self):
        m = self.manager()
        name = self.state_a_then_b(m)
        stop, errors = threading.Event(), []

        def writer():
            w = sqlite3.connect(self.db, timeout=30, isolation_level=None)
            while not stop.is_set():
                try:
                    w.execute("BEGIN IMMEDIATE"); w.execute("INSERT INTO marks (v) VALUES ('w')"); w.execute("COMMIT")
                except sqlite3.OperationalError as exc:
                    errors.append(str(exc))
                    try: w.execute("ROLLBACK")
                    except sqlite3.Error: pass
                time.sleep(0.002)
        th = threading.Thread(target=writer, daemon=True); th.start()
        time.sleep(0.1)
        res = self.restore(m, name)
        stop.set(); th.join(5)
        self.assertTrue(res["ok"], res)
        c = sqlite3.connect(self.db)
        self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM students").fetchone()[0], 40)
        c.close()

    def test_restore_onto_a_missing_database_creates_it_in_wal_mode(self):          # disaster recovery on a fresh disk
        m = self.manager()
        name = self.run_ok(m)["name"]
        for f in (self.db, self.db + "-wal", self.db + "-shm"):
            if os.path.exists(f): os.remove(f)
        br.apply_in_place(m.path(name), self.db)
        c = sqlite3.connect(self.db)
        self.assertEqual(c.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(c.execute("SELECT COUNT(*) FROM students").fetchone()[0], 40)
        self.assertEqual(c.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        c.close()


class RunningStateTests(Base):
    def test_a_stale_in_progress_record_from_a_crashed_run_is_ignored(self):
        m = self.manager(remote=False)
        m.status.update(current={"op": "backup", "pid": os.getpid(), "started_at": bs.iso(bs.utcnow()), "step": "snapshot"})   # crash leftover
        self.assertFalse(m.busy(), "nothing holds the lock, so nothing is running")
        self.assertIsNone(m.current())
        self.assertTrue(m.start_background("manual"))                       # a manual backup must not be blocked by the leftover
        for _ in range(100):
            if m.status.read().get("last_success"):
                break
            time.sleep(0.1)
        self.assertTrue(m.status.read()["last_success"]["ok"])

    def test_a_real_running_operation_is_seen_from_another_manager(self):
        m1, m2 = self.manager(remote=False), self.manager(remote=False)
        lock = m1.operation().__enter__()
        try:
            self.assertTrue(m2.busy())
            self.assertFalse(m2.start_background("manual"))
        finally:
            lock.__exit__(None, None, None)
        self.assertFalse(m2.busy())


class FreshDiskRecoveryTests(Base):
    def test_restore_onto_an_empty_disk_creates_the_database_and_needs_no_safety_backup(self):
        m = self.manager()
        name = self.run_ok(m)["name"]
        for f in (self.db, self.db + "-wal", self.db + "-shm"):
            if os.path.exists(f):
                os.remove(f)
        res = br.restore_backup(m, name, "local", actor="cli", schema=CODE_SCHEMA, migrate=False)
        self.assertTrue(res["ok"], res)
        self.assertIsNone(res["safety_backup"])
        self.assertEqual(count(self.db), 40)
        c = sqlite3.connect(self.db)
        self.assertEqual((c.execute("PRAGMA journal_mode").fetchone()[0], c.execute("PRAGMA integrity_check").fetchone()[0]), ("wal", "ok"))
        c.close()

    def test_a_failed_restore_onto_an_empty_disk_leaves_no_half_made_database(self):
        m = self.manager()
        name = self.run_ok(m)["name"]
        for f in (self.db, self.db + "-wal", self.db + "-shm"):
            if os.path.exists(f):
                os.remove(f)
        res = br.restore_backup(m, name, "local", actor="cli", schema=CODE_SCHEMA, migrate=False,
                                hooks={"after_apply": lambda: (_ for _ in ()).throw(RuntimeError("boom"))})
        self.assertFalse(res["ok"])
        self.assertFalse(os.path.exists(self.db), "an empty/partial school.db would make the app start with no data")

    def test_restore_from_r2_alone_after_losing_the_whole_disk(self):
        m = self.manager()
        name = self.run_ok(m)["name"]
        shutil.rmtree(m.cfg.backup_dir)                                     # the disk is gone: no local backups, no database
        for f in (self.db, self.db + "-wal", self.db + "-shm"):
            if os.path.exists(f):
                os.remove(f)
        m2 = self.manager()                                                 # a new manager on the new, empty disk
        self.assertEqual([e["name"] for e in m2.catalogue()["items"]], [name], "the backup is discoverable from R2 alone")
        res = br.restore_backup(m2, name, "r2", actor="cli", schema=CODE_SCHEMA, migrate=False)
        self.assertTrue(res["ok"], res)
        self.assertEqual(count(self.db), 40)


# ---------------------------------------------------------------------------------------------- 5. maintenance gate (real Flask)
class GateTests(Base):
    def make_app(self):
        from flask import Flask, jsonify
        app = Flask("gate_test")
        self.writes = []

        @app.route("/write", methods=["POST", "GET"])
        def write():
            self.writes.append(time.monotonic())
            return "written"

        @app.route("/healthz")
        def healthz():
            return "ok"

        @app.route("/api/thing")
        def api_thing():
            return jsonify({"x": 1})
        self.slow_in, self.slow_go = threading.Event(), threading.Event()

        @app.route("/slow")
        def slow():
            self.slow_in.set()
            self.slow_go.wait(10)
            self.writes.append(time.monotonic())
            return "slow done"
        br.install_gate(app, os.path.join(self.tmp, "gate"))
        os.makedirs(os.path.join(self.tmp, "gate"), exist_ok=True)
        self.addCleanup(lambda: setattr(br.GATE, "flag_path", None))
        return app

    def test_writes_are_refused_during_the_restore_window_but_health_checks_pass(self):
        app = self.make_app()
        client = app.test_client()
        self.assertEqual(client.get("/write").status_code, 200)
        self.assertTrue(br.GATE.engage("test", 2))
        try:
            r = client.get("/write")
            self.assertEqual((r.status_code, r.headers.get("Retry-After")), (503, "20"))
            self.assertIn(b"back in a minute", r.data.lower())
            r = client.get("/api/thing")
            self.assertEqual(r.status_code, 503)
            self.assertEqual(r.get_json()["error"], "maintenance")
            self.assertEqual(client.get("/healthz").status_code, 200, "Render's health check must stay green or it restarts the service")
            self.assertEqual(client.post("/write").status_code, 503)
        finally:
            br.GATE.release()
        self.assertEqual(client.get("/write").status_code, 200)
        self.assertEqual(len(self.writes), 2, "no request reached the handler while the gate was engaged")

    def test_in_flight_requests_finish_before_the_restore_is_applied(self):
        app = self.make_app()
        m = self.manager()
        name = RestoreTests.state_a_then_b(self, m)
        events = []
        t = threading.Thread(target=lambda: (app.test_client().get("/slow"), events.append("slow_finished")), daemon=True)
        t.start()
        self.assertTrue(self.slow_in.wait(5))
        res = {}
        rt = threading.Thread(target=lambda: res.update(br.restore_backup(m, name, "local", actor="t", schema=CODE_SCHEMA, migrate=False, drain_timeout=10,
                                                                          hooks={"after_apply": lambda: events.append("applied")})), daemon=True)
        rt.start()
        for _ in range(100):                                      # wait until the restore has closed the gate and is draining
            if br.GATE.engaged:
                break
            time.sleep(0.05)
        self.assertTrue(br.GATE.engaged)
        self.assertEqual(app.test_client().get("/write").status_code, 503)         # new requests are refused while it drains
        self.assertNotIn("applied", events, "the restore must wait for the running request")
        self.slow_go.set()
        rt.join(15); t.join(5)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(events, ["slow_finished", "applied"])
        self.assertEqual(app.test_client().get("/write").status_code, 200)

    def test_restore_gives_up_cleanly_if_requests_never_drain(self):
        app = self.make_app()
        m = self.manager()
        name = RestoreTests.state_a_then_b(self, m)
        t = threading.Thread(target=lambda: app.test_client().get("/slow"), daemon=True)
        t.start()
        self.assertTrue(self.slow_in.wait(5))
        res = br.restore_backup(m, name, "local", actor="t", schema=CODE_SCHEMA, migrate=False, drain_timeout=0.5)
        self.assertFalse(res["ok"])
        self.assertEqual(res["stage"], "maintenance")
        self.assertEqual(count(self.db), 65, "nothing may change if the site could not be quiesced")
        self.assertFalse(br.GATE.is_engaged(), "the gate must reopen")
        self.slow_go.set(); t.join(5)

    def test_a_stale_flag_from_a_crashed_process_does_not_lock_the_site(self):
        gate = br.MaintenanceGate()
        gate.flag_path = os.path.join(self.tmp, ".maintenance")
        open(gate.flag_path, "w").write("123 crashed\n")
        self.assertFalse(gate.enter())
        old = time.time() - 3600
        os.utime(gate.flag_path, (old, old))
        self.assertTrue(gate.enter())


# ---------------------------------------------------------------------------------------------- 6. scheduler
class SchedulerLogicTests(Base):
    def make(self, now, **kw):
        m = self.manager(remote=False, clock=lambda: now[0])
        s = sched.BackupScheduler(m, clock=lambda: now[0], startup_grace_s=kw.pop("grace", 0), **kw)
        s.started = now[0] - dt.timedelta(hours=1)
        self.addCleanup(s._release)
        return m, s

    def test_slot_maths(self):
        t = dt.datetime(2026, 3, 10, 1, 0, tzinfo=UTC)
        self.assertEqual(sched.latest_slot(t, (2, 0)), dt.datetime(2026, 3, 9, 2, 0, tzinfo=UTC))
        self.assertEqual(sched.latest_slot(t.replace(hour=2, minute=0), (2, 0)), dt.datetime(2026, 3, 10, 2, 0, tzinfo=UTC))
        self.assertEqual(sched.latest_slot(t.replace(hour=23), (2, 0)), dt.datetime(2026, 3, 10, 2, 0, tzinfo=UTC))

    def test_runs_once_per_day_and_catches_up_after_downtime(self):
        now = [dt.datetime(2026, 3, 10, 1, 0, tzinfo=UTC)]
        m, s = self.make(now)
        self.assertTrue(s.due(), "no backup exists yet: take one")
        self.assertEqual(s.tick(), "ran")
        self.assertTrue(m.status.read()["last_success"]["ok"])
        now[0] = dt.datetime(2026, 3, 10, 1, 30, tzinfo=UTC)
        self.assertFalse(s.due())
        self.assertEqual(s.tick(), "idle")
        now[0] = dt.datetime(2026, 3, 10, 2, 5, tzinfo=UTC)            # today's slot has passed, nothing since
        self.assertTrue(s.due())
        s.tick()
        now[0] = dt.datetime(2026, 3, 10, 23, 0, tzinfo=UTC)
        self.assertFalse(s.due(), "already done for today")
        now[0] = dt.datetime(2026, 3, 13, 9, 0, tzinfo=UTC)            # server was off for days: catch up immediately, once
        self.assertTrue(s.due())
        s.tick()
        self.assertFalse(s.due())
        self.assertEqual(len([e for e in m.local_entries()]), 3)

    def test_startup_grace_and_missing_database(self):
        now = [dt.datetime(2026, 3, 10, 12, 0, tzinfo=UTC)]
        m, s = self.make(now, grace=90)
        s.started = now[0] - dt.timedelta(seconds=10)
        self.assertFalse(s.due(), "do not back up in the middle of booting")
        s.started = now[0] - dt.timedelta(seconds=100)
        self.assertTrue(s.due())
        os.remove(self.db)
        for ext in ("-wal", "-shm"):
            if os.path.exists(self.db + ext): os.remove(self.db + ext)
        self.assertFalse(s.due())

    def test_failures_are_retried_with_backoff_then_give_up_for_the_day(self):
        now = [dt.datetime(2026, 3, 10, 12, 0, tzinfo=UTC)]
        m, s = self.make(now, retry_after_s=1800, max_attempts=3)
        m.cfg.min_free_bytes = 10 ** 18                                # every attempt fails
        s.tick()
        self.assertFalse(m.status.read()["last_failure"]["ok"])
        self.assertFalse(s.due(), "do not hammer: wait before retrying")
        now[0] += dt.timedelta(minutes=31); s.tick()
        now[0] += dt.timedelta(minutes=31); s.tick()
        now[0] += dt.timedelta(minutes=31)
        self.assertFalse(s.due(), "3 attempts used: stop until the next slot")
        now[0] = dt.datetime(2026, 3, 11, 2, 1, tzinfo=UTC)
        m.cfg.min_free_bytes = 0
        self.assertTrue(s.due())
        self.assertEqual(s.tick(), "ran")
        self.assertTrue(m.status.read()["last_success"]["ok"])

    def test_enabled_matrix(self):
        self.assertTrue(sched.scheduler_enabled({"RENDER": "true"})[0])
        self.assertTrue(sched.scheduler_enabled({"REQUIRE_PERSISTENT_DISK": "1"})[0])
        self.assertFalse(sched.scheduler_enabled({})[0], "development / tests must not spawn background threads")
        self.assertTrue(sched.scheduler_enabled({"BACKUP_SCHEDULER": "1"})[0])
        self.assertFalse(sched.scheduler_enabled({"RENDER": "true", "BACKUP_SCHEDULER": "0"})[0])
        self.assertFalse(sched.scheduler_enabled({"RENDER": "true", "DATABASE_URL": "postgres://x"})[0])
        self.assertIsNone(sched.maybe_start({}))


SINGLE_INSTANCE_CHILD = r'''
import os, sys, time
sys.path.insert(0, sys.argv[1]); sys.path.insert(0, sys.argv[1] + "/tests")
import backup_service as bs, backup_scheduler as sched
cfg = bs.BackupConfig(db_path=sys.argv[2], backup_dir=sys.argv[3], min_free_bytes=0)
m = bs.BackupManager(cfg)
# call it several times from several threads: still one scheduler object / thread in this process
import threading
got = []
ts = [threading.Thread(target=lambda: got.append(sched.start_scheduler_once(m, poll_s=0.1, startup_grace_s=3600))) for _ in range(6)]
[t.start() for t in ts]; [t.join() for t in ts]
assert len({id(x) for x in got}) == 1, "start_scheduler_once created more than one scheduler in a process"
assert len([t for t in threading.enumerate() if t.name == "sh-backup-scheduler"]) == 1
deadline = time.time() + float(sys.argv[5])
while time.time() < deadline:
    time.sleep(0.05)
    if sys.argv[4] == "stay" or got[0].active:
        pass
open(os.path.join(sys.argv[3], "report_%d" % os.getpid()), "w").write("active" if got[0].active else "standby")
if sys.argv[4] == "stay":
    time.sleep(60)
'''


class SingleInstanceTests(Base):
    def spawn(self, backup_dir, mode, seconds):
        script = os.path.join(self.tmp, "child.py")
        if not os.path.exists(script):                      # write ONCE: rewriting it while an earlier child is starting gives that child an empty script
            tmp_script = script + ".tmp"
            with open(tmp_script, "w") as fh:
                fh.write(SINGLE_INSTANCE_CHILD)
            os.replace(tmp_script, script)
        return subprocess.Popen([sys.executable, script, ROOT, self.db, backup_dir, mode, str(seconds)], stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_only_one_process_runs_the_scheduler_and_a_standby_takes_over(self):
        bdir = os.path.join(self.tmp, "bk_single")
        os.makedirs(bdir)
        procs = [self.spawn(bdir, "stay", 2) for _ in range(4)]

        def read_reports():
            out = {}
            for f in os.listdir(bdir):
                if f.startswith("report_"):
                    try:
                        text = open(os.path.join(bdir, f)).read()
                    except OSError:
                        continue
                    if text in ("active", "standby"):
                        out[f] = text
            return out
        try:
            reports = {}
            for _ in range(300):                                      # up to 60 s: child start-up time depends on machine load
                reports = read_reports()
                if len(reports) == 4:
                    break
                time.sleep(0.2)
            diag = [(p.pid, p.poll()) for p in procs]
            listing = {f: (open(os.path.join(bdir, f)).read()[:40] if os.path.isfile(os.path.join(bdir, f)) else "?") for f in sorted(os.listdir(bdir))}
            self.assertEqual(len(reports), 4, f"children did not all report: {diag} {reports} dir={listing}")
            self.assertEqual(sorted(reports.values()).count("active"), 1, f"exactly one process may run the scheduler: {reports}")
            holder = int(open(os.path.join(bdir, ".scheduler.lock")).read().strip())
            self.assertEqual(reports.get(f"report_{holder}"), "active")
            # the active process dies (e.g. gunicorn --max-requests recycling): a standby must take over
            next(p for p in procs if p.pid == holder).kill()
            took_over = False
            for _ in range(150):
                time.sleep(0.2)
                try:
                    new_holder = int(open(os.path.join(bdir, ".scheduler.lock")).read().strip())
                except ValueError:
                    continue
                if new_holder != holder:
                    took_over = True
                    break
            self.assertTrue(took_over, "no standby took over the lock after the active scheduler died")
        finally:
            for p in procs:
                p.kill()
                p.wait()
                p.stdout.close()
                p.stderr.close()

    def test_a_forked_child_gets_its_own_scheduler_not_the_parents_dead_one(self):
        code = r'''
import os, sys
sys.path.insert(0, sys.argv[1])
import backup_service as bs, backup_scheduler as sched
m = bs.BackupManager(bs.BackupConfig(db_path=sys.argv[2], backup_dir=sys.argv[3], min_free_bytes=0))
parent = sched.start_scheduler_once(m, poll_s=0.1, startup_grace_s=3600)
pid = os.fork()
if pid == 0:
    child = sched.start_scheduler_once(m, poll_s=0.1, startup_grace_s=3600)
    print("child_new", child is not parent, child.pid == os.getpid(), child.thread.is_alive())
    os._exit(0)
os.waitpid(pid, 0)
print("parent_same", sched.start_scheduler_once(m) is parent)
'''
        out = subprocess.run([sys.executable, "-c", code, ROOT, self.db, os.path.join(self.tmp, "bk_fork")], capture_output=True, text=True, timeout=60)
        self.assertIn("child_new True True True", out.stdout, out.stderr)
        self.assertIn("parent_same True", out.stdout, out.stderr)


class CliTests(Base):
    def run_cli(self, *args, stdin=""):
        env = dict(os.environ, DATA_DIR=self.tmp, SECRET_KEY="x")
        for k in ("RENDER", "REQUIRE_PERSISTENT_DISK", "SKIP_DEMO_SEED", "BACKUP_R2_BUCKET", "R2_BUCKET"):
            env.pop(k, None)
        return subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "backup_tool.py"), *args], cwd=ROOT, env=env,
                              input=stdin, capture_output=True, text=True, timeout=120)

    def test_backup_list_verify_restore_from_the_command_line(self):
        # real schema + demo data, created by the app itself exactly where the CLI will look (DATA_DIR/school.db)
        for f in (self.db, self.db + "-wal", self.db + "-shm"):
            if os.path.exists(f):
                os.remove(f)
        env = dict(os.environ, DATA_DIR=self.tmp, SECRET_KEY="x")
        for k in ("RENDER", "REQUIRE_PERSISTENT_DISK", "SKIP_DEMO_SEED"):
            env.pop(k, None)
        subprocess.run([sys.executable, "-c", "import db; db.init_db()"], cwd=ROOT, env=env, check=True, capture_output=True)
        names = lambda: [r[0] for r in sqlite3.connect(self.db).execute("SELECT first_name FROM students ORDER BY id")]
        original = names()
        self.assertTrue(original)
        out = self.run_cli("backup")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        listing = self.run_cli("list").stdout
        name = [w for w in listing.split() if w.startswith("school_backup_")][0]
        verify = self.run_cli("verify", name)
        self.assertEqual(verify.returncode, 0, verify.stdout + verify.stderr)
        self.assertIn("113 tables", verify.stdout)
        c = sqlite3.connect(self.db); c.execute("UPDATE students SET first_name='CHANGED'"); c.commit(); c.close()
        self.assertEqual(set(names()), {"CHANGED"})
        self.assertEqual(self.run_cli("restore", name, stdin="nope\n").returncode, 2, "without typing RESTORE nothing happens")
        self.assertEqual(set(names()), {"CHANGED"})
        res = self.run_cli("restore", name, "--yes")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(names(), original)
        self.assertIn("Safety copy", res.stdout)
        self.assertEqual(self.run_cli("status").returncode, 0)
        self.assertEqual(self.run_cli("check-r2").returncode, 1, "R2 is not configured in this run")


if __name__ == "__main__":
    unittest.main()
