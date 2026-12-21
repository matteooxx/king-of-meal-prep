"""R3.2: ai/personal.py, the household context blocks of personal tasks
(final plan §3.3 "How household data reaches a personal task", Decision 3;
Release 3 step 2), the need names in ai.registry and the router's
pull-only wiring.

- Per block: the named columns only, the caps (rows and characters; long
  values cut), a stable order, empty tables, parameter checks, read-only.
- Registry: an unknown need, needs on a generic task, a parameterised need
  without its input and a declared context are refused; NEEDS and
  ai.personal.BLOCKS name the same blocks.
- Router: blocks are built only for a personal task, only after the
  attempt's address check kept a confirmed private provider local and
  boundary.verify_local() made the attempt's LocalEndpoint, and only its
  declared needs; never with only hosted, unconfirmed private, violated
  or drifting providers, nor when verify_local refuses the attempt's
  verdict (spies on the block functions, on verify_local and on every SQL
  statement that reads a household table).
- R3.2b: verify_local itself (each refusal, the token type); discarded
  receipts; the redaction of long numbers in receipts; weight_kg in
  targets; line breaks and bidi controls escaped in a line; the exact
  character cap of _render; the columns receipt_text and preferences
  SELECT.
- R3.3 (reviews #52, #55): a LocalEndpoint cannot be copied or pickled;
  the redaction's wider separators (dots before 3-4 digit groups, runs of
  spaces, tabs, no-break spaces, '/', '_', '-', en dash) with amounts
  kept; LRM, RLM and ALM escaped in a line.

The fence (only ai/router.py imports ai.personal) is in
test_z_ai_boundary.py. Fakes only; no network. Generic example data only
(docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import copy
import dataclasses
import json
import pickle
import random
import re
import sys
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory

import clock  # noqa: E402
import db  # noqa: E402
from _fake_dns import FakeDns, nxdomain  # noqa: E402
from ai import boundary as B  # noqa: E402
from ai import personal as P  # noqa: E402  (tests are outside the fence)
from ai import registry  # noqa: E402
from ai import router as R  # noqa: E402
from ai import store  # noqa: E402
from ai.registry import (GENERIC, HOUSEHOLD, NEEDS, PERSONAL, TYPED,  # noqa: E402
                         UNLIMITED, InputError, Prompt, Registry,
                         RegistrationError, Spec, Task)
from test_z_ai_router import (ANSWER_SCHEMA, FakeClock, FakeCompat,  # noqa: E402
                              FakeSend, add_provider, answer, compat, gem,
                              gemini_key, reset_database, rows)

TODAY = date(2026, 12, 21)
SENTINEL = "SENTINEL-household"
HOUSEHOLD_TABLES = re.compile(
    r"\b(pantry_items|user_profile|preferences|meal_plan|ad_hoc_meals|"
    r"receipt_imports|receipt_items|recipes)\b")
PRIVATE_URL = "http://10.0.0.1:8080/v1"
NAMED_URL = "http://llm-gw.internal:8080/v1"
NAMED_HOST = "llm-gw.internal"
HOSTED_URL = "https://llm-other.example/v1"


# ------------------------------------------------------------------ seeding


def sql(statement: str, params=()) -> int:
    return int(db._conn().execute(statement, params).lastrowid or 0)


def pantry(name: str, *, qty=1.0, unit="g", expires=None, exhausted=None, **extra) -> int:
    cols = {"ingredient_key": "k-" + name.lower()[:20], "display_name": name,
            "quantity": qty, "unit": unit, "expires_on": expires, "source": "manual",
            "added_at": "2026-12-01T10:00:00+00:00", "exhausted_at": exhausted, **extra}
    return sql(f"INSERT INTO pantry_items ({', '.join(cols)}) "
               f"VALUES ({', '.join('?' * len(cols))})", tuple(cols.values()))


def recipe(name: str, **extra) -> int:
    cols = {"name": name, "source": "manual", "created_at": "2026-12-01T10:00:00+00:00",
            **extra}
    return sql(f"INSERT INTO recipes ({', '.join(cols)}) "
               f"VALUES ({', '.join('?' * len(cols))})", tuple(cols.values()))


def plan(day: str, slot: str, recipe_id: int | None, *, status="planned",
         servings=1.0, training=0, notes=None) -> None:
    sql("INSERT INTO meal_plan (date, slot, recipe_id, servings, status, "
        "is_training_day, notes) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (day, slot, recipe_id, servings, status, training, notes))


def ad_hoc(day: str, slot: str, *, text=None, recipe_id=None, servings=1.0,
           kcal=None, logged="2026-12-20T12:00:00+00:00") -> int:
    return sql("INSERT INTO ad_hoc_meals (date, slot, free_text, recipe_id, servings, "
               "est_kcal, logged_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
               (day, slot, text, recipe_id, servings, kcal, logged))


def receipt(raw: str, *, merchant="Corner Shop", purchased="2026-12-20",
            image=b"\xff\xd8SENTINEL-image", status="review") -> int:
    return sql("INSERT INTO receipt_imports (merchant, purchased_on, raw_text, "
               "image_jpeg, image_sha256, created_at, status) "
               "VALUES (?, ?, ?, ?, ?, ?, ?)",
               (merchant, purchased, raw, image, "SENTINEL-sha",
                "2026-12-20T12:00:00+00:00", status))


_SELECT = re.compile(r"SELECT\s+(.*?)\s+FROM\s+(\w+)", re.S)


def selected_columns(statement: str) -> list[str]:
    """The column list of a one-table SELECT statement."""
    m = _SELECT.search(statement)
    return [c.strip() for c in m.group(1).split(",")]


def objs(text: str) -> list[dict]:
    return [json.loads(line) for line in text.split("\n")] if text else []


class Statements:
    """Every SQL statement the calling thread's connection runs."""

    def __init__(self, case: unittest.TestCase) -> None:
        self.all: list[str] = []
        conn = db._conn()
        conn.set_trace_callback(self.all.append)
        case.addCleanup(conn.set_trace_callback, None)

    def household(self) -> list[str]:
        return [s for s in self.all if HOUSEHOLD_TABLES.search(s)]


class BlockCase(unittest.TestCase):

    def setUp(self):
        reset_database()
        self.addCleanup(db.close_thread_conn)


# ------------------------------------------------------------------- blocks


class PantrySnapshotTests(BlockCase):

    def test_named_columns_only_and_active_rows(self):
        pantry("Oat flakes", qty=500.0, unit="g", expires="2026-12-30",
               ean="SENTINEL-ean", nutrition_basis="SENTINEL-basis", kcal_100g=389.0,
               canonical_unit="SENTINEL-unit", ingredient_key="SENTINEL-key")
        pantry("Old lentils", exhausted="2026-12-10T10:00:00+00:00")
        out = P.pantry_snapshot()
        self.assertEqual(objs(out), [{"name": "Oat flakes", "quantity": 500, "unit": "g",
                                      "expires_on": "2026-12-30"}])
        self.assertNotIn("SENTINEL", out)

    def test_stable_order_whatever_the_insertion_order(self):
        names = [("Quince jam", None), ("apples", "2026-12-25"), ("Beans", "2026-12-25"),
                 ("Carrots", "2026-12-22"), ("Apples", "2026-12-25")]
        for name, exp in names:
            pantry(name, expires=exp)
        first = P.pantry_snapshot()
        reset_database()
        for name, exp in reversed(names):
            pantry(name, expires=exp)
        self.assertEqual(P.pantry_snapshot(), first)
        # soonest first, no date last, then the name without case
        self.assertEqual([o["name"].lower() for o in objs(first)],
                         ["carrots", "apples", "apples", "beans", "quince jam"])

    def test_caps(self):
        for i in range(150):
            pantry(f"Item {i:03d} " + "x" * 300, expires=f"2026-12-{(i % 28) + 1:02d}")
        out = P.pantry_snapshot()
        max_rows, max_chars = P.CAPS["pantry_snapshot"]
        lines = out.split("\n")
        self.assertLessEqual(len(out), max_chars)
        self.assertLessEqual(len(lines), max_rows + 1)
        self.assertEqual(lines[-1], P.TRUNCATED)
        for o in objs(out)[:-1]:
            self.assertEqual(len(o["name"]), P.FIELD_MAX_CHARS)

    def test_the_row_cap_bites_on_its_own(self):
        for i in range(5):
            pantry(f"Item {i}", expires=f"2026-12-0{i + 1}")
        with mock.patch.object(P, "CAPS", {**P.CAPS, "pantry_snapshot": (3, 4000)}):
            out = P.pantry_snapshot()
        self.assertEqual([o.get("name") for o in objs(out)],
                         ["Item 0", "Item 1", "Item 2", None])
        self.assertEqual(out.split("\n")[-1], P.TRUNCATED)

    def test_the_character_cap_bites_on_its_own(self):
        for i in range(5):
            pantry(f"Item {i}", expires=f"2026-12-0{i + 1}")
        with mock.patch.object(P, "CAPS", {**P.CAPS, "pantry_snapshot": (100, 200)}):
            out = P.pantry_snapshot()
        self.assertLessEqual(len(out), 200)
        self.assertEqual(out.split("\n")[-1], P.TRUNCATED)
        self.assertEqual(objs(out)[0]["name"], "Item 0")

    def test_empty(self):
        self.assertEqual(P.pantry_snapshot(), "")

    def test_values_are_escaped_and_non_finite_numbers_dropped(self):
        pantry('Jam "x"\n{"name":"forged"}', qty=float("inf"))
        out = P.pantry_snapshot()
        self.assertNotIn("\n", out)
        [o] = objs(out)
        self.assertEqual(o["name"], 'Jam "x"\n{"name":"forged"}')
        self.assertIsNone(o["quantity"])


