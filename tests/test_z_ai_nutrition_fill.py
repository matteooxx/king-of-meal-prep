"""The AI nutrition fill pass (4.2.0, Task 3; 4.3.0: the pick over the
option list): nutrition/ai_fill.py, the dataset matching it uses
(nutrition.resolve: food_en_exact, food_en_candidates, food_en_options,
food_en_off_exact, closest_food, dataset_ready, known_grams,
household_grams) and the non-hosted run option of ai.run (allow_hosted).

`ai.run` is replaced by FakeAI: it checks the inputs with the registered
task, builds a numbered answer from a script, passes it through the task's
own validation (task.accept) as the router would, and raises
AIUnavailable("invalid_output") when that rejects it. It records every call
and whether a db transaction was open at the time. No provider, no network.
The nutrition dataset is a small file with the bootstrap schema. Its rows are
invented, or real public-domain USDA FoodData Central names and numbers where
a comment says so; no personal or deployment data (docs/PUBLIC-GIT.md).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)
from _fake_dns import FakeDns  # noqa: E402  (tests/_fake_dns.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory

import json  # noqa: E402
import os  # noqa: E402
import sqlite3  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import unittest  # noqa: E402
from types import SimpleNamespace  # noqa: E402
from unittest import mock  # noqa: E402

import config  # noqa: E402
import db  # noqa: E402
import ai  # noqa: E402
from ai import registry as _registry  # noqa: E402
from ai import router as R  # noqa: E402
from ai import store  # noqa: E402
from ai.adapters import HTTPRequest, ProviderError, Reply  # noqa: E402
from ai.registry import (GENERIC, RECIPE_CONTENT, TYPED, UNLIMITED,  # noqa: E402
                         InvalidOutput, Prompt, Registry, RegistrationError,
                         Spec, Task)
from ai.tasks import ingredient_normalize as NORM  # noqa: E402
from ai.tasks import nutrition_estimate as EST  # noqa: E402
from nutrition import ai_fill  # noqa: E402
from nutrition import bootstrap  # noqa: E402
from nutrition import resolve  # noqa: E402
from recipes import dao as recipes_dao  # noqa: E402

MARKER = "2026-12-22T10:00:00+00:00"
NEWER = "2026-12-22T11:00:00+00:00"
VALUES = ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g")

# (key, name, kcal, protein, carbs, fat, fiber, source), in rowid order.
# USDA names and values as the 2026-12-23 trial found them (kcal, protein,
# carbs, fat; fiber invented), plus invented rows for the other cases.
DATASET = (
    ("usda:watermelon", "Watermelon, raw", 30.0, 0.61, 7.55, 0.15, 0.4, "usda"),
    ("usda:watercress", "Watercress, raw", 11.0, 2.3, 1.29, 0.1, 0.5, "usda"),
    ("usda:water-convolvulus", "Water convolvulus,raw", 19.0, 2.6, 3.1, 0.2, 2.1, "usda"),
    ("usda:water-bottled", "Water, bottled, generic", 0.0, 0.0, 0.0, 0.0, 0.0, "usda"),
    ("usda:chicken-skin-on",
     "Chicken, broilers or fryers, breast, meat and skin, raw",
     172.0, 20.85, 0.0, 9.25, 0.0, "usda"),
    ("usda:chicken-skinless",
     "Chicken, broiler or fryers, breast, skinless, boneless, meat only, raw",
     120.0, 22.5, 0.0, 2.62, None, "usda"),
    ("usda:mozzarella-nonfat", "Cheese, mozzarella, nonfat", 141.0, 31.7, 3.5, 0.0, 0.0,
     "usda"),
    ("usda:mozzarella-whole", "Cheese, mozzarella, whole milk", 299.0, 22.2, 2.4, 22.1,
     0.0, "usda"),
    ("usda:mozzarella-substitute", "Cheese substitute, mozzarella", 248.0, 11.47, 23.67,
     12.22, 0.0, "usda"),
    ("usda:almond-oil", "Oil, almond", 884.0, 0.0, 0.0, 100.0, 0.0, "usda"),
    ("usda:almonds", "Nuts, almonds", 579.0, 21.1, 21.6, 49.9, 12.5, "usda"),
    # Same length (28) and score as the next row: rowid would put it first,
    # the word-position term of the order must not.
    ("usda:oil-blend", "Oil, corn, peanut, and olive", 884.0, 0.0, 0.0, 100.0, 0.0,
     "usda"),
    ("usda:olive-oil", "Oil, olive, salad or cooking", 884.0, 0.0, 0.0, 100.0, 0.0,
     "usda"),
    ("usda:sugar-apples", "Sugar-apples, (sweetsop), raw", 94.0, 2.1, 23.6, 0.3, 4.4,
     "usda"),
    ("usda:sugar", "Sugars, granulated", 385.0, 0.0, 99.6, 0.32, 0.0, "usda"),
    ("usda:mayo-tofu", "Mayonnaise, made with tofu", 322.0, 6.0, 3.1, 31.8, 0.0, "usda"),
    ("usda:mayo", "Salad dressing, mayonnaise, regular", 680.0, 1.0, 0.6, 74.8, 0.0,
     "usda"),
    ("usda:potato-skin", "Potatoes, raw, skin", 58.0, 2.57, 12.44, 0.1, 2.5, "usda"),
    ("usda:potato", "Potatoes, flesh and skin, raw", 77.0, 2.0, 17.5, 0.1, 2.1, "usda"),
    ("usda:sweet-potato-leaves", "Sweet potato leaves, raw", 42.0, 2.5, 8.8, 0.5, 2.0,
     "usda"),
    ("usda:parmesan", "Cheese, parmesan, grated", 421.0, 29.6, 12.4, 28.0, 0.0, "usda"),
    ("usda:onion", "Onions, raw", 40.0, 1.1, 9.34, 0.1, 1.7, "usda"),
    ("usda:banana", "Bananas, raw", 89.0, 1.09, 22.84, 0.33, 2.6, "usda"),
    ("usda:honey", "Honey", 304.0, 0.3, 82.4, 0.0, 0.2, "usda"),
    ("usda:rice", "Rice, white, long-grain, raw", 365.0, 7.1, 80.0, 0.7, 1.3, "usda"),
    ("usda:snack-axb", "Snack axb mix", 450.0, 8.0, 60.0, 20.0, 3.0, "usda"),
    # Plurals in "y"/"ies" (real USDA names and numbers; "Berries, mixed,
    # frozen" invented).
    ("usda:strawberry-drink", "Beverages, V8 SPLASH Juice Drinks, Strawberry Kiwi",
     29.0, 0.0, 7.4, 0.0, 0.0, "usda"),
    ("usda:strawberries", "Strawberries, raw", 32.0, 0.67, 7.68, 0.3, 2.0, "usda"),
    ("usda:acerola", "Acerola, (west indian cherry), raw", 32.0, 0.4, 7.69, 0.3, 1.1,
     "usda"),
    ("usda:cherries", "Cherries, sweet, raw", 63.0, 1.06, 16.01, 0.2, 2.1, "usda"),
    ("usda:anchovy", "Fish, anchovy, european, raw", 131.0, 20.35, 0.0, 4.84, 0.0,
     "usda"),
    ("usda:blueberries", "Blueberries, raw", 57.0, 0.74, 14.49, 0.33, 2.4, "usda"),
    ("usda:berries", "Berries, mixed, frozen", 48.0, 0.7, 11.5, 0.3, 3.0, "usda"),
    # A 0-kcal "ice" must not take it (real USDA name and numbers).
    ("usda:ice-pop",
     "Frozen novelties, ice type, sugar free, orange, cherry, and grape POPSICLE pops",
     21.0, 0.0, 5.1, 0.0, 0.0, "usda"),
    ("usda:tomato", "Tomatoes, red, ripe, raw, year round average", 18.0, 0.88, 3.89,
     0.2, 1.2, "usda"),
    ("usda:figs", "Figs, raw", 74.0, 0.75, 19.18, 0.3, 2.9, "usda"),
    ("usda:pe-tsai", "Pe tsai, raw", 16.0, 1.2, 3.2, 0.2, 1.2, "usda"),
    ("usda:pasta-dente", "Pasta dente, dry", 371.0, 13.0, 75.0, 1.5, 3.2, "usda"),
    # Ties: each group has equal numbers, so only the order picks.
    ("usda:zucchini-boiled", "Zucchini, boiled", 50.0, 2.0, 8.0, 0.5, 1.0, "usda"),
    ("usda:zucchini-raw", "Zucchini, raw, baby, sliced", 50.0, 2.0, 8.0, 0.5, 1.0,
     "usda"),
    ("usda:okra-cut", "Okra, cut, wet", 50.0, 2.0, 8.0, 0.5, 1.0, "usda"),
    ("usda:okra-plain", "Okra, unseasoned", 50.0, 2.0, 8.0, 0.5, 1.0, "usda"),
    ("usda:leek-steamed", "Leek, steamed", 50.0, 2.0, 8.0, 0.5, 1.0, "usda"),
    ("usda:leek-boiled", "Leek, boiled", 50.0, 2.0, 8.0, 0.5, 1.0, "usda"),
    ("usda:beet-fried", "Beet, fried", 50.0, 2.0, 8.0, 0.5, 1.0, "usda"),
    ("usda:beet-baked", "Beet, baked", 50.0, 2.0, 8.0, 0.5, 1.0, "usda"),
    ("usda:lentils-broth", "Lentils, broth, canned", 50.0, 2.0, 8.0, 0.5, 1.0, "usda"),
    ("usda:lentils-boiled", "Lentils, boiled, canned, salted", 50.0, 2.0, 8.0, 0.5,
     1.0, "usda"),
    # A name with no word character.
    ("usda:dots", "...", 50.0, 2.0, 8.0, 0.5, 1.0, "usda"),
    # Garbage numbers: REAL affinity keeps the text.
    ("usda:garbage", "Garbage food, raw", "abc", 2.0, 8.0, 0.5, 1.0, "usda"),
    ("usda:junk-exact", "Junk exact", 100.0, "abc", 10.0, 3.0, 1.0, "usda"),
    ("usda:junk-fiber", "Fiberless thing, raw", 50.0, 2.0, 8.0, 0.5, "abc", "usda"),
    # A name with no numbers: must never count as a match.
    ("usda:chickpeas", "Chickpeas, mature seeds, raw", None, None, None, None, None,
     "usda"),
    ("off:bar", "Example bar", 400.0, 10.0, 60.0, 15.0, 5.0, "off"),
    ("off:almonds", "Almonds", 600.0, 20.0, 20.0, 52.0, 10.0, "off"),
    ("off:hollow", "Hollow food", None, None, None, None, None, "off"),
    ("off:partial", "Partial food", 100.0, 5.0, None, 1.0, None, "off"),
)
FILLER = 600  # enough rows that a scan and an index search differ

# A generic estimate per 100 g that passes nutrition_estimate's checks.
DEFAULT_ESTIMATE = {"kcal": 100.0, "protein_g": 5.0, "carbs_g": 10.0,
                    "fat_g": 3.0, "fiber_g": 1.0}


def build_dataset(path: Path) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(bootstrap.SCHEMA)
        connection.executemany(
            "INSERT INTO ingredients (key, name, category, kcal_100g, protein_100g, "
            "carbs_100g, fat_100g, fiber_100g, source) "
            "VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?)", DATASET)
        connection.executemany(
            "INSERT INTO ingredients (key, name, category, kcal_100g, protein_100g, "
            "carbs_100g, fat_100g, fiber_100g, source) "
            "VALUES (?, ?, NULL, 1, 1, 1, 1, 1, ?)",
            [(f"{src}:filler-{i}", f"Filler item {i:05d}", src)
             for src in ("usda", "off") for i in range(FILLER)])
        connection.commit()
    finally:
        connection.close()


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


def line(name, quantity=None, unit=None, **over) -> dict:
    out = {"display_name": name, "quantity": quantity, "unit": unit,
           "nutrition_source": "manual", "nutrition_confidence": "unknown",
           "nutrition_basis": "no_dataset_match"}
    out.update(over)
    return out


_LINE_COLUMNS = ("ingredient_key", "display_name", "display_name_it", "quantity",
                 "unit", "optional", *VALUES, "nutrition_source",
                 "nutrition_confidence", "nutrition_basis", "nutrition_key",
                 "nutrition_grams", "grams_estimated", "nutrition_picked")


def insert_line(rid: int, position: int, spec: dict) -> int:
    row = {"ingredient_key": "name:" + spec["display_name"].lower().replace(" ", "-"),
           "display_name_it": None, "optional": 0, "grams_estimated": 0,
           "nutrition_picked": 0, "nutrition_key": None, "nutrition_grams": None,
           **{k: None for k in VALUES}}
    row.update(spec)
    cols = [c for c in _LINE_COLUMNS if c in row]
    cur = db._conn().execute(
        f"INSERT INTO recipe_ingredients (recipe_id, position, {', '.join(cols)}) "
        f"VALUES (?, ?, {', '.join('?' for _ in cols)})",
        (rid, position, *(row[c] for c in cols)))
    return int(cur.lastrowid)


def make_recipe(lines=(), *, servings=2, pending=MARKER) -> int:
    cur = db._conn().execute(
        "INSERT INTO recipes (name, source, servings, created_at, "
        "nutrition_ai_pending_at) VALUES ('Test dish', 'manual', ?, ?, ?)",
        (servings, "2026-12-01T09:00:00+00:00", pending))
    rid = int(cur.lastrowid)
    for pos, spec in enumerate(lines):
        insert_line(rid, pos, spec)
    return rid


def lines_of(rid: int) -> list[dict]:
    return [dict(r) for r in db._conn().execute(
        "SELECT * FROM recipe_ingredients WHERE recipe_id = ? ORDER BY position, id",
        (rid,))]


def recipe(rid: int) -> dict:
    return dict(db._conn().execute("SELECT * FROM recipes WHERE id = ?",
                                   (rid,)).fetchone())


def resave(rid: int, specs: list[dict]) -> None:
    """What a save does to the lines: delete them all and insert them again
    (recipes/dao.py update). Does not touch the pending marker."""
    recipes_dao.update(rid, fields={}, ingredients=specs)


class FakeAI:
    """ai.run's signature. `normalize` maps a line text to (food_en, grams,
    grams_estimated); `estimate` maps a food (lower case) to its per-100 g
    values (DEFAULT_ESTIMATE otherwise); `pick` maps a food (lower case) to
    its nutrition_pick entry (0, none, otherwise); `pick_reply(checked)`,
    when given, returns the raw nutrition_pick answer list instead. `fail`
    maps a call number (1-based, over all calls) to an AIUnavailable reason;
    `hooks` maps a call number to a callable run before the answer is
    returned."""

    def __init__(self, normalize=None, estimate=None, *, pick=None, pick_reply=None,
                 fail=None, hooks=None):
        self.normalize = dict(normalize or {})
        self.estimate = dict(estimate or {})
        self.pick = dict(pick or {})
        self.pick_reply = pick_reply
        self.fail = dict(fail or {})
        self.hooks = dict(hooks or {})
        self.calls: list[tuple[str, dict, bool]] = []
        self.in_tx: list[bool] = []

    def tasks(self) -> list[str]:
        return [c[0] for c in self.calls]

    def inputs(self, task: str) -> list[dict]:
        return [c[1] for c in self.calls if c[0] == task]

    def hosted(self) -> list[tuple[str, bool]]:
        """(task, the allow_hosted it got) per call."""
        return [(c[0], c[2]) for c in self.calls]

    def __call__(self, task, /, *, allow_hosted=True, **inputs):
        self.in_tx.append(store.in_transaction())
        self.calls.append((task, dict(inputs), allow_hosted))
        number = len(self.calls)
        spec = _registry.get(task)
        checked = spec.check_inputs(inputs)  # the caller's inputs are valid
        if number in self.fail:
            raise ai.AIUnavailable(self.fail[number])
        if task == "ingredient_normalize":
            answer = []
            for i, text in enumerate(checked["lines"], 1):
                food, grams, estimated = self.normalize.get(
                    text, ("unscripted food", 100.0, False))
                answer.append({"line": i, "food_en": food, "grams": grams,
                               "grams_estimated": estimated})
        elif task == "nutrition_pick":
            answer = (self.pick_reply(checked) if self.pick_reply is not None else
                      [{"food": i, "entry": self.pick.get(food.lower(), 0)}
                       for i, food in enumerate(checked["foods"], 1)])
        else:
            answer = [{"item": i, **self.estimate.get(food.lower(), DEFAULT_ESTIMATE)}
                      for i, food in enumerate(checked["foods"], 1)]
        if number in self.hooks:
            self.hooks[number]()
        try:
            data = spec.accept(answer, checked)
        except InvalidOutput:
            raise ai.AIUnavailable("invalid_output") from None
        return SimpleNamespace(data=data, task=task)


class FillCase(unittest.TestCase):

    def setUp(self):
        reset_database()
        self._tmp = tempfile.TemporaryDirectory()
        self.dataset = Path(self._tmp.name) / "nutrition.db"
        build_dataset(self.dataset)
        resolve.close_thread_conn()
        patcher = mock.patch.object(config, "NUTRITION_DB", str(self.dataset))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        resolve.close_thread_conn()
        db.close_thread_conn()
        self._tmp.cleanup()

    def fill(self, fake: FakeAI, rid: int, **kw) -> str:
        kw.setdefault("allow_hosted", True)
        with mock.patch.object(ai, "run", fake):
            result = ai_fill.fill_recipe(rid, **kw)
        self.assertNotIn(True, fake.in_tx, "ai.run was called inside a transaction")
        return result

    def assertUnchanged(self, before: list[dict], after: list[dict]):
        self.assertEqual(after, before)


# ----------------------------------------------------------------- lookups


def estimate(kcal, protein, carbs, fat, fiber=0.0) -> dict:
    return {"kcal": float(kcal), "protein_g": float(protein), "carbs_g": float(carbs),
            "fat_g": float(fat), "fiber_g": float(fiber)}


def candidate(kcal, protein, carbs, fat, name="cand") -> dict:
    """A dataset-row stand-in for closest_food."""
    return {"name": name, "kcal_100g": kcal, "protein_100g": protein,
            "carbs_100g": carbs, "fat_100g": fat}


# (food_en, estimate, expected key or None for the AI estimate), checked
# through the functions and through a full fill_recipe.
MATCHES = (
    ("water", estimate(0, 0, 0, 0), "usda:water-bottled"),
    ("chicken breast, raw", estimate(120, 22.5, 0, 2.6), "usda:chicken-skinless"),
    ("mozzarella cheese", estimate(300, 22, 2.2, 22), "usda:mozzarella-whole"),
    ("almonds", estimate(579, 21, 22, 50), "usda:almonds"),
    ("olive oil", estimate(884, 0, 0, 100), "usda:olive-oil"),
    ("sugar", estimate(387, 0, 100, 0), "usda:sugar"),
    ("mayonnaise", estimate(680, 1, 0.6, 75), "usda:mayo"),
    ("potatoes, raw", estimate(77, 2, 17, 0.1), "usda:potato"),
    ("onion, raw", estimate(40, 1.1, 9.3, 0.1), "usda:onion"),
    ("banana, raw", estimate(89, 1.1, 22.8, 0.3), "usda:banana"),
    # y/ies plurals: before 2026-12-23 "strawberry" reached only the drink,
    # "cherry" only Acerola and the ice pop, "anchovies" nothing.
    ("strawberry", estimate(32, 0.7, 7.7, 0.3), "usda:strawberries"),
    ("cherry", estimate(63, 1.1, 16, 0.2), "usda:cherries"),
    ("anchovies", estimate(131, 20.4, 0, 4.8), "usda:anchovy"),
    # "es" plurals.
    ("tomato", estimate(18, 0.9, 3.9, 0.2), "usda:tomato"),
    ("potato", estimate(77, 2, 17, 0.1), "usda:potato"),
    # A low estimate: the 21-kcal ice pop is not close to a 0-kcal ice
    # (tolerance min(30, max(10, 0)) = 10).
    ("ice", estimate(0, 0, 0, 0), None),
    # Garbage numbers in the only candidate: never close, never raises.
    ("garbage food", estimate(50, 2, 8, 0.5), None),
    ("parmesan cheese, grated", estimate(431, 38, 4, 29), None),
    ("zzz unknown food", estimate(100, 5, 10, 3), None),
)


class DatasetMatchTests(FillCase):

    def keys(self, rows):
        return [r["key"] for r in rows]

    def test_constants(self):
        self.assertEqual(resolve.KCAL_TOLERANCE_MIN, 30.0)
        self.assertEqual(resolve.KCAL_TOLERANCE_SHARE, 0.25)
        self.assertEqual(resolve.MACRO_TOLERANCE_MIN_G, 6.0)
        self.assertEqual(resolve.MACRO_TOLERANCE_SHARE, 0.35)
        self.assertEqual(resolve.SCORE_KCAL_PER_GRAM, 9.0)
        self.assertEqual(resolve.SCORE_DECIMALS, 1)
        self.assertEqual(resolve.KCAL_TOLERANCE_LOW, 10.0)
        self.assertFalse(hasattr(resolve, "CANDIDATES_MAX"))
        self.assertEqual(resolve.FOOD_EN_TOKEN_MIN, 3)
        self.assertEqual(resolve.FOOD_EN_NOISE, {
            "skin", "fat", "feet", "neck", "gizzard", "liver", "heart", "gravy",
            "broth", "spread", "substitute", "imitation", "oil", "nonfat",
            "lowfat", "skim", "reduced"})

    def test_matches_through_the_functions(self):
        for food, est, key in MATCHES:
            with self.subTest(food=food):
                self.assertIsNone(resolve.food_en_exact(food))
                found = resolve.closest_food(resolve.food_en_candidates(food), est)
                self.assertEqual(None if found is None else found["key"], key)

    def test_matches_through_a_fill(self):
        # 4.3.0: the entry is the model's pick from the option list, not the
        # candidate closest to an estimate. Each expected key is in its
        # food's list and is picked by its number: it is written as picked,
        # with no estimate asked. A food without an expected key answers
        # entry 0 (when it has a list at all) and gets its estimate.
        for food, est, key in MATCHES:
            with self.subTest(food=food):
                rid = make_recipe([line("Cibo", 100, "g")])
                options = [r["key"] for r in resolve.food_en_options(food)]
                entry = options.index(key) + 1 if key is not None else 0
                fake = FakeAI({"100 g Cibo": (food, 100.0, False)}, {food: est},
                              pick={food: entry})
                self.assertEqual(self.fill(fake, rid), "done")
                self.assertEqual(fake.inputs("nutrition_pick"),
                                 [{"foods": [food], "options": [ai_fill._option_text(
                                     resolve.food_en_options(food))]}] if options else [])
                (row,) = lines_of(rid)
                if key is None:
                    self.assertEqual(fake.inputs("nutrition_estimate"), [{"foods": [food]}])
                    self.assertEqual((row["nutrition_source"], row["nutrition_basis"],
                                      row["nutrition_confidence"], row["nutrition_key"]),
                                     ("ai", "ai_estimate", "low", None))
                    self.assertEqual(row["kcal"], est["kcal"])
                else:
                    self.assertEqual(fake.inputs("nutrition_estimate"), [])
                    self.assertEqual((row["nutrition_key"], row["nutrition_source"],
                                      row["nutrition_basis"], row["nutrition_confidence"]),
                                     (key, "usda", "ai_mapped_by_name", "medium"))

    def test_whole_words_only(self):
        found = self.keys(resolve.food_en_candidates("water"))
        self.assertEqual(found, ["usda:water-bottled", "usda:water-convolvulus"])
        self.assertNotIn("usda:watermelon", found)
        self.assertNotIn("usda:watercress", found)

    def test_plurals_both_ways(self):
        self.assertEqual(self.keys(resolve.food_en_candidates("onion, raw")),
                         ["usda:onion"])
        self.assertEqual(self.keys(resolve.food_en_candidates("bananas")),
                         ["usda:banana"])
        self.assertIn("usda:sweet-potato-leaves",
                      self.keys(resolve.food_en_candidates("potatoes")))
        self.assertIn("usda:sugar", self.keys(resolve.food_en_candidates("sugar")))

    def test_candidate_order(self):
        chicken = self.keys(resolve.food_en_candidates("chicken breast, raw"))
        self.assertEqual(chicken, ["usda:chicken-skinless", "usda:chicken-skin-on"])
        self.assertEqual(self.keys(resolve.food_en_candidates("mozzarella cheese")),
                         ["usda:mozzarella-whole", "usda:mozzarella-nonfat",
                          "usda:mozzarella-substitute"])
        self.assertEqual(self.keys(resolve.food_en_candidates("olive oil")),
                         ["usda:olive-oil", "usda:oil-blend"])
        self.assertEqual(self.keys(resolve.food_en_candidates("almonds")),
                         ["usda:almonds", "usda:almond-oil"])
        self.assertEqual(self.keys(resolve.food_en_candidates("sugar")),
                         ["usda:sugar", "usda:sugar-apples", "usda:ice-pop"])
        self.assertEqual(self.keys(resolve.food_en_candidates("potatoes, raw")),
                         ["usda:potato-skin", "usda:potato", "usda:sweet-potato-leaves"])

    def test_candidates_need_words_and_numbers(self):
        self.assertEqual(resolve.food_en_candidates("a_b"), [])  # no word of 3+
        self.assertEqual(resolve.food_en_candidates(" , "), [])
        self.assertEqual(resolve.food_en_candidates("chickpeas"), [])  # no numbers
        self.assertEqual(len(resolve.food_en_candidates("filler item")), FILLER)
        self.assertIsNone(resolve.food_en_exact("snack a_b mix"))
        self.assertNotIn("usda:snack-axb", self.keys(resolve.food_en_candidates("a_b")))

    def test_exact_lookups(self):
        self.assertEqual(resolve.food_en_exact("  HONEY ")["key"], "usda:honey")
        self.assertEqual(resolve.food_en_exact("onions,  raw")["key"], "usda:onion")
        self.assertIsNone(resolve.food_en_exact("example bar"))   # OFF only
        self.assertIsNone(resolve.food_en_exact("chickpeas, mature seeds, raw"))
        self.assertEqual(resolve.food_en_off_exact("EXAMPLE BAR")["key"], "off:bar")
        self.assertIsNone(resolve.food_en_off_exact("hollow food"))   # no numbers
        self.assertIsNone(resolve.food_en_off_exact("partial food"))  # carbs NULL
        self.assertIsNone(resolve.food_en_off_exact("honey"))

    def test_exact_usda_needs_no_estimate(self):
        rid = make_recipe([line("Miele", 20, "g")])
        fake = FakeAI({"20 g Miele": ("honey", 20.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.tasks(), ["ingredient_normalize"])
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_key"], row["nutrition_basis"],
                          row["nutrition_confidence"]),
                         ("usda:honey", "ai_mapped_exact_name", "high"))

    def test_off_exact_only_when_close(self):
        rid = make_recipe([line("Barretta", 50, "g"), line("Mandorle", 50, "g")])
        script = {"50 g Barretta": ("example bar", 50.0, False),
                  "50 g Mandorle": ("almonds", 50.0, False)}
        close = FakeAI(script, {"example bar": estimate(410, 11, 58, 15),
                                "almonds": estimate(600, 20, 20, 52)},
                       pick={"almonds": 1})
        self.assertEqual(self.fill(close, rid), "done")
        bar, almonds = lines_of(rid)
        self.assertEqual((bar["nutrition_key"], bar["nutrition_source"],
                          bar["nutrition_basis"], bar["nutrition_confidence"]),
                         ("off:bar", "off", "ai_mapped_exact_name", "medium"))
        # 4.3.0: a pick comes before a close OFF exact row (almonds has
        # one), and a picked food gets no estimate
        self.assertEqual((almonds["nutrition_key"], almonds["nutrition_basis"]),
                         ("usda:almonds", "ai_mapped_by_name"))
        self.assertEqual(close.inputs("nutrition_estimate"), [{"foods": ["example bar"]}])
        rid = make_recipe([line("Barretta", 50, "g")])
        far = FakeAI(script, {"example bar": estimate(200, 10, 20, 5)})
        self.assertEqual(self.fill(far, rid), "done")
        self.assertEqual(lines_of(rid)[0]["nutrition_source"], "ai")

    def test_closeness_edges(self):
        base = estimate(200, 20, 20, 5)
        cases = (
            (candidate(250, 20, 20, 5), True),     # kcal: 25% of 200 = 50
            (candidate(150, 20, 20, 5), True),
            (candidate(250.1, 20, 20, 5), False),
            (candidate(149.9, 20, 20, 5), False),
            (candidate(200, 27, 20, 5), True),     # protein: 35% of 20 = 7
            (candidate(200, 27.1, 20, 5), False),
            (candidate(200, 20, 20, 11), True),    # fat: the 6 g floor
            (candidate(200, 20, 20, 11.1), False),
        )
        for row, close in cases:
            with self.subTest(row=row):
                self.assertIs(resolve.closest_food([row], base) is not None, close)
        low = estimate(10, 1, 1, 0.5)
        for row, close in ((candidate(10, 7, 1, 0.5), True),     # protein floor 6
                           (candidate(10, 7.1, 1, 0.5), False)):
            with self.subTest(low=row):
                self.assertIs(resolve.closest_food([row], low) is not None, close)

    def test_kcal_tolerance_for_low_estimates(self):
        # min(max(30, 25% of kcal), max(10, kcal)): 0 -> 10, 16 -> 16,
        # 20 -> 20, 40 -> 30, 200 -> 50.
        cases = (
            (0, 10.0, True), (0, 10.1, False),
            (16, 14.0, True),                     # celery-like: 2 kcal off
            (16, 32.0, True), (16, 32.1, False),
            (20, 40.0, True), (20, 40.1, False), (20, 0.0, True),
            (40, 70.0, True), (40, 70.1, False), (40, 10.0, True), (40, 9.9, False),
            (200, 250.0, True), (200, 250.1, False),
        )
        for kcal, row_kcal, close in cases:
            with self.subTest(kcal=kcal, row_kcal=row_kcal):
                found = resolve.closest_food([candidate(row_kcal, 0.7, 3, 0.2)],
                                             estimate(kcal, 0.7, 3, 0.2))
                self.assertIs(found is not None, close)

    def test_low_estimate_ice_falls_back_and_water_still_maps(self):
        rid = make_recipe([line("Ghiaccio", 100, "g"), line("Acqua", 200, "g")])
        # 4.3.0: the ice pop is offered for "ice" and the model answers
        # entry 0 (none): the 0-kcal estimate is not replaced by an OFF or
        # other row; water is picked by its entry number.
        fake = FakeAI({"100 g Ghiaccio": ("ice", 100.0, False),
                       "200 g Acqua": ("water", 200.0, False)},
                      {"ice": estimate(0, 0, 0, 0), "water": estimate(0, 0, 0, 0)},
                      pick={"ice": 0, "water": 1})
        self.assertIn("usda:ice-pop", self.keys(resolve.food_en_candidates("ice")))
        self.assertEqual(self.keys(resolve.food_en_options("ice")), ["usda:ice-pop"])
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.inputs("nutrition_estimate"), [{"foods": ["ice"]}])
        ice, water = lines_of(rid)
        self.assertEqual((ice["nutrition_source"], ice["nutrition_basis"],
                          ice["nutrition_confidence"], ice["nutrition_key"], ice["kcal"]),
                         ("ai", "ai_estimate", "low", None, 0.0))
        self.assertEqual((water["nutrition_key"], water["nutrition_basis"]),
                         ("usda:water-bottled", "ai_mapped_by_name"))

    def test_y_and_ies_plurals(self):
        keys = lambda food: self.keys(resolve.food_en_candidates(food))  # noqa: E731
        self.assertEqual(keys("strawberry"),
                         ["usda:strawberries", "usda:strawberry-drink"])
        self.assertEqual(keys("strawberries"),
                         ["usda:strawberries", "usda:strawberry-drink"])
        self.assertEqual(keys("cherry"),
                         ["usda:cherries", "usda:acerola", "usda:ice-pop"])
        self.assertEqual(keys("anchovies"), ["usda:anchovy"])
        self.assertEqual(keys("anchovy"), ["usda:anchovy"])
        # "berry" and "berries" reach "Berries, ..." by the whole word only:
        # not Strawberries, Blueberries or the Strawberry drink.
        self.assertEqual(keys("berry"), ["usda:berries"])
        self.assertEqual(keys("berries"), ["usda:berries"])
        # "cherry" at 50 kcal: Cherries scores 13/9 + 0.06 + 3.81 + 0.1 = 5.4,
        # Acerola 18/9 + 0.6 + 4.51 + 0 = 7.1, the ice pop is not close
        # (carbs off by 7.1 > 6). Cherries is truly the closest close row, so
        # Acerola is not taken.
        found = resolve.closest_food(resolve.food_en_candidates("cherry"),
                                     estimate(50, 1, 12.2, 0.3))
        self.assertEqual(found["key"], "usda:cherries")
        # The drink is close to a strawberry estimate too (score 1.6): the
        # raw fruit wins on its score (0.0), not by luck of the order.
        self.assertEqual(resolve._close(resolve.food_en_candidates("strawberry")[1],
                                        estimate(32, 0.7, 7.7, 0.3)), 1.6)
        # "ies" is the plural of a word in "y" only.
        self.assertFalse(resolve._plural_of("mango", "mangies"))
        self.assertFalse(resolve._word_matches("mangies", "mango"))

    def test_word_matches_and_stem(self):
        wm = resolve._word_matches
        for token, word, match in (
                ("onion", "onion", True), ("onion", "onions", True),
                ("onions", "onion", True), ("tomato", "tomatoes", True),
                ("tomatoes", "tomato", True), ("cherry", "cherries", True),
                ("cherries", "cherry", True), ("anchovy", "anchovies", True),
                ("anchovies", "anchovy", True), ("berry", "berries", True),
                ("berry", "strawberries", False), ("berries", "strawberry", False),
                ("cherry", "cherri", False), ("cherri", "cherry", False),
                ("cherry", "cherr", False), ("cherry", "cherryes", True),
                ("water", "watermelon", False), ("ice", "rice", False),
                ("fry", "fries", False),   # the stem "fry" is not in "fries"
                ("soy", "soys", True)):
            with self.subTest(token=token, word=word):
                self.assertIs(wm(token, word), match)
        for token, stem in (("cherries", "cherr"), ("cherry", "cherr"),
                            ("anchovies", "anchov"), ("anchovy", "anchov"),
                            ("berries", "berr"), ("berry", "berr"),
                            ("tomatoes", "tomato"), ("onions", "onion"),
                            ("soy", "soy"), ("dry", "dry"), ("gas", "gas"),
                            ("figs", "fig"), ("fig", "fig"), ("pies", "pie"),
                            ("eggs", "egg"), ("ices", "ice"), ("water", "water")):
            with self.subTest(stem=token):
                self.assertEqual(resolve._stem(token), stem)

    def test_prefilter_is_a_superset(self):
        # For every pair _word_matches accepts, the LIKE text (_stem) is in
        # the word: the SQL prefilter never drops a whole-word match.
        bases = ("cherry", "anchovy", "berry", "soy", "dry", "fry", "key", "tomato",
                 "potato", "onion", "glass", "bus", "gas", "pie", "pea", "fig", "egg",
                 "ice", "water", "box", "dish", "peach", "toy", "fly", "lily")
        forms = set()
        for base in bases:
            forms.update((base, base + "s", base + "es"))
            if base.endswith("y"):
                forms.add(base[:-1] + "ies")
        accepted = 0
        for token in sorted(forms):
            for word in sorted(forms):
                if resolve._word_matches(token, word):
                    accepted += 1
                    self.assertIn(resolve._stem(token), word, (token, word))
        self.assertGreater(accepted, len(forms))

    def test_no_cap_on_candidates(self):
        # The closest row sorts after more than 150 other candidates, and
        # after substring-only rows at lower rowids that equal the estimate.
        close = (70.0, 4.0, 9.0, 1.0)
        rows = [("usda:kalettes", "Kalettes, raw", *close),
                ("usda:kaleidoscope", "Kaleidoscope mix", *close)]
        rows += [(f"usda:kale-soup-{i}", f"Soup, kale, v{i:05d}", 500.0, 30.0, 30.0, 30.0)
                 for i in range(160)]
        rows.append(("usda:kale-stew", "Stew, with beans and kale, homestyle", *close))
        connection = sqlite3.connect(self.dataset)
        connection.executemany(
            "INSERT INTO ingredients (key, name, kcal_100g, protein_100g, carbs_100g, "
            "fat_100g, source) VALUES (?, ?, ?, ?, ?, ?, 'usda')", rows)
        connection.commit()
        connection.close()
        resolve.close_thread_conn()
        found = resolve.food_en_candidates("kale")
        self.assertEqual(len(found), 161)
        self.assertEqual(found[-1]["key"], "usda:kale-stew")
        self.assertNotIn("usda:kalettes", self.keys(found))
        self.assertEqual(resolve.closest_food(found, estimate(*close))["key"],
                         "usda:kale-stew")

    def test_garbage_numbers_are_never_close(self):
        base = estimate(100, 5, 10, 3)
        self.assertIsNone(resolve.closest_food([candidate("abc", 5, 10, 3)], base))
        self.assertIsNone(resolve.closest_food([candidate(100, -1, 10, 3)], base))
        self.assertIsNone(resolve.closest_food([candidate(100, 5, "x", 3)], base))
        self.assertIsNone(resolve.closest_food([candidate(100, 5, 10, float("nan"))],
                                               base))
        for value in (float("inf"), float("-inf"), float("nan"), -1, True, "1", None):
            self.assertIsNone(resolve._finite(value), value)
        self.assertEqual(resolve._finite(0), 0.0)
        good = candidate(100, 5, 10, 3, "good")
        self.assertEqual(resolve.closest_food([candidate(100, 5, 10, -0.5), good],
                                              base)["name"], "good")
        self.assertEqual(self.keys(resolve.food_en_candidates("garbage food")),
                         ["usda:garbage"])
        self.assertIsNone(resolve.closest_food(resolve.food_en_candidates("garbage food"),
                                               estimate(50, 2, 8, 0.5)))

    def test_garbage_in_an_exact_row_is_not_taken(self):
        # The exact-name row has text for protein: the food goes on to the
        # estimate like any food without an exact row, and nothing raises.
        self.assertEqual(resolve.food_en_exact("junk exact")["key"], "usda:junk-exact")
        rid = make_recipe([line("Cibo", 100, "g")])
        est = estimate(100, 5, 10, 3)
        fake = FakeAI({"100 g Cibo": ("junk exact", 100.0, False)}, {"junk exact": est})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.inputs("nutrition_estimate"), [{"foods": ["junk exact"]}])
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_source"], row["nutrition_basis"],
                          row["nutrition_key"], row["kcal"]),
                         ("ai", "ai_estimate", None, 100.0))

    def test_garbage_fiber_in_a_close_row_is_no_fiber(self):
        rid = make_recipe([line("Cibo", 200, "g")])
        # 4.3.0: reached through a pick (the row's four numbers are usable,
        # its fiber is text).
        fake = FakeAI({"200 g Cibo": ("fiberless thing", 200.0, False)},
                      {"fiberless thing": estimate(50, 2, 8, 0.5, 3)},
                      pick={"fiberless thing": 1})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "nutrition_pick"])
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_key"], row["nutrition_basis"]),
                         ("usda:junk-fiber", "ai_mapped_by_name"))
        self.assertEqual([row[k] for k in VALUES], [100.0, 4.0, 16.0, 1.0, None])

    def test_score_and_ties(self):
        base = estimate(200, 20, 20, 5)
        fat_off = candidate(200, 20, 20, 7, "fat off by 2")
        protein_off = candidate(200, 21, 20, 5, "protein off by 1")
        self.assertEqual(resolve.closest_food([fat_off, protein_off], base)["name"],
                         "protein off by 1")
        kcal_off = candidate(218, 20, 20, 5, "kcal off by 18 = 2.0")
        carbs_off = candidate(200, 20, 23, 5, "carbs off by 3")
        self.assertEqual(resolve.closest_food([carbs_off, kcal_off], base)["name"],
                         "kcal off by 18 = 2.0")
        first, second = candidate(200, 21, 20, 5, "first"), candidate(200, 20, 21, 5, "second")
        self.assertEqual(resolve.closest_food([first, second], base)["name"], "first")
        # rounded to one decimal: 1.04 and 1.0 are equal scores
        a, b = candidate(200, 21.04, 20, 5, "a"), candidate(200, 21, 20, 5, "b")
        self.assertEqual(resolve.closest_food([a, b], base)["name"], "a")
        self.assertIsNone(resolve.closest_food([], base))

    def test_kcal_counts_in_the_score(self):
        base = estimate(200, 20, 20, 5)
        far = candidate(210, 20, 20, 5, "10 kcal off")
        near = candidate(201, 20, 20, 5, "1 kcal off")
        self.assertEqual(resolve.closest_food([far, near], base)["name"], "1 kcal off")

    def test_kcal_per_gram_divisor(self):
        # 18 kcal off scores 2.0 with the divisor 9: against carbs off by 1.5
        # it loses (a divisor of 18 would make it 1.0 and win); against carbs
        # off by 3 it wins (a divisor of 4.5 would make it 4.0 and lose).
        base = estimate(200, 20, 20, 5)
        kcal_off = candidate(218, 20, 20, 5, "kcal")
        self.assertEqual(resolve.closest_food(
            [kcal_off, candidate(200, 20, 21.5, 5, "carbs 1.5")], base)["name"],
            "carbs 1.5")
        self.assertEqual(resolve.closest_food(
            [candidate(200, 20, 23, 5, "carbs 3"), kcal_off], base)["name"], "kcal")

    def test_order_breaks_equal_scores(self):
        same = estimate(50, 2, 8, 0.5)
        for food, order, why in (
                ("zucchini", ["usda:zucchini-raw", "usda:zucchini-boiled"],
                 "'raw' first, before fewer words, a shorter name and rowid"),
                ("okra", ["usda:okra-plain", "usda:okra-cut"],
                 "fewer unmatched words, before a shorter name and rowid"),
                ("leek", ["usda:leek-boiled", "usda:leek-steamed"],
                 "the shorter name, before rowid"),
                ("beet", ["usda:beet-fried", "usda:beet-baked"], "rowid last"),
                ("lentils", ["usda:lentils-boiled", "usda:lentils-broth"],
                 "a noise word ('broth'), before fewer words")):
            with self.subTest(food=food, why=why):
                found = resolve.food_en_candidates(food)
                self.assertEqual(self.keys(found), order)
                self.assertEqual(resolve.closest_food(found, same)["key"], order[0])

    def test_short_query_words(self):
        keys = lambda food: self.keys(resolve.food_en_candidates(food))  # noqa: E731
        # "al" (2 letters) is not required; "dente" and "pasta" are.
        self.assertEqual(keys("al dente pasta"), ["usda:pasta-dente"])
        self.assertEqual(keys("pe"), [])      # only short words: no candidate
        self.assertEqual(keys("al pe"), [])
        self.assertEqual(keys("fig"), ["usda:figs"])  # 3 letters is enough

    def test_exact_needs_a_word(self):
        self.assertIsNone(resolve.food_en_exact("..."))
        self.assertIsNone(resolve.food_en_off_exact("..."))

    def test_a_failed_estimate_for_a_food_with_candidates_fails_the_pass(self):
        # 4.3.0: a food with options first goes to the pick; a failed pick
        # fails the pass, and so does a failed estimate after an entry 0.
        for fail, tasks in ((2, ["ingredient_normalize", "nutrition_pick"]),
                            (3, ["ingredient_normalize", "nutrition_pick",
                                 "nutrition_estimate"])):
            with self.subTest(fail=fail):
                rid = make_recipe([line("Acqua", 100, "g")])
                before = lines_of(rid)
                fake = FakeAI({"100 g Acqua": ("water", 100.0, False)},
                              fail={fail: "busy"})
                self.assertEqual(self.fill(fake, rid), "pending")
                self.assertEqual(fake.tasks(), tasks)
                self.assertEqual(lines_of(rid), before)
                self.assertEqual(recipe(rid)["nutrition_ai_attempts"], 1)

    def test_dataset_matching_plans_use_indexes(self):
        statements: list[str] = []
        connection = resolve._conn()
        connection.set_trace_callback(statements.append)
        try:
            resolve.food_en_exact("honey")
            resolve.food_en_off_exact("example bar")
            resolve.food_en_candidates("chicken breast, raw")
        finally:
            connection.set_trace_callback(None)
        selects = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
        self.assertEqual(len(selects), 3, selects)
        plans = [" | ".join(r[3] for r in connection.execute("EXPLAIN QUERY PLAN " + s))
                 for s in selects]
        for statement, plan in zip(selects, plans):
            message = f"{statement} -> {plan}"
            self.assertNotIn("SCAN ingredients", plan, message)
            self.assertIn("USING INDEX idx_ingredients_source_name", plan, message)
        self.assertIn("(source=? AND name=?)", plans[0])
        self.assertIn("(source=? AND name=?)", plans[1])
        self.assertIn("(source=?)", plans[2])
        self.assertIn("source = 'usda'", selects[2])
        self.assertNotIn("'off'", selects[2])


class DatasetErrorTests(FillCase):

    def broken(self, content: bytes | str) -> str:
        """A dataset file: raw bytes, or a database made by the SQL text."""
        path = Path(self._tmp.name) / "broken.db"
        if isinstance(content, bytes):
            path.write_bytes(content)
        else:
            connection = sqlite3.connect(path)
            connection.executescript(content)
            connection.commit()
            connection.close()
        return str(path)

    def test_unreadable_dataset_keeps_pending_without_ai(self):
        for what, content in (("empty file", b""),
                              ("not sqlite", b"this is not a database " * 200),
                              ("no table", "CREATE TABLE other (x);"),
                              ("no kcal_100g column",
                               "CREATE TABLE ingredients (key TEXT, name TEXT, "
                               "category TEXT, protein_100g REAL, carbs_100g REAL, "
                               "fat_100g REAL, fiber_100g REAL, source TEXT); "
                               "INSERT INTO ingredients VALUES "
                               "('usda:rice', 'Rice', NULL, 7, 80, 1, 1, 'usda');")):
            with self.subTest(what=what):
                reset_database()
                rid = make_recipe([line("Riso", 100, "g")])
                before = lines_of(rid)
                resolve.close_thread_conn()
                with mock.patch.object(config, "NUTRITION_DB", self.broken(content)):
                    self.assertFalse(resolve.dataset_ready())
                    fake = FakeAI()
                    self.assertEqual(self.fill(fake, rid), "pending")
                resolve.close_thread_conn()
                self.assertEqual(fake.calls, [])
                self.assertEqual(lines_of(rid), before)
                r = recipe(rid)
                self.assertEqual((r["nutrition_ai_attempts"], r["nutrition_ai_error"]),
                                 (1, "unavailable"))
                (Path(self._tmp.name) / "broken.db").unlink()

    def test_a_dataset_error_during_the_pass_keeps_pending(self):
        # The error is raised by the connection, below the three lookups, so
        # the real functions run: one that swallowed it ("no match" for
        # "could not read") would end "done" with an estimate.
        real_conn = resolve._conn

        class FailingConnection:
            def __init__(self, fails):
                self.fails = fails

            def execute(self, sql, params=()):
                if self.fails(sql, list(params)):
                    raise sqlite3.OperationalError("disk I/O error")
                return real_conn().execute(sql, params)

        def exact_of(source):
            return lambda sql, params: "name = ?" in sql and params[-1] == source

        # (function that raises, food reaching it, its query, AI calls made)
        # 4.3.0: the candidate query is read by the option lookup
        # (food_en_options), before the pick call, so only the normalize
        # call is made.
        for function, food, fails, calls in (
                ("food_en_exact", "honey", exact_of("usda"), 1),
                ("food_en_options", "water", lambda sql, params: "LIKE" in sql, 1),
                ("food_en_off_exact", "example bar", exact_of("off"), 2)):
            with self.subTest(function=function):
                rid = make_recipe([line("Cibo", 100, "g")])
                before = lines_of(rid)
                fake = FakeAI({"100 g Cibo": (food, 100.0, False)})
                with mock.patch.object(resolve, "_conn",
                                       lambda: FailingConnection(fails)):
                    self.assertEqual(self.fill(fake, rid), "pending")
                self.assertEqual(len(fake.calls), calls)
                self.assertEqual(lines_of(rid), before)
                r = recipe(rid)
                self.assertEqual((r["nutrition_ai_attempts"], r["nutrition_ai_error"],
                                  r["nutrition_ai_done_at"]), (1, "unavailable", None))


class KnownGramsTests(unittest.TestCase):

    def test_known_grams(self):
        kg = resolve.known_grams
        self.assertEqual(kg(200, "g", "petto di pollo"), 200.0)
        self.assertEqual(kg(0.5, "kg", "patate"), 500.0)
        self.assertEqual(kg(1, "cup", "olive oil"), 240 * 0.92)
        self.assertIsNone(kg(1, "cup", "brodo vegetale"))  # no density: no guess
        self.assertEqual(kg(2, None, "eggs"), 100.0)
        self.assertEqual(kg(2, "pcs", "onion"), 300.0)
        self.assertIsNone(kg(2, None, "cipolle"))
        self.assertIsNone(kg(1, "pinch", "salt"))
        self.assertIsNone(kg(None, "g", "rice"))
        self.assertIsNone(kg(0, "g", "rice"))
        self.assertEqual(kg(100, " G ", "rice"), 100.0)
        for bad in (float("nan"), float("inf"), float("-inf"), True, -5, "abc"):
            with self.subTest(bad=bad):
                self.assertIsNone(kg(bad, "g", "rice"))

    def test_to_grams_is_unchanged(self):
        # The default density 1.0 still applies to resolve's own conversion.
        self.assertEqual(resolve._to_grams(1, "cup", "brodo vegetale"), 240.0)


# ----------------------------------------------------------- the fill pass


class FillPassTests(FillCase):

    def test_maps_to_usda_and_scales_by_grams(self):
        rid = make_recipe([line("Petto di pollo", 200, "g"), line("Cipolla", 1)])
        fake = FakeAI({"200 g Petto di pollo": ("chicken breast, raw", 210.0, False),
                       "1 Cipolla": ("onions, raw", 150.0, False)},
                      {"chicken breast, raw": estimate(120, 22.5, 0, 2.6)},
                      pick={"chicken breast, raw": 1})
        self.assertEqual(self.fill(fake, rid), "done")
        # "onions, raw" is an exact USDA name: no pick asked for it; the
        # chicken is picked, so no estimate is asked at all (4.3.0)
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "nutrition_pick"])
        self.assertEqual(fake.inputs("ingredient_normalize"),
                         [{"servings": "2", "lines": ["200 g Petto di pollo", "1 Cipolla"]}])
        self.assertEqual(fake.inputs("nutrition_pick"),
                         [{"foods": ["chicken breast, raw"],
                           "options": ["Chicken, broiler or fryers, breast, skinless, "
                                       "boneless, meat only, raw\n"
                                       "Chicken, broilers or fryers, breast, meat and "
                                       "skin, raw"]}])
        chicken, onion = lines_of(rid)
        self.assertEqual(chicken["nutrition_key"], "usda:chicken-skinless")
        self.assertEqual(chicken["nutrition_source"], "usda")
        self.assertEqual(chicken["nutrition_basis"], "ai_mapped_by_name")
        self.assertEqual(chicken["nutrition_confidence"], "medium")
        self.assertEqual(chicken["nutrition_grams"], 200.0)  # the owner's grams
        self.assertEqual(chicken["grams_estimated"], 0)
        self.assertEqual([chicken[k] for k in VALUES], [240.0, 45.0, 0.0, 5.2, None])
        self.assertEqual(onion["nutrition_key"], "usda:onion")
        self.assertEqual(onion["nutrition_basis"], "ai_mapped_exact_name")
        self.assertEqual(onion["nutrition_confidence"], "high")
        self.assertEqual(onion["nutrition_grams"], 150.0)  # no piece weight: the task's
        self.assertEqual([onion[k] for k in VALUES],
                         [round(v * 1.5, 1) for v in (40.0, 1.1, 9.34, 0.1, 1.7)])
        r = recipe(rid)
        self.assertIsNone(r["nutrition_ai_pending_at"])
        self.assertIsNotNone(r["nutrition_ai_done_at"])

    def test_off_only_on_exact_name(self):
        rid = make_recipe([line("Barretta", 50, "g"), line("Barretta due", 50, "g"),
                           line("Esempio", 50, "g")])
        fake = FakeAI({"50 g Barretta": ("example bar", 50.0, False),
                       "50 g Barretta due": ("bar example", 50.0, False),
                       "50 g Esempio": ("example", 50.0, False)},
                      {food: estimate(400, 10, 60, 15)
                       for food in ("example bar", "bar example", "example")})
        self.assertEqual(self.fill(fake, rid), "done")
        exact, words, prefix = lines_of(rid)
        self.assertEqual((exact["nutrition_source"], exact["nutrition_key"],
                          exact["nutrition_basis"], exact["nutrition_confidence"]),
                         ("off", "off:bar", "ai_mapped_exact_name", "medium"))
        self.assertEqual(exact["kcal"], 200.0)
        for other in (words, prefix):
            self.assertEqual(other["nutrition_source"], "ai")
            self.assertIsNone(other["nutrition_key"])
        self.assertEqual(fake.inputs("nutrition_estimate"),
                         [{"foods": ["example bar", "bar example", "example"]}])

    def test_unmatched_gets_labelled_ai_estimate(self):
        rid = make_recipe([line("Spezia rara", 10, "g")])
        fake = FakeAI({"10 g Spezia rara": ("zzz rare spice", 10.0, False)},
                      {"zzz rare spice": {"kcal": 300.0, "protein_g": 10.0,
                                          "carbs_g": 50.0, "fat_g": 5.0,
                                          "fiber_g": 20.0}})
        self.assertEqual(self.fill(fake, rid), "done")
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_source"], row["nutrition_confidence"],
                          row["nutrition_basis"], row["nutrition_key"]),
                         ("ai", "low", "ai_estimate", None))
        self.assertEqual([row[k] for k in VALUES], [30.0, 1.0, 5.0, 0.5, 2.0])
        self.assertEqual(row["nutrition_grams"], 10.0)

    def test_dataset_row_without_numbers_ends_as_ai_estimate(self):
        rid = make_recipe([line("Ceci", 100, "g"), line("Cibo vuoto", 100, "g")])
        fake = FakeAI({"100 g Ceci": ("chickpeas, mature seeds, raw", 100.0, False),
                       "100 g Cibo vuoto": ("hollow food", 100.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        for row in lines_of(rid):
            self.assertEqual(row["nutrition_source"], "ai")
            self.assertEqual(row["kcal"], 100.0)
        self.assertEqual(fake.inputs("nutrition_estimate"),
                         [{"foods": ["chickpeas, mature seeds, raw", "hollow food"]}])

    def test_manual_and_picked_lines_untouched(self):
        rid = make_recipe([
            line("Olio", 10, "g", nutrition_source="user", kcal=90.0, fat_g=10.0,
                 nutrition_basis="user_entered"),
            line("Farro", 100, "g", nutrition_source="manual", kcal=340.0,
                 nutrition_basis="manual"),
            line("Riso", 100, "g", nutrition_source="usda", nutrition_picked=1,
                 kcal=365.0, nutrition_basis="user_selected"),
            line("Cipolla", 100, "g"),
        ])
        before = lines_of(rid)
        fake = FakeAI({"100 g Cipolla": ("onions, raw", 100.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.inputs("ingredient_normalize")[0]["lines"],
                         ["100 g Cipolla"])
        after = lines_of(rid)
        self.assertEqual(after[:3], before[:3])
        self.assertEqual(after[3]["nutrition_key"], "usda:onion")
        # force does not send them either
        fake2 = FakeAI({"100 g Cipolla": ("onions, raw", 100.0, False)})
        self.assertEqual(self.fill(fake2, rid, force=True), "done")
        self.assertEqual(fake2.inputs("ingredient_normalize")[0]["lines"],
                         ["100 g Cipolla"])
        self.assertEqual(lines_of(rid)[:3], before[:3])

    def test_eligible(self):
        base = {"nutrition_picked": 0, **{k: None for k in VALUES}}
        cases = (
            ({"nutrition_source": "user"}, False),
            ({"nutrition_source": "user", "kcal": None}, False),
            ({"nutrition_source": "manual"}, True),
            ({"nutrition_source": "manual", "fiber_g": 0.0}, False),
            ({"nutrition_source": "unknown"}, True),
            ({"nutrition_source": "usda", "kcal": 1.0}, True),
            ({"nutrition_source": "off"}, True),
            ({"nutrition_source": "ai", "kcal": 1.0}, True),
            ({"nutrition_source": "usda", "nutrition_picked": 1}, False),
        )
        for over, expected in cases:
            with self.subTest(over=over):
                self.assertIs(ai_fill.eligible({**base, **over}), expected)

    def test_unmatched_manual_line_without_values_is_filled(self):
        rid = make_recipe([line("Cipolla dorata", 100, "g", nutrition_source="manual",
                                nutrition_basis="no_dataset_match")])
        fake = FakeAI({"100 g Cipolla dorata": ("onions, raw", 100.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.inputs("ingredient_normalize")[0]["lines"],
                         ["100 g Cipolla dorata"])
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_source"], row["kcal"]), ("usda", 40.0))

    def test_quantity_unit_and_ingredient_key_never_change(self):
        rid = make_recipe([line("Petto di pollo", 200, "g", optional=1,
                                display_name_it="Petto di pollo"),
                           line("Sale q.b."), line("Brodo", 1, "cup")])
        keep = ("id", "recipe_id", "position", "ingredient_key", "display_name",
                "display_name_it", "quantity", "unit", "optional", "nutrition_picked")
        before = [{k: r[k] for k in keep} for r in lines_of(rid)]
        fake = FakeAI({"200 g Petto di pollo": ("chicken breast, raw", 200.0, False),
                       "Sale q.b.": ("salt, table", 3.0, True),
                       "1 cup Brodo": ("broth, vegetable", 240.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        after = [{k: r[k] for k in keep} for r in lines_of(rid)]
        self.assertEqual(after, before)
        self.assertIsNone(lines_of(rid)[1]["quantity"])  # the estimate is not a quantity

    def test_estimated_grams_flagged(self):
        rid = make_recipe([line("Sale q.b."), line("Farina 00"),
                           line("Riso", None, None)])
        fake = FakeAI({"Sale q.b.": ("zzz salt", 4.0, True),
                       # the task cannot tell "00" is not an amount
                       "Farina 00": ("zzz flour", 250.0, False),
                       "Riso": ("rice, white, long-grain, raw", 160.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        salt, flour, rice = lines_of(rid)
        for row in (salt, flour, rice):
            self.assertEqual(row["grams_estimated"], 1)
        self.assertEqual(flour["nutrition_grams"], 250.0)
        # a dataset match scaled by estimated grams is low confidence
        self.assertEqual((rice["nutrition_source"], rice["nutrition_confidence"]),
                         ("usda", "low"))
        self.assertEqual(rice["kcal"], 584.0)

    def test_owner_amount_wins_when_it_converts(self):
        rid = make_recipe([line("Petto di pollo", 200, "g"),
                           line("Brodo vegetale", 1, "cup"),
                           line("Olive oil", 1, "cup"),
                           line("Eggs", 2)])
        fake = FakeAI({"200 g Petto di pollo": ("chicken breast, raw", 999.0, True),
                       "1 cup Brodo vegetale": ("zzz broth", 230.0, False),
                       "1 cup Olive oil": ("oil, olive, salad or cooking", 999.0, False),
                       "2 Eggs": ("zzz egg", 999.0, False)},
                      {"chicken breast, raw": estimate(120, 22.5, 0, 2.6)},
                      pick={"chicken breast, raw": 1})
        self.assertEqual(self.fill(fake, rid), "done")
        chicken, broth, oil, eggs = lines_of(rid)
        self.assertEqual((chicken["nutrition_grams"], chicken["grams_estimated"]),
                         (200.0, 0))
        self.assertEqual(chicken["nutrition_confidence"], "medium")
        self.assertEqual((broth["nutrition_grams"], broth["grams_estimated"]), (230.0, 0))
        self.assertAlmostEqual(oil["nutrition_grams"], 240 * 0.92)
        self.assertEqual(eggs["nutrition_grams"], 100.0)

    def test_quantity_text(self):
        rid = make_recipe([line("Riso", 200.0, "g"), line("Burro", 0.5, "cup"),
                           line("Uova", 3.0), line("Pane", None, "fetta")])
        fake = FakeAI()
        self.fill(fake, rid)
        self.assertEqual(fake.inputs("ingredient_normalize")[0]["lines"],
                         ["200 g Riso", "0.5 cup Burro", "3 Uova", "fetta Pane"])

    def test_long_line_is_cut_and_blank_line_skipped(self):
        long_name = "Formaggio " + "x" * 300
        rid = make_recipe([line(long_name, 10, "g"), line("   ")])
        fake = FakeAI()
        self.assertEqual(self.fill(fake, rid), "done")
        sent = fake.inputs("ingredient_normalize")[0]["lines"]
        self.assertEqual(len(sent), 1)
        self.assertEqual(len(sent[0]), NORM.LINE_MAX)
        self.assertTrue(sent[0].startswith("10 g Formaggio"))
        blank = lines_of(rid)[1]
        self.assertEqual(blank["nutrition_basis"], "no_dataset_match")

    def test_servings_text(self):
        for servings, expected in ((4, "4"), (0, "1"), (123456789, "1")):
            with self.subTest(servings=servings):
                rid = make_recipe([line("Riso", 100, "g")], servings=servings)
                fake = FakeAI()
                self.fill(fake, rid)
                self.assertEqual(fake.inputs("ingredient_normalize")[0]["servings"],
                                 expected)

    def test_ai_unavailable_keeps_pending_and_writes_nothing(self):
        for reason in ("not_configured", "busy", "local_ai_offline", "all_failed",
                       "cap_reached", "too_long", "local_ai_required"):
            with self.subTest(reason=reason):
                rid = make_recipe([line("Riso", 100, "g")])
                before = lines_of(rid)
                fake = FakeAI(fail={1: reason})
                self.assertEqual(self.fill(fake, rid), "pending")
                self.assertEqual(lines_of(rid), before)
                r = recipe(rid)
                self.assertEqual(r["nutrition_ai_pending_at"], MARKER)
                self.assertIsNone(r["nutrition_ai_done_at"])
                self.assertEqual(r["nutrition_ai_error"], "unavailable")
                self.assertEqual(r["nutrition_ai_attempts"], 1)
                self.assertIsNotNone(r["nutrition_ai_attempted_at"])

    def test_bad_answer_keeps_pending(self):
        for grams in (0, -5.0, 20001.0, float("nan")):
            with self.subTest(grams=grams):
                rid = make_recipe([line("Riso", 100, "g"), line("Sale")])
                before = lines_of(rid)
                fake = FakeAI({"100 g Riso": ("rice, white, long-grain, raw", 100.0, False),
                               "Sale": ("salt", grams, True)})
                self.assertEqual(self.fill(fake, rid), "pending")
                self.assertEqual(lines_of(rid), before)
                r = recipe(rid)
                self.assertEqual(r["nutrition_ai_pending_at"], MARKER)
                self.assertEqual(r["nutrition_ai_error"], "invalid_answer")
                self.assertEqual(r["nutrition_ai_attempts"], 1)

    def test_missing_dataset_keeps_pending(self):
        rid = make_recipe([line("Riso", 100, "g")])
        before = lines_of(rid)
        resolve.close_thread_conn()
        with mock.patch.object(config, "NUTRITION_DB",
                               str(Path(self._tmp.name) / "missing.db")):
            fake = FakeAI({"100 g Riso": ("rice, white, long-grain, raw", 100.0, False)})
            self.assertEqual(self.fill(fake, rid), "pending")
        self.assertEqual(fake.calls, [])
        self.assertEqual(lines_of(rid), before)
        self.assertEqual(recipe(rid)["nutrition_ai_error"], "unavailable")

    def test_missing_recipe_is_nothing_to_do(self):
        fake = FakeAI()
        self.assertEqual(self.fill(fake, 999), "nothing_to_do")
        self.assertEqual(fake.calls, [])
        self.assertEqual(db._conn().execute("SELECT COUNT(*) FROM recipes").fetchone()[0], 0)

    def test_empty_or_all_manual_recipe_clears_pending_without_ai(self):
        empty = make_recipe([])
        manual = make_recipe([
            line("Olio", 10, "g", nutrition_source="user", kcal=90.0),
            line("Riso", 100, "g", nutrition_source="usda", nutrition_picked=1, kcal=1.0),
            line("Farro", 100, "g", nutrition_source="manual", protein_g=12.0),
        ])
        for rid in (empty, manual):
            with self.subTest(rid=rid):
                db._conn().execute("UPDATE recipes SET nutrition_ai_attempts = 2, "
                                   "nutrition_ai_error = 'unavailable' WHERE id = ?",
                                   (rid,))
                before = lines_of(rid)
                fake = FakeAI()
                self.assertEqual(self.fill(fake, rid), "nothing_to_do")
                self.assertEqual(fake.calls, [])
                self.assertEqual(lines_of(rid), before)
                r = recipe(rid)
                self.assertIsNone(r["nutrition_ai_pending_at"])
                self.assertEqual(r["nutrition_ai_attempts"], 0)
                self.assertIsNone(r["nutrition_ai_error"])

    def test_already_done_lines_are_not_sent_again(self):
        rid = make_recipe([line("Riso", 100, "g"), line("Cipolla", 100, "g")])
        script = {"100 g Riso": ("rice, white, long-grain, raw", 100.0, False),
                  "100 g Cipolla": ("onions, raw", 100.0, False),
                  "50 g Burro": ("zzz butter", 50.0, False)}
        self.assertEqual(self.fill(FakeAI(script), rid), "done")
        done = lines_of(rid)
        self.assertTrue(all(ai_fill.already_done(r) for r in done))
        db._conn().execute("UPDATE recipes SET nutrition_ai_pending_at = ? WHERE id = ?",
                           (NEWER, rid))
        second = FakeAI(script)
        self.assertEqual(self.fill(second, rid), "nothing_to_do")
        self.assertEqual(second.calls, [])
        self.assertIsNone(recipe(rid)["nutrition_ai_pending_at"])
        insert_line(rid, 2, line("Burro", 50, "g"))
        third = FakeAI(script)
        self.assertEqual(self.fill(third, rid), "done")
        self.assertEqual(third.inputs("ingredient_normalize"),
                         [{"servings": "2", "lines": ["50 g Burro"]}])
        self.assertEqual(lines_of(rid)[:2], done)
        self.assertEqual(lines_of(rid)[2]["nutrition_source"], "ai")

    def test_force_sends_every_eligible_line(self):
        rid = make_recipe([line("Riso", 100, "g"), line("Cipolla", 100, "g"),
                           line("Olio", 10, "g", nutrition_source="user", kcal=90.0)])
        script = {"100 g Riso": ("rice, white, long-grain, raw", 100.0, False),
                  "100 g Cipolla": ("onions, raw", 100.0, False)}
        self.assertEqual(self.fill(FakeAI(script), rid), "done")
        again = FakeAI({"100 g Riso": ("rice, white, long-grain, raw", 100.0, False),
                        "100 g Cipolla": ("zzz shallot", 100.0, False)})
        self.assertEqual(self.fill(again, rid, force=True), "done")
        self.assertEqual(again.inputs("ingredient_normalize")[0]["lines"],
                         ["100 g Riso", "100 g Cipolla"])
        self.assertEqual(lines_of(rid)[1]["nutrition_source"], "ai")

    def test_allow_hosted_is_passed_on(self):
        rid = make_recipe([line("Spezia", 10, "g")])
        fake = FakeAI({"10 g Spezia": ("zzz spice", 10.0, False)})
        self.fill(fake, rid, allow_hosted=False)
        self.assertEqual([c[2] for c in fake.calls], [False, False])

    def test_a_quantity_that_is_not_an_amount_is_like_none(self):
        for bad in (0.0, -2.0, float("inf")):
            with self.subTest(bad=bad):
                rid = make_recipe([line("Riso", bad, "g")])
                fake = FakeAI({"g Riso": ("rice, white, long-grain, raw", 80.0, False)})
                self.assertEqual(self.fill(fake, rid), "done")
                self.assertEqual(fake.inputs("ingredient_normalize")[0]["lines"],
                                 ["g Riso"])
                (row,) = lines_of(rid)
                self.assertEqual((row["nutrition_grams"], row["grams_estimated"]),
                                 (80.0, 1))
                self.assertEqual(row["quantity"], bad)  # never written

    def test_a_blank_line_between_sent_lines(self):
        rid = make_recipe([line("Riso", 100, "g"), line("   "), line("Cipolla", 100, "g")])
        fake = FakeAI({"100 g Riso": ("rice, white, long-grain, raw", 100.0, False),
                       "100 g Cipolla": ("onions, raw", 100.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        rice, blank, onion = lines_of(rid)
        self.assertEqual((rice["nutrition_key"], rice["kcal"]), ("usda:rice", 365.0))
        self.assertEqual((blank["nutrition_key"], blank["kcal"]), (None, None))
        self.assertEqual((onion["nutrition_key"], onion["kcal"]), ("usda:onion", 40.0))

    def test_a_mixed_case_food_gets_its_estimate(self):
        rid = make_recipe([line("Spezia", 10, "g")])
        fake = FakeAI({"10 g Spezia": ("Zzz Rare Spice", 10.0, False)},
                      {"zzz rare spice": estimate(300, 10, 50, 5, 20)})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.inputs("nutrition_estimate"), [{"foods": ["Zzz Rare Spice"]}])
        (row,) = lines_of(rid)
        self.assertEqual([row[k] for k in VALUES], [30.0, 1.0, 5.0, 0.5, 2.0])

    def test_a_failed_pass_with_no_marker_records_the_attempt(self):
        rid = make_recipe([line("Riso", 100, "g")], pending=None)
        self.assertEqual(self.fill(FakeAI(fail={1: "busy"}), rid), "pending")
        r = recipe(rid)
        self.assertEqual((r["nutrition_ai_attempts"], r["nutrition_ai_error"]),
                         (1, "unavailable"))
        self.assertIsNotNone(r["nutrition_ai_attempted_at"])

    def test_only_blank_eligible_lines_is_nothing_to_do(self):
        rid = make_recipe([line("   "),
                           line("Olio", 10, "g", nutrition_source="user", kcal=90.0)])
        db._conn().execute("UPDATE recipes SET nutrition_ai_done_at = ? WHERE id = ?",
                           (MARKER, rid))
        before = lines_of(rid)
        fake = FakeAI()
        self.assertEqual(self.fill(fake, rid), "nothing_to_do")
        self.assertEqual(fake.calls, [])
        self.assertEqual(lines_of(rid), before)
        r = recipe(rid)
        self.assertEqual(r["nutrition_ai_done_at"], MARKER)
        self.assertIsNone(r["nutrition_ai_pending_at"])

    # -- chunking

    def test_thirteen_lines_make_three_normalize_calls_in_order(self):
        names = [f"Ingrediente {i:02d}" for i in range(13)]
        rid = make_recipe([line(n, 10, "g") for n in names])
        fake = FakeAI({f"10 g {n}": ("onions, raw", 10.0, False) for n in names})
        self.assertEqual(self.fill(fake, rid), "done")
        sent = fake.inputs("ingredient_normalize")
        self.assertEqual([len(s["lines"]) for s in sent], [6, 6, 1])
        self.assertEqual(sent[0]["lines"] + sent[1]["lines"] + sent[2]["lines"], [f"10 g {n}" for n in names])
        self.assertTrue(all(r["nutrition_key"] == "usda:onion" for r in lines_of(rid)))

    def test_eleven_foods_make_two_estimate_calls_and_duplicates_once(self):
        names = [f"Spezia {i:02d}" for i in range(11)]
        script = {f"10 g {n}": (f"zzz spice {i:02d}", 10.0, False)
                  for i, n in enumerate(names)}
        script["10 g Doppione"] = ("ZZZ Spice 03", 10.0, False)  # a duplicate food
        rid = make_recipe([line(n, 10, "g") for n in names] + [line("Doppione", 10, "g")])
        fake = FakeAI(script)
        self.assertEqual(self.fill(fake, rid), "done")
        estimated = fake.inputs("nutrition_estimate")
        self.assertEqual([len(s["foods"]) for s in estimated], [6, 5])
        foods = [f.lower() for s in estimated for f in s["foods"]]
        self.assertEqual(len(foods), len(set(foods)))
        self.assertEqual(len(foods), 11)
        rows = lines_of(rid)
        self.assertEqual(rows[3]["kcal"], 10.0)
        self.assertEqual(rows[11]["kcal"], 10.0)
        self.assertEqual(rows[11]["nutrition_source"], "ai")

    def test_a_failed_second_chunk_writes_nothing_and_records_one_attempt(self):
        names = [f"Ingrediente {i:02d}" for i in range(13)]
        rid = make_recipe([line(n, 10, "g") for n in names])
        before = lines_of(rid)
        fake = FakeAI({f"10 g {n}": ("onions, raw", 10.0, False) for n in names},
                      fail={2: "busy"})
        self.assertEqual(self.fill(fake, rid), "pending")
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(lines_of(rid), before)
        r = recipe(rid)
        self.assertEqual(r["nutrition_ai_attempts"], 1)
        self.assertEqual(r["nutrition_ai_pending_at"], MARKER)

    def test_a_failed_estimate_chunk_writes_nothing(self):
        names = [f"Spezia {i:02d}" for i in range(11)]
        rid = make_recipe([line("Riso", 100, "g")] + [line(n, 10, "g") for n in names])
        before = lines_of(rid)
        script = {f"10 g {n}": (f"zzz spice {i:02d}", 10.0, False)
                  for i, n in enumerate(names)}
        script["100 g Riso"] = ("rice, white, long-grain, raw", 100.0, False)
        fake = FakeAI(script, fail={4: "invalid_output"})
        self.assertEqual(self.fill(fake, rid), "pending")
        # 12 lines: two normalize calls (6 + 6); 11 foods: two estimate
        # calls (6 + 5), the second one fails.
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "ingredient_normalize",
                                        "nutrition_estimate", "nutrition_estimate"])
        self.assertEqual(lines_of(rid), before)
        self.assertEqual(recipe(rid)["nutrition_ai_error"], "invalid_answer")

    # -- attempts

    def test_attempts_count_up_and_reset_on_a_pass_that_writes(self):
        rid = make_recipe([line("Riso", 100, "g")])
        for n in (1, 2, 3):
            self.assertEqual(self.fill(FakeAI(fail={1: "busy"}), rid), "pending")
            self.assertEqual(recipe(rid)["nutrition_ai_attempts"], n)
        self.assertEqual(self.fill(FakeAI({"100 g Riso": ("rice, white, long-grain, raw", 100.0, False)}),
                                   rid), "done")
        r = recipe(rid)
        self.assertEqual(r["nutrition_ai_attempts"], 0)
        self.assertIsNone(r["nutrition_ai_error"])

    def test_a_newer_marker_during_a_failed_pass_records_no_attempt(self):
        rid = make_recipe([line("Riso", 100, "g")])

        def new_request():
            db._conn().execute("UPDATE recipes SET nutrition_ai_pending_at = ? "
                               "WHERE id = ?", (NEWER, rid))

        fake = FakeAI(fail={2: "busy"}, hooks={1: new_request})
        fake.normalize = {"100 g Riso": ("zzz rice", 100.0, False)}
        self.assertEqual(self.fill(fake, rid), "pending")
        r = recipe(rid)
        self.assertEqual(r["nutrition_ai_attempts"], 0)
        self.assertIsNone(r["nutrition_ai_error"])
        self.assertIsNone(r["nutrition_ai_attempted_at"])
        self.assertEqual(r["nutrition_ai_pending_at"], NEWER)

    # -- totals

    def test_totals_are_over_every_line(self):
        rid = make_recipe([line("Riso", 100, "g"),
                           line("Olio", 10, "g", nutrition_source="user", kcal=90.0,
                                protein_g=0.0, carbs_g=0.0, fat_g=10.0, fiber_g=0.0),
                           line("Spezia", 10, "g")],
                          servings=2)
        fake = FakeAI({"100 g Riso": ("rice, white, long-grain, raw", 100.0, False),
                       "10 g Spezia": ("zzz spice", 10.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        rows = lines_of(rid)
        r = recipe(rid)
        for key in VALUES:
            with self.subTest(key=key):
                total = sum(row[key] for row in rows if row[key] is not None)
                self.assertEqual(r[key], round(total / 2, 1))
        self.assertEqual(r["kcal"], round((365.0 + 90.0 + 10.0) / 2, 1))

    def test_ai_run_is_never_called_inside_a_transaction(self):
        # 4.3.0: the second line's food has options and no exact name, so
        # all three calls are made (the default pick answer is entry 0).
        rid = make_recipe([line("Riso", 100, "g"), line("Spezia", 10, "g")])
        seen = []

        def run(task, /, *, allow_hosted=True, **inputs):
            seen.append((task, store.in_transaction(),
                         bool(getattr(db._local, "in_tx", False))))
            return FakeAI({"100 g Riso": ("rice, white, long-grain, raw", 100.0, False),
                           "10 g Spezia": ("potatoes", 10.0, False)})(
                task, allow_hosted=allow_hosted, **inputs)

        with mock.patch.object(ai, "run", run):
            self.assertEqual(ai_fill.fill_recipe(rid, allow_hosted=True), "done")
        self.assertEqual(seen, [("ingredient_normalize", False, False),
                                ("nutrition_pick", False, False),
                                ("nutrition_estimate", False, False)])


# ------------------------------------------------- the 4.3.0 matching order


class PickOrderTests(FillCase):
    """Normalize, the exact USDA name, the pick over the option list, then
    the estimate only for the foods left (nutrition/ai_fill.py)."""

    FIVE = ("almonds", "water", "sugar", "potatoes", "zucchini")

    def five_food_recipe(self) -> tuple[int, dict]:
        names = [f"Cibo {i}" for i in range(5)]
        rid = make_recipe([line(n, 100, "g") for n in names])
        script = {f"100 g {n}": (food, 100.0, False) for n, food in zip(names, self.FIVE)}
        return rid, script

    def test_a_pick_is_taken_by_name(self):
        rid = make_recipe([line("Patate", 100, "g")])
        fake = FakeAI({"100 g Patate": ("potatoes", 100.0, False)}, pick={"potatoes": 2})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "nutrition_pick"])
        self.assertEqual(fake.inputs("nutrition_pick"), [{
            "foods": ["potatoes"],
            "options": ["Potatoes, raw, skin\nPotatoes, flesh and skin, raw\n"
                        "Sweet potato leaves, raw"]}])
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_key"], row["nutrition_source"],
                          row["nutrition_basis"], row["nutrition_confidence"], row["kcal"]),
                         ("usda:potato", "usda", "ai_mapped_by_name", "medium", 77.0))

    def test_estimated_grams_make_a_pick_low(self):
        rid = make_recipe([line("Patate", None, None)])
        fake = FakeAI({"Patate": ("potatoes", 150.0, True)}, pick={"potatoes": 2})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.inputs("ingredient_normalize")[0]["lines"], ["Patate"])
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_key"], row["nutrition_basis"],
                          row["nutrition_confidence"], row["grams_estimated"]),
                         ("usda:potato", "ai_mapped_by_name", "low", 1))
        self.assertEqual((row["nutrition_grams"], row["kcal"]), (150.0, 115.5))

    def test_entry_zero_and_no_options_go_to_the_estimate(self):
        rid = make_recipe([line("Patate", 100, "g"), line("Pasta zorblax", 100, "g")])
        fake = FakeAI({"100 g Patate": ("potatoes", 100.0, False),
                       "100 g Pasta zorblax": ("zorblax paste", 100.0, False)},
                      pick={"potatoes": 0})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "nutrition_pick",
                                        "nutrition_estimate"])
        self.assertEqual([i["foods"] for i in fake.inputs("nutrition_pick")],
                         [["potatoes"]])
        self.assertEqual(fake.inputs("nutrition_estimate"),
                         [{"foods": ["potatoes", "zorblax paste"]}])
        for row in lines_of(rid):
            self.assertEqual((row["nutrition_source"], row["nutrition_basis"],
                              row["nutrition_confidence"]), ("ai", "ai_estimate", "low"))

    def test_no_options_means_no_pick_call(self):
        rid = make_recipe([line("Pasta zorblax", 100, "g")])
        fake = FakeAI({"100 g Pasta zorblax": ("zorblax paste", 100.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "nutrition_estimate"])
        self.assertEqual(lines_of(rid)[0]["nutrition_basis"], "ai_estimate")

    def test_allow_hosted_reaches_every_call(self):
        for allow in (False, True):
            with self.subTest(allow_hosted=allow):
                rid = make_recipe([line("Patate", 100, "g"),
                                   line("Pasta zorblax", 100, "g")])
                fake = FakeAI({"100 g Patate": ("potatoes", 100.0, False),
                               "100 g Pasta zorblax": ("zorblax paste", 100.0, False)})
                self.assertEqual(self.fill(fake, rid, allow_hosted=allow), "done")
                self.assertEqual(fake.hosted(),
                                 [("ingredient_normalize", allow),
                                  ("nutrition_pick", allow),
                                  ("nutrition_estimate", allow)])

    def test_a_partial_reply_sends_the_unanswered_food_to_the_estimate(self):
        # Round 6: food numbers 3, 2, 3, 4, 5 for five foods. Food 1 is not
        # named: unanswered, so it gets the estimate; the others are taken.
        rid, script = self.five_food_recipe()
        reply = [{"food": 3, "entry": 1}, {"food": 2, "entry": 1}, {"food": 3, "entry": 1},
                 {"food": 4, "entry": 2}, {"food": 5, "entry": 1}]
        fake = FakeAI(script, pick_reply=lambda checked: reply)
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.inputs("nutrition_pick")[0]["foods"], list(self.FIVE))
        self.assertEqual(fake.inputs("nutrition_estimate"), [{"foods": ["almonds"]}])
        rows = lines_of(rid)
        self.assertEqual([r["nutrition_key"] for r in rows],
                         [None, "usda:water-bottled", "usda:sugar", "usda:potato",
                          "usda:zucchini-raw"])
        self.assertEqual([r["nutrition_basis"] for r in rows],
                         ["ai_estimate"] + ["ai_mapped_by_name"] * 4)

    def test_too_few_answers_fails_the_pass(self):
        rid, script = self.five_food_recipe()
        before = lines_of(rid)
        reply = [{"food": 1, "entry": 1}, {"food": 2, "entry": 1}, {"food": 1, "entry": 1},
                 {"food": 2, "entry": 1}, {"food": 1, "entry": 1}]
        fake = FakeAI(script, pick_reply=lambda checked: reply)
        self.assertEqual(self.fill(fake, rid), "pending")
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "nutrition_pick"])
        self.assertEqual(recipe(rid)["nutrition_ai_error"], "invalid_answer")
        self.assertEqual(lines_of(rid), before)

    def test_off_exact_only_for_foods_left(self):
        close = estimate(600, 20, 20, 52, 10)
        rid = make_recipe([line("Mandorle", 50, "g")])
        fake = FakeAI({"50 g Mandorle": ("almonds", 50.0, False)}, {"almonds": close},
                      pick={"almonds": 0})
        self.assertEqual(self.fill(fake, rid), "done")
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_key"], row["nutrition_source"],
                          row["nutrition_basis"], row["nutrition_confidence"]),
                         ("off:almonds", "off", "ai_mapped_exact_name", "medium"))
        rid = make_recipe([line("Mandorle", 50, "g")])
        fake = FakeAI({"50 g Mandorle": ("almonds", 50.0, False)}, {"almonds": close},
                      pick={"almonds": 1})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "nutrition_pick"])
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_key"], row["nutrition_basis"]),
                         ("usda:almonds", "ai_mapped_by_name"))

    def test_household_rule_in_the_fill(self):
        rid = make_recipe([line("olio extravergine di oliva", 1, "cucchiaio"),
                           line("parmigiano grattugiato", 1, "cucchiaio"),
                           line("cucchiaio olio", 1, None)])
        fake = FakeAI({
            "1 cucchiaio olio extravergine di oliva": ("olive oil, extra virgin", 1.0, False),
            "1 cucchiaio parmigiano grattugiato": ("cheese, parmesan, grated", 5.0, True),
            "1 cucchiaio olio": ("olive oil", 1.0, False)})
        self.assertEqual(self.fill(fake, rid), "done")
        oil, cheese, spoon_first = lines_of(rid)
        self.assertAlmostEqual(oil["nutrition_grams"], 13.8)
        self.assertEqual(oil["grams_estimated"], 0)
        # no density for cheese: the model's grams and its flag
        self.assertEqual((cheese["nutrition_grams"], cheese["grams_estimated"]), (5.0, 1))
        # the spoon as the name's first word, no unit
        self.assertAlmostEqual(spoon_first["nutrition_grams"], 13.8)
        self.assertEqual(spoon_first["grams_estimated"], 0)

    def test_batches_of_six_six_and_five(self):
        foods = ("almonds", "water", "sugar", "potatoes", "zucchini", "lentils", "leek",
                 "beet", "okra", "berries", "strawberries")
        names = [f"Cibo {i:02d}" for i in range(len(foods))]
        rid = make_recipe([line(n, 10, "g") for n in names])
        fake = FakeAI({f"10 g {n}": (food, 10.0, False) for n, food in zip(names, foods)})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "ingredient_normalize",
                                        "nutrition_pick", "nutrition_pick", "nutrition_pick",
                                        "nutrition_estimate", "nutrition_estimate"])
        self.assertEqual([len(i["foods"]) for i in fake.inputs("nutrition_pick")], [5, 5, 1])
        self.assertEqual([len(i["foods"]) for i in fake.inputs("nutrition_estimate")], [6, 5])

    def test_a_save_during_the_pick_call_is_stale(self):
        rid = make_recipe([line("Patate", 100, "g")])
        saved = [line("Patate", 250, "g")]
        fake = FakeAI({"100 g Patate": ("potatoes", 100.0, False)}, pick={"potatoes": 2},
                      hooks={2: lambda: resave(rid, saved)})
        self.assertEqual(self.fill(fake, rid), "stale")
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "nutrition_pick"])
        (row,) = lines_of(rid)
        self.assertEqual((row["quantity"], row["kcal"], row["nutrition_key"]),
                         (250.0, None, None))
        self.assertIsNone(recipe(rid)["nutrition_ai_done_at"])

    def unconfigured_router(self):
        # The fresh database's Gemini row has no key: not_configured.
        return mock.patch.object(R, "_default",
                                 R.Router(keys=lambda p: None, resolver=FakeDns()))

    def test_no_ai_configured_writes_nothing_and_logs_no_error(self):
        # A regression guard: the real ai.run fails at the first call
        # (ingredient_normalize, not_configured), before the pick and the
        # household code.
        rid = make_recipe([line("Patate", 100, "g"), line("Riso", 100, "g")])
        before = lines_of(rid)
        with self.unconfigured_router(), self.assertNoLogs(level="ERROR"):
            self.assertEqual(ai_fill.fill_recipe(rid, allow_hosted=True), "pending")
        self.assertEqual(lines_of(rid), before)
        self.assertEqual(recipe(rid)["nutrition_ai_error"], "unavailable")

    def test_no_pick_provider_writes_nothing_and_logs_no_error(self):
        # ingredient_normalize answers; nutrition_pick reaches the real
        # ai.run with no provider configured. The exact-name line is not
        # written either: a pass writes all its lines or none.
        real_run = ai.run

        class NormalizeOnly(FakeAI):
            def __call__(self, task, /, *, allow_hosted=True, **inputs):
                if task == "ingredient_normalize":
                    return super().__call__(task, allow_hosted=allow_hosted, **inputs)
                self.calls.append((task, dict(inputs), allow_hosted))
                return real_run(task, allow_hosted=allow_hosted, **inputs)

        rid = make_recipe([line("Riso", 100, "g"), line("Patate", 100, "g")])
        before = lines_of(rid)
        fake = NormalizeOnly({"100 g Riso": ("rice, white, long-grain, raw", 100.0, False),
                              "100 g Patate": ("potatoes", 100.0, False)})
        with self.unconfigured_router(), self.assertNoLogs(level="ERROR"):
            self.assertEqual(self.fill(fake, rid), "pending")
        self.assertEqual(fake.tasks(), ["ingredient_normalize", "nutrition_pick"])
        self.assertEqual(lines_of(rid), before)
        self.assertEqual(recipe(rid)["nutrition_ai_error"], "unavailable")

    def test_a_4_2_0_basis_is_done_and_refilled_on_recalculate(self):
        rid = make_recipe([line("Patate", 100, "g", nutrition_source="usda",
                                nutrition_confidence="medium",
                                nutrition_basis="ai_mapped_checked",
                                nutrition_key="usda:potato-skin", nutrition_grams=100.0,
                                kcal=58.0, protein_g=2.6, carbs_g=12.4, fat_g=0.1,
                                fiber_g=2.5)])
        script = {"100 g Patate": ("potatoes", 100.0, False)}
        fake = FakeAI(script, pick={"potatoes": 2})
        self.assertEqual(self.fill(fake, rid), "nothing_to_do")
        self.assertEqual(fake.calls, [])
        fake = FakeAI(script, pick={"potatoes": 2})
        self.assertEqual(self.fill(fake, rid, force=True), "done")
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_key"], row["nutrition_basis"],
                          row["nutrition_confidence"]),
                         ("usda:potato", "ai_mapped_by_name", "medium"))

    def test_a_dataset_error_in_the_option_lookup_keeps_pending(self):
        rid = make_recipe([line("Patate", 100, "g")])
        before = lines_of(rid)
        fake = FakeAI({"100 g Patate": ("potatoes", 100.0, False)})
        with mock.patch.object(resolve, "food_en_options",
                               side_effect=sqlite3.OperationalError("disk I/O error")):
            self.assertEqual(self.fill(fake, rid), "pending")
        self.assertEqual(fake.tasks(), ["ingredient_normalize"])
        self.assertEqual(lines_of(rid), before)
        self.assertEqual(recipe(rid)["nutrition_ai_error"], "unavailable")

    def test_ai_mapped_checked_is_never_written(self):
        self.assertNotIn("ai_mapped_checked", Path(ai_fill.__file__).read_text())

    def test_option_text(self):
        rows = [{"name": "A" * 90}, {"name": "Two\nlines\rhere"}, {"name": None}]
        self.assertEqual(ai_fill._option_text(rows),
                         "A" * 80 + "\nTwo lines here\n")
        self.assertEqual(ai_fill.PICKS_PER_CALL, 5)


# ------------------------------------------------------------- staleness


class StalenessTests(FillCase):

    SCRIPT = {"100 g Riso": ("rice, white, long-grain, raw", 100.0, False),
              "100 g Cipolla": ("onions, raw", 100.0, False),
              "200 g Cipolla": ("onions, raw", 200.0, False)}

    def test_stale_recipe_not_overwritten(self):
        rid = make_recipe([line("Riso", 100, "g"), line("Cipolla", 100, "g")])

        def owner_edits():
            resave(rid, [line("Riso", 100, "g"), line("Cipolla", 200, "g")])
            db._conn().execute("UPDATE recipes SET nutrition_ai_pending_at = ? "
                               "WHERE id = ?", (NEWER, rid))

        fake = FakeAI(self.SCRIPT, hooks={1: owner_edits})
        self.assertEqual(self.fill(fake, rid), "stale")
        rows = lines_of(rid)
        self.assertEqual(rows[1]["quantity"], 200.0)
        self.assertTrue(all(r["kcal"] is None and r["nutrition_key"] is None for r in rows))
        r = recipe(rid)
        self.assertEqual(r["nutrition_ai_pending_at"], NEWER)
        self.assertIsNone(r["nutrition_ai_done_at"])
        self.assertEqual(r["nutrition_ai_attempts"], 0)
        self.assertIsNone(r["nutrition_ai_error"])

    def test_stale_when_same_ids_come_back(self):
        # A save deletes the lines and inserts them again; SQLite can hand
        # the same ids out again. Each case changes ONE column only.
        # (display_name_it is not here: the translation thread owns it and
        # it is left out of the comparison, ai_fill.NOT_COMPARED.)
        changes = {
            "display_name": {"display_name": "Scalogno"},
            "owner_typed": {"nutrition_source": "user"},
            "picked": {"nutrition_picked": 1},
        }
        for what, change in changes.items():
            with self.subTest(what=what):
                reset_database()
                rid = make_recipe([line("Riso", 100, "g"), line("Cipolla", 100, "g")])
                original = lines_of(rid)

                def same_ids_back():
                    rows = [dict(r) for r in original]
                    rows[1].update(change)
                    c = db._conn()
                    c.execute("DELETE FROM recipe_ingredients WHERE recipe_id = ?", (rid,))
                    for row in rows:
                        c.execute(f"INSERT INTO recipe_ingredients ({', '.join(row)}) "
                                  f"VALUES ({', '.join('?' for _ in row)})",
                                  tuple(row.values()))

                fake = FakeAI(self.SCRIPT, hooks={1: same_ids_back})
                self.assertEqual(self.fill(fake, rid), "stale")
                rows = lines_of(rid)
                self.assertEqual([r["id"] for r in rows], [r["id"] for r in original])
                expected = [dict(r) for r in original]
                expected[1].update(change)
                self.assertEqual(rows, expected)  # nothing written
                self.assertEqual(recipe(rid)["nutrition_ai_pending_at"], MARKER)

    def test_a_translation_written_during_the_pass_is_not_stale(self):
        rid = make_recipe([line("Riso", 100, "g")])

        def translation_thread_writes():
            db._conn().execute("UPDATE recipe_ingredients SET display_name_it = 'Riso' "
                               "WHERE recipe_id = ?", (rid,))

        fake = FakeAI(self.SCRIPT, hooks={1: translation_thread_writes})
        self.assertEqual(self.fill(fake, rid), "done")
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_key"], row["kcal"], row["display_name_it"]),
                         ("usda:rice", 365.0, "Riso"))
        self.assertEqual(ai_fill.NOT_COMPARED, ("display_name_it",))

    def test_every_other_column_changed_during_the_pass_is_stale(self):
        # One column at a time, to a value its constraints accept.
        other = {"nutrition_source": "user", "nutrition_confidence": "low",
                 "optional": 1, "grams_estimated": 1, "nutrition_picked": 1}
        columns = [r[1] for r in db._conn().execute("PRAGMA table_info(recipe_ingredients)")]
        checked = [c for c in columns if c not in ai_fill.NOT_COMPARED]
        self.assertIn("display_name", checked)
        for column in checked:
            with self.subTest(column=column):
                reset_database()
                rid = make_recipe([line("Riso", 100, "g"), line("Cipolla", 100, "g")])
                spare = make_recipe(pending=None)
                row = lines_of(rid)[1]

                def change():
                    c = db._conn()
                    if column == "recipe_id":  # the line moves away
                        value = spare
                    elif column == "id":
                        value = row["id"] + 1000
                    elif column in other:
                        value = other[column]
                    elif isinstance(row[column], (int, float)):
                        value = row[column] + 1
                    elif row[column] is None:
                        value = 1.0 if column in VALUES or column == "nutrition_grams" else "x"
                    else:
                        value = row[column] + "x"
                    c.execute(f"UPDATE recipe_ingredients SET {column} = ? WHERE id = ?",
                              (value, row["id"]))

                fake = FakeAI(self.SCRIPT, hooks={1: change})
                self.assertEqual(self.fill(fake, rid), "stale")

    def test_servings_changed_during_the_pass_is_stale(self):
        rid = make_recipe([line("Riso", 100, "g")], servings=2)

        def owner_edits():
            recipes_dao.update(rid, fields={"servings": 4})

        fake = FakeAI(self.SCRIPT, hooks={1: owner_edits})
        self.assertEqual(self.fill(fake, rid), "stale")
        self.assertIsNone(lines_of(rid)[0]["kcal"])
        self.assertIsNone(recipe(rid)["nutrition_ai_done_at"])

    def test_newer_pending_marker_is_not_cleared(self):
        rid = make_recipe([line("Riso", 100, "g")])

        def name_only_save():
            db._conn().execute("UPDATE recipes SET name = 'Renamed', "
                               "nutrition_ai_pending_at = ? WHERE id = ?", (NEWER, rid))

        fake = FakeAI(self.SCRIPT, hooks={1: name_only_save})
        self.assertEqual(self.fill(fake, rid), "done")
        self.assertEqual(lines_of(rid)[0]["nutrition_key"], "usda:rice")
        r = recipe(rid)
        self.assertEqual(r["nutrition_ai_pending_at"], NEWER)
        self.assertIsNotNone(r["nutrition_ai_done_at"])
        self.assertEqual(r["nutrition_ai_attempts"], 0)

    def test_a_second_pass_from_the_same_snapshot_is_stale(self):
        rid = make_recipe([line("Riso", 100, "g")])
        first = FakeAI({"100 g Riso": ("rice, white, long-grain, raw", 100.0, False)})
        results = []

        def other_pass_finishes_first():
            results.append(self.fill(first, rid))

        second = FakeAI({"100 g Riso": ("zzz other rice", 100.0, False)},
                        hooks={1: other_pass_finishes_first})
        self.assertEqual(self.fill(second, rid), "stale")
        self.assertEqual(results, ["done"])
        (row,) = lines_of(rid)
        self.assertEqual((row["nutrition_key"], row["kcal"]), ("usda:rice", 365.0))
        # the first pass cleared the marker; "stale" must leave it pending
        self.assertIsNotNone(recipe(rid)["nutrition_ai_pending_at"])
        third = FakeAI()
        self.assertEqual(self.fill(third, rid), "nothing_to_do")
        self.assertEqual(third.calls, [])
        self.assertIsNone(recipe(rid)["nutrition_ai_pending_at"])

    def test_stale_with_a_null_marker_marks_it_pending(self):
        rid = make_recipe([line("Riso", 100, "g")], pending=None)
        fake = FakeAI(self.SCRIPT,
                      hooks={1: lambda: resave(rid, [line("Riso", 150, "g")])})
        self.assertEqual(self.fill(fake, rid), "stale")
        marker = recipe(rid)["nutrition_ai_pending_at"]
        self.assertIsNotNone(marker)
        self.assertIn("+00:00", marker)
        self.assertIsNone(lines_of(rid)[0]["kcal"])

    def test_a_pass_runs_on_a_recipe_that_is_not_pending(self):
        rid = make_recipe([line("Riso", 100, "g")], pending=None)
        self.assertEqual(self.fill(FakeAI(self.SCRIPT), rid), "done")
        self.assertEqual(lines_of(rid)[0]["nutrition_key"], "usda:rice")
        self.assertIsNone(recipe(rid)["nutrition_ai_pending_at"])


# ------------------------------------------------- the non-hosted option


class FakeCompat:
    """A fake openai_compat adapter (as tests/test_z_ai_router.py)."""

    @staticmethod
    def build(task, inputs, model, key, base_url):
        prompt = task.prompt(inputs)
        return HTTPRequest(url=f"{base_url}/chat/completions",
                           headers={"Content-Type": "application/json"},
                           body=json.dumps({"model": model, "user": prompt.user}).encode())

    @staticmethod
    def parse(body):
        if not isinstance(body, dict) or not isinstance(body.get("text"), str):
            raise ProviderError("malformed_response")
        return Reply(text=body["text"], input_tokens=3, output_tokens=4)


ANSWER_SCHEMA = {"type": "object",
                 "properties": {"answer": {"type": "string", "minLength": 1,
                                           "maxLength": 50}},
                 "required": ["answer"]}
KEY = "AIzaTEST-fill-key-0123456789"  # fake fixture  gitleaks:allow


def fake_task(**over) -> Task:
    fields = dict(name="fake_generic", privacy=GENERIC, role="fast",
                  inputs={"text": Spec("text", max=200, origin=TYPED)},
                  output_schema=ANSWER_SCHEMA,
                  build=lambda i: Prompt("Answer in JSON.", i["text"]),
                  max_output_tokens=256, attempt_timeout_s=30, total_timeout_s=90,
                  daily_cap=UNLIMITED, interactive=True)
    fields.update(over)
    return Task(**fields)


class AllowHostedTests(unittest.TestCase):

    def setUp(self):
        reset_database()
        self.sent: list[str] = []
        self.private_fails = False
        self.dns = FakeDns({"10.0.0.1": ["10.0.0.1"]})

    def tearDown(self):
        db.close_thread_conn()

    def send(self, request, *, privacy, timeouts, endpoint, refine=None,
             max_bytes=None, transport=None):
        self.sent.append(request.url)
        if "10.0.0.1" in request.url and self.private_fails:
            raise ProviderError("connect_failed")
        if "generativelanguage" in request.url:
            return {"candidates": [{"content": {"parts": [
                        {"text": json.dumps({"answer": "hosted"})}]},
                        "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1}}
        return {"text": json.dumps({"answer": "private"})}

    def router(self) -> R.Router:
        reg = Registry()
        reg.register(fake_task())
        return R.Router(
            send=self.send, registry=reg,
            keys=lambda p: KEY if p.kind == "gemini" else None,
            adapters={"gemini": R.GEMINI,
                      "openai_compat": R.Adapter(kind="openai_compat", needs_key=False,
                                                 build=FakeCompat.build,
                                                 parse=FakeCompat.parse)},
            resolver=self.dns)

    def add_private(self, priority: int = 50) -> None:
        self.add_compat("Home server", "http://10.0.0.1:8080/v1", "private", priority)

    @staticmethod
    def add_compat(label: str, url: str, address_class: str, priority: int) -> None:
        db._conn().execute(
            "INSERT INTO ai_providers (kind, label, base_url, address_class, "
            "model_fast, model_quality, model_vision, enabled, priority, "
            "created_at, updated_at) VALUES ('openai_compat', ?, ?, ?, 'm-fast', "
            "'m-quality', NULL, 1, ?, "
            "'2026-12-01T10:00:00+00:00', '2026-12-01T10:00:00+00:00')",
            (label, url, address_class, priority))

    def calls_rows(self) -> int:
        return db._conn().execute("SELECT COUNT(*) FROM ai_calls").fetchone()[0]

    def test_any_value_but_true_drops_hosted(self):
        r = self.router()
        for value in (None, 0, "false", False, "", "true", 1):
            with self.subTest(value=value):
                self.sent.clear()
                with self.assertRaises(R.AIUnavailable) as caught:
                    r.run("fake_generic", {"text": "hello"}, allow_hosted=value)
                self.assertEqual(caught.exception.reason, "not_configured")
                self.assertEqual(self.sent, [])
        self.assertEqual(self.calls_rows(), 0)

    def test_a_hosted_openai_compat_provider_is_never_resolved_or_sent(self):
        self.add_compat("Gateway", "https://llm-gw.example/v1", "hosted", 1)
        r = self.router()
        with self.assertRaises(R.AIUnavailable):
            r.run("fake_generic", {"text": "hello"}, allow_hosted=False)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.dns.calls, [])
        self.assertEqual(self.calls_rows(), 0)
        # A private provider first that cannot be reached: the hosted ones
        # are still neither tried nor resolved.
        self.add_private(priority=0)
        self.private_fails = True
        with self.assertRaises(R.AIUnavailable):
            r.run("fake_generic", {"text": "hello"}, allow_hosted=False)
        self.assertEqual(self.sent, ["http://10.0.0.1:8080/v1/chat/completions"])
        self.assertFalse([h for h in self.dns.calls if h != "10.0.0.1"], self.dns.calls)
        hosts = {row[0] for row in db._conn().execute(
            "SELECT p.address_class FROM ai_calls c JOIN ai_providers p "
            "ON p.id = c.provider_id")}
        self.assertEqual(hosts, {"private"})
        # with the default, a hosted provider answers instead
        self.sent.clear()
        self.assertEqual(r.run("fake_generic", {"text": "hello"}).data["answer"], "hosted")
        self.assertTrue([u for u in self.sent if "10.0.0.1" not in u], self.sent)

    def test_allow_hosted_false_drops_hosted_candidates(self):
        r = self.router()
        with mock.patch.object(R, "_default", r):
            # Only the hosted Gemini row: nothing is sent or reserved.
            with self.assertRaises(R.AIUnavailable) as caught:
                ai.run("fake_generic", allow_hosted=False, text="hello")
            self.assertEqual(caught.exception.reason, "not_configured")
            self.assertEqual(self.sent, [])
            self.assertEqual(db._conn().execute(
                "SELECT COUNT(*) FROM ai_calls").fetchone()[0], 0)
            # The default still uses it.
            self.assertEqual(ai.run("fake_generic", text="hello").data,
                             {"answer": "hosted"})
            self.assertEqual(len(self.sent), 1)
            # A private provider after Gemini in priority: only it is tried.
            self.add_private()
            self.sent.clear()
            result = ai.run("fake_generic", allow_hosted=False, text="hello")
            self.assertEqual(result.data, {"answer": "private"})
            self.assertEqual(self.sent, ["http://10.0.0.1:8080/v1/chat/completions"])

    def test_router_run_takes_the_option(self):
        r = self.router()
        with self.assertRaises(R.AIUnavailable):
            r.run("fake_generic", {"text": "hello"}, allow_hosted=False)
        self.assertEqual(self.sent, [])

    def test_input_named_allow_hosted_refused(self):
        reg = Registry()
        with self.assertRaisesRegex(RegistrationError, "allow_hosted"):
            reg.register(fake_task(inputs={
                "allow_hosted": Spec("text", max=10, origin=RECIPE_CONTENT)}))
        with self.assertRaises(RegistrationError):
            _registry.validate_task(fake_task(inputs={
                "text": Spec("text", max=10, origin=TYPED),
                "allow_hosted": Spec("text", max=10, origin=TYPED)}))
        reg.register(fake_task())  # any other name is fine


if __name__ == "__main__":
    unittest.main()
