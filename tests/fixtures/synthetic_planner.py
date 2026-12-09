#!/usr/bin/env python3
"""Synthetic planner fixture: time plan_week on a generated recipe set.

A measurement, not a test: it prints timings against the 500 ms goal in the
planner.solver docstring and always exits 0. It builds a throwaway SQLite
database in a temp directory (never the runtime database), fills it with
invented data, and times plan_week over the Monday the day after a fixed,
patched household clock (Sunday 2030-01-13), so the run is repeatable.

    python tests/fixtures/synthetic_planner.py --recipes 300 --runs 5

Not collected by `python -m unittest discover -s tests` (no test_ prefix,
no unittest classes).
"""
from __future__ import annotations

import argparse
import os
import random
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

GOAL_MS = 500.0
CLOCK_INSTANT = datetime(2030, 1, 13, 12, 0, tzinfo=timezone.utc)  # Sunday
WEEK_START = "2030-01-14"  # the Monday after it
SLOT_BY_SHARE = ("breakfast", "lunch", "lunch", "dinner", "dinner", "dinner",
                 "snack", "")  # "" = recipe with no slot set

BASE_FOODS = [
    "Test rice", "Test pasta", "Test oats", "Test bread", "Test potato",
    "Test chicken", "Test beef", "Test tofu", "Test lentils", "Test beans",
    "Test eggs", "Test milk", "Test yogurt", "Test cheese", "Test butter",
    "Test tomato", "Test onion", "Test carrot", "Test spinach", "Test pepper",
    "Test apple", "Test banana", "Test almonds", "Test olive oil",
    "Test flour", "Test salmon", "Test peas", "Test broccoli",
    "Test walnuts", "Test sesame paste", "Test mushroom", "Test lemon",
]
CUISINES = ["Plain", "Test-Mediterranean", "Test-Asian", "Test-Home", None]
EQUIPMENT = ["oven", "blender", "air fryer"]


def build_environment(root: Path) -> None:
    os.environ["DB_PATH"] = str(root / "data.db")
    os.environ["DB_BACKUP_DIR"] = str(root / "backups")
    os.environ["APP_ENV_PATH"] = str(root / "app.env")
    os.environ["NUTRITION_DB"] = str(root / "nutrition.db")
    os.environ.setdefault("SECRET_KEY", "synthetic-fixture-secret-not-real")
    Path(os.environ["APP_ENV_PATH"]).write_text("", encoding="utf-8")


