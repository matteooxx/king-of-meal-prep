"""A committed fixture week: the planner's exact picks, as a readable table.

A small, invented, deterministic household (generic "Test ..." recipes, a few
pantry items, one prepared batch, one allergy, one dislike, one favourite,
some cook history, a fixed household clock). `solver.plan_week` runs for one
week and its picks are compared with EXPECTED_WEEK below, line by line.

Why it exists: the planner is a scoring function, and a change to a weight,
a rule or a tie-break moves picks without failing any narrow test. This test
turns that into a visible diff in review. When a change to the planner is
INTENDED to move picks:

  1. run   KMP_PRINT_FIXTURE_WEEK=1 python -m unittest tests.test_z_planner_fixture_week
     (it prints the table the current code produces);
  2. read the new table: the checks in FixtureWeekInvariants must still hold
     (no allergy or dislike match, no pick in the past, prepared portions
     used, no empty slot you did not expect);
  3. paste it over EXPECTED_WEEK and put the reason in the commit message.

Never regenerate it just to make the test pass.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock


_FALLBACK = None
if "DB_PATH" not in os.environ:
    _FALLBACK = tempfile.TemporaryDirectory()
    _ROOT = Path(_FALLBACK.name)
    os.environ["DB_PATH"] = str(_ROOT / "data.db")
    os.environ["DB_BACKUP_DIR"] = str(_ROOT / "backups")
    os.environ["APP_ENV_PATH"] = str(_ROOT / "app.env")
    os.environ["NUTRITION_DB"] = str(_ROOT / "nutrition.db")
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import config

# Another test module may have imported config before SECRET_KEY was set.
if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import clock
import db
import prepared
from nutrition import resolve as nutrition_resolve
from pantry import dao as pantry_dao
from planner import solver
from recipes import dao as recipes_dao


# Wednesday 12:00 UTC; the household zone is Europe/Dublin (UTC in winter),
# so the household's today is Wednesday 2030-01-16 and Monday and Tuesday of
# the planned week are in the past.
CLOCK_INSTANT = datetime(2030, 1, 16, 12, 0, tzinfo=timezone.utc)
WEEK_START = "2030-01-14"

# (name, meal_slot, servings, minutes, [(ingredient, grams, kcal, protein_g)])
# kcal and protein are for the whole line; None = unknown. The recipe's
# per-serving values are the line totals divided by the servings.
RECIPES = [
    ("Test Oat Porridge", "breakfast", 1, 10,
     [("Test oats", 60, 220, 8), ("Test milk", 200, 100, 7)]),
    ("Test Yogurt Bowl", "breakfast", 1, 5,
     [("Test yogurt", 200, 130, 12), ("Test berries", 80, 40, 1)]),
    ("Test Egg Scramble", "breakfast", 1, 10,
     [("Test eggs", 120, 170, 14), ("Test bread", 60, 150, 5)]),
    ("Test Berry Toast", "breakfast", 1, 5,
     [("Test bread", 80, 200, 7), ("Test berries", 100, 50, 1)]),
    ("Test Cheese Toast", "breakfast", 1, 8,
     [("Test bread", 80, 200, 7), ("Test cheese", 40, 160, 10)]),
    ("Test Peanut Toast", "breakfast", 1, 5,           # blocked: allergy
     [("Test bread", 80, 200, 7), ("Test peanut butter", 30, 190, 8)]),
    ("Test Lentil Soup", "lunch,dinner", 4, 35,          # has a prepared batch
     [("Test lentils", 300, 1000, 70), ("Test carrot", 200, 80, 2)]),
    ("Test Chicken Wrap", "lunch,dinner", 2, 15,
     [("Test chicken", 200, 330, 62), ("Test wrap", 100, 300, 9)]),
    ("Test Tuna Salad", "lunch,dinner", 2, 10,
     [("Test tuna", 160, 190, 42), ("Test spinach", 100, 25, 3)]),
    ("Test Veggie Wrap", "lunch,dinner", 2, 15,
     [("Test hummus", 100, 230, 8), ("Test wrap", 100, 300, 9)]),
    ("Test Bean Burrito", "lunch,dinner", 2, 20,
     [("Test beans", 250, 330, 22), ("Test rice", 150, 200, 4),
      ("Test wrap", 100, 300, 9)]),
    ("Test Chicken Curry", "lunch,dinner", 4, 40,
     [("Test chicken", 500, 825, 155), ("Test rice", 300, 400, 8),
      ("Test tomato", 200, 40, 2)]),
    ("Test Beef Stew", "dinner", 4, 90,                  # over the 30 min budget
     [("Test beef", 600, 1200, 130), ("Test potato", 400, 300, 8)]),
    ("Test Pasta Tomato", "lunch,dinner", 2, 20,
     [("Test pasta", 200, 700, 24), ("Test tomato", 300, 60, 3)]),
    ("Test Tofu Stir Fry", "lunch,dinner", 2, 20,
     [("Test tofu", 300, 430, 45), ("Test rice", 150, 200, 4),
      ("Test pepper", 100, 30, 1)]),
    ("Test Baked Salmon", "dinner", 2, 30,
     [("Test salmon", 300, 620, 66), ("Test potato", 300, 230, 6)]),
    ("Test Veggie Chili", "lunch,dinner", 4, 30,        # the favourite
     [("Test beans", 400, 520, 35), ("Test tomato", 400, 80, 4),
      ("Test pepper", 200, 60, 2), ("Test rice", 200, 270, 5)]),
    ("Test Mushroom Risotto", "dinner", 2, 30,          # blocked: dislike
     [("Test rice", 200, 270, 5), ("Test mushroom", 200, 45, 6)]),
    ("Test Pea Pasta", "lunch,dinner", 2, 20,
     [("Test pasta", 200, 700, 24), ("Test peas", 150, 120, 8)]),
    ("Test Mystery Stew", "lunch,dinner", 2, 20,        # nutrition unknown
     [("Test mystery mix", 300, None, None)]),
    ("Test Apple Slices", "snack", 1, 2,
     [("Test apple", 150, 80, 0)]),
    ("Test Yogurt Cup", "snack", 1, 2,
     [("Test yogurt", 150, 100, 9)]),
    ("Test Almond Bar", "snack", 1, 2,
     [("Test almonds", 40, 230, 8)]),
]


def reset_database() -> None:
    db.close_thread_conn()
    nutrition_resolve.close_thread_conn()
    database = Path(config.DB_PATH)
    for path in database.parent.glob(database.name + "*"):
        path.unlink()
    backup_dir = Path(os.environ["DB_BACKUP_DIR"])
    if backup_dir.exists():
        for path in backup_dir.iterdir():
            path.unlink()
    Path(config.APP_ENV_PATH).parent.mkdir(parents=True, exist_ok=True)
    Path(config.APP_ENV_PATH).write_text("", encoding="utf-8")
    db.init()


def build_household() -> dict[str, int]:
    """Fill the empty database with the fixture household; name -> id."""
    db.mark_setup_completed()
    db.kv_set("timezone", "Europe/Dublin")
    db.kv_set("rotation_window_days", 14)
    db.kv_set("default_servings", 1)
    # Weekends have no snack.
    db.kv_set("planner_slots", {
        day: (["breakfast", "lunch", "dinner"] if day in ("sat", "sun")
              else ["breakfast", "lunch", "dinner", "snack"])
        for day in solver.DAY_OF_WEEK
    })
    ids: dict[str, int] = {}
    for name, slot, servings, minutes, lines in RECIPES:
        ids[name] = recipes_dao.create(
            name=name, name_it=None, source="manual", source_url=None,
            servings=servings, total_time_min=minutes, active_time_min=None,
            difficulty=None, cuisine=None, meal_slot=slot, equipment=[],
            steps=["Cook it."], notes=None,
            ingredients=[
                {
                    "display_name": ingredient, "quantity": grams,
                    "unit": "g", "kcal": kcal, "protein_g": protein,
                }
                for ingredient, grams, kcal, protein in lines
            ],
        )

    # One allergy, one dislike, one favourite.
    db.update_preferences(
        allergies=["peanut"], dislikes=["mushroom"],
        favorites=[ids["Test Veggie Chili"]],
    )

    # Pantry: rice and spinach (the spinach expires inside the week), and
    # tomatoes in pieces, which no recipe line measures in grams.
    pantry_dao.add(ingredient_key="", display_name="Test rice",
                   quantity=1000, unit="g", expires_on="2030-06-30")
    pantry_dao.add(ingredient_key="", display_name="Test spinach",
                   quantity=300, unit="g", expires_on="2030-01-18")
    pantry_dao.add(ingredient_key="", display_name="Test tomato",
                   quantity=4, unit="piece", expires_on="2030-01-25")

    # One prepared batch: 3 portions of the soup, chilled, good for the week.
    conn = db._conn()
    with db.tx() as c:
        event = c.execute(
            "INSERT INTO cook_events "
            "(event_key, date, slot, recipe_id, servings, cooked_at) "
            "VALUES ('fixture-week-batch', '2030-01-15', 'dinner', ?, 1, ?)",
            (ids["Test Lentil Soup"], prepared._now()),
        ).lastrowid
        prepared.create_batch(
            c, recipe_id=ids["Test Lentil Soup"], source_cook_event_id=event,
            portions_total=3, portions_remaining=3, frozen=False,
            expires_on="2030-01-20",
        )

    # Cook history: two recipes inside the 14-day rotation window (not
    # eligible), one outside it.
    for name, cooked_at in (
        ("Test Chicken Curry", "2030-01-10T18:00:00+00:00"),
        ("Test Egg Scramble", "2030-01-12T08:00:00+00:00"),
        ("Test Pasta Tomato", "2029-12-20T18:00:00+00:00"),
    ):
        conn.execute(
            "UPDATE recipes SET last_cooked_at = ?, cook_count = 1 "
            "WHERE id = ?", (cooked_at, ids[name]),
        )

    # Existing rows: Monday's dinner (past, kept as it is) and a locked
    # Wednesday lunch.
    for day, slot, name, locked in (
        ("2030-01-14", "dinner", "Test Beef Stew", 0),
        ("2030-01-16", "lunch", "Test Tuna Salad", 1),
    ):
        conn.execute(
            "INSERT INTO meal_plan (date, slot, recipe_id, servings, status, "
            "origin, locked) VALUES (?, ?, ?, 1, 'planned', 'planner', ?)",
            (day, slot, ids[name], locked),
        )
    return ids


def render_week(proposal: dict) -> str:
    """The proposal as a table: day, slot, recipe, servings, note."""
    lines = []
    for day, slots in proposal["plan"].items():
        for slot in solver.SLOTS:
            item = slots.get(slot)
            if not item:
                continue
            if item.get("empty"):
                name, servings, note = "-", "-", "empty"
            else:
                name = item["name"]
                servings = f"{item['servings']:g}"
                if item.get("preserved"):
                    note = f"kept ({item['preserve_reason']})"
                elif item.get("uses_prepared"):
                    note = "prepared"
                elif item.get("repeat"):
                    note = "repeat"
                else:
                    note = ""
            lines.append(
                f"{day} {slot:<9} | {name:<23} | {servings:>2} | {note}".rstrip()
            )
    return "\n".join(lines)


# The expected picks of plan_week("2030-01-14") for the fixture household.
# Columns: day, slot | recipe | servings | note. A note of "kept (...)" is an
# existing row the planner leaves alone, "prepared" a pick served from a
# prepared batch, "repeat" a pick the rotation rule would otherwise exclude,
# "empty" a planned slot with nothing eligible. See the module docstring for
# how to update this on purpose.
EXPECTED_WEEK = """\
2030-01-14 dinner    | Test Beef Stew          |  1 | kept (past)
2030-01-16 breakfast | Test Cheese Toast       |  1 |
2030-01-16 lunch     | Test Tuna Salad         |  1 | kept (locked)
2030-01-16 dinner    | Test Lentil Soup        |  1 | prepared
2030-01-16 snack     | Test Almond Bar         |  1 |
2030-01-17 breakfast | Test Oat Porridge       |  1 |
2030-01-17 lunch     | Test Lentil Soup        |  1 | prepared
2030-01-17 dinner    | Test Baked Salmon       |  1 |
2030-01-17 snack     | Test Yogurt Cup         |  1 |
2030-01-18 breakfast | Test Yogurt Bowl        |  1 |
2030-01-18 lunch     | Test Baked Salmon       |  1 | prepared
2030-01-18 dinner    | Test Lentil Soup        |  1 | prepared
2030-01-18 snack     | Test Apple Slices       |  1 |
2030-01-19 breakfast | Test Berry Toast        |  1 |
2030-01-19 lunch     | Test Tofu Stir Fry      |  1 |
2030-01-19 dinner    | Test Pasta Tomato       |  1 |
2030-01-20 breakfast | Test Cheese Toast       |  1 | repeat
2030-01-20 lunch     | Test Tofu Stir Fry      |  1 | prepared
2030-01-20 dinner    | Test Pasta Tomato       |  1 | prepared
"""


class FixtureWeekTests(unittest.TestCase):
    def setUp(self):
        reset_database()
        patcher = mock.patch.object(
            clock, "_utcnow", return_value=CLOCK_INSTANT
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ids = build_household()
        self.proposal = solver.plan_week(WEEK_START)
        self.table = render_week(self.proposal)

    def test_picks_match_the_committed_table(self):
        if os.environ.get("KMP_PRINT_FIXTURE_WEEK"):
            print("\n" + self.table)
        self.assertEqual(self.table, EXPECTED_WEEK.rstrip("\n"))

    def test_same_picks_on_a_second_run(self):
        self.assertEqual(render_week(solver.plan_week(WEEK_START)), self.table)


class FixtureWeekInvariants(FixtureWeekTests):
    """Properties the table must keep, whatever the weights are."""

    def picks(self):
        for day, slots in self.proposal["plan"].items():
            for slot, item in slots.items():
                if item and not item.get("empty") and not item.get("preserved"):
                    yield day, slot, item

    def test_the_blocked_recipes_are_never_picked(self):
        names = {item["name"] for _, _, item in self.picks()}
        self.assertNotIn("Test Peanut Toast", names)       # allergy
        self.assertNotIn("Test Mushroom Risotto", names)   # dislike

    def test_nothing_is_planned_in_the_past(self):
        today = clock.today_iso()
        for day, slots in self.proposal["plan"].items():
            if day < today:
                for item in slots.values():
                    self.assertTrue(item["preserved"], (day, item))
        self.assertEqual(
            self.proposal["plan"]["2030-01-14"]["dinner"]["preserve_reason"],
            "past",
        )
        self.assertNotIn("lunch", self.proposal["plan"]["2030-01-14"])

    def test_kept_and_switched_off_slots(self):
        locked = self.proposal["plan"]["2030-01-16"]["lunch"]
        self.assertEqual(locked["preserve_reason"], "locked")
        for day in ("2030-01-19", "2030-01-20"):
            self.assertNotIn("snack", self.proposal["plan"][day])
        self.assertIn("snack", self.proposal["plan"]["2030-01-17"])

    def test_prepared_portions_are_used_and_not_over_drawn(self):
        soup = self.ids["Test Lentil Soup"]
        prepared_picks = [
            item for _, _, item in self.picks() if item["uses_prepared"]
        ]
        # The real batch has 3 portions of soup; the rest are the leftovers
        # of a fresh pick (a recipe that makes 2 and was planned for 1).
        soup_picks = [i for i in prepared_picks if i["recipe_id"] == soup]
        self.assertEqual(len(soup_picks), 3)
        self.assertGreater(len(prepared_picks), len(soup_picks))

    def test_recipes_cooked_inside_the_rotation_window_are_not_picked(self):
        names = {item["name"] for _, _, item in self.picks()}
        self.assertNotIn("Test Chicken Curry", names)
        self.assertNotIn("Test Egg Scramble", names)

    def test_unknown_nutrition_is_null_never_zero(self):
        for _, _, item in self.picks():
            if item["name"] == "Test Mystery Stew":
                self.assertIsNone(item["kcal"])
                self.assertIsNone(item["protein_g"])
        week = self.proposal["totals"]["week"]
        self.assertLessEqual(week["kcal_known"], week["count"])

    def test_no_recipe_twice_in_a_day(self):
        for day, slots in self.proposal["plan"].items():
            ids = [i["recipe_id"] for i in slots.values()
                   if i.get("recipe_id") is not None]
            self.assertEqual(len(ids), len(set(ids)), day)


if __name__ == "__main__":
    unittest.main()
