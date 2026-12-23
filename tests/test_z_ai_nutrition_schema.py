"""Schema 10: nutrition provenance for the AI nutrition pass (4.2.0, Task 1).

A schema-9 database keeps every recipe and ingredient row and value through
the recipe_ingredients rebuild, existing non-archived recipes become pending
for the one-off AI pass, the pre-migration backup is written, and a fresh
database ends with the same schema as a migrated one.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory

import config  # noqa: E402
import db  # noqa: E402

# The two schema-9 tables that schema 10 changes, frozen as db.py created
# them in 4.1.1. The fixture swaps them into db.SCHEMA, so it does not
# depend on how the current code spells schema 10.
V9_RECIPES = """CREATE TABLE IF NOT EXISTS recipes (
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  name_it TEXT,
  source TEXT NOT NULL CHECK (source IN ('manual','url','ocr','llm')),
  source_url TEXT,
  servings INTEGER NOT NULL DEFAULT 1,
  total_time_min INTEGER,
  active_time_min INTEGER,
  difficulty INTEGER CHECK (difficulty BETWEEN 1 AND 5),
  cuisine TEXT,
  meal_slot TEXT,
  equipment_json TEXT NOT NULL DEFAULT '[]',
  steps_json TEXT NOT NULL DEFAULT '[]',
  notes TEXT,
  kcal REAL, protein_g REAL, carbs_g REAL, fat_g REAL, fiber_g REAL,
  created_at TEXT NOT NULL,
  last_cooked_at TEXT,
  cook_count INTEGER NOT NULL DEFAULT 0,
  archived_at TEXT,
  legacy_cook_count INTEGER NOT NULL DEFAULT 0,
  legacy_last_cooked_at TEXT
);"""
V9_RECIPE_INGREDIENTS = """CREATE TABLE IF NOT EXISTS recipe_ingredients (
  id INTEGER PRIMARY KEY,
  recipe_id INTEGER NOT NULL REFERENCES recipes(id) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  ingredient_key TEXT NOT NULL,
  display_name TEXT NOT NULL,
  display_name_it TEXT,
  quantity REAL,
  unit TEXT,
  optional INTEGER NOT NULL DEFAULT 0,
  kcal REAL,
  protein_g REAL,
  carbs_g REAL,
  fat_g REAL,
  fiber_g REAL,
  nutrition_source TEXT NOT NULL DEFAULT 'unknown'
    CHECK (nutrition_source IN ('usda','off','user','manual','unknown')),
  nutrition_confidence TEXT NOT NULL DEFAULT 'unknown'
    CHECK (nutrition_confidence IN ('high','medium','low','unknown')),
  nutrition_basis TEXT
);"""

ARCHIVED_AT = "2026-11-01T10:00:00+00:00"

# Generic recipes: 1, 2 and 4 live (4 has no ingredients), 3 archived.
RECIPES = [
    # id, name, name_it, source, servings, kcal, notes, created_at,
    # last_cooked_at, cook_count, archived_at
    (1, "Tomato pasta", "Pasta al pomodoro", "manual", 2, 512.3,
     "Serve warm.", "2026-10-01T09:00:00+00:00",
     "2026-12-01T19:30:00+00:00", 4, None),
    (2, "Spelt salad", "Insalata di farro", "url", 3, None,
     None, "2026-10-02T09:00:00+00:00", None, 0, None),
    (3, "Old soup", "Zuppa vecchia", "llm", 1, 88.0,
     None, "2026-09-03T09:00:00+00:00", None, 1, ARCHIVED_AT),
    (4, "Empty draft", None, "manual", 1, None,
     None, "2026-10-04T09:00:00+00:00", None, 0, None),
]
RECIPE_COLUMNS = (
    "id", "name", "name_it", "source", "servings", "kcal", "notes",
    "created_at", "last_cooked_at", "cook_count", "archived_at",
)

# One line per nutrition source, sparse ids, accents, NULLs and floats that
# do not round-trip through a short decimal form.
INGREDIENTS = [
    # id, recipe_id, position, ingredient_key, display_name,
    # display_name_it, quantity, unit, optional, kcal, protein_g, carbs_g,
    # fat_g, fiber_g, nutrition_source, nutrition_confidence, nutrition_basis
    (10, 1, 0, "name:spaghetti", "Spaghetti", "Spaghetti", 200.0, "g", 0,
     714.0, 25.1, 150.2, 3.0, 6.4, "usda", "high", "usda_exact"),
    (11, 1, 1, "name:peeled-tomatoes", "Peeled tomatoes", "Pomodori pelati",
     400.0, "g", 0, 0.1 + 0.2, 1.0 / 3.0, 15.6, 0.8, 4.4,
     "off", "medium", "off_exact"),
    (12, 1, 2, "name:basil", "Basil", "Basilico", None, None, 1,
     None, None, None, None, None, "unknown", "unknown", None),
    (20, 2, 0, "name:pearled-spelt", "Pearled spelt", "Farro perlato",
     150.0, "g", 0, 507.5, 22.0, 101.3, 3.6, 10.2,
     "manual", "high", "manual"),
    (21, 2, 1, "name:olive-oil", "Olive oil", "Olio d'oliva", 1.0, "tbsp", 0,
     119.0, 0.0, 0.0, 13.5, 0.0, "user", "low", "user_entered"),
    (22, 2, 2, "name:pecorino", "Pecorino", "Pecorino già grattugiato", 0.5, "cup", 0,
     198.75, 10.66, 3.1, 16.1, None, "usda", "medium",
     "migrated_without_match_detail"),
    (35, 3, 0, "name:onion", "Onion", "Cipolla dorata", 1.0 / 3.0, "piece", 0,
     13.333333333333334, 0.37, 3.11, 0.03, 0.57, "off", "low", "off_words"),
]
V9_INGREDIENT_COLUMNS = (
    "id", "recipe_id", "position", "ingredient_key", "display_name",
    "display_name_it", "quantity", "unit", "optional", "kcal", "protein_g",
    "carbs_g", "fat_g", "fiber_g", "nutrition_source",
    "nutrition_confidence", "nutrition_basis",
)
V9_RECIPE_ALL_COLUMNS = (
    "id", "name", "name_it", "source", "source_url", "servings",
    "total_time_min", "active_time_min", "difficulty", "cuisine",
    "meal_slot", "equipment_json", "steps_json", "notes", "kcal",
    "protein_g", "carbs_g", "fat_g", "fiber_g", "created_at",
    "last_cooked_at", "cook_count", "archived_at", "legacy_cook_count",
    "legacy_last_cooked_at",
)
# The declared shape of the schema-10 columns, as PRAGMA table_xinfo gives
# it (name, type, notnull, dflt_value), in table order at the end of each
# table. Literal, so a change to the one shared DDL constant cannot pass
# unnoticed on both the fresh and the migrated side.
NEW_INGREDIENT_SHAPE = [
    ("nutrition_key", "TEXT", 0, None),
    ("nutrition_grams", "REAL", 0, None),
    ("grams_estimated", "INTEGER", 1, "0"),
    ("nutrition_picked", "INTEGER", 1, "0"),
]
NEW_RECIPE_SHAPE = [
    ("nutrition_ai_pending_at", "TEXT", 0, None),
    ("nutrition_ai_done_at", "TEXT", 0, None),
    ("nutrition_ai_attempted_at", "TEXT", 0, None),
    ("nutrition_ai_attempts", "INTEGER", 1, "0"),
    ("nutrition_ai_error", "TEXT", 0, None),
]
NEW_INGREDIENT_DEFAULTS = {
    "nutrition_key": None,
    "nutrition_grams": None,
    "grams_estimated": 0,
    "nutrition_picked": 0,
}


def _remove_database_files() -> None:
    db.close_thread_conn()
    database = Path(config.DB_PATH)
    for path in database.parent.glob(database.name + "*"):
        path.unlink()
    backup_dir = Path(os.environ["DB_BACKUP_DIR"])
    if backup_dir.exists():
        for path in backup_dir.iterdir():
            path.unlink()


def reset_database() -> None:
    """A fresh database built by db.init()."""
    _remove_database_files()
    db.init()


def schema_nine_sql() -> str:
    schema = db.SCHEMA
    for table, frozen in (
        ("recipes", V9_RECIPES),
        ("recipe_ingredients", V9_RECIPE_INGREDIENTS),
    ):
        schema, count = re.subn(
            r"CREATE TABLE IF NOT EXISTS " + table + r" \(.*?\n\);",
            lambda _match: frozen,
            schema,
            flags=re.S,
        )
        if count != 1:
            raise AssertionError(f"{table} DDL not found once in db.SCHEMA")
    return schema


def write_schema_nine_database() -> None:
    """A schema-9 data.db holding RECIPES and INGREDIENTS."""
    _remove_database_files()
    legacy = sqlite3.connect(config.DB_PATH)
    try:
        legacy.execute("PRAGMA foreign_keys = ON")
        legacy.executescript(schema_nine_sql())
        legacy.executemany(
            f"INSERT INTO recipes ({', '.join(RECIPE_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in RECIPE_COLUMNS)})",
            RECIPES,
        )
        legacy.executemany(
            f"INSERT INTO recipe_ingredients "
            f"({', '.join(V9_INGREDIENT_COLUMNS)}) "
            f"VALUES ({', '.join('?' for _ in V9_INGREDIENT_COLUMNS)})",
            INGREDIENTS,
        )
        legacy.execute("PRAGMA user_version = 9")
        legacy.commit()
    finally:
        legacy.close()


def xinfo(connection, table: str) -> list[tuple]:
    """PRAGMA table_xinfo rows: (cid, name, type, notnull, dflt_value, pk,
    hidden)."""
    return [
        tuple(row) for row in connection.execute(
            f"PRAGMA table_xinfo({table})"
        )
    ]


def typed_rows(connection, table: str, columns) -> list[tuple]:
    """Every row as (value, storage class) pairs, ordered by id."""
    select = ", ".join(f"{name}, typeof({name})" for name in columns)
    return [
        tuple(row) for row in connection.execute(
            f"SELECT {select} FROM {table} ORDER BY id"
        )
    ]


def schema_shape(connection) -> dict:
    """The schema as comparable data: each object's SQL with whitespace
    removed (an ALTER TABLE ADD COLUMN reflows the stored text), plus each
    table's columns, foreign keys and indexes."""
    objects = sorted(
        (
            row[0], row[1], row[2],
            None if row[3] is None else re.sub(r"\s+", "", row[3]),
        )
        for row in connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master"
        )
    )
    tables = [
        row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "ORDER BY name"
        )
    ]
    shape = {"objects": objects}
    for table in tables:
        shape[f"{table}.columns"] = [
            tuple(row) for row in connection.execute(
                f"PRAGMA table_xinfo({table})"
            )
        ]
        shape[f"{table}.foreign_keys"] = [
            tuple(row) for row in connection.execute(
                f"PRAGMA foreign_key_list({table})"
            )
        ]
        indexes = []
        for index in connection.execute(f"PRAGMA index_list({table})"):
            indexes.append((
                tuple(index)[1:],
                [
                    tuple(row) for row in connection.execute(
                        f"PRAGMA index_xinfo({index[1]})"
                    )
                ],
            ))
        shape[f"{table}.indexes"] = sorted(indexes)
    return shape


