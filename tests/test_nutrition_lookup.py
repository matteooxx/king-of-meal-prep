"""Nutrition name lookup: match results and query plans.

The recipe preview and save paths resolve every ingredient line through
nutrition.resolve._lookup_name. On a dataset of about 800k rows a lookup
that cannot use an index scans the whole table (about 0.5 s a query, about
10 queries an ingredient), which made Save look dead. These tests pin:

- the match results (case variants, exact, prefix, all-words, substring,
  USDA over OFF, ties, no match), which were written against 4.1.0's
  resolve.py and must not change;
- that the exact, prefix and USDA queries are index searches, not scans;
- that a dataset built before the (source, name) index still works.

All data is invented.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # every test module fences the test database first

import os
import re
import sqlite3
import tempfile
import unittest
from unittest import mock

import config
from nutrition import bootstrap
from nutrition import resolve as nutrition_resolve


# The layout of a dataset built by 4.1.0 (and earlier): only the name index.
LEGACY_SCHEMA = """
CREATE TABLE ingredients (
  key TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  category TEXT,
  kcal_100g REAL,
  protein_100g REAL,
  carbs_100g REAL,
  fat_100g REAL,
  fiber_100g REAL,
  source TEXT NOT NULL CHECK (source IN ('usda', 'off'))
);
CREATE INDEX idx_ingredients_name ON ingredients(name COLLATE NOCASE);
CREATE TABLE barcodes (
  ean TEXT PRIMARY KEY,
  ingredient_key TEXT NOT NULL REFERENCES ingredients(key)
);
"""

# Inserted in this order, so rowid follows the list. OFF rows sit before
# their USDA twins on purpose, and ties are inserted against name order.
ROWS = (
    ("off:hummus", "Hummus", "off"),
    ("usda:hummus", "Hummus", "usda"),
    ("usda:tofu-upper", "TOFU", "usda"),
    ("usda:tofu-title", "Tofu", "usda"),
    ("usda:rice", "Rice, white, long-grain, raw", "usda"),
    ("usda:bean-pinto", "Bean, pinto", "usda"),
    ("usda:bean-black", "Bean, black", "usda"),
    ("usda:chicken-skin",
     "Chicken, broilers or fryers, thigh, skin only, raw", "usda"),
    ("usda:chicken-cooked",
     "Chicken, broilers or fryers, thigh, meat only, cooked", "usda"),
    ("usda:chicken-raw",
     "Chicken, broilers or fryers, thigh, meat only, raw", "usda"),
    ("usda:soup-b", "Soup, lentil, b", "usda"),
    ("usda:soup-a", "Soup, lentil, a", "usda"),
    ("off:peanut", "Crunchy peanut butter", "off"),
    ("off:bar", "Example bar", "off"),
    ("usda:juice", "100% juice, orange", "usda"),
    ("usda:juice-decoy", "100x juice, decoy", "usda"),
    ("usda:a_b", "Snack a_b mix", "usda"),
    ("usda:axb", "Snack axb", "usda"),
    ("usda:creme", "Crème fraîche", "usda"),
    ("usda:creme-upper", "CRÈME brûlée", "usda"),
    ("usda:oxtail", "Beef, oxtail, raw", "usda"),
    ("off:box", "Box", "off"),
    ("off:qz", "Qz crisps", "off"),
    ("usda:whole", "Whole", "usda"),
    ("off:oat-off", "Oat drink barista", "off"),
    ("usda:oat-usda", "Oats, rolled, dry", "usda"),
)

# (typed name, expected ingredient_key, expected basis); key None = no match.
CASES = (
    ("Hummus", "usda:hummus", "exact_name"),          # USDA over an earlier OFF twin
    ("hummus", "usda:hummus", "exact_name"),
    ("HUMMUS", "usda:hummus", "exact_name"),
    ("tofu", "usda:tofu-upper", "exact_name"),         # case variants: first row wins
    ("ToFu", "usda:tofu-upper", "exact_name"),
    ("example bar", "off:bar", "exact_name"),          # OFF exact when USDA has none
    ("EXAMPLE BAR", "off:bar", "exact_name"),
    ("rice", "usda:rice", "name_prefix"),
    ("RICE", "usda:rice", "name_prefix"),
    ("bean", "usda:bean-pinto", "name_prefix"),        # equal length: first row wins
    ("100% juice", "usda:juice", "name_prefix"),       # % is literal, not a wildcard
    ("snack a_b", "usda:a_b", "name_prefix"),          # _ is literal, not a wildcard
    ("crème", "usda:creme", "name_prefix"),
    ("CRÈME", "usda:creme", "name_prefix"),            # Python lowers È; SQLite would not
    ("crème brûlée", None, None),                      # SQLite folds ASCII only
    ("chicken thigh", "usda:chicken-raw", "all_words"),  # raw, not skin, not cooked
    ("thigh chicken", "usda:chicken-raw", "all_words"),
    ("lentil soup", "usda:soup-b", "all_words"),       # full tie: first row wins
    ("peanut crunchy", "off:peanut", "all_words"),     # OFF when USDA has none
    ("oat", "usda:oat-usda", "name_prefix"),
    ("drink oat", "off:oat-off", "all_words"),
    ("ox", "usda:oxtail", "name_substring"),           # no token > 2 chars: substring
    ("qz", "off:qz", "name_substring"),
    ("whole", "usda:whole", "exact_name"),             # normalized to "": second lookup
    ("zzz unknown thing", None, None),
)

FILLER_OFF = 4000
FILLER_USDA = 400


def build_dataset(path: Path, schema: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(schema)
        connection.executemany(
            "INSERT INTO ingredients "
            "(key, name, category, kcal_100g, protein_100g, carbs_100g, "
            " fat_100g, fiber_100g, source) "
            "VALUES (?, ?, NULL, 100, 5, 10, 2, 1, ?)",
            ROWS,
        )
        # Enough rows that a scan and an index search are different plans.
        # The filler names share no token with any case above.
        connection.executemany(
            "INSERT INTO ingredients "
            "(key, name, category, kcal_100g, protein_100g, carbs_100g, "
            " fat_100g, fiber_100g, source) "
            "VALUES (?, ?, NULL, 1, 1, 1, 1, 1, ?)",
            [(f"off:filler-{i}", f"Filler item {i:05d}", "off")
             for i in range(FILLER_OFF)]
            + [(f"usda:filler-{i}", f"Filler item {i:05d}", "usda")
               for i in range(FILLER_USDA)],
        )
        connection.execute(
            "INSERT INTO barcodes (ean, ingredient_key) VALUES (?, ?)",
            ("4000000000001", "off:bar"),
        )
        connection.commit()
    finally:
        connection.close()


# (query, expected [(ingredient_key, basis), ...]) for search(), limit 6.
SEARCH_CASES = (
    ("bean", [("usda:bean-pinto", "name_prefix"), ("usda:bean-black", "name_prefix")]),
    ("tofu", [("usda:tofu-upper", "name_prefix"), ("usda:tofu-title", "name_prefix")]),
    ("hum", [("usda:hummus", "name_prefix"), ("off:hummus", "name_prefix")]),
    ("OAT", [("usda:oat-usda", "name_prefix"), ("off:oat-off", "name_prefix")]),
    ("ox", [("usda:oxtail", "name_substring"), ("off:box", "name_substring")]),
    ("Filler", [(f"usda:filler-{i}", "name_prefix") for i in range(6)]),
    ("zzz", []),
)


def dataset_rows(path: Path) -> list[tuple]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT rowid, * FROM ingredients ORDER BY rowid"
        ).fetchall() + connection.execute(
            "SELECT rowid, * FROM barcodes ORDER BY rowid"
        ).fetchall()
    finally:
        connection.close()


def index_names(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        return {row[0] for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' "
            "AND name LIKE 'idx_%'")}
    finally:
        connection.close()


class _DatasetCase(unittest.TestCase):
    schema = bootstrap.SCHEMA

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "nutrition.db"
        build_dataset(self.path, self.schema)
        nutrition_resolve.close_thread_conn()
        patcher = mock.patch.object(config, "NUTRITION_DB", str(self.path))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        nutrition_resolve.close_thread_conn()
        self._tmp.cleanup()

    def resolve(self, name: str) -> dict:
        return nutrition_resolve.resolve_fields(
            display_name=name, quantity=100, unit="g",
        )

    def assert_cases(self):
        for name, key, basis in CASES:
            with self.subTest(name=name):
                out = self.resolve(name)
                if key is None:
                    self.assertFalse(out["resolved"])
                    self.assertEqual(out["nutrition_basis"], "no_dataset_match")
                    self.assertEqual(out["nutrition_status"], "no_match")
                    continue
                self.assertEqual(out["ingredient_key"], key)
                self.assertEqual(out["nutrition_basis"], basis)
                self.assertEqual(out["nutrition_source"], key.split(":")[0])
                self.assertTrue(out["resolved"])


class LookupResultsTests(_DatasetCase):
    """Written first and run against 4.1.0's resolve.py: the results here
    are the behaviour the index work must keep."""

    def test_match_results(self):
        self.assert_cases()

    def test_search_results(self):
        for query, expected in SEARCH_CASES:
            with self.subTest(query=query):
                found = nutrition_resolve.search(query, limit=6)
                self.assertEqual(
                    [(item["ingredient_key"], item["nutrition_basis"])
                     for item in found],
                    expected,
                )

    def test_barcode_and_key_lookups(self):
        self.assertEqual(
            nutrition_resolve.resolve_by_ean("4000000000001")["ingredient_key"],
            "off:bar",
        )
        self.assertIsNone(nutrition_resolve.resolve_by_ean("4000000000002"))
        self.assertEqual(
            nutrition_resolve.by_key("usda:rice")["display_name"],
            "Rice, white, long-grain, raw",
        )


class LegacyDatasetTests(_DatasetCase):
    """A dataset built before the (source, name) index: same results, the
    queries just fall back to scans where the index is missing."""

    schema = LEGACY_SCHEMA

    def test_dataset_without_the_new_index_gives_the_same_results(self):
        self.assertEqual(index_names(self.path), {"idx_ingredients_name"})
        self.assert_cases()

    def test_add_indexes_swaps_in_an_indexed_copy_with_the_same_rows(self):
        connection = sqlite3.connect(self.path)
        try:  # as bootstrap leaves a dataset: WAL mode, checkpointed
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            connection.close()
        os.chmod(self.path, 0o600)
        rows = dataset_rows(self.path)
        before = os.stat(self.path)
        self.assertEqual(self.resolve("hummus")["ingredient_key"], "usda:hummus")

        self.assertTrue(bootstrap.add_indexes(self.path))

        after = os.stat(self.path)
        self.assertNotEqual(after.st_ino, before.st_ino)  # swapped, not written in place
        self.assertEqual(after.st_mode & 0o777, 0o600)
        self.assertEqual(index_names(self.path),
                         {"idx_ingredients_name", "idx_ingredients_source_name"})
        self.assertEqual(dataset_rows(self.path), rows)
        self.assertEqual(sorted(os.listdir(self.path.parent)), ["nutrition.db"])
        # The open app connection notices the new file and reopens on it.
        self.assert_cases()
        plan = " | ".join(row[3] for row in nutrition_resolve._conn().execute(
            "EXPLAIN QUERY PLAN SELECT * FROM ingredients "
            "WHERE name LIKE '%a%' AND source = 'usda'"))
        self.assertIn("idx_ingredients_source_name", plan)

        # Idempotent: a second run leaves the file alone.
        self.assertFalse(bootstrap.add_indexes(self.path))
        again = os.stat(self.path)
        self.assertEqual((again.st_ino, again.st_mtime_ns, again.st_size),
                         (after.st_ino, after.st_mtime_ns, after.st_size))

    def test_add_indexes_from_the_command_line(self):
        with mock.patch.object(bootstrap, "DB_PATH", self.path), \
                mock.patch.object(sys, "argv", ["bootstrap", "--add-indexes"]), \
                mock.patch.object(bootstrap, "load_usda") as load_usda, \
                mock.patch.object(bootstrap, "load_off") as load_off:
            bootstrap.main()
        load_usda.assert_not_called()
        load_off.assert_not_called()
        self.assertIn("idx_ingredients_source_name", index_names(self.path))

    def test_add_indexes_refuses_a_user_who_does_not_own_the_file(self):
        # The copy would belong to the running user: the app (the file's
        # owner) would then get "unable to open database file".
        owner = os.stat(self.path).st_uid
        before = os.stat(self.path)
        rows = dataset_rows(self.path)
        with mock.patch.object(bootstrap.os, "geteuid", return_value=owner + 1), \
                mock.patch.object(bootstrap.os, "chown") as chown:
            with self.assertRaisesRegex(PermissionError, "owner of nutrition.db"):
                bootstrap.add_indexes(self.path)
            with mock.patch.object(bootstrap, "DB_PATH", self.path), \
                    mock.patch.object(sys, "argv", ["bootstrap", "--add-indexes"]):
                self.assertEqual(bootstrap.main(), 1)
        chown.assert_not_called()
        after = os.stat(self.path)
        self.assertEqual((after.st_ino, after.st_mtime_ns, after.st_size),
                         (before.st_ino, before.st_mtime_ns, before.st_size))
        self.assertEqual(index_names(self.path), {"idx_ingredients_name"})
        self.assertEqual(dataset_rows(self.path), rows)
        self.assertEqual(sorted(os.listdir(self.path.parent)), ["nutrition.db"])

    def test_add_indexes_as_root_hands_the_copy_back_to_the_owner(self):
        os.chmod(self.path, 0o640)
        # The suite may run as root, which would make the owner equal to the
        # running uid: report the file as owned by another user and group.
        fields = list(os.stat(self.path)[:10])
        fields[4], fields[5] = 1234, 5678  # st_uid, st_gid
        owned_by_another = os.stat_result(fields)
        target = self.path
        real_stat = Path.stat

        def fake_stat(path, *args, **kwargs):
            if Path(path) == target:
                return owned_by_another
            return real_stat(path, *args, **kwargs)

        events: list[tuple] = []
        real_replace = os.replace

        def replace(src, dst):
            events.append(("replace", Path(src).name, Path(dst).name))
            return real_replace(src, dst)

        with mock.patch.object(Path, "stat", autospec=True, side_effect=fake_stat), \
                mock.patch.object(bootstrap.os, "geteuid", return_value=0), \
                mock.patch.object(bootstrap.os, "chown",
                                  side_effect=lambda *a: events.append(
                                      ("chown", Path(a[0]).name, a[1], a[2]))), \
                mock.patch.object(bootstrap.os, "replace", side_effect=replace):
            self.assertTrue(bootstrap.add_indexes(self.path))
        self.assertEqual(events, [
            ("chown", "nutrition.db.indexing", 1234, 5678),
            ("replace", "nutrition.db.indexing", "nutrition.db"),
        ])
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o640)

    def test_add_indexes_as_the_owner_needs_no_chown(self):
        # The suite may run as root: report the file as owned by a plain
        # user and run as that user.
        real = os.stat(self.path)
        fields = list(real[:10])
        fields[4] = 1234  # st_uid
        as_user = os.stat_result(fields)
        target = self.path
        real_stat = Path.stat

        def fake_stat(path, *args, **kwargs):
            return as_user if Path(path) == target else real_stat(path, *args, **kwargs)

        with mock.patch.object(Path, "stat", autospec=True, side_effect=fake_stat), \
                mock.patch.object(bootstrap.os, "geteuid", return_value=1234), \
                mock.patch.object(bootstrap.os, "chown") as chown:
            self.assertTrue(bootstrap.add_indexes(self.path))
        chown.assert_not_called()
        self.assertIn("idx_ingredients_source_name", index_names(self.path))


class LookupPlanTests(_DatasetCase):
    """Every query a hit on the exact, prefix or USDA branch runs is an index
    search, never a scan of the whole ingredients table."""

    def traced(self, name: str) -> list[str]:
        statements: list[str] = []
        nutrition_resolve._conn().set_trace_callback(statements.append)
        try:
            self.resolve(name)
        finally:
            nutrition_resolve._conn().set_trace_callback(None)
        return [s for s in statements if s.lstrip().upper().startswith("SELECT")]

    def plan(self, statement: str) -> str:
        rows = nutrition_resolve._conn().execute(
            "EXPLAIN QUERY PLAN " + statement
        ).fetchall()
        return " | ".join(row[3] for row in rows)

    def assert_indexed(self, statement: str) -> str:
        plan = self.plan(statement)
        self.assertNotIn("SCAN ingredients", plan, statement)
        self.assertIn("USING INDEX", plan, statement)
        return plan

    def test_the_schema_has_the_source_name_index(self):
        connection = sqlite3.connect(self.path)
        try:
            sql = connection.execute(
                "SELECT sql FROM sqlite_master WHERE type = 'index' "
                "AND name = 'idx_ingredients_source_name'"
            ).fetchone()
        finally:
            connection.close()
        self.assertIsNotNone(sql)
        self.assertIn("(source, name COLLATE NOCASE)", sql[0])

    def test_exact_lookup_searches_the_name_index(self):
        statements = self.traced("Hummus")
        self.assertEqual(len(statements), 1, statements)
        plan = self.assert_indexed(statements[0])
        self.assertIn("name=?", plan)
        self.assertNotIn("TEMP B-TREE", plan)  # ORDER BY rowid is the index order

    def test_off_exact_lookup_searches_the_name_index(self):
        statements = self.traced("example bar")
        self.assertEqual(len(statements), 2, statements)
        for statement in statements:
            self.assertIn("name=?", self.assert_indexed(statement))

    def test_prefix_lookup_searches_a_name_range(self):
        for name in ("rice", "100% juice", "snack a_b", "crème"):
            with self.subTest(name=name):
                statements = self.traced(name)
                self.assertEqual(len(statements), 3, statements)
                for statement in statements[:2]:
                    self.assertIn("name=?", self.assert_indexed(statement))
                prefix = self.assert_indexed(statements[2])
                self.assertIn("name>? AND name<?", prefix)

    def test_usda_all_words_lookup_reads_only_usda_rows(self):
        statements = self.traced("chicken thigh")
        self.assertEqual(len(statements), 4, statements)
        for statement in statements:
            self.assert_indexed(statement)
        self.assertRegex(statements[3], r"source = 'usda'")
        self.assertIn("(source=?)", self.plan(statements[3]))

    def test_a_miss_runs_each_query_once(self):
        # exact USDA, exact OFF, prefix, all-words USDA, all-words OFF; the
        # substring query cannot match after all-words missed, and the name
        # lowercased is the normalized name, so no second pass.
        statements = self.traced("zzz unknown thing")
        self.assertEqual(len(statements), 5, statements)
        for statement in statements:
            self.assert_indexed(statement)

    def test_search_prefix_searches_a_name_range(self):
        statements: list[str] = []
        nutrition_resolve._conn().set_trace_callback(statements.append)
        try:
            nutrition_resolve.search("bean")
        finally:
            nutrition_resolve._conn().set_trace_callback(None)
        self.assertIn("name>? AND name<?", self.assert_indexed(statements[0]))

    def test_barcode_and_key_lookups_search_primary_keys(self):
        statements: list[str] = []
        nutrition_resolve._conn().set_trace_callback(statements.append)
        try:
            nutrition_resolve.resolve_by_ean("4000000000001")
            nutrition_resolve.by_key("usda:rice")
        finally:
            nutrition_resolve._conn().set_trace_callback(None)
        self.assertEqual(len(statements), 2, statements)
        for statement in statements:
            plan = self.plan(statement)
            self.assertNotRegex(plan, r"\bSCAN\b", statement)
            self.assertIn("(key=?)", plan)


def source(path: str) -> str:
    return (Path(__file__).resolve().parents[1] / path).read_text(encoding="utf-8")


class RecipeSaveFeedbackTests(unittest.TestCase):
    """Save first checks the ingredients, which took a minute on 4.1.0 with
    no sign of life, so the owner pressed it again and again."""

    def function_body(self, text: str, head: str) -> str:
        found = re.search(re.escape(head) + r"\n(.*?)\n  \}\n", text, re.S)
        self.assertIsNotNone(found, head)
        return found.group(1)

    def test_save_says_what_it_does_and_ignores_a_second_press(self):
        recipes = source("static/js/recipes.js")
        save = self.function_body(
            recipes, "\n  let saving = false;\n  async function save() {")
        self.assertNotRegex(save, r"\.disabled\b")
        for needle in ("    if (saving) return;\n", "saving = true;",
                       'btn.setAttribute("aria-disabled", "true");',
                       "await saveSteps();", "saving = false;",
                       'btn.removeAttribute("aria-disabled");'):
            with self.subTest(needle=needle):
                self.assertIn(needle, save)
        self.assertLess(save.index("if (saving) return;"), save.index("saving = true;"))
        # The flag and the attribute are reset however the steps end.
        self.assertRegex(save, r'\} finally \{\s*saving = false;\s*'
                               r'btn\.removeAttribute\("aria-disabled"\);\s*\}$')
        self.assertEqual(save.count("saving = false;"), 1)
        self.assertLess(save.index("saving = true;"), save.index("await saveSteps();"))
        steps = self.function_body(recipes, "\n  async function saveSteps() {")
        self.assertNotRegex(steps, r"\.disabled\b")
        order = [
            steps.index('$("formResult").textContent = "Checking ingredients…";'),
            steps.index("const preview = await reviewIngredients();"),
            steps.index('$("formResult").textContent = "Saving…";'),
            steps.index('king.fetchJSON("/api/recipes", {'),
        ]
        self.assertEqual(order, sorted(order))
        self.assertIn('$("formSaveBtn").addEventListener("click", save);', recipes)
        self.assertIn('<div class="result" id="formResult" role="status"></div>',
                      source("templates/recipes.html"))

    def test_check_nutrition_keeps_focus_while_it_runs(self):
        recipes = source("static/js/recipes.js")
        review = self.function_body(
            recipes,
            "\n  let reviewing = false;\n"
            "  async function reviewIngredients(input = null, quiet = false) {")
        self.assertNotRegex(review, r"\.disabled\b")
        for needle in ("reviewing = true;",
                       'button.setAttribute("aria-disabled", "true");',
                       "reviewing = false;",
                       'button.removeAttribute("aria-disabled");'):
            with self.subTest(needle=needle):
                self.assertIn(needle, review)
        self.assertRegex(review, r'\} finally \{\s*reviewing = false;\s*'
                                 r'button\.removeAttribute\("aria-disabled"\);\s*\}$')
        self.assertEqual(review.count("reviewing = false;"), 1)
        self.assertIn('$("ingredientReviewBtn").addEventListener("click", () => {\n'
                      "      if (reviewing) return;\n", recipes)


if __name__ == "__main__":
    unittest.main()