def fill(rng: random.Random, n: int, fav_mode: str) -> dict:
    """Insert n recipes plus pantry, batches, preferences, history."""
    import db
    from pantry import dao as pantry_dao
    from recipes import dao as recipes_dao

    db.kv_set("timezone", "Europe/Dublin")
    db.kv_set("favorites_bypass_mode", fav_mode)
    db.kv_set("rotation_window_days", 14)

    recipe_ids: list[int] = []
    for i in range(1, n + 1):
        slot = rng.choice(SLOT_BY_SHARE)
        unknown_nutrition = i % 25 == 0
        servings = rng.choice([1, 2, 2, 4])
        lines = []
        for _ in range(rng.randint(3, 8)):
            food = rng.choice(BASE_FOODS)
            known = not unknown_nutrition
            lines.append({
                "display_name": food,
                "quantity": rng.choice([50, 100, 150, 200, 300]),
                "unit": "g",
                "optional": 1 if rng.random() < 0.1 else 0,
                "kcal": rng.uniform(40, 350) if known else None,
                "protein_g": rng.uniform(1, 30) if known else None,
                "carbs_g": rng.uniform(0, 60) if known else None,
                "fat_g": rng.uniform(0, 25) if known else None,
                "fiber_g": rng.uniform(0, 8) if known else None,
                "nutrition_source": "manual" if known else "unknown",
                "nutrition_confidence": "medium" if known else "unknown",
            })
        # a few recipes carry an allergen/dislike ingredient to be blocked
        if i % 20 == 3:
            lines.append({"display_name": "Test hazelnut spread",
                          "quantity": 30, "unit": "g", "optional": 0})
        if i % 30 == 7:
            lines.append({"display_name": "Test anchovy", "quantity": 20,
                          "unit": "g", "optional": 0})
        total = rng.choice([10, 15, 20, 30, 45, 60, 90, None])
        rid = recipes_dao.create(
            name=f"Recipe {i:03d}", name_it=None, source="manual",
            source_url=None, servings=servings, total_time_min=total,
            active_time_min=None if total is None else max(5, total // 2),
            difficulty=rng.randint(1, 5), cuisine=rng.choice(CUISINES),
            meal_slot=slot or None,
            equipment=rng.sample(EQUIPMENT, rng.choice([0, 0, 1])),
            steps=["Cook it."], notes=None, ingredients=lines,
        )
        recipe_ids.append(rid)

    conn = db._conn()
    # Pantry: overlap with the recipe foods; some expire inside the week.
    for j, food in enumerate(BASE_FOODS[:20]):
        day = 14 + (j % 12) - 3  # 11..22 Jan: before, inside and after the week
        pantry_dao.add(
            ingredient_key="", display_name=food,
            quantity=rng.choice([200, 500, 1000, 2000]), unit="g",
            expires_on=f"2030-01-{day:02d}" if j % 4 else None,
        )

    # Prepared batches: a few recipes with portions in the fridge/freezer.
    for k, rid in enumerate(rng.sample(recipe_ids, min(6, len(recipe_ids)))):
        conn.execute(
            "INSERT INTO prepared_batches (recipe_id, portions_total, "
            "portions_remaining, prepared_at, expires_on, frozen) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (rid, 4, rng.choice([1, 2, 3, 4]), "2030-01-12T18:00:00+00:00",
             "2030-04-12" if k % 3 == 0 else "2030-01-17", 1 if k % 3 == 0 else 0),
        )

    # Preferences, favourites, allergy and an exception for one blocked recipe.
    blocked = [rid for idx, rid in enumerate(recipe_ids, 1) if idx % 20 == 3]
    favourites = rng.sample(recipe_ids, min(10, len(recipe_ids)))
    db.update_preferences(
        allergies=["hazelnut"], dislikes=["anchovy"],
        favorites=favourites, equipment=["oven", "blender"],
    )
    if blocked:
        db.kv_set("allergy_exceptions", {str(blocked[0]): ["hazelnut"]})

    # Cook history inside and outside the 14-day rotation window.
    for rid in rng.sample(recipe_ids, max(1, n // 5)):
        days_ago = rng.randint(1, 40)
        stamp = (CLOCK_INSTANT - timedelta(days=days_ago)).isoformat()
        conn.execute(
            "UPDATE recipes SET last_cooked_at = ?, cook_count = ? WHERE id = ?",
            (stamp, rng.randint(1, 6), rid),
        )

    # A few existing rows in the week (one locked planner row, one manual).
    for (day, slot, locked, origin), rid in zip(
        [("2030-01-15", "dinner", 1, "planner"),
         ("2030-01-17", "lunch", 0, "manual")],
        rng.sample(recipe_ids, 2),
    ):
        conn.execute(
            "INSERT INTO meal_plan (date, slot, recipe_id, servings, status, "
            "origin, locked) VALUES (?, ?, ?, 1, 'planned', ?, ?)",
            (day, slot, rid, origin, locked),
        )
    return {"recipes": len(recipe_ids), "blocked": len(blocked),
            "favourites": len(favourites)}


def filled_slots(plan: dict) -> int:
    count = 0
    for slots in plan.get("plan", {}).values():
        for item in slots.values():
            if item and item.get("recipe_id") is not None and not item.get("empty"):
                count += 1
    return count


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--recipes", type=int, default=300)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument(
        "--favourites-mode", default="max_once_per_week",
        choices=("max_once_per_week", "always", "off"),
        help="favorites_bypass_mode (default max_once_per_week, so the "
             "weekly cap is exercised)")
    args = parser.parse_args(argv)
    if args.recipes < 2:
        parser.error("--recipes must be at least 2")

    repo = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(repo))
    rng = random.Random(args.seed)

    with tempfile.TemporaryDirectory(prefix="kmp-synthetic-") as tmp:
        build_environment(Path(tmp))
        import clock
        import db
        from planner import solver

        with mock.patch.object(clock, "_utcnow", return_value=CLOCK_INSTANT):
            db.init()
            info = fill(rng, args.recipes, args.favourites_mode)
            solver.plan_week(WEEK_START)  # warm-up
            times = []
            result = {}
            try:
                for _ in range(max(1, args.runs)):
                    t0 = time.perf_counter()
                    result = solver.plan_week(WEEK_START)
                    times.append((time.perf_counter() - t0) * 1000.0)
            finally:
                db.close_thread_conn()

    low, mid, high = min(times), statistics.median(times), max(times)
    print(f"recipes={info['recipes']} seed={args.seed} runs={len(times)} "
          f"(favourites={info['favourites']} [{args.favourites_mode}], allergy-blocked={info['blocked']})")
    print(f"plan_week ms: min={low:.1f} median={mid:.1f} max={high:.1f}")
    print(f"filled slots: {filled_slots(result)} (incl. 2 kept rows) "
          f"(skipped entries: {len(result.get('skipped', []))})")
    verdict = "within" if mid <= GOAL_MS else "OVER"
    print(f"goal <{GOAL_MS:.0f} ms: median {mid:.1f} ms is {verdict} the goal")
    return 0


if __name__ == "__main__":
    sys.exit(main())
