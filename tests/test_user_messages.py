from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # nutrition imports config, which caches DB_PATH

from errors import UserMessage  # noqa: E402
from nutrition import resolve as nutrition_resolve


class UserMessageTests(unittest.TestCase):
    def test_message_is_the_authored_text_and_bases_are_kept(self):
        class Example(UserMessage, ValueError):
            pass

        error = Example("portion is too large")
        self.assertEqual(error.message, "portion is too large")
        self.assertEqual(str(error), "portion is too large")
        self.assertIsInstance(error, ValueError)

    def test_plain_exceptions_carry_no_public_message(self):
        # Routes read ``exc.message`` only. A filesystem or network error has
        # no such attribute, so its text cannot be returned by mistake.
        self.assertFalse(hasattr(OSError(28, "No space left", "/data/x"), "message"))
        self.assertFalse(hasattr(RuntimeError("internal"), "message"))


class NormalizeNameTests(unittest.TestCase):
    def test_parentheticals_are_dropped(self):
        self.assertEqual(
            nutrition_resolve.parse_line(
                "2 Chicken Thigh (boneless)"
            ).name_normalized,
            "chicken thigh",
        )

    def test_unclosed_parentheses_do_not_stall(self):
        started = time.perf_counter()
        nutrition_resolve.parse_line("1 " + "(" * 200_000)
        self.assertLess(time.perf_counter() - started, 1.0)


if __name__ == "__main__":
    unittest.main()
