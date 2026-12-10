"""db.tx(): a BEGIN that times out leaves the thread usable; nesting is
still refused; an interrupted transaction is rolled back."""
from __future__ import annotations

import os
import sys
import sqlite3
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory

import config
import db


def reset_database() -> None:
    db.close_thread_conn()
    db._local.in_tx = False
    database = Path(config.DB_PATH)
    for path in database.parent.glob(database.name + "*"):
        path.unlink()
    backup_dir = Path(os.environ["DB_BACKUP_DIR"])
    if backup_dir.exists():
        for path in backup_dir.iterdir():
            path.unlink()
    db.init()


def write(c: sqlite3.Connection, key: str) -> None:
    c.execute(
        "INSERT INTO settings_kv (key, value_json, updated_at, is_default) "
        "VALUES (?, '1', '2026-12-09T10:00:00+00:00', 0)", (key,))


def keys() -> set[str]:
    return {r[0] for r in db._conn().execute(
        "SELECT key FROM settings_kv WHERE key LIKE 'tx_test_%'")}


class TxTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    def test_a_begin_that_times_out_leaves_the_thread_usable(self):
        holder = sqlite3.connect(config.DB_PATH, isolation_level=None)
        try:
            holder.execute("BEGIN IMMEDIATE")
            db._conn().execute("PRAGMA busy_timeout = 100")
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                with db.tx() as c:
                    write(c, "tx_test_blocked")
            self.assertFalse(getattr(db._local, "in_tx", False))
        finally:
            holder.execute("ROLLBACK")
            holder.close()
        with db.tx() as c:
            write(c, "tx_test_after")
        self.assertEqual(keys(), {"tx_test_after"})

    def test_the_write_lock_is_taken_at_begin(self):
        # BEGIN IMMEDIATE: before any statement runs, another writer waits.
        other = sqlite3.connect(config.DB_PATH, isolation_level=None,
                                timeout=0.1)
        try:
            with db.tx():
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
            other.execute("BEGIN IMMEDIATE")
            other.execute("ROLLBACK")
        finally:
            other.close()

    def test_nesting_is_still_refused(self):
        with self.assertRaisesRegex(RuntimeError, "nested"):
            with db.tx() as c:
                write(c, "tx_test_outer")
                with db.tx():
                    pass
        self.assertEqual(keys(), set())
        self.assertFalse(getattr(db._local, "in_tx", False))
        with db.tx() as c:
            write(c, "tx_test_after")
        self.assertEqual(keys(), {"tx_test_after"})

    def test_an_interrupted_transaction_is_rolled_back(self):
        with self.assertRaises(KeyboardInterrupt):
            with db.tx() as c:
                write(c, "tx_test_interrupted")
                raise KeyboardInterrupt
        self.assertFalse(db._conn().in_transaction)
        self.assertEqual(keys(), set())
        with db.tx() as c:
            write(c, "tx_test_after")
        self.assertEqual(keys(), {"tx_test_after"})


if __name__ == "__main__":
    unittest.main()
