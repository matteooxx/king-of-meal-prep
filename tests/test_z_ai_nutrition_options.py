"""4.3.0 Task 1: the option list food_en_options (nutrition/resolve.py).

- the constants equal the measured prototype's (evaluation round 6);
- parity with the prototype on the fill dataset (expected lists produced by
  the prototype);
- rows without usable numbers are never offered;
- the state rule applies to the extra entries only;
- the five option lists of the round 6 rejected request are reproduced;
- a missing dataset raises sqlite3.Error.

Public USDA names only; no network."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_z_ai_nutrition_fill import DATASET, FillCase  # noqa: E402

import config  # noqa: E402
from nutrition import bootstrap  # noqa: E402
from nutrition import resolve  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "nutrition_pick_r6.json"


def keys(name: str) -> list[str]:
    return [r["key"] for r in resolve.food_en_options(name)]


def make_dataset(path: Path, rows) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(bootstrap.SCHEMA)
        connection.executemany(
            "INSERT INTO ingredients (key, name, category, kcal_100g, protein_100g, "
            "carbs_100g, fat_100g, fiber_100g, source) "
            "VALUES (?, ?, NULL, ?, ?, ?, ?, ?, 'usda')", rows)
        connection.commit()
    finally:
        connection.close()


class OwnDataset(unittest.TestCase):
    """A temporary dataset of the test's own rows."""

    def use(self, rows) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "nutrition.db"
        make_dataset(path, rows)
        resolve.close_thread_conn()
        patcher = mock.patch.object(config, "NUTRITION_DB", str(path))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(resolve.close_thread_conn)


class OptionsConstants(unittest.TestCase):

    def test_constants(self):
        self.assertEqual(resolve.FOOD_EN_PROCESSED, frozenset({
            "cooked", "boiled", "roasted", "baked", "fried", "grilled", "steamed",
            "stewed", "braised", "broiled", "microwaved", "toasted", "prepared",
            "heated", "simmered", "canned", "drained", "mashed", "smoked", "pickled",
            "frozen", "dehydrated", "sauteed", "rotisserie", "poached", "scrambled",
            "breaded", "juice", "powder", "infant", "babyfood", "restaurant", "fast",
            "mix"}))
        self.assertEqual(resolve.FOOD_EN_RAWISH, frozenset({
            "raw", "dry", "uncooked", "fresh", "unprepared", "dried"}))
        self.assertEqual(resolve.FOOD_EN_SPECIAL, frozenset({
            "diet", "low", "reduced", "light", "lite", "free", "imitation",
            "substitute", "fortified", "flavored", "flavoured", "sweetened",
            "meatless", "nonfat", "lowfat", "skim", "cholesterol"}))
        self.assertEqual(resolve.FOOD_EN_STOP, frozenset({
            "with", "without", "and", "the", "for", "from", "not", "type", "style",
            "added"}))
        self.assertEqual(resolve.FOOD_EN_WORDS_MAX, 6)
        self.assertEqual(resolve.FOOD_EN_EXTRA_MAX, 5)


class OptionsOnTheFillDataset(FillCase):

    EXPECTED = {
        "almonds": ["usda:almonds", "usda:almond-oil"],
        "olive oil, extra virgin": ["usda:oil-blend", "usda:olive-oil", "usda:almond-oil"],
        "potatoes": ["usda:potato-skin", "usda:potato", "usda:sweet-potato-leaves"],
        "zucchini": ["usda:zucchini-raw"],
        "zucchini, boiled": ["usda:zucchini-boiled"],
        "cheese, mozzarella": ["usda:mozzarella-whole", "usda:parmesan",
                               "usda:mozzarella-nonfat", "usda:mozzarella-substitute"],
        "lentils": ["usda:lentils-boiled", "usda:lentils-broth"],
        "water": ["usda:water-bottled", "usda:water-convolvulus"],
        "sugar": ["usda:sugar", "usda:sugar-apples"],
        "chicken breast, raw": ["usda:chicken-skinless", "usda:chicken-skin-on"],
        "sweet potato, raw": ["usda:potato-skin", "usda:potato", "usda:cherries",
                              "usda:sweet-potato-leaves"],
        "fiberless thing": ["usda:junk-fiber"],
        "chickpeas": [], "zorblax paste": [],
    }

    def test_parity_with_the_prototype_on_the_fill_dataset(self):
        self.assertTrue(DATASET)
        for food, expected in self.EXPECTED.items():
            with self.subTest(food=food):
                self.assertEqual(keys(food), expected)

    def test_unusable_numbers_are_never_offered(self):
        self.assertEqual(keys("garbage food, raw"), [])

    def test_errors_are_let_through(self):
        resolve.close_thread_conn()
        with mock.patch.object(config, "NUTRITION_DB",
                               str(Path(self._tmp.name) / "missing" / "none.db")):
            with self.assertRaises(sqlite3.Error):
                resolve.food_en_options("water")
        resolve.close_thread_conn()


class StateRule(OwnDataset):

    def test_state_rule_for_extra_entries(self):
        self.use([
            ("usda:pasta-cooked", "Pasta, cooked, enriched", 158, 5.8, 30.9, 0.9, 1.8),
            ("usda:pasta-dry", "Pasta, dry, unenriched", 371, 13, 74.7, 1.5, 3.2),
            ("usda:provolone", "Cheese, provolone", 351, 25.6, 2.1, 26.6, 0),
            ("usda:provolone-light", "Cheese, provolone, reduced fat",
             274, 24.7, 3.5, 17.6, 0),
        ])
        self.assertEqual(keys("pasta, cooked"), ["usda:pasta-cooked"])
        self.assertEqual(keys("pasta"), ["usda:pasta-dry"])
        self.assertEqual(keys("provolone cheese, smoked"),
                         ["usda:provolone", "usda:provolone-light"])


class RoundSixLists(OwnDataset):

    def test_r6_stored_lists(self):
        fx = json.loads(FIXTURE.read_text(encoding="utf-8"))
        full = fx["full_names"]
        names = list(dict.fromkeys(
            n for option in fx["options"] for n in option.split("\n")))
        self.use([(f"usda:r6-{i}", full.get(n, n), 100, 5, 10, 3, 1)
                  for i, n in enumerate(names)])
        self.assertEqual(len(fx["foods"]), len(fx["options"]))
        for food, stored in zip(fx["foods"], fx["options"]):
            with self.subTest(food=food):
                got = "\n".join(r["name"][:80]
                                for r in resolve.food_en_options(food)[:15])
                self.assertEqual(got, stored)


if __name__ == "__main__":
    unittest.main()
