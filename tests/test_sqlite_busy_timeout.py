"""Focused regression tests for the explicit SQLite busy timeout.

Every connection returned by tenancy.connect() must report the configured
finite busy_timeout via PRAGMA busy_timeout. Lock contention must wait up to
the configured timeout and fail loudly (OperationalError) when the lock is
held longer, while succeeding when the lock is released before timeout.

The production default is 15000 ms; tests override tenancy.BUSY_TIMEOUT_MS to
a small value so the suite does not wait 15 seconds, while a dedicated test
proves the production default is exactly 15000 ms.
"""
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

import tenancy


def _fresh_db_path():
    return Path(tempfile.mkdtemp()) / "bt.sqlite3"


class BusyTimeoutTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "bt.sqlite3"
        self._old_db = tenancy.DB_PATH
        self._old_timeout = tenancy.BUSY_TIMEOUT_MS
        tenancy.DB_PATH = self.db_path
        # Seed schema on the disposable DB.
        c = tenancy.connect()
        try:
            c.execute("CREATE TABLE t(id INTEGER PRIMARY KEY)")
        finally:
            c.close()

    def tearDown(self):
        tenancy.DB_PATH = self._old_db
        tenancy.BUSY_TIMEOUT_MS = self._old_timeout
        self._tmp.cleanup()

    def test_production_default_is_15000(self):
        self.assertEqual(tenancy.BUSY_TIMEOUT_MS, 15000)

    def test_connect_reports_explicit_busy_timeout_15000(self):
        # Use a fresh path so the production default is exercised un-mocked.
        tenancy.DB_PATH = Path(self._tmp.name) / "prod.sqlite3"
        tenancy.BUSY_TIMEOUT_MS = 15000
        c = tenancy.connect()
        try:
            self.assertEqual(c.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
        finally:
            c.close()

    def test_lock_contention_waits_up_to_configured_timeout(self):
        tenancy.BUSY_TIMEOUT_MS = 80
        c1 = tenancy.connect()
        c2 = tenancy.connect()
        try:
            c1.execute("BEGIN IMMEDIATE")
            start = time.monotonic()
            with self.assertRaises(sqlite3.OperationalError):
                c2.execute("INSERT INTO t(id) VALUES(1)")
            elapsed = time.monotonic() - start
            # It waited roughly the configured small timeout rather than the
            # 15000 ms production default, and well under 15 seconds.
            self.assertGreaterEqual(elapsed, 0.05)
            self.assertLess(elapsed, 5.0)
        finally:
            try:
                c1.execute("COMMIT")
            except Exception:
                pass
            c1.close()
            c2.close()

    def test_lock_released_before_timeout_allows_second_writer(self):
        tenancy.BUSY_TIMEOUT_MS = 500
        c1 = tenancy.connect()
        try:
            c1.execute("BEGIN IMMEDIATE")
            result = {}
            def blocked_writer():
                c2 = tenancy.connect()
                try:
                    start = time.monotonic()
                    c2.execute("INSERT INTO t(id) VALUES(1)")
                    c2.commit()
                    result["ok"] = True
                    result["elapsed"] = time.monotonic() - start
                except Exception as e:
                    result["ok"] = False
                    result["error"] = repr(e)
                finally:
                    c2.close()
            t = threading.Thread(target=blocked_writer)
            t.start()
            time.sleep(0.03)
            c1.execute("COMMIT")
            t.join(timeout=5)
            self.assertTrue(result.get("ok"), result.get("error"))
            check = tenancy.connect()
            try:
                self.assertEqual(check.execute("SELECT COUNT(*) FROM t").fetchone()[0], 1)
            finally:
                check.close()
            # Succeeded well within the configured timeout; no 15s wait.
            self.assertLess(result["elapsed"], 5.0)
        finally:
            try:
                c1.execute("COMMIT")
            except Exception:
                pass
            c1.close()

    def test_busy_timeout_is_applied_to_every_connect_call(self):
        # Repeated connect() calls must each report the configured timeout.
        tenancy.BUSY_TIMEOUT_MS = 250
        conns = [tenancy.connect() for _ in range(3)]
        try:
            for c in conns:
                self.assertEqual(c.execute("PRAGMA busy_timeout").fetchone()[0], 250)
        finally:
            for c in conns:
                c.close()


if __name__ == "__main__":
    unittest.main()