class ExpiringSoonTests(BlockCase):

    def test_window_columns_and_order(self):
        pantry("Milk", expires="2026-12-28", ean="SENTINEL-ean")      # today + 7
        pantry("Cream", expires="2026-12-29")                         # today + 8
        pantry("Yogurt", expires="2026-12-19")                        # expired
        pantry("Rice")                                                # no date
        pantry("Butter", expires="2026-12-21", exhausted="2026-12-20T10:00:00")
        out = P.expiring_soon(today=TODAY)
        self.assertEqual(objs(out), [
            {"name": "Yogurt", "quantity": 1, "unit": "g", "expires_on": "2026-12-19"},
            {"name": "Milk", "quantity": 1, "unit": "g", "expires_on": "2026-12-28"}])
        self.assertNotIn("SENTINEL", out)

    def test_caps_and_empty(self):
        self.assertEqual(P.expiring_soon(today=TODAY), "")
        for i in range(60):
            pantry(f"Item {i:02d}", expires="2026-12-22")
        out = P.expiring_soon(today=TODAY)
        max_rows, max_chars = P.CAPS["expiring_soon"]
        self.assertLessEqual(len(out), max_chars)
        self.assertLessEqual(len(out.split("\n")), max_rows + 1)
        self.assertEqual(out.split("\n")[-1], P.TRUNCATED)

    def test_today_is_the_household_day(self):
        instant = datetime(2026, 12, 21, 23, 30, tzinfo=timezone.utc)
        for zone in ("Asia/Tokyo", "America/New_York", "Not/AZone", ""):
            with self.subTest(zone=zone):
                db.kv_set("timezone", zone)
                with mock.patch.object(P, "_utcnow", return_value=instant), \
                        mock.patch.object(clock, "_utcnow", return_value=instant):
                    self.assertEqual(P._today(), clock.today())


class TargetsTests(BlockCase):

    def test_named_columns_only(self):
        sql("UPDATE user_profile SET weight_kg = 81.5, height_cm = 182, age_years = 41, "
            "sex = 'm', activity_level = 'very_active', goal = 'cut', "
            "rest_kcal_target = 2100, rest_protein_g = 160, rest_carbs_g = 200, "
            "rest_fat_g = 70 WHERE id = 1")
        out = P.targets()
        # weight_kg in (owner decision 2026-12-21); height, age, sex and
        # activity level out.
        self.assertEqual(objs(out), [{
            "goal": "cut", "weight_kg": 81.5, "kcal": 2100, "protein_g": 160,
            "carbs_g": 200, "fat_g": 70, "training_kcal_delta": 300,
            "training_protein_delta": 30}])
        for absent in ("182", "41", '"m"', "very_active", "height", "age", "sex",
                       "activity"):
            self.assertNotIn(absent, out)
        self.assertLessEqual(len(out), P.CAPS["targets"][1])

    def test_no_profile_row(self):
        sql("DELETE FROM user_profile")
        self.assertEqual(P.targets(), "")


class PreferencesTests(BlockCase):

    def set(self, **lists):
        db.update_preferences(**lists)

    def test_lines_in_a_fixed_order_allergies_first(self):
        soup = recipe("Lentil soup")  # the app stores favourites as recipe ids
        self.set(supermarkets=["Corner Shop"], favorites=[soup],
                 equipment=["Oven"], dislikes=["Olives"], allergies=["Peanuts", "Sesame"])
        self.assertEqual(objs(P.preferences()), [
            {"allergy": "Peanuts"}, {"allergy": "Sesame"}, {"dislike": "Olives"},
            {"equipment": "Oven"}, {"favorite": "Lentil soup"}, {"shop": "Corner Shop"}])

    def test_bad_stored_values_are_skipped_without_error(self):
        sql("UPDATE preferences SET allergies_json = '{not json', "
            "dislikes_json = '{\"a\": 1}', equipment_json = '[1, null, \"  \", \"Wok\"]' "
            "WHERE id = 1")
        self.assertEqual(objs(P.preferences()), [{"equipment": "Wok"}])

    def test_favourites_are_the_names_of_live_recipes_in_the_stored_order(self):
        # R3.3 (owner decision 2026-12-21): favourites are recipe ids; the
        # block writes the names of those that exist and are not archived.
        soup, old, dal = recipe("Lentil soup"), recipe("Old stew"), recipe("Red dal")
        sql("UPDATE recipes SET archived_at = '2026-12-01T10:00:00+00:00' WHERE id = ?",
            (old,))
        sql("UPDATE preferences SET favorites_json = ? WHERE id = 1",
            (json.dumps([dal, 999, soup, str(soup), True, 1.5, old, None]),))
        self.assertEqual(objs(P.preferences()),
                         [{"favorite": "Red dal"}, {"favorite": "Lentil soup"}])
        for stored in ("{not json", '{"a": 1}', '"x"', "[]", "null"):
            with self.subTest(stored=stored):
                sql("UPDATE preferences SET favorites_json = ? WHERE id = 1", (stored,))
                self.assertEqual(P.preferences(), "")

    def test_caps_keep_allergies(self):
        dishes = [recipe(f"Dish {i} " + "y" * 200) for i in range(300)]
        self.set(allergies=[f"Allergen {i}" for i in range(20)], favorites=dishes)
        out = P.preferences()
        max_rows, max_chars = P.CAPS["preferences"]
        self.assertLessEqual(len(out), max_chars)
        self.assertLessEqual(len(out.split("\n")), max_rows + 1)
        self.assertEqual(out.split("\n")[-1], P.TRUNCATED)
        self.assertEqual(objs(out)[:20], [{"allergy": f"Allergen {i}"} for i in range(20)])

    def test_empty(self):
        self.assertEqual(P.preferences(), "")
        sql("DELETE FROM preferences")
        self.assertEqual(P.preferences(), "")

    def test_the_select_reads_only_the_five_lists(self):
        spy = Statements(self)
        P.preferences()
        [statement] = spy.household()
        # The five lists of preferences, and of recipes only the name of a
        # favourite (by id, not archived): one statement, named columns.
        self.assertEqual(set(re.findall(r"\bp\.(\w+)", statement)),
                         {"allergies_json", "dislikes_json", "equipment_json",
                          "favorites_json", "supermarkets_json", "id"})
        self.assertEqual(set(re.findall(r"\br\.(\w+)", statement)),
                         {"name", "id", "archived_at"})
        self.assertEqual(set(re.findall(r"\b(?:FROM|JOIN)\s+(\w+)", statement)),
                         {"preferences", "recipes", "json_each"})
        self.assertNotRegex(statement, r"\*")


