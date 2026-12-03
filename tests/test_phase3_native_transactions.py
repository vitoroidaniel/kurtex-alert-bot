"""Test PostgreSQL locks on the dedicated local CI database, never staging."""
import os
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import Mock, patch

from backend.database.transactions import core_transaction, repository_cursor


class RepositoryFailureTests(TestCase):
    def test_postgres_failure_never_opens_legacy_database(self):
        db = Mock()
        db.postgres_enabled.return_value = True
        with patch("backend.database.transactions.core_transaction", side_effect=RuntimeError("offline")):
            with self.assertRaises(RuntimeError):
                with repository_cursor(db, "/tmp"):
                    self.fail("must not yield")
        db.read_conn.assert_not_called()
        db.write_tx.assert_not_called()


@skipUnless(os.getenv("KURTEX_TEST_POSTGRES_URL"), "Dedicated PostgreSQL CI required")
class NativeTransactionTests(TestCase):
    def test_independent_inboxes_and_exclusive_compatibility_barrier(self):
        from psycopg import connect
        from psycopg.conninfo import conninfo_to_dict
        url = os.environ["KURTEX_TEST_POSTGRES_URL"]
        options = conninfo_to_dict(url)
        self.assertEqual(options.get("dbname"), "kurtex_test")
        self.assertIn(options.get("host"), ("localhost", "127.0.0.1", "::1"))
        with connect(url) as setup:
            if setup.execute("SELECT to_regnamespace('kurtex_core')").fetchone()[0]:
                self.fail("Refusing to alter an existing core schema")
            setup.execute("CREATE SCHEMA kurtex_core")
            setup.execute("CREATE TABLE kurtex_core.migration_receipt(version integer PRIMARY KEY)")
            setup.execute("INSERT INTO kurtex_core.migration_receipt VALUES(1)")
        class TestPool:
            @contextmanager
            def connection(self):
                with connect(url) as conn:
                    yield conn
        try:
            entered = Event()
            release = Event()
            def hold():
                with core_transaction(write=True, scope="notifications:a"):
                    entered.set()
                    if not release.wait(8):
                        raise AssertionError("test did not release transaction")
            def attempt(scope):
                with core_transaction(write=True, scope=scope):
                    return True
            with patch("backend.database.transactions.pool", return_value=TestPool()):
                with ThreadPoolExecutor(max_workers=3) as workers:
                    first = workers.submit(hold)
                    try:
                        self.assertTrue(entered.wait(4))
                        other = workers.submit(attempt, "notifications:b")
                        self.assertTrue(other.result(timeout=4))
                        same = workers.submit(attempt, "notifications:a")
                        self.assertFalse(same.done())
                        release.set()
                        self.assertTrue(same.result(timeout=4))
                        first.result(timeout=4)
                    finally:
                        release.set()
                entered.clear()
                release.clear()
                with ThreadPoolExecutor(max_workers=2) as workers:
                    first = workers.submit(hold)
                    try:
                        self.assertTrue(entered.wait(4))
                        exclusive = workers.submit(attempt, None)
                        self.assertFalse(exclusive.done())
                        release.set()
                        self.assertTrue(exclusive.result(timeout=4))
                        first.result(timeout=4)
                    finally:
                        release.set()
        finally:
            with connect(url) as setup:
                setup.execute("DROP SCHEMA kurtex_core CASCADE")
