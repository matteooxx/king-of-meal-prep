"""Schema 9: the ai_calls write-ahead CHECK keeps personal prompts on
confirmed local providers (plan §3.3, enforcement point 3)."""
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
    database = Path(config.DB_PATH)
    for path in database.parent.glob(database.name + "*"):
        path.unlink()
    backup_dir = Path(os.environ["DB_BACKUP_DIR"])
    if backup_dir.exists():
        for path in backup_dir.iterdir():
            path.unlink()
    db.init()


INSERT = (
    "INSERT INTO ai_calls (ts, run_id, attempt, task, role, privacy, "
    "provider_kind, locality, model, status) VALUES "
    "('2026-12-09T10:00:00', 'run', 1, 'task', 'quality', ?, "
    "'openai_compat', ?, 'model', 'started')"
)


class AiCallsPrivacyCheckTests(unittest.TestCase):
    def setUp(self):
        reset_database()

    def test_personal_rows_only_for_local_or_no_provider(self):
        connection = db._conn()
        for locality in ("hosted", "private"):
            with self.subTest(locality=locality):
                with self.assertRaisesRegex(
                    sqlite3.IntegrityError, "CHECK constraint failed"
                ):
                    connection.execute(INSERT, ("personal", locality))
        for privacy, locality in (
            ("personal", "local"),
            ("personal", "none"),
            ("generic", "hosted"),
            ("generic", "private"),
        ):
            connection.execute(INSERT, (privacy, locality))
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM ai_calls").fetchone()[0],
            4,
        )


if __name__ == "__main__":
    unittest.main()
