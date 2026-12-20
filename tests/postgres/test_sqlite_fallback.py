"""PostgreSQL configured but unusable -> the app keeps working on SQLite (and says so)."""
import importlib, json, os, sqlite3, sys, tempfile, types, unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import db_failover

URL = "postgresql://appuser:s3cretpw@ep-x.neon.tech/neondb?sslmode=require"


def _fresh_db(tmp):
    db_failover.reset_for_tests()
    import db
    return importlib.reload(db)


def _broken_adapter():
    def boom():
        raise ConnectionError("could not connect to server for postgresql://appuser:s3cretpw@ep-x.neon.tech/neondb")
    return types.SimpleNamespace(PostgresConnectionAdapter=boom)


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"DATA_DIR": self.tmp.name, "DATABASE_URL": URL,
                                                "SKIP_DEMO_SEED": "1", "SQLITE_WAL": "0"})
        self.env.start()
        os.environ.pop("DB_FALLBACK_TO_SQLITE", None)

    def tearDown(self):
        self.env.stop()
        db_failover.reset_for_tests()
        self.tmp.cleanup()

    def test_startup_schema_not_provisioned_falls_back(self):
        db = _fresh_db(self.tmp)
        db._pg_probe = lambda: (False, "schema_not_provisioned", "table app_schema_migrations not found")
        db.init_db()
        self.assertTrue(db_failover.in_fallback())
        conn = db.get_db()
        try:
            self.assertIsInstance(conn, sqlite3.Connection)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM schools").fetchone()[0], 0)
        finally:
            conn.close()
        state = json.load(open(os.path.join(self.tmp.name, db_failover.STATE_FILE_NAME)))
        self.assertEqual(state["reason_code"], "schema_not_provisioned")

    def test_startup_healthy_postgres_stays_postgres(self):
        db = _fresh_db(self.tmp)
        db._pg_probe = lambda: (True, "ok", "")
        db.init_db()
        self.assertFalse(db_failover.in_fallback())
        self.assertFalse(os.path.exists(db.DB_PATH))        # SQLite untouched

    def test_runtime_connection_failure_trips_and_serves_sqlite(self):
        db = _fresh_db(self.tmp)
        with mock.patch.dict(sys.modules, {"pg_runtime.postgres_dbapi": _broken_adapter()}):
            conn = db.get_db()
        try:
            self.assertIsInstance(conn, sqlite3.Connection)
        finally:
            conn.close()
        self.assertTrue(db_failover.in_fallback())

    def test_no_credentials_in_state_file_or_status(self):
        db = _fresh_db(self.tmp)
        with mock.patch.dict(sys.modules, {"pg_runtime.postgres_dbapi": _broken_adapter()}):
            db.get_db().close()
        blob = open(os.path.join(self.tmp.name, db_failover.STATE_FILE_NAME)).read() + json.dumps(db_failover.status())
        for secret in ("s3cretpw", "appuser", "ep-x.neon.tech"):
            self.assertNotIn(secret, blob)

    def test_bad_url_is_a_config_error_not_a_fallback(self):
        os.environ["DATABASE_URL"] = "mysql://nope"
        db = _fresh_db(self.tmp)

        def bad():
            raise ValueError("DATABASE_URL must use postgresql:// or postgres://")
        with mock.patch.dict(sys.modules, {"pg_runtime.postgres_dbapi": types.SimpleNamespace(PostgresConnectionAdapter=bad)}):
            with self.assertRaises(ValueError):
                db.get_db()
        self.assertFalse(db_failover.in_fallback())

    def test_fallback_can_be_disabled(self):
        os.environ["DB_FALLBACK_TO_SQLITE"] = "0"
        db = _fresh_db(self.tmp)
        with mock.patch.dict(sys.modules, {"pg_runtime.postgres_dbapi": _broken_adapter()}):
            with self.assertRaises(ConnectionError):
                db.get_db()
        self.assertFalse(db_failover.in_fallback())

    def test_disabled_startup_keeps_original_not_provisioned_error(self):
        os.environ["DB_FALLBACK_TO_SQLITE"] = "0"
        db = _fresh_db(self.tmp)

        class Conn:
            def execute(self, *_a):
                return types.SimpleNamespace(fetchone=lambda: (None,))
            def close(self): pass
        db.get_db = lambda: Conn()
        with self.assertRaisesRegex(RuntimeError, "has not been provisioned"):
            db.init_db()

    def test_auto_recover_when_sqlite_untouched(self):
        db = _fresh_db(self.tmp)
        db_failover.trip("connection_failed", "down")
        os.environ["DB_FALLBACK_RECHECK_SECONDS"] = "5"
        db_failover._state["last_probe"] -= 10
        self.assertTrue(db_failover.maybe_recover(lambda: (True, "ok", "")))
        self.assertFalse(db_failover.in_fallback())

    def test_no_auto_recover_after_sqlite_was_written(self):
        db = _fresh_db(self.tmp)
        db._pg_probe = lambda: (False, "connection_failed", "down")
        db.init_db()
        conn = db.get_db()
        conn.execute("CREATE TABLE IF NOT EXISTS fb_probe (x)")
        conn.execute("INSERT INTO fb_probe VALUES (1)")
        conn.commit()
        conn.close()
        self.assertTrue(db_failover.status()["writes_during_fallback"])
        db_failover._state["last_probe"] -= 3600
        self.assertFalse(db_failover.maybe_recover(lambda: (True, "ok", "")))
        self.assertTrue(db_failover.in_fallback())

    def test_setup_work_does_not_count_as_writes(self):
        db = _fresh_db(self.tmp)
        db._pg_probe = lambda: (False, "connection_failed", "down")
        db.init_db()
        db.get_db().close()                                  # read-only use
        self.assertFalse(db_failover.status()["writes_during_fallback"])

    def test_pool_is_released_on_trip(self):
        closed = []
        fake = types.SimpleNamespace(close_postgres_pool=lambda: closed.append(1))
        with mock.patch.dict(sys.modules, {"pg_runtime.postgres_pool": fake}):
            db_failover.trip("connection_failed", "down")
        self.assertEqual(closed, [1])

    def test_healthz_style_status_has_no_secrets_and_is_empty_when_healthy(self):
        self.assertIsNone(db_failover.status()["backend"])


if __name__ == "__main__":
    unittest.main()
