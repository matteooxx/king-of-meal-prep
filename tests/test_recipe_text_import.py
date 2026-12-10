from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # every test module fences the test database first

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from recipes import text_import


class TextImportTests(unittest.TestCase):
    def test_sectioned_recipe(self):
        parsed = text_import.parse(
            """Lemon chicken
Serves 4
Total time: 35 minutes

Ingredients
- 600 g chicken breast
- 2 lemons

Method
1. Heat the oven.
2. Roast until cooked.
"""
        )
        self.assertEqual(parsed["name"], "Lemon chicken")
        self.assertEqual(parsed["servings"], 4)
        self.assertEqual(parsed["total_time_min"], 35)
        self.assertEqual(
            parsed["ingredients"],
            ["600 g chicken breast", "2 lemons"],
        )
        self.assertEqual(
            parsed["steps"],
            ["Heat the oven.", "Roast until cooked."],
        )

    def test_requires_ingredients(self):
        with self.assertRaisesRegex(ValueError, "Ingredients"):
            text_import.parse("A title\n\nJust some prose")

    def test_servings_and_time_accept_optional_separators(self):
        for line, servings, minutes in (
            ("Serves 4\nTime 20 min", 4, 20),
            ("Servings: 6\nTotal time: 35 minutes", 6, 35),
            ("Yield - 2\nTime  -  5 minute", 2, 5),
            ("serves:12\ntime:90min", 12, 90),
        ):
            parsed = text_import.parse(
                f"Soup\n{line}\n\nIngredients\n- 1 onion\n"
            )
            self.assertEqual(parsed["servings"], servings, line)
            self.assertEqual(parsed["total_time_min"], minutes, line)

    def test_long_whitespace_runs_do_not_stall_parsing(self):
        # The servings and time patterns used to backtrack quadratically on
        # a keyword followed by a long run of spaces: about eight seconds for
        # one 30,000-character request, the size the import route accepts.
        padding = " " * 30_000
        started = time.perf_counter()
        parsed = text_import.parse(
            f"Soup\nserves{padding}x\ntime{padding}x\n\n"
            "Ingredients\n- 1 onion\n"
        )
        self.assertLess(time.perf_counter() - started, 1.0)
        self.assertEqual(parsed["servings"], 1)
        self.assertIsNone(parsed["total_time_min"])


if __name__ == "__main__":
    unittest.main()
