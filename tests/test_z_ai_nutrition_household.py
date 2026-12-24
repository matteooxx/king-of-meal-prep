"""4.3.0 Task 2: the household grams rule of the nutrition pick in
nutrition/resolve.py (HOUSEHOLD_ML, food_en_density, household_grams), as
measured in the prototype (evaluation round 6). No dataset, no provider."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # every test module fences the test database first

import unittest

from nutrition import resolve

TABLE = {"cucchiaio": 15, "cucchiai": 15, "cucchiaino": 5, "cucchiaini": 5,
         "bicchiere": 200, "bicchieri": 200, "tazza": 240, "tazze": 240,
         "glass": 200, "glasses": 200, "tsp": 5, "teaspoon": 5, "teaspoons": 5,
         "tbsp": 15, "tablespoon": 15, "tablespoons": 15, "cup": 240, "cups": 240}

PROBES = {"sugar snap peas": None, "milk powder": None, "powdered sugar": 0.85,
          "whipped cream": 0.99, "butter beans": None, "salt pork": None,
          "milk chocolate": None, "pasta cooked": None, "coconut milk": 1.03,
          "peanut butter": 0.95, "olive oil extra virgin": None, "oil sunflower": None,
          "vegetable oil": 0.92, "sugar white": None, "rice flour": 0.59,
          "pasta, cooked": 0.4, "olive oil, extra virgin": 0.92,
          "oil, sunflower": 0.92, "sugar, white": 0.85, "potatoes, boiled": None}


class HouseholdGrams(unittest.TestCase):
    def test_table(self):
        self.assertEqual(dict(resolve.HOUSEHOLD_ML), TABLE)
        with self.assertRaises(TypeError):
            resolve.HOUSEHOLD_ML["x"] = 1  # type: ignore[index]

    def test_density_key_rule(self):
        for name, want in PROBES.items():
            with self.subTest(name=name):
                self.assertEqual(resolve.food_en_density(name), want)
        self.assertIsNone(resolve.food_en_density(None))
        self.assertIsNone(resolve.food_en_density(""))

    def test_r6_spoon_lines(self):
        hg = resolve.household_grams
        self.assertEqual(round(hg(1, None, "cucchiaino di zucchero", "sugar, white"), 1), 4.2)
        self.assertEqual(round(hg(1, None, "cucchiaio olio extravergine di oliva",
                                  "olive oil, extra virgin"), 1), 13.8)
        for f in ("oil, sunflower", "vegetable oil", "vegetable oil, refined"):
            with self.subTest(food=f):
                self.assertEqual(round(hg(2, None, "cucchiai olio di semi", f), 1), 27.6)

    def test_unit_or_first_word(self):
        hg = resolve.household_grams
        self.assertAlmostEqual(hg(1, "cucchiaio", "olio extravergine di oliva", "olive oil"), 13.8)
        self.assertAlmostEqual(hg(2, "tbsp", "olio", "olive oil"), 27.6)
        self.assertAlmostEqual(hg(1, None, "tazza di latte", "milk, whole"), 247.2)
        self.assertAlmostEqual(hg(1, "Cucchiaio", "olio", "olive oil"), 13.8)
        self.assertIsNone(hg(1, "g", "cucchiaio olio", "olive oil"))

    def test_no_density_no_rule(self):
        hg = resolve.household_grams
        self.assertIsNone(hg(1, None, "cucchiaio parmigiano grattugiato", "cheese, parmesan, grated"))
        self.assertIsNone(hg(1, None, "cucchiaio capperi", "capers, canned"))
        self.assertIsNone(hg(1, "cup", "patate", "potatoes, boiled"))

    def test_bad_quantities(self):
        for q in (None, 0, -1, float("nan"), float("inf"), True):
            with self.subTest(q=q):
                self.assertIsNone(resolve.household_grams(q, "tbsp", "olio", "olive oil"))


if __name__ == "__main__":
    unittest.main()