class SchemaTenMigrationTests(unittest.TestCase):
    def setUp(self):
        write_schema_nine_database()
        legacy = sqlite3.connect(config.DB_PATH)
        try:
            self.ingredients_before = typed_rows(
                legacy, "recipe_ingredients", V9_INGREDIENT_COLUMNS
            )
            self.recipes_before = typed_rows(
                legacy, "recipes", V9_RECIPE_ALL_COLUMNS
            )
            self.ingredient_columns_before = xinfo(
                legacy, "recipe_ingredients"
            )
            self.recipe_columns_before = xinfo(legacy, "recipes")
            self.ingredient_fks_before = [
                tuple(row) for row in legacy.execute(
                    "PRAGMA foreign_key_list(recipe_ingredients)"
                )
            ]
        finally:
            legacy.close()
        self.assertEqual(len(self.ingredients_before), len(INGREDIENTS))
        self.started = datetime.now(timezone.utc)
        db.init()
        self.finished = datetime.now(timezone.utc)

    def tearDown(self):
        reset_database()

    def test_migration_9_to_10_keeps_every_row(self):
        connection = db._conn()
        self.assertGreaterEqual(db.SCHEMA_VERSION, 10)
        self.assertEqual(
            connection.execute("PRAGMA user_version").fetchone()[0],
            db.SCHEMA_VERSION,
        )
        self.assertIsNotNone(
            connection.execute(
                "SELECT applied_at FROM migration_history WHERE version = 10"
            ).fetchone()
        )

        # Every ingredient row and value, with its storage class, unchanged.
        self.assertEqual(
            typed_rows(connection, "recipe_ingredients", V9_INGREDIENT_COLUMNS),
            self.ingredients_before,
        )
        self.assertEqual(
            typed_rows(connection, "recipes", V9_RECIPE_ALL_COLUMNS),
            self.recipes_before,
        )
        # The new columns sit at their defaults on every migrated line.
        for row in connection.execute(
            "SELECT id, nutrition_key, nutrition_grams, grams_estimated, "
            "nutrition_picked FROM recipe_ingredients ORDER BY id"
        ):
            with self.subTest(ingredient=row["id"]):
                self.assertEqual(
                    {key: row[key] for key in NEW_INGREDIENT_DEFAULTS},
                    NEW_INGREDIENT_DEFAULTS,
                )

        # The rebuild re-declares the whole table: every schema-9 column
        # keeps its position, name, type, NOT NULL, default and key, and the
        # new columns follow them.
        self.assertEqual(
            len(self.ingredient_columns_before), len(V9_INGREDIENT_COLUMNS)
        )
        after = xinfo(connection, "recipe_ingredients")
        self.assertEqual(
            after[:len(V9_INGREDIENT_COLUMNS)], self.ingredient_columns_before
        )
        self.assertEqual(len(after), len(V9_INGREDIENT_COLUMNS) + 4)
        recipes_after = xinfo(connection, "recipes")
        self.assertEqual(
            recipes_after[:len(V9_RECIPE_ALL_COLUMNS)],
            self.recipe_columns_before,
        )
        self.assertEqual(
            [
                tuple(row) for row in connection.execute(
                    "PRAGMA foreign_key_list(recipe_ingredients)"
                )
            ],
            self.ingredient_fks_before,
        )

        # The rebuild kept the foreign key, its cascade and the index, and
        # left no copy of the old table behind.
        self.assertEqual(
            [
                (row["table"], row["from"], row["to"], row["on_delete"])
                for row in connection.execute(
                    "PRAGMA foreign_key_list(recipe_ingredients)"
                )
            ],
            [("recipes", "recipe_id", "id", "CASCADE")],
        )
        self.assertEqual(
            connection.execute("PRAGMA foreign_key_check").fetchall(), []
        )
        self.assertEqual(
            [
                row["name"] for row in connection.execute(
                    "PRAGMA index_info(idx_recipe_ingredients_recipe)"
                )
            ],
            ["recipe_id", "position"],
        )
        self.assertEqual(
            connection.execute(
                "SELECT tbl_name FROM sqlite_master "
                "WHERE name = 'idx_recipe_ingredients_recipe'"
            ).fetchone()[0],
            "recipe_ingredients",
        )
        self.assertEqual(
            [
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master "
                    "WHERE name LIKE 'recipe_ingredients%'"
                )
            ],
            ["recipe_ingredients"],
        )
        connection.execute("DELETE FROM recipes WHERE id = 2")
        self.assertEqual(
            connection.execute(
                "SELECT COUNT(*) FROM recipe_ingredients WHERE recipe_id = 2"
            ).fetchone()[0],
            0,
        )

    def test_ai_source_is_accepted(self):
        def check(connection, label):
            insert = (
                "INSERT INTO recipe_ingredients (recipe_id, position, "
                "ingredient_key, display_name, nutrition_source, "
                "nutrition_confidence, grams_estimated, nutrition_picked) "
                "VALUES (?, 9, 'name:lentils', 'Lentils', ?, 'low', ?, ?)"
            )
            with self.subTest(database=label):
                connection.execute(insert, (recipe_id, "ai", 1, 1))
                for source, estimated, picked in (
                    ("xyz", 0, 0),
                    ("ai", 2, 0),
                    ("ai", 0, 2),
                ):
                    with self.assertRaisesRegex(
                        sqlite3.IntegrityError, "CHECK constraint failed"
                    ):
                        connection.execute(
                            insert, (recipe_id, source, estimated, picked)
                        )
                self.assertEqual(
                    connection.execute(
                        "SELECT COUNT(*) FROM recipe_ingredients "
                        "WHERE nutrition_source = 'ai'"
                    ).fetchone()[0],
                    1,
                )

        recipe_id = 1
        check(db._conn(), "migrated")
        reset_database()
        recipe_id = db._conn().execute(
            "INSERT INTO recipes (name, source, created_at) "
            "VALUES ('Lentil soup', 'manual', '2026-12-01T10:00:00+00:00')"
        ).lastrowid
        check(db._conn(), "fresh")

    def test_existing_recipes_become_pending(self):
        rows = {
            row["id"]: row for row in db._conn().execute(
                "SELECT id, archived_at, nutrition_ai_pending_at, "
                "nutrition_ai_done_at, nutrition_ai_attempted_at, "
                "nutrition_ai_attempts, nutrition_ai_error FROM recipes"
            )
        }
        self.assertEqual(set(rows), {1, 2, 3, 4})
        for rid in (1, 2, 4):
            with self.subTest(recipe=rid):
                stamp = rows[rid]["nutrition_ai_pending_at"]
                self.assertIsInstance(stamp, str)
                moment = datetime.fromisoformat(stamp)
                self.assertEqual(moment.utcoffset(), timedelta(0))
                self.assertLessEqual(self.started, moment)
                self.assertLessEqual(moment, self.finished)
                self.assertIsNone(rows[rid]["nutrition_ai_done_at"])
        self.assertEqual(rows[3]["archived_at"], ARCHIVED_AT)
        self.assertIsNone(rows[3]["nutrition_ai_pending_at"])
        # The back-off and error columns stay at their defaults everywhere.
        for rid, row in rows.items():
            with self.subTest(recipe=rid, part="back-off"):
                self.assertEqual(
                    (
                        row["nutrition_ai_attempted_at"],
                        row["nutrition_ai_attempts"],
                        row["nutrition_ai_error"],
                    ),
                    (None, 0, None),
                )
        self.assertIsNone(rows[3]["nutrition_ai_done_at"])

    def test_pre_migration_backup_written(self):
        backups = list(
            Path(os.environ["DB_BACKUP_DIR"]).glob(
                f"data.db.pre-v9-to-v{db.SCHEMA_VERSION}.*"
            )
        )
        self.assertGreaterEqual(db.SCHEMA_VERSION, 10)
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)
        copy = sqlite3.connect(f"file:{backups[0]}?mode=ro", uri=True)
        try:
            # A schema-9 copy taken before the rebuild, rows included.
            self.assertEqual(
                copy.execute("PRAGMA user_version").fetchone()[0], 9
            )
            stored = copy.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE name = 'recipe_ingredients'"
            ).fetchone()[0]
            self.assertIn(
                "('usda','off','user','manual','unknown')", stored
            )
            self.assertNotIn("nutrition_picked", stored)
            self.assertEqual(
                typed_rows(copy, "recipe_ingredients", V9_INGREDIENT_COLUMNS),
                self.ingredients_before,
            )
        finally:
            copy.close()

    def test_fresh_and_migrated_schemas_match(self):
        def stored_sql(connection):
            return {
                name: sql for name, sql in connection.execute(
                    "SELECT name, sql FROM sqlite_master WHERE name IN "
                    "('recipe_ingredients', 'idx_recipe_ingredients_recipe')"
                )
            }

        migrated = schema_shape(db._conn())
        migrated_sql = stored_sql(db._conn())
        reset_database()
        fresh = schema_shape(db._conn())
        fresh_sql = stored_sql(db._conn())
        self.assertEqual(sorted(migrated), sorted(fresh))
        for key in fresh:
            with self.subTest(part=key):
                self.assertEqual(migrated[key], fresh[key])
        # The rebuilt table and its index store exactly the fresh text, not
        # a reflow (compared raw, whitespace included).
        self.assertEqual(len(fresh_sql), 2)
        self.assertEqual(migrated_sql, fresh_sql)
        self.assertIn("'ai'", fresh_sql["recipe_ingredients"])

    def test_new_columns_have_their_declared_shape(self):
        def check(connection, label):
            for table, expected in (
                ("recipe_ingredients", NEW_INGREDIENT_SHAPE),
                ("recipes", NEW_RECIPE_SHAPE),
            ):
                with self.subTest(database=label, table=table):
                    tail = xinfo(connection, table)[-len(expected):]
                    self.assertEqual(
                        [(row[1], row[2], row[3], row[4]) for row in tail],
                        expected,
                    )
            # The rebuild re-creates the line index: plain (not unique),
            # created by CREATE INDEX, not partial.
            with self.subTest(database=label, index="recipe_ingredients"):
                self.assertEqual(
                    [
                        (row["name"], row["unique"], row["origin"],
                         row["partial"])
                        for row in connection.execute(
                            "PRAGMA index_list(recipe_ingredients)"
                        )
                        if row["name"] == "idx_recipe_ingredients_recipe"
                    ],
                    [("idx_recipe_ingredients_recipe", 0, "c", 0)],
                )
            line = (
                "INSERT INTO recipe_ingredients (recipe_id, position, "
                "ingredient_key, display_name, {column}) "
                "VALUES (?, 8, 'name:rice', 'Rice', ?)"
            )
            recipe = (
                "INSERT INTO recipes (name, source, created_at, {column}) "
                "VALUES ('Rice bowl', 'manual', "
                "'2026-12-01T10:00:00+00:00', ?)"
            )
            for sql, args, column, value, message in (
                (line, (recipe_id,), "grams_estimated", None, "NOT NULL"),
                (line, (recipe_id,), "nutrition_picked", None, "NOT NULL"),
                (recipe, (), "nutrition_ai_attempts", None, "NOT NULL"),
                (recipe, (), "nutrition_ai_attempts", -1, "CHECK"),
            ):
                with self.subTest(database=label, column=column, value=value):
                    with self.assertRaisesRegex(
                        sqlite3.IntegrityError, f"{message} constraint failed"
                    ):
                        connection.execute(
                            sql.format(column=column), (*args, value)
                        )
            connection.execute(
                recipe.format(column="nutrition_ai_attempts"), (3,)
            )

        recipe_id = 1
        check(db._conn(), "migrated")
        reset_database()
        recipe_id = db._conn().execute(
            "INSERT INTO recipes (name, source, created_at) "
            "VALUES ('Lentil soup', 'manual', '2026-12-01T10:00:00+00:00')"
        ).lastrowid
        check(db._conn(), "fresh")

    def test_writers_still_work_after_migration(self):
        from recipes import dao as recipes_dao

        line = {
            "display_name": "Chickpeas", "quantity": 120, "unit": "g",
            "kcal": 140.0, "nutrition_source": "usda",
            "nutrition_confidence": "high", "nutrition_basis": "usda_exact",
        }
        rid = recipes_dao.create(
            name="Chickpea bowl", name_it=None, source="manual",
            source_url=None, servings=1, total_time_min=None,
            active_time_min=None, difficulty=None, cuisine=None,
            meal_slot=None, equipment=[], steps=[], notes=None,
            ingredients=[line],
        )
        recipes_dao.update(1, fields={"notes": "Edited."}, ingredients=[line])
        for recipe_id in (rid, 1):
            with self.subTest(recipe=recipe_id):
                rows = db._conn().execute(
                    "SELECT nutrition_key, nutrition_grams, grams_estimated, "
                    "nutrition_picked, nutrition_source FROM "
                    "recipe_ingredients WHERE recipe_id = ?",
                    (recipe_id,),
                ).fetchall()
                self.assertEqual(
                    [tuple(row) for row in rows],
                    [(None, None, 0, 0, "usda")],
                )


if __name__ == "__main__":
    unittest.main()