class RecentMealsTests(BlockCase):

    def test_window_columns_and_order(self):
        soup = recipe("Lentil soup", notes="SENTINEL-notes")
        bowl = recipe("Rice bowl")
        plan("2026-12-21", "dinner", soup, status="cooked", servings=2.0,
             notes="SENTINEL-plan-notes")
        plan("2026-12-21", "breakfast", bowl, status="cooked")
        plan("2026-12-20", "lunch", bowl, status="planned")          # not eaten
        plan("2026-12-14", "lunch", bowl, status="cooked")           # before the window
        ad_hoc("2026-12-21", "snack", text="Apple", kcal=95.0)
        ad_hoc("2026-12-21", "dinner", recipe_id=bowl)
        ad_hoc("2026-12-22", "lunch", text="Tomorrow")                # after today
        out = P.recent_meals(7, today=TODAY)
        self.assertEqual(objs(out), [
            {"date": "2026-12-21", "slot": "breakfast", "meal": "Rice bowl", "servings": 1},
            {"date": "2026-12-21", "slot": "dinner", "meal": "Lentil soup", "servings": 2},
            {"date": "2026-12-21", "slot": "dinner", "meal": "Rice bowl", "servings": 1},
            {"date": "2026-12-21", "slot": "snack", "meal": "Apple", "servings": 1}])
        self.assertNotIn("SENTINEL", out)
        self.assertNotIn("95", out)
        self.assertEqual(objs(P.recent_meals(1, today=date(2026, 12, 14))),
                         [{"date": "2026-12-14", "slot": "lunch", "meal": "Rice bowl",
                           "servings": 1}])

    def test_days_are_bounded(self):
        for bad in (0, -1, P.RECENT_DAYS_MAX + 1, True, "7", 7.0, None):
            with self.subTest(days=bad):
                with self.assertRaises(ValueError) as cm:
                    P.recent_meals(bad, today=TODAY)
                self.assertEqual(str(cm.exception),
                                 f"days must be an int 1..{P.RECENT_DAYS_MAX}")
        self.assertEqual(P.recent_meals(P.RECENT_DAYS_MAX, today=TODAY), "")

    def test_caps(self):
        for i in range(100):
            ad_hoc("2026-12-20", "snack", text=f"Snack {i:03d} " + "z" * 200)
        out = P.recent_meals(7, today=TODAY)
        max_rows, max_chars = P.CAPS["recent_meals"]
        self.assertLessEqual(len(out), max_chars)
        self.assertLessEqual(len(out.split("\n")), max_rows + 1)
        self.assertEqual(out.split("\n")[-1], P.TRUNCATED)
        self.assertTrue(objs(out)[0]["meal"].startswith("Snack 000 "))  # by id


class PlanWeekTests(BlockCase):

    def test_range_columns_and_order(self):
        soup = recipe("Lentil soup", notes="SENTINEL-notes")
        plan("2026-12-27", "lunch", soup, servings=1.5, training=1, notes="SENTINEL-n")
        plan("2026-12-21", "dinner", soup, status="cooked")
        plan("2026-12-21", "breakfast", None)
        plan("2026-12-28", "lunch", soup)                             # start + 7
        plan("2026-12-20", "lunch", soup)                             # before start
        out = P.plan_week("2026-12-21")
        self.assertEqual(objs(out), [
            {"date": "2026-12-21", "slot": "breakfast", "meal": None, "servings": 1,
             "status": "planned", "training": 0},
            {"date": "2026-12-21", "slot": "dinner", "meal": "Lentil soup", "servings": 1,
             "status": "cooked", "training": 0},
            {"date": "2026-12-27", "slot": "lunch", "meal": "Lentil soup", "servings": 1.5,
             "status": "planned", "training": 1}])
        self.assertNotIn("SENTINEL", out)

    def test_start_is_an_iso_date(self):
        for bad in ("2026-02-30", "20261221", "2026-12-21T00:00", " 2026-12-21",
                    "2026-12-21\n", 20261221, None, date(2026, 12, 21)):
            with self.subTest(start=bad):
                with self.assertRaises(ValueError) as cm:
                    P.plan_week(bad)
                self.assertEqual(str(cm.exception), "start must be an ISO date (YYYY-MM-DD)")
                self.assertIsNone(cm.exception.__context__)

    def test_caps_and_empty(self):
        self.assertEqual(P.plan_week("2026-12-21"), "")
        soup = recipe("Soup " + "w" * 300)
        for d in range(21, 28):
            for slot in ("breakfast", "lunch", "dinner", "snack"):
                plan(f"2026-12-{d}", slot, soup)
        out = P.plan_week("2026-12-21")
        max_rows, max_chars = P.CAPS["plan_week"]
        self.assertLessEqual(len(out), max_chars)
        self.assertLessEqual(len(out.split("\n")), max_rows + 1)
        self.assertEqual(out.split("\n")[-1], P.TRUNCATED)


class ReceiptTextTests(BlockCase):

    def test_named_columns_only_never_the_image(self):
        rid = receipt("CORNER SHOP\n\nOAT FLAKES 1.99\nLENTILS 2.49\n")
        out = P.receipt_text(rid)
        self.assertEqual(objs(out), [
            {"merchant": "Corner Shop", "purchased_on": "2026-12-20"},
            {"line": "CORNER SHOP"}, {"line": "OAT FLAKES 1.99"}, {"line": "LENTILS 2.49"}])
        self.assertNotIn("SENTINEL", out)

    def test_a_missing_receipt_is_empty(self):
        self.assertEqual(P.receipt_text(999), "")

    def test_a_discarded_receipt_is_empty_like_a_missing_one(self):
        # Owner decision 2026-12-21.
        for status in ("review", "committed"):
            with self.subTest(status):
                self.assertNotEqual(P.receipt_text(receipt("OAT FLAKES 1.99",
                                                           status=status)), "")
        rid = receipt("OAT FLAKES 1.99", status="discarded")
        self.assertEqual(P.receipt_text(rid), "")
        self.assertEqual(P.receipt_text(rid), P.receipt_text(999))

    def test_the_select_reads_only_its_columns_never_the_image(self):
        rid = receipt("A")
        spy = Statements(self)
        P.receipt_text(rid)
        [statement] = spy.household()
        self.assertEqual(selected_columns(statement),
                         ["merchant", "purchased_on", "raw_text"])
        self.assertNotIn("image", statement)

    def test_long_numbers_are_redacted_in_lines_and_merchant_before_the_cut(self):
        long_line = "z" * 115 + " 4111111111111111"  # fake fixture  gitleaks:allow
        rid = receipt("CARD 4111 1111 1111 1111\n"  # fake fixture  gitleaks:allow
                      "LOYALTY 1234-5678-9012\n"
                      "OAT FLAKES 2 x 1.99 3.98\n"
                      "EAN 4006381333931 2.49\n" + long_line,
                      merchant="Corner Shop 12345678")
        out = P.receipt_text(rid)
        self.assertEqual(objs(out), [
            {"merchant": "Corner Shop [number]", "purchased_on": "2026-12-20"},
            {"line": "CARD [number]"}, {"line": "LOYALTY [number]"},
            {"line": "OAT FLAKES 2 x 1.99 3.98"}, {"line": "EAN [number] 2.49"},
            {"line": ("z" * 115 + " [number]")[:P.FIELD_MAX_CHARS]}])
        for leaked in ("4111", "5678", "4006381333931", "12345678"):
            self.assertNotIn(leaked, out)


