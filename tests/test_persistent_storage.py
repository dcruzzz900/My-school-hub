"""Persistent-disk guard: the app must never silently put school.db or uploads on temporary storage.

unittest-based, so it runs under pytest or `python -m unittest tests.test_persistent_storage`.
End-to-end cases need a real mount point at /var/data (Render has one; elsewhere they skip, see REAL_MOUNT).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import persistent_storage as ps  # noqa: E402

REAL_MOUNT = os.path.ismount("/var/data")
BASE_ENV = {k: v for k, v in os.environ.items() if k not in {"DATA_DIR", "RENDER", "REQUIRE_PERSISTENT_DISK", "PERSISTENT_MOUNT_PATH",
                                                              "ALLOW_DB_REINIT", "DATABASE_URL", "DB_FALLBACK_TO_SQLITE"}}
BASE_ENV.update(SKIP_DEMO_SEED="1", SECRET_KEY="test", SQLITE_WAL="1", STORAGE_BACKEND="local")


def run_app(extra_env, code="import app, db; print('DB', db.DB_PATH)"):
    env = dict(BASE_ENV, **extra_env)
    return subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=300)


class GuardUnitTests(unittest.TestCase):
    def setUp(self):
        self.mount = tempfile.mkdtemp(prefix="fakedisk_")
        self.addCleanup(shutil.rmtree, self.mount, True)
        self.kw = dict(app_dir="/srv/app", ismount=lambda p: os.path.realpath(p) == os.path.realpath(self.mount), temp_roots=("/nonexistent-tmp",))

    def env(self, **kw):
        return dict({"RENDER": "true", "DATA_DIR": self.mount, "PERSISTENT_MOUNT_PATH": self.mount}, **kw)

    def test_render_requires_persistence_and_dev_does_not(self):
        self.assertTrue(ps.persistence_required({"RENDER": "true"}))
        self.assertFalse(ps.persistence_required({}))
        self.assertTrue(ps.persistence_required({"REQUIRE_PERSISTENT_DISK": "1"}))
        self.assertFalse(ps.persistence_required({"RENDER": "true", "REQUIRE_PERSISTENT_DISK": "0"}))

    def test_dev_mode_is_unchanged(self):
        self.assertEqual(ps.resolve_data_dir("/x/instance", {}), "/x/instance")
        self.assertEqual(ps.resolve_data_dir("/x/instance", {"DATA_DIR": "/elsewhere"}), "/elsewhere")

    def test_valid_mounted_disk_is_accepted(self):
        self.assertEqual(ps.validate_data_dir(self.env(), **self.kw), os.path.normpath(self.mount))

    def test_missing_data_dir_is_refused_when_no_disk_is_attached(self):
        with self.assertRaisesRegex(ps.PersistentStorageError, "DATA_DIR is not set"):
            ps.validate_data_dir(self.env(DATA_DIR=""), app_dir="/srv/app", ismount=lambda p: False, temp_roots=())

    def test_missing_data_dir_uses_the_attached_disk(self):
        self.assertEqual(ps.validate_data_dir(self.env(DATA_DIR=""), **self.kw), os.path.normpath(self.mount))

    def test_relative_path_is_refused(self):
        with self.assertRaisesRegex(ps.PersistentStorageError, "absolute"):
            ps.validate_data_dir(self.env(DATA_DIR="instance"), **self.kw)

    def test_unmounted_disk_is_refused_and_nothing_is_created(self):
        missing = os.path.join(tempfile.gettempdir(), "never_mounted_disk")
        shutil.rmtree(missing, True)
        with self.assertRaisesRegex(ps.PersistentStorageError, "not a mounted disk"):
            ps.validate_data_dir({"RENDER": "true", "DATA_DIR": missing, "PERSISTENT_MOUNT_PATH": missing},
                                 app_dir="/srv/app", ismount=lambda p: False, temp_roots=())
        self.assertFalse(os.path.exists(missing), "the guard must never create the mount path on the ephemeral filesystem")

    def test_plain_directory_that_is_not_a_mount_is_refused(self):
        with self.assertRaisesRegex(ps.PersistentStorageError, "not a mounted disk"):
            ps.validate_data_dir(self.env(), app_dir="/srv/app", ismount=lambda p: False, temp_roots=())

    def test_dir_outside_the_mount_is_refused(self):
        other = tempfile.mkdtemp(prefix="other_")
        self.addCleanup(shutil.rmtree, other, True)
        with self.assertRaisesRegex(ps.PersistentStorageError, "not on the persistent disk mount"):
            ps.validate_data_dir(self.env(DATA_DIR=other), **self.kw)

    def test_temp_and_app_folders_are_refused(self):
        with self.assertRaisesRegex(ps.PersistentStorageError, "temporary directory"):
            ps.validate_data_dir({"RENDER": "true", "DATA_DIR": "/tmp/data", "PERSISTENT_MOUNT_PATH": "/tmp/data"},
                                 app_dir="/srv/app", ismount=lambda p: True)
        with self.assertRaisesRegex(ps.PersistentStorageError, "application folder"):
            ps.validate_data_dir(self.env(), app_dir=self.mount, ismount=lambda p: True, temp_roots=())

    def test_subfolder_of_the_mount_is_accepted(self):
        sub = os.path.join(self.mount, "school")
        os.mkdir(sub)
        self.assertEqual(ps.validate_data_dir(self.env(DATA_DIR=sub), **self.kw), sub)

    def test_read_only_disk_is_refused(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores directory permissions")
        os.chmod(self.mount, 0o500)
        self.addCleanup(os.chmod, self.mount, 0o700)
        with self.assertRaisesRegex(ps.PersistentStorageError, "not writable"):
            ps.validate_data_dir(self.env(), **self.kw)

    def test_vanished_database_is_not_silently_recreated(self):
        db = os.path.join(self.mount, "school.db")
        env = self.env()
        ps.assert_safe_to_initialise(self.mount, db, env)                      # first boot: fine
        Path(db).write_bytes(b"x")
        ps.record_initialised(self.mount, db, tables=5, env=env)
        ps.assert_safe_to_initialise(self.mount, db, env)                      # db present: fine
        os.remove(db)
        with self.assertRaisesRegex(ps.PersistentStorageError, "Refusing to silently create an empty database"):
            ps.assert_safe_to_initialise(self.mount, db, env)
        ps.assert_safe_to_initialise(self.mount, db, dict(env, ALLOW_DB_REINIT="1"))   # explicit override works

    def test_marker_counts_boots(self):
        db = os.path.join(self.mount, "school.db")
        for n in (1, 2, 3):
            self.assertEqual(ps.record_initialised(self.mount, db, tables=9, env=self.env())["boot_count"], n)
        self.assertEqual(json.loads(Path(self.mount, ps.MARKER_NAME).read_text())["table_count"], 9)

    def test_status_has_no_paths(self):
        st = ps.status(self.mount, os.path.join(self.mount, "school.db"), self.env())
        self.assertNotIn(self.mount, json.dumps(st))

    def test_postgres_fallback_to_sqlite_is_off_by_default_when_persistence_required(self):
        import db_failover
        old = {k: os.environ.get(k) for k in ("RENDER", "DB_FALLBACK_TO_SQLITE", "REQUIRE_PERSISTENT_DISK")}
        try:
            os.environ.pop("DB_FALLBACK_TO_SQLITE", None); os.environ.pop("REQUIRE_PERSISTENT_DISK", None)
            os.environ["RENDER"] = "true"
            self.assertFalse(db_failover.fallback_enabled())
            os.environ["DB_FALLBACK_TO_SQLITE"] = "1"
            self.assertTrue(db_failover.fallback_enabled())
            os.environ.pop("RENDER"); os.environ.pop("DB_FALLBACK_TO_SQLITE")
            self.assertTrue(db_failover.fallback_enabled())                    # unchanged outside Render
        finally:
            for k, v in old.items():
                os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


class StartupRefusalTests(unittest.TestCase):
    """Real app imports in a subprocess: on Render without the disk the process must exit, not limp on."""

    def assert_refused(self, env, fragment):
        proc = run_app(env)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr[-800:])
        self.assertIn("PersistentStorageError", proc.stderr)
        self.assertIn(fragment, proc.stderr)

    def test_render_without_data_dir_and_without_disk_will_not_start(self):
        if os.path.ismount("/var/data"):
            self.skipTest("a disk is mounted at /var/data here, so DATA_DIR would be auto-detected")
        self.assert_refused({"RENDER": "true"}, "DATA_DIR is not set")

    def test_render_with_unmounted_path_will_not_start_and_creates_nothing(self):
        probe = "/srv/definitely_not_mounted"
        self.assertFalse(os.path.exists(probe))
        self.assert_refused({"RENDER": "true", "DATA_DIR": probe, "PERSISTENT_MOUNT_PATH": probe}, "not a mounted disk")
        self.assertFalse(os.path.exists(probe))

    def test_render_with_temp_data_dir_will_not_start(self):
        self.assert_refused({"RENDER": "true", "DATA_DIR": tempfile.gettempdir()}, "temporary directory")

    def test_render_without_disk_leaves_no_database_in_the_app_folder(self):
        before = (ROOT / "instance" / "school.db").exists()
        run_app({"RENDER": "true"})
        self.assertEqual((ROOT / "instance" / "school.db").exists(), before)

    def test_local_development_is_unchanged(self):
        d = tempfile.mkdtemp(prefix="dev_")
        self.addCleanup(shutil.rmtree, d, True)
        proc = run_app({"DATA_DIR": d})
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        self.assertIn(f"DB {d}/school.db", proc.stdout)


@unittest.skipUnless(REAL_MOUNT, "needs a real mount point at /var/data (always true on Render)")
class RealDiskEndToEnd(unittest.TestCase):
    ENV = {"RENDER": "true", "DATA_DIR": "/var/data"}

    @classmethod
    def setUpClass(cls):
        leftovers = [p for p in os.listdir("/var/data")]
        if leftovers:
            raise unittest.SkipTest(f"/var/data is not empty ({leftovers[:5]}); this test needs a fresh, empty disk")

    def tool(self, phase):
        env = dict(BASE_ENV, **self.ENV)
        return subprocess.run([sys.executable, "scripts/verify_persistent_disk.py", phase], cwd=ROOT, env=env, capture_output=True, text=True, timeout=600)

    def test_00_data_dir_forgotten_but_disk_attached_still_uses_the_disk(self):
        proc = run_app({"RENDER": "true"})        # DATA_DIR deliberately not set
        self.assertEqual(proc.returncode, 0, proc.stderr[-1500:])
        self.assertIn("DB /var/data/school.db", proc.stdout)
        for name in ("school.db", ".storage_marker.json"):
            os.remove(os.path.join("/var/data", name))
        shutil.rmtree("/var/data/backups", True)
        for name in os.listdir("/var/data"):
            if name.startswith(("school.db", "migration")):
                os.remove(os.path.join("/var/data", name))

    def test_01_fresh_database_is_created_on_the_disk_with_full_schema(self):
        self.assertFalse(os.path.exists("/var/data/school.db"))
        p = self.tool("preflight"); self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.tool("init"); self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertTrue(os.path.getsize("/var/data/school.db") > 100_000)

    def test_02_write_restart_verify(self):
        p = self.tool("write"); self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        p = self.tool("verify"); self.assertEqual(p.returncode, 0, p.stdout + p.stderr)      # new process == restart
        p = self.tool("cleanup"); self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def test_03_deleted_database_is_refused_then_override_works(self):
        os.rename("/var/data/school.db", "/var/data/school.db.aside")
        for ext in ("-wal", "-shm"):
            if os.path.exists("/var/data/school.db" + ext):
                os.rename("/var/data/school.db" + ext, "/var/data/school.db" + ext + ".aside")
        proc = run_app(self.ENV)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("Refusing to silently create an empty database", proc.stderr)
        self.assertFalse(os.path.exists("/var/data/school.db"))
        os.rename("/var/data/school.db.aside", "/var/data/school.db")                           # put the real one back
        for ext in ("-wal", "-shm"):
            if os.path.exists("/var/data/school.db" + ext + ".aside"):
                os.rename("/var/data/school.db" + ext + ".aside", "/var/data/school.db" + ext)
        self.assertEqual(run_app(self.ENV).returncode, 0)

    def test_04_two_workers_starting_together_do_not_corrupt(self):
        procs = [subprocess.Popen([sys.executable, "-c", "import app"], cwd=ROOT, env=dict(BASE_ENV, **self.ENV),
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
        for pr in procs:
            out, err = pr.communicate(timeout=300)
            self.assertEqual(pr.returncode, 0, err[-1000:])
        import sqlite3
        con = sqlite3.connect("/var/data/school.db")
        self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        con.close()


if __name__ == "__main__":
    unittest.main()
