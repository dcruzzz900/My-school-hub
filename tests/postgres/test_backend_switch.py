"""get_db() backend switch: SQLite by default, PostgreSQL only when DATABASE_URL is set."""
import importlib, os, sqlite3, sys, tempfile, types, unittest
from unittest import mock

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def _db():
    import db
    return importlib.reload(db)


class BackendSwitchTests(unittest.TestCase):
    def test_default_is_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"DATA_DIR": tmp}):
            os.environ.pop("DATABASE_URL", None)
            db = _db()
            self.assertFalse(db.use_postgres())
            conn = db.get_db()
            try:
                self.assertIsInstance(conn, sqlite3.Connection)
            finally:
                conn.close()

    def test_blank_url_stays_sqlite(self):
        with mock.patch.dict(os.environ, {"DATABASE_URL": "   "}):
            self.assertFalse(_db().use_postgres())

    def test_url_selects_postgres_adapter(self):
        sentinel = object()
        fake = types.SimpleNamespace(PostgresConnectionAdapter=lambda: sentinel)
        with mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://u:p@h/d"}), \
             mock.patch.dict(sys.modules, {"pg_runtime.postgres_dbapi": fake}):
            db = _db()
            self.assertTrue(db.use_postgres())
            self.assertIs(db.get_db(), sentinel)

    def test_init_db_reset_refused_on_postgres(self):
        with mock.patch.dict(os.environ, {"DATABASE_URL": "postgresql://u:p@h/d"}):
            with self.assertRaises(RuntimeError):
                _db().init_db(reset=True)


if __name__ == "__main__":
    unittest.main()