class RedactNumbersTests(unittest.TestCase):

    def test_the_rule_and_its_edge_cases(self):
        cases = {
            # 8 digits or more, joined by single spaces or hyphens: redacted
            "4111 1111 1111 1111": "[number]",  # fake fixture  gitleaks:allow
            "4111-1111-1111-1111": "[number]",  # fake fixture  gitleaks:allow
            "4111111111111111": "[number]",  # fake fixture  gitleaks:allow
            "1234 5678": "[number]",
            "CARD NO 12345678": "CARD NO [number]",
            "CARD,12345678.": "CARD,[number].",
            "x12345678y": "x[number]y",
            "TEL 01 234 5678": "TEL [number]",
            "1 2 3 4 5 6 7 8": "[number]",
            "\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18": "[number]",
            # accepted: dates as 8 digits or with hyphens, barcodes
            "20261221": "[number]",
            "2026-12-21": "[number]",
            "21-12-2026": "[number]",
            "4006381333931": "[number]",
            # kept: prices, quantities, short codes, other dates, times
            "1234567": "1234567",
            "1234 567": "1234 567",
            "OAT FLAKES 1.99": "OAT FLAKES 1.99",
            "2 x 3.98 = 7.96": "2 x 3.98 = 7.96",
            "12,50 EUR": "12,50 EUR",
            "1.99 2.49 3.98": "1.99 2.49 3.98",
            "21/12/26": "21/12/26",
            "21.12.2026": "21.12.2026",
            # a price next to a long number keeps its digits
            "12345678 1.99": "[number] 1.99",
            "1.99 12345678": "1.99 [number]",
            "2,49 12345678": "2,49 [number]",
            # R3.3 (review #55): more separators join a run
            "4111.1111.1111.1111": "[number]",  # fake fixture  gitleaks:allow
            "4111  1111 1111 1111": "[number]",  # fake fixture  gitleaks:allow
            "4111  1111  1111  1111": "[number]",  # fake fixture  gitleaks:allow
            "4111\t1111\t1111\t1111": "[number]",  # fake fixture  gitleaks:allow
            "4111 \t1111\u00a0 1111\u00a01111": "[number]",  # fake fixture  gitleaks:allow
            "4111/1111/1111/1111": "[number]",  # fake fixture  gitleaks:allow
            "4111_1111_1111_1111": "[number]",  # fake fixture  gitleaks:allow
            "4111\u20131111\u20131111\u20131111": "[number]",  # fake fixture  gitleaks:allow
            "CARD 4111.1111.1111.1111 OK": "CARD [number] OK",  # fake fixture  gitleaks:allow
            "1234  5678": "[number]",
            "1234.5678": "[number]",
            "12.345.678": "[number]",
            # a dot joins only a group of 3 or 4 digits after it
            "1234.56789": "1234.56789",
            "1.2345678": "1.2345678",
            "1.12345678": "1.[number]",
            # amounts under 8 digits survive; a decimal part ends a number
            "1,234.56": "1,234.56",
            "1.234,56": "1.234,56",
            "1,234,567.89": "1,234,567.89",
            "1 234 567,89": "1 234 567,89",
            "1234567.99": "1234567.99",
            "880645  44,689.13": "880645  44,689.13",
            "9999999  1 234,56": "9999999  1 234,56",
            "2 x 3.98": "2 x 3.98",
            # owner decision (review #56): an amount of 8 digits or more is
            # redacted like any long run
            "12345678.99": "[number].99",
            "1 12345678.99": "[number].99",
            "12 345 678,90": "[number],90",
            "12\u00a0345\u00a0678,90": "[number],90",
            "12.345.678,90": "[number],90",
            "12,345,678.90": "[number].90",
            "12 345 678 901,23": "[number],23",
            "12.345.678.901,23": "[number],23",
            "Tessera 123 456 789 012        125,00": "Tessera [number]        125,00",
            "TV 55 799 356,80": "TV [number],80",
            "1,234,567,890": "[number]",
            # re-review #56: after a single separator the head is the same
            # number; only a column gap (2+ spaces, a tab) splits it off
            "Carta 1234 567 890 123,00": "Carta [number] 123,00",
            "1234-567-890-123.50": "[number]-123.50",
            "1234/567/890/123,00": "[number]/123,00",
            "Tessera 1234 5678 9012 345 678,00": "Tessera [number] 678,00",
            "1234567 1,234.56": "[number] 1,234.56",
            "1234567 89.99": "[number] 89.99",
            "123456 1.99": "123456 1.99",
            "5785950 88 850,17": "[number] 850,17",
            # a decimal part has exactly 1 or 2 digits (review #56)
            "12345678,123": "[number],123",
            "1234 5678,123": "[number],123",
            "12345678.12345": "[number].12345",
            "1234567 12,345": "[number]",
            "TOTAL 1 234,56 EUR": "TOTAL 1 234,56 EUR",
            "3 1.99": "3 1.99",
            "123456  2  1.99": "123456  2  1.99",
            "1234567  2  1.99": "[number]  1.99",
            "1234567  12  3.99": "[number]  3.99",
            "4111 1111 1111 1111 12,50": "[number] 12,50",  # fake fixture  gitleaks:allow
            "4111 1111 1111 1111,00": "[number] 1111,00",  # fake fixture  gitleaks:allow
            "4111.1111.1111.1111,00": "[number].1111,00",  # fake fixture  gitleaks:allow
            # accepted (module docstring): dates with '/' and a time after them
            "21/12/2026": "[number]",
            "21/12/2026 12:30": "[number]:30",
            "21/12/26 12:30": "[number]:30",
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(P.redact_numbers(text), expected)

    def test_normal_prices_survive_a_fuzz(self):
        # Review #56: random receipt lines; every amount under 8 digits, in
        # the formats receipts use, comes out unchanged. Not generated: a
        # price grouped by spaces right after a number and ONE space, which
        # reads as one longer amount (module docstring: accepted).
        rng = random.Random(20261221)
        names = ["OAT FLAKES", "Latte intero", "PANE", "Bananas", "Uova x6", "TV 55"]

        def price() -> str:
            whole = rng.choice([rng.randint(0, 99), rng.randint(100, 999),
                                rng.randint(1000, 99999), rng.randint(100000, 9999999)])
            dec = rng.choice([",", "."])
            text = str(whole)
            if whole >= 1000 and rng.random() < 0.6:
                text = f"{whole:,}".replace(",", rng.choice(
                    [" ", "\u00a0", "." if dec == "," else ","]))
            return text + dec + f"{rng.randint(0, 99):02d}"[:rng.choice([1, 2, 2])]

        def gap(after_digit: bool, p: str) -> str:
            grouped = re.match(r"\d{1,3}[ \u00a0]\d{3}", p)
            return rng.choice(["  ", "\t", "    "] if after_digit and grouped
                              else [" ", "  ", "\t", "        "])

        lost = []
        for _ in range(5000):
            p, q = price(), price()
            n, code = rng.randint(1, 99), str(rng.randint(100000, 9999999))
            name = rng.choice(names)
            digit = name[-1].isdigit()  # "TV 55", "Uova x6" end with a number
            line = rng.choice([
                f"{name}{gap(digit, p)}{p}",
                f"{name} {n} x {p}{gap(False, q)}{q}",
                f"{name} {n}{gap(True, p)}{p}{gap(True, q)}{q}",
                f"{name} 0,{n:03d} kg x {p} EUR/kg{gap(False, q)}{q}",
                f"TOTALE EUR{gap(False, p)}{p}",
                f"{code}{gap(True, p)}{name}{gap(digit, p)}{p}",
                f"{code}{gap(True, p)}{p}",
                f"EUR {p}{gap(False, p)}{p} \u20ac",
            ])
            out = P.redact_numbers(line)
            lost += [(line, x, out) for x in (p, q) if x in line and x not in out]
        self.assertEqual(lost, [])

    def test_long_numbers_before_a_decimal_leave_at_most_4_digits(self):
        # Re-review #56: numbers of 12-19 digits in groups of 3 or 4, joined
        # by one space, '-' or '/', followed by a decimal part: at most the
        # last group (4 digits) stays in clear.
        rng = random.Random(56)
        worst = []
        for _ in range(3000):
            groups = []
            while sum(map(len, groups)) < 12 or (rng.random() < 0.3
                                                 and sum(map(len, groups)) < 16):
                groups.append("".join(rng.choice("0123456789")
                                      for _ in range(rng.choice([3, 4]))))
            number = rng.choice([" ", "-", "/"]).join(groups)
            decimal = rng.choice([",00", ".50", ",99", ".5"])
            out = P.redact_numbers(f"Carta {number}{decimal}")
            self.assertTrue(out.endswith(decimal), out)
            clear = len(re.findall(r"\d", out[:-len(decimal)]))
            if clear > 4:
                worst.append((number, out))
        self.assertEqual(worst, [])

    def test_the_id_is_an_int(self):
        for bad in (0, -1, True, "1", 1.0, None, 2 ** 63):
            with self.subTest(id=bad):
                with self.assertRaises(ValueError) as cm:
                    P.receipt_text(bad)
                self.assertEqual(str(cm.exception), "receipt id must be an int >= 1")

    def test_caps(self):
        rid = receipt("\n".join(f"LINE {i:03d} " + "q" * 200 for i in range(200)))
        out = P.receipt_text(rid)
        max_rows, max_chars = P.CAPS["receipt_text"]
        self.assertLessEqual(len(out), max_chars)
        self.assertLessEqual(len(out.split("\n")), max_rows + 1)
        self.assertEqual(out.split("\n")[-1], P.TRUNCATED)
        self.assertEqual(objs(out)[1]["line"], "LINE 000 " + "q" * (P.FIELD_MAX_CHARS - 9))


class RenderTests(BlockCase):
    """The character cap of _render at its exact boundary, and escaping."""

    MAX = 100

    def render(self, lines: list[dict]) -> str:
        with mock.patch.object(P, "CAPS", {**P.CAPS, "targets": (100, self.MAX)}):
            return P._render(lines, "targets")

    @staticmethod
    def obj(length: int) -> dict:
        """An object whose line is exactly `length` characters."""
        o = {"n": "a" * (length - 8)}
        assert len(P._line(o)) == length
        return o

    def test_a_cut_block_may_fill_max_chars_but_never_exceed_it(self):
        room = self.MAX - len(P.TRUNCATED) - 1  # kept lines, the newline, TRUNCATED
        big = self.obj(30)  # always pushes the whole text over MAX
        out = self.render([self.obj(room), big])
        self.assertEqual(len(out), self.MAX)
        self.assertEqual(out.split("\n"), [P._line(self.obj(room)), P.TRUNCATED])
        out = self.render([self.obj(40), self.obj(40), big])  # 40 + 1 + 40
        self.assertEqual(len(out), self.MAX)
        self.assertEqual(out.split("\n")[-1], P.TRUNCATED)
        # One character more does not fit: the line goes.
        self.assertEqual(self.render([self.obj(room + 1), big]), P.TRUNCATED)
        self.assertEqual(self.render([self.obj(40), self.obj(41), big]),
                         P._line(self.obj(40)) + "\n" + P.TRUNCATED)
        for first in range(room - 3, room + 4):
            for second in range(9, 14):
                with self.subTest(first=first, second=second):
                    out = self.render([self.obj(first), self.obj(second), self.obj(90)])
                    self.assertLessEqual(len(out), self.MAX)
                    self.assertEqual(out.split("\n")[-1], P.TRUNCATED)

    def test_an_uncut_block_may_be_exactly_max_chars(self):
        whole = [self.obj(50), self.obj(49)]  # 50 + 1 + 49
        self.assertEqual(self.render(whole), "\n".join(P._line(o) for o in whole))
        self.assertEqual(len(self.render(whole)), self.MAX)
        self.assertEqual(self.render([self.obj(self.MAX)]), P._line(self.obj(self.MAX)))
        self.assertEqual(self.render([self.obj(self.MAX + 1)]), P.TRUNCATED)

    def test_line_breaks_and_bidi_controls_are_escaped(self):
        unsafe = ("\u0085\u2028\u2029" + "".join(map(chr, range(0x202A, 0x202F)))
                  + "".join(map(chr, range(0x2066, 0x206A)))
                  + "\u200e\u200f\u061c")  # LRM, RLM, ALM (R3.3)
        self.assertEqual(len(unsafe), 15)
        value = "Jam é" + unsafe + "end"
        line = P._line({"name": value})
        for ch in unsafe:
            self.assertNotIn(ch, line)
        self.assertEqual(line, '{"name":"Jam é' + "".join(f"\\u{ord(c):04x}" for c in unsafe)
                         + 'end"}')
        self.assertEqual(line.splitlines(), [line])
        self.assertEqual(json.loads(line), {"name": value})
        # Through a block: one line per row whatever the value holds.
        pantry("Jam\u2028{\"name\":\"forged\"}\u202eevil")
        pantry("Oats")
        out = P.pantry_snapshot()
        self.assertEqual(len(out.splitlines()), 2)
        self.assertEqual([o["name"] for o in objs(out)],
                         ["Jam\u2028{\"name\":\"forged\"}\u202eevil", "Oats"])


class ReadOnlyTests(BlockCase):

    def test_every_block_runs_only_selects(self):
        recipe("Lentil soup")
        rid = receipt("A")
        spy = Statements(self)
        for name, fn in P.BLOCKS.items():
            args = {"recent_meals": (7,), "plan_week": ("2026-12-21",),
                    "receipt_text": (rid,)}.get(name, ())
            fn(*args)
        self.assertTrue(spy.household())
        for statement in spy.all:
            self.assertTrue(statement.lstrip().upper().startswith("SELECT"), statement)
            self.assertNotRegex(statement, r"SELECT\s+\*|\.\*")


# ------------------------------------------------------- names and params


class NeedNamesTests(unittest.TestCase):

    def test_one_list_of_blocks(self):
        self.assertEqual(set(P.BLOCKS), set(NEEDS))
        self.assertEqual(set(P.CAPS), set(NEEDS))
        self.assertEqual({n for n, p in NEEDS.items() if p},
                         {"recent_meals", "plan_week", "receipt_text"})

    def test_check_params(self):
        needs = ("targets", "recent_meals", "plan_week", "receipt_text")
        good = {"days": "14", "week_start": "2026-12-21", "receipt_id": "42"}
        self.assertEqual(P.check_params(needs, good), {
            "targets": (), "recent_meals": (14,), "plan_week": ("2026-12-21",),
            "receipt_text": (42,)})
        for field, bad in (("days", "0"), ("days", "15"), ("days", "7 "), ("days", "-1"),
                           ("days", "٣"), ("week_start", "2026-02-30"),
                           ("receipt_id", "0"), ("receipt_id", "1e3"),
                           ("receipt_id", str(2 ** 63)), ("days", None)):
            with self.subTest(field=field, value=bad):
                with self.assertRaises(InputError) as cm:
                    P.check_params(needs, {**good, field: bad})
                self.assertEqual((cm.exception.field, cm.exception.reason),
                                 (field, "invalid"))
                self.assertIsNone(cm.exception.__cause__)
                self.assertIsNone(cm.exception.__context__)


def personal_task(name="fake_personal", needs=("pantry_snapshot", "recent_meals"),
                  seen=None, **kw) -> Task:
    def build(inputs, context):
        if seen is not None:
            seen.append((dict(inputs), dict(context)))
        return Prompt("Answer in JSON.", "\n".join([inputs["text"], *context.values()]))
    fields = dict(
        name=name, privacy=PERSONAL, role="quality",
        inputs={"text": Spec("text", max=200, origin=HOUSEHOLD),
                "days": Spec("text", max=2, origin=TYPED)},
        needs=needs, output_schema=ANSWER_SCHEMA, build=build, max_output_tokens=256,
        attempt_timeout_s=30, total_timeout_s=90, daily_cap=UNLIMITED)
    fields.update(kw)
    return Task(**fields)


class RegistryNeedsTests(unittest.TestCase):

    def rejects(self, pattern: str, task: Task) -> None:
        with self.assertRaisesRegex(RegistrationError, pattern):
            Registry().register(task)

    def test_known_needs_register(self):
        task = Registry().register(personal_task(needs=tuple(n for n in NEEDS
                                                             if NEEDS[n] in (None, "days"))))
        self.assertEqual(task.privacy, PERSONAL)

    def test_an_unknown_need_is_refused(self):
        for need in ("pantry", "household_dump", "receipts"):
            with self.subTest(need=need):
                self.rejects("unknown need", personal_task(needs=(need,)))

    def test_needs_or_household_inputs_on_a_generic_task_are_refused(self):
        self.rejects("generic task may not declare needs", personal_task(
            privacy=GENERIC, needs=("pantry_snapshot",),
            inputs={"text": Spec("text", max=200, origin=TYPED),
                    "days": Spec("text", max=2, origin=TYPED)}))
        self.rejects("generic task may not take a household input",
                     personal_task(privacy=GENERIC, needs=()))

    def test_a_parameterised_need_needs_its_text_input(self):
        self.rejects("receipt_id", personal_task(needs=("receipt_text",)))
        self.rejects("days", personal_task(needs=("recent_meals",), inputs={
            "text": Spec("text", max=200, origin=HOUSEHOLD)}))
        self.rejects("days", personal_task(needs=("recent_meals",), inputs={
            "text": Spec("text", max=200, origin=HOUSEHOLD),
            "days": Spec("text_list", max=2, item_max=2, origin=TYPED)}))

    def test_a_declared_context_is_refused(self):
        self.rejects("never declared", personal_task(
            context={"pantry_snapshot": "", "recent_meals": ""}))

    def test_the_context_reaches_the_builder_apart_from_the_inputs(self):
        seen: list = []
        task = Registry().register(personal_task(seen=seen))
        inputs = {"text": "Plan dinner", "days": "7"}
        with self.assertRaisesRegex(TypeError, "needs its household context"):
            task.prompt(inputs)
        for bad in ({}, {"pantry_snapshot": "a"}, {"pantry_snapshot": "a", "recent_meals": 1},
                    {"pantry_snapshot": "a", "recent_meals": "b", "targets": "c"}, None):
            with self.subTest(context=bad), self.assertRaises(TypeError):
                task.with_context(bad)
        bound = task.with_context({"pantry_snapshot": SENTINEL, "recent_meals": "m"})
        self.assertNotIn(SENTINEL, repr(bound))
        self.assertIsNone(task.context)  # the registered task is unchanged
        self.assertEqual(bound.prompt(inputs).user, f"Plan dinner\n{SENTINEL}\nm")
        self.assertEqual(seen, [(inputs, {"pantry_snapshot": SENTINEL, "recent_meals": "m"})])
        generic = Registry().register(Task(
            name="g", privacy=GENERIC, role="fast",
            inputs={"q": Spec("text", max=5, origin=TYPED)}, output_schema=ANSWER_SCHEMA,
            build=lambda i: Prompt("s", i["q"]), max_output_tokens=8,
            attempt_timeout_s=30, total_timeout_s=90, daily_cap=1))
        with self.assertRaises(TypeError):
            generic.with_context({})


# ------------------------------------------------------------------ router


class Spies:
    """Wraps every block function (in the order called, with the router's
    address checks) and watches household SQL."""

    def __init__(self, case: unittest.TestCase) -> None:
        self.events: list[str] = []
        wrapped = {}
        for name, fn in P.BLOCKS.items():
            wrapped[name] = self._wrap(name, fn)
        for p in (mock.patch.object(P, "BLOCKS", wrapped),
                  mock.patch.object(R._boundary, "classify_url",
                                    self._wrap("verify", R._boundary.classify_url)),
                  mock.patch.object(R._boundary, "verify_local",
                                    self._wrap("verify_local",
                                               R._boundary.verify_local))):
            p.start()
            case.addCleanup(p.stop)
        self.sql = Statements(case)

    def _wrap(self, name, fn):
        def spy(*a, **k):
            self.events.append(name)
            return fn(*a, **k)
        return spy

    def blocks(self) -> list[str]:
        return [e for e in self.events if e not in ("verify", "verify_local")]


class RouterWiringTests(BlockCase):

    def setUp(self):
        super().setUp()
        pantry(SENTINEL + " oat flakes", expires="2026-12-30")
        sql("UPDATE user_profile SET rest_kcal_target = 2345 WHERE id = 1")
        self.dns = FakeDns({NAMED_HOST: ["172.18.0.5"]})
        self.compat = FakeCompat()
        self.seen: list = []

    def router(self, send, task=None) -> R.Router:
        reg = Registry()
        reg.register(task or personal_task(seen=self.seen))
        return R.Router(send=send, registry=reg, keys=gemini_key, clock=FakeClock(),
                        adapters={"gemini": R.GEMINI, "openai_compat": self.compat.adapter()},
                        resolver=self.dns)

    def send(self) -> FakeSend:
        return FakeSend(gemini=[gem(answer())], llm_other=[compat(answer())],
                        llm_gw=[compat(answer("named"))], **{"10": [compat(answer("local"))]})

    def run_unavailable(self, r, reason, inputs=None):
        with self.assertRaises(R.AIUnavailable) as cm:
            r.run("fake_personal", inputs or {"text": "Plan dinner", "days": "7"})
        self.assertEqual(cm.exception.reason, reason)

    def assertNothingHousehold(self, spies, send):
        self.assertEqual(spies.blocks(), [])
        self.assertEqual(spies.sql.household(), [])
        self.assertEqual(send.calls, [])
        self.assertEqual(self.seen, [])

    def test_a_confirmed_local_provider_gets_only_the_declared_blocks_after_its_check(self):
        pid = add_provider("Home", base_url=PRIVATE_URL, address_class="private",
                           confirmed=True, priority=1)
        add_provider("Hosted", base_url=HOSTED_URL, priority=0)
        spies, send = Spies(self), self.send()
        result = self.router(send).run("fake_personal", {"text": "Plan dinner", "days": "7"})
        self.assertEqual((result.data, result.locality), ({"answer": "local"}, "local"))
        self.assertEqual(spies.events,
                         ["verify", "verify_local", "pantry_snapshot", "recent_meals"])
        self.assertEqual(send.hosts(), ["10"])
        self.assertIs(type(send.calls[0]["endpoint"]), B.LocalEndpoint)
        self.assertIn(SENTINEL.encode(), send.calls[0]["request"].body)
        self.assertNotIn(b"2345", send.calls[0]["request"].body)  # targets not declared
        # Built for the size check and for the request: the same each time.
        self.assertEqual(len(self.seen), 2)
        self.assertEqual(self.seen[0], self.seen[1])
        inputs, context = self.seen[0]
        self.assertEqual(inputs, {"text": "Plan dinner", "days": "7"})
        self.assertEqual(set(context), {"pantry_snapshot", "recent_meals"})
        self.assertIn(SENTINEL, context["pantry_snapshot"])
        self.assertEqual([(x["privacy"], x["locality"], x["provider_id"]) for x in rows()],
                         [("personal", "local", pid)])

    def test_each_attempt_reads_its_own_blocks(self):
        add_provider("Home", base_url=PRIVATE_URL, address_class="private",
                     confirmed=True)
        spies = Spies(self)
        send = FakeSend(**{"10": [compat("not json"), compat(answer("local"))]})
        self.router(send).run("fake_personal", {"text": "Plan dinner", "days": "7"})
        self.assertEqual(spies.events,
                         ["verify", "verify_local", "pantry_snapshot", "recent_meals"] * 2)

    def test_no_confirmed_local_provider_reads_nothing(self):
        cases = {
            "gemini only": lambda: None,
            "hosted": lambda: add_provider("Hosted", base_url=HOSTED_URL),
            "unconfirmed private": lambda: add_provider(
                "Home", base_url=PRIVATE_URL, address_class="private"),
            "confirmed for another URL": lambda: sql(
                "UPDATE ai_providers SET local_confirmed_url = ? WHERE id = ?",
                ("http://10.0.0.1:9090/v1", add_provider(
                    "Home", base_url=PRIVATE_URL, address_class="private",
                    confirmed=True))),
            "confirmed in boundary violation": lambda: sql(
                "UPDATE ai_providers SET boundary_violation_at = '2026-12-20T10:00:00' "
                "WHERE id = ?", (add_provider("Home", base_url=PRIVATE_URL,
                                              address_class="private", confirmed=True),)),
            "confirmed but disabled": lambda: sql(
                "UPDATE ai_providers SET enabled = 0 WHERE id = ?",
                (add_provider("Home", base_url=PRIVATE_URL, address_class="private",
                              confirmed=True),)),
        }
        for label, arrange in cases.items():
            with self.subTest(label):
                self.setUp()
                try:
                    arrange()
                    spies, send = Spies(self), self.send()
                    r = self.router(send)
                    self.assertEqual(r.available("fake_personal"),
                                     R.Availability("off", "local_ai_required"))
                    self.run_unavailable(r, "local_ai_required")
                    self.assertNothingHousehold(spies, send)
                    self.assertEqual(spies.events, [])  # not even an address check
                finally:
                    self.doCleanups()

    def test_an_attempt_whose_address_check_fails_reads_nothing(self):
        for label, answer_ in (("drift to a global address", ["8.8.8.8"]),
                               ("drift to a refused address", ["192.0.2.7"]),
                               ("unresolvable", nxdomain())):
            with self.subTest(label):
                self.setUp()
                try:
                    pid = add_provider("Gateway", base_url=NAMED_URL,
                                       address_class="private", confirmed=True)
                    self.dns.table[NAMED_HOST] = answer_
                    spies, send = Spies(self), self.send()
                    self.run_unavailable(self.router(send), "local_ai_offline")
                    self.assertEqual(spies.events, ["verify"])
                    self.assertNothingHousehold(spies, send)
                    self.assertEqual(rows(), [])
                    drift = store.provider(pid).boundary_violation_at is not None
                    self.assertEqual(drift, label.startswith("drift"))
                finally:
                    self.doCleanups()

    def test_the_locality_guard_holds_on_its_own(self):
        # Were an unconfirmed verdict ever to reach an attempt, it reads
        # nothing (the candidate filter is the first line; this the second).
        add_provider("Home", base_url=PRIVATE_URL, address_class="private", confirmed=True)
        spies, send = Spies(self), self.send()
        with mock.patch.object(R, "_locality", return_value="private"):
            self.run_unavailable(self.router(send), "local_ai_offline")
        self.assertEqual(spies.events, ["verify"])
        self.assertNothingHousehold(spies, send)

    def test_the_candidate_filter_holds_on_its_own(self):
        add_provider("Hosted", base_url=HOSTED_URL)
        add_provider("Home", base_url=PRIVATE_URL, address_class="private")
        local = add_provider("Local", base_url="http://10.0.0.1:8081/v1",
                             address_class="private", confirmed=True)
        r = self.router(self.send())
        self.assertEqual([c.id for c in r._candidates(r._get_task("fake_personal"))],
                         [local])

    def test_a_task_without_needs_reads_no_block(self):
        add_provider("Home", base_url=PRIVATE_URL, address_class="private", confirmed=True)
        spies, send = Spies(self), self.send()
        task = personal_task(needs=(), build=lambda i: Prompt("Answer in JSON.", i["text"]))
        self.router(send, task).run("fake_personal", {"text": "Plan dinner", "days": "7"})
        self.assertEqual(spies.events, ["verify", "verify_local"])
        self.assertEqual(spies.sql.household(), [])
        self.assertEqual(send.hosts(), ["10"])

    def test_a_bad_block_parameter_is_a_caller_bug_raised_before_anything(self):
        add_provider("Home", base_url=PRIVATE_URL, address_class="private", confirmed=True)
        spies, send = Spies(self), self.send()
        r = self.router(send)
        with mock.patch.object(R.store, "providers") as providers, \
                self.assertRaises(InputError) as cm:
            r.run("fake_personal", {"text": "Plan dinner", "days": "99"})
        providers.assert_not_called()
        self.assertEqual((cm.exception.field, cm.exception.reason), ("days", "invalid"))
        self.assertNothingHousehold(spies, send)
        self.assertEqual(spies.events, [])

    def test_the_size_check_measures_the_blocks(self):
        for i in range(100):
            pantry(f"Item {i:03d} " + "v" * 40)
        pid = add_provider("Home", base_url=PRIVATE_URL, address_class="private",
                           confirmed=True)
        db.kv_set(store.context_kv_key(pid), store.MIN_CONTEXT_TOKENS)
        spies, send = Spies(self), self.send()
        self.run_unavailable(self.router(send), "too_long")
        self.assertEqual(spies.events,
                         ["verify", "verify_local", "pantry_snapshot", "recent_meals"])
        self.assertEqual(send.calls, [])
        self.assertEqual([(x["status"], x["error_code"], x["privacy"], x["locality"])
                          for x in rows()],
                         [("refused", "context_truncated", "personal", "none")])
        # With small blocks the same task fits that provider: the skip
        # came from the blocks, measured after they were read.
        sql("DELETE FROM pantry_items")
        result = self.router(send).run("fake_personal", {"text": "Plan dinner", "days": "7"})
        self.assertEqual(result.data, {"answer": "local"})

    def test_context_floor_counts_a_personal_task_with_empty_blocks(self):
        r = self.router(self.send())
        self.assertIsInstance(r.context_floor("openai_compat"), int)
        self.assertIsInstance(r.context_floor("gemini"), int)


# ------------------------------------------------------- R3.2b: verify_local


class VerifyLocalTests(unittest.TestCase):
    """boundary.verify_local (§3.3, point 2) on the attempt's verdict."""

    CONFIRMED_AT = "2026-12-21T10:00:00+00:00"

    def verdict(self, **kw) -> B.Classification:
        fields = dict(address_class=B.PRIVATE, scheme="http", host=NAMED_HOST, port=8080,
                      addresses=("172.18.0.5", "fd00::5"), host_is_literal=False)
        fields.update(kw)
        return B.Classification(**fields)

    def stored(self, **kw) -> dict:
        fields = dict(base_url=NAMED_URL, address_class=B.PRIVATE,
                      local_confirmed_at=self.CONFIRMED_AT, local_confirmed_url=NAMED_URL,
                      boundary_violation_at=None)
        fields.update(kw)
        return fields

    def test_a_confirmed_private_verdict_becomes_a_local_endpoint(self):
        for url, dns in ((NAMED_URL, FakeDns({NAMED_HOST: ["172.18.0.5", "fd00::5"]})),
                         (PRIVATE_URL, FakeDns())):
            with self.subTest(url):
                v = B.classify_url(url, resolver=dns)
                ep = B.verify_local(v, **self.stored(base_url=url, local_confirmed_url=url))
                self.assertIs(type(ep), B.LocalEndpoint)
                self.assertIsInstance(ep, B.Classification)
                for f in dataclasses.fields(B.Classification):
                    self.assertEqual(getattr(ep, f.name), getattr(v, f.name))

    def test_each_refusal(self):
        cases = [
            ("not_confirmed", {}, {"local_confirmed_at": None}),
            ("not_confirmed", {}, {"local_confirmed_url": None}),
            ("not_confirmed", {}, {"local_confirmed_at": None, "local_confirmed_url": None}),
            ("not_confirmed", {}, {"base_url": None}),
            ("url_mismatch", {}, {"local_confirmed_url": "http://llm-gw.internal:9090/v1"}),
            ("url_mismatch", {"port": 9090}, {}),
            ("url_mismatch", {"scheme": "https"}, {}),
            ("url_mismatch", {"host": "10.0.0.1", "addresses": ("10.0.0.1",),
                              "host_is_literal": True}, {}),
            ("url_mismatch", {}, {"base_url": "not a url", "local_confirmed_url": "not a url"}),
            ("boundary_violation", {}, {"boundary_violation_at": "2026-12-21T09:00:00"}),
            ("not_private", {"address_class": B.HOSTED}, {}),
            ("not_private", {}, {"address_class": B.HOSTED}),
            ("address_not_allowed", {"addresses": ("8.8.8.8",)}, {}),
            ("address_not_allowed", {"addresses": ("192.0.2.7",)}, {}),
            ("address_not_allowed", {"addresses": ("172.18.0.5", "8.8.8.8")}, {}),
            ("address_not_allowed", {"addresses": ()}, {}),
            ("address_not_allowed", {"addresses": ("llm-gw.internal",)}, {}),
        ]
        for code, verdict, stored in cases:
            with self.subTest(code=code, verdict=verdict, stored=stored):
                with self.assertRaises(B.NotLocal) as cm:
                    B.verify_local(self.verdict(**verdict), **self.stored(**stored))
                self.assertEqual(cm.exception.code, code)
                self.assertIn(code, B.NOT_LOCAL_CODES)

    def test_a_failed_lookup_or_drift_leaves_no_verdict_to_verify(self):
        # Unresolvable, refused or global answers end in classify_url (the
        # router's address check, before verify_local): there is no
        # Classification to turn into a LocalEndpoint.
        for answer_, exc in ((nxdomain(), B.Unresolvable), (["192.0.2.7"], B.Refused)):
            with self.subTest(exc.__name__), self.assertRaises(exc):
                B.classify_url(NAMED_URL, resolver=FakeDns({NAMED_HOST: answer_}))
        hosted = B.classify_url("https://llm-gw.internal/v1",
                                resolver=FakeDns({NAMED_HOST: ["8.8.8.8"]}))
        with self.assertRaises(B.NotLocal) as cm:
            B.verify_local(hosted, **self.stored(base_url="https://llm-gw.internal/v1",
                                                 local_confirmed_url="https://llm-gw.internal/v1"))
        self.assertEqual(cm.exception.code, "not_private")

    def test_only_verify_local_makes_a_local_endpoint(self):
        v = self.verdict()
        ep = B.verify_local(v, **self.stored())
        for make in (lambda: B.LocalEndpoint(v),
                     lambda: B.LocalEndpoint(v, object()),
                     lambda: B.LocalEndpoint(**dataclasses.asdict(v)),
                     lambda: dataclasses.replace(ep, host="llm-other.example"),
                     lambda: B.verify_local(ep, **self.stored()),
                     lambda: B.verify_local(dataclasses.asdict(v), **self.stored())):
            with self.assertRaises(TypeError):
                make()
        if hasattr(copy, "replace"):  # Python 3.13+
            with self.assertRaises(TypeError):
                copy.replace(ep, addresses=("8.8.8.8",))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            ep.addresses = ("8.8.8.8",)
        with self.assertRaises(ValueError):
            B.NotLocal("anything")

    def test_a_local_endpoint_cannot_be_copied_or_pickled(self):
        # R3.3 hardening: a copy or an unpickled endpoint would be one
        # verify_local() never made for the attempt at hand.
        ep = B.verify_local(self.verdict(), **self.stored())
        copies = {"copy": lambda: copy.copy(ep), "deepcopy": lambda: copy.deepcopy(ep),
                  "deepcopy inside": lambda: copy.deepcopy({"endpoint": ep}),
                  "reduce": lambda: ep.__reduce__(),
                  "reduce_ex": lambda: ep.__reduce_ex__(2)}
        for protocol in range(pickle.HIGHEST_PROTOCOL + 1):
            copies[f"pickle {protocol}"] = lambda p=protocol: pickle.dumps(ep, protocol=p)
        for label, make in copies.items():
            with self.subTest(label):
                with self.assertRaises(TypeError):
                    make()
        # A plain Classification still copies and pickles (nothing else changed).
        v = self.verdict()
        self.assertEqual(copy.deepcopy(v), v)
        self.assertEqual(pickle.loads(pickle.dumps(v)), v)


class RouterVerifyLocalTests(BlockCase):
    """Only verify_local stands between the attempt and the blocks: the
    candidate filter and the locality guard are made to pass (the
    `confirmed` property patched) while the provider's stored fields, or
    the attempt's verdict, are not local."""

    def setUp(self):
        super().setUp()
        pantry(SENTINEL + " oat flakes", expires="2026-12-30")
        self.dns = FakeDns({NAMED_HOST: ["172.18.0.5"]})
        self.seen: list = []

    def run_case(self, changes=None, verdict=None) -> tuple[Spies, FakeSend]:
        pid = add_provider("Gateway", base_url=NAMED_URL, address_class="private",
                           confirmed=True)
        original = R.Router._candidates

        def candidates(router, task):
            return [dataclasses.replace(c, provider=dataclasses.replace(
                c.provider, **(changes or {}))) for c in original(router, task)]

        patches = [mock.patch.object(  # every private provider passes as confirmed
                       store.Provider, "confirmed",
                       new=property(lambda self: self.address_class == "private")),
                   mock.patch.object(R.Router, "_candidates", candidates)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        spies = Spies(self)
        if verdict is not None:
            lying = mock.patch.object(R._boundary, "classify_url", return_value=verdict)
            lying.start()
            self.addCleanup(lying.stop)
        send = FakeSend(llm_gw=[compat(answer("named"))])
        reg = Registry()
        reg.register(personal_task(seen=self.seen))
        r = R.Router(send=send, registry=reg, keys=gemini_key, clock=FakeClock(),
                     adapters={"gemini": R.GEMINI, "openai_compat": FakeCompat().adapter()},
                     resolver=self.dns)
        with self.assertRaises(R.AIUnavailable) as cm:
            r.run("fake_personal", {"text": "Plan dinner", "days": "7"})
        self.assertEqual(cm.exception.reason, "local_ai_offline")
        self.assertEqual(spies.blocks(), [])
        self.assertEqual(spies.sql.household(), [])
        self.assertEqual(send.calls, [])
        self.assertEqual(self.seen, [])
        self.assertEqual(rows(), [])  # nothing reserved: no row of any locality
        self.assertIsNone(store.provider(pid).boundary_violation_at)
        return spies, send

    def test_the_control_case_reads_and_sends(self):
        # The same harness with a local provider: blocks read, prompt sent.
        add_provider("Gateway", base_url=NAMED_URL, address_class="private",
                     confirmed=True)
        spies = Spies(self)
        send = FakeSend(llm_gw=[compat(answer("named"))])
        reg = Registry()
        reg.register(personal_task(seen=self.seen))
        r = R.Router(send=send, registry=reg, keys=gemini_key, clock=FakeClock(),
                     adapters={"gemini": R.GEMINI, "openai_compat": FakeCompat().adapter()},
                     resolver=self.dns)
        r.run("fake_personal", {"text": "Plan dinner", "days": "7"})
        self.assertEqual(spies.events,
                         ["verify", "verify_local", "pantry_snapshot", "recent_meals"])
        self.assertIn(SENTINEL.encode(), send.calls[0]["request"].body)

    def test_verify_local_refusals_read_nothing(self):
        cases = {
            "unconfirmed": dict(changes={"local_confirmed_at": None,
                                         "local_confirmed_url": None}),
            "confirmed for another URL": dict(changes={
                "local_confirmed_url": "http://llm-gw.internal:9090/v1"}),
            "boundary violation": dict(changes={
                "boundary_violation_at": "2026-12-21T09:00:00"}),
            "global address": dict(verdict=B.Classification(
                address_class=B.PRIVATE, scheme="http", host=NAMED_HOST, port=8080,
                addresses=("8.8.8.8",), host_is_literal=False)),
            "refused address": dict(verdict=B.Classification(
                address_class=B.PRIVATE, scheme="http", host=NAMED_HOST, port=8080,
                addresses=("192.0.2.7",), host_is_literal=False)),
            "verdict for another URL": dict(verdict=B.Classification(
                address_class=B.PRIVATE, scheme="http", host="10.0.0.1", port=8080,
                addresses=("10.0.0.1",), host_is_literal=True)),
        }
        for label, case in cases.items():
            with self.subTest(label):
                self.setUp()
                try:
                    spies, _ = self.run_case(**case)
                    self.assertEqual(spies.events, ["verify_local"] if "verdict" in case
                                     else ["verify", "verify_local"])
                finally:
                    self.doCleanups()


if __name__ == "__main__":
    unittest.main()
