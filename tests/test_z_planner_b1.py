"""B1 step 1: one household "today".

The clock is patched to an instant where UTC and the household zone are on
different dates; every "what day is it" caller must answer with the
household date.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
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
from app import app as flask_app
from nutrition import resolve as nutrition_resolve
from pantry import dao as pantry_dao
from planner import solver
from recipes import dao as recipes_dao


# Sunday 12:00 UTC is Monday 01:00 in Auckland (NZDT, UTC+13).
INSTANT = datetime(2030, 1, 13, 12, 0, tzinfo=timezone.utc)
UTC_TODAY = date(2030, 1, 13)
HOUSEHOLD_TODAY = date(2030, 1, 14)
HOUSEHOLD_ZONE = "Pacific/Auckland"

# 1 July 23:30 UTC is 2 July 00:30 in Dublin (IST, UTC+1). In winter Dublin
# is on UTC, so the fallback is only visible in summer.
SUMMER_INSTANT = datetime(2030, 7, 1, 23, 30, tzinfo=timezone.utc)
DUBLIN_SUMMER_DAY = date(2030, 7, 2)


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


def make_recipe(name: str) -> int:
    return recipes_dao.create(
        name=name, name_it=None, source="manual", source_url=None,
        servings=2, total_time_min=None, active_time_min=None,
        difficulty=None, cuisine=None, meal_slot=None, equipment=[],
        steps=["Cook it."], notes=None, ingredients=[],
    )


def set_last_cooked(recipe_id: int, cooked_at: str) -> None:
    db._conn().execute(
        "UPDATE recipes SET last_cooked_at = ?, cook_count = 1 WHERE id = ?",
        (cooked_at, recipe_id),
    )


class HouseholdClockTests(unittest.TestCase):
    def setUp(self):
        reset_database()
        db.kv_set("timezone", HOUSEHOLD_ZONE)
        patcher = mock.patch.object(clock, "_utcnow", return_value=INSTANT)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertNotEqual(INSTANT.date(), HOUSEHOLD_TODAY)
        self.assertEqual(INSTANT.date(), UTC_TODAY)

    # --- clock itself ----------------------------------------------------

    def test_clock_today_is_household_date(self):
        self.assertEqual(clock.today(), HOUSEHOLD_TODAY)
        self.assertEqual(clock.today_iso(), "2030-01-14")
        self.assertEqual(clock.date_of("2030-01-13T12:00:00+00:00"),
                         HOUSEHOLD_TODAY)
        # A naive timestamp is read as UTC (read as Auckland time it would
        # still be 2030-01-13).
        self.assertEqual(clock.date_of("2030-01-13T11:00:00"),
                         HOUSEHOLD_TODAY)
        self.assertEqual(
            clock.start_of_day_utc(HOUSEHOLD_TODAY),
            datetime(2030, 1, 13, 11, 0, tzinfo=timezone.utc),
        )

    def test_invalid_or_missing_timezone_falls_back_to_dublin(self):
        with mock.patch.object(clock, "_utcnow", return_value=SUMMER_INSTANT):
            for bad in ("Not/A_Zone", "", "../etc/passwd", 42):
                with self.subTest(timezone=bad):
                    db.kv_set("timezone", bad)
                    self.assertEqual(clock.zone().key, "Europe/Dublin")
                    self.assertEqual(clock.today(), DUBLIN_SUMMER_DAY)
                    self.assertEqual(prepared._today(), "2030-07-02")
            db._conn().execute("DELETE FROM settings_kv WHERE key = 'timezone'")
            self.assertIsNone(db.kv_get("timezone"))
            self.assertEqual(clock.today(), DUBLIN_SUMMER_DAY)
            self.assertEqual(prepared._today(), "2030-07-02")

    # --- the six callers -------------------------------------------------

    def test_prepared_today_uses_household_date(self):
        self.assertEqual(prepared._today(), "2030-01-14")

    def test_prepared_expiry_counts_from_household_date(self):
        # Defaults: 4 days prepared, 90 days frozen.
        self.assertEqual(prepared._expiry(frozen=False), "2030-01-18")
        self.assertEqual(prepared._expiry(frozen=True), "2030-04-14")
        # A batch made at the patched instant was made on household Monday.
        self.assertEqual(
            prepared._expiry(
                frozen=False, prepared_at="2030-01-13T12:00:00+00:00"
            ),
            "2030-01-18",
        )

    def test_pantry_dao_today_uses_household_date(self):
        self.assertEqual(
            pantry_dao._today(),
            datetime(2030, 1, 14, tzinfo=timezone.utc),
        )
        # produce: 5 days (KV default) from household Monday.
        self.assertEqual(
            pantry_dao.estimate_expiry("test spinach"), "2030-01-19"
        )

    def test_list_pantry_buckets_by_household_date(self):
        profile = {"nutrition_source": "unknown"}
        # Household Monday: 1 day left -> urgent (UTC Sunday: 2 -> this_week).
        pantry_dao.add(
            ingredient_key="test spinach", display_name="test spinach",
            quantity=100, unit="g", expires_on="2030-01-15",
            nutrition_profile=profile,
        )
        # 7 days left -> this_week (UTC Sunday: 8 -> stocked).
        pantry_dao.add(
            ingredient_key="test lettuce", display_name="test lettuce",
            quantity=100, unit="g", expires_on="2030-01-21",
            nutrition_profile=profile,
        )
        db.mark_setup_completed()
        response = flask_app.test_client().get("/api/pantry")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        buckets = response.get_json()["buckets"]
        names = {
            bucket: [item["display_name"] for item in items]
            for bucket, items in buckets.items()
        }
        self.assertEqual(names["urgent"], ["test spinach"])
        self.assertEqual(names["this_week"], ["test lettuce"])
        self.assertEqual(names["stocked"], [])

    def test_get_shopping_demand_starts_on_household_date(self):
        db.mark_setup_completed()
        response = flask_app.test_client().get("/api/shopping?start=2030-01-07")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["demand_start"], "2030-01-14")

    def test_solver_rotation_uses_household_date(self):
        rotation_days = int(db.kv_get("rotation_window_days"))
        self.assertEqual(rotation_days, 14)
        # Household cutoff: recent iff household date > 2029-12-31, i.e. from
        # Auckland 2030-01-01 00:00 = 2029-12-31T11:00Z.
        before_cutoff = make_recipe("Test bowl A")
        set_last_cooked(before_cutoff, "2029-12-31T10:30:00+00:00")
        after_cutoff = make_recipe("Test bowl B")
        set_last_cooked(after_cutoff, "2029-12-31T11:30:00+00:00")
        # UTC date 2029-12-30, household date 2029-12-31.
        late_evening = make_recipe("Test bowl C")
        set_last_cooked(late_evening, "2029-12-30T12:00:00+00:00")

        with mock.patch.object(
            solver, "_eligible", wraps=solver._eligible
        ) as eligible, mock.patch.object(
            solver, "_score_details", wraps=solver._score_details
        ) as score:
            solver.plan_week("2030-01-14", allow_repeats=False)

        first_recently = eligible.call_args_list[0].kwargs["cooked_recently"]
        self.assertEqual(
            first_recently & {before_cutoff, after_cutoff, late_evening},
            {after_cutoff},
        )
        days_since: dict[int, int] = {}
        for call in score.call_args_list:
            days_since.setdefault(call.args[0].id, call.kwargs["days_since_cook"])
        # Household Monday 2030-01-14 minus household 2029-12-31.
        self.assertEqual(days_since[before_cutoff], 14)
        self.assertEqual(days_since[late_evening], 14)
        # Excluded on Monday (see first_recently), first scored Tuesday:
        # household 2030-01-01 to 2030-01-15 is 14 days.
        self.assertEqual(days_since[after_cutoff], 14)

    # --- other household-today defaults ----------------------------------

    def test_week_defaults_to_household_monday(self):
        db.mark_setup_completed()
        response = flask_app.test_client().get("/api/plan/week")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        # UTC Sunday would give the week of 2030-01-07.
        self.assertEqual(response.get_json()["start"], "2030-01-14")

    def test_ad_hoc_meal_defaults_to_household_date(self):
        db.mark_setup_completed()
        client = flask_app.test_client()
        token = client.get("/api/csrf-token").get_json()["csrf_token"]
        response = client.post(
            "/api/log/ad-hoc",
            json={"free_text": "Test snack"},
            headers={
                "X-Requested-With": "XMLHttpRequest",
                "X-CSRF-Token": token,
            },
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        row = db._conn().execute(
            "SELECT date FROM ad_hoc_meals WHERE free_text = 'Test snack'"
        ).fetchone()
        self.assertEqual(row["date"], "2030-01-14")


class RotationFromPlannedDayTests(unittest.TestCase):
    """B1 step 7: "recently cooked" and days_since are measured from the day
    being planned, not from today. The boundary is exclusive: a recipe is recent
    iff last_d > d - rotation_days, i.e. days_since < rotation_days. Step 6's
    `>= cutoff` counted d-14 as recent; now d-14 is free."""

    def setUp(self):
        reset_database()
        db.kv_set("timezone", HOUSEHOLD_ZONE)
        db.kv_set("rotation_window_days", "14")
        patcher = mock.patch.object(clock, "_utcnow", return_value=INSTANT)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _picked_days(self, recipe_id: int, start: str = "2030-01-14"):
        # Eligibility alone: no flagged repeat (B1 step 8).
        result = solver.plan_week(start, allow_repeats=False)
        days = set()
        for diso, slots in result["plan"].items():
            for item in slots.values():
                if item.get("recipe_id") == recipe_id:
                    days.add(diso)
        return days

    def test_recipe_excluded_on_monday_and_picked_once_window_passes(self):
        # Only candidate. Cooked 2030-01-04 (10 days before Monday the 14th).
        only = make_recipe("Test stew")
        set_last_cooked(only, "2030-01-04T00:00:00+00:00")
        # 14 days since counts as out of the window: free on Friday the 18th.
        picked = self._picked_days(only)
        self.assertEqual(min(picked), "2030-01-18")
        self.assertNotIn("2030-01-14", picked)
        self.assertNotIn("2030-01-17", picked)

    def test_boundary_13_days_excluded_14_days_free(self):
        d = date(2030, 1, 14)
        at_13 = make_recipe("Test stew A")
        set_last_cooked(at_13, "2030-01-01T00:00:00+00:00")  # d - 13
        # d - 13 on Monday: still excluded.
        picked = self._picked_days(at_13)
        self.assertNotIn("2030-01-14", picked)
        self.assertTrue(picked)
        reset_database()
        db.kv_set("timezone", HOUSEHOLD_ZONE)
        db.kv_set("rotation_window_days", "14")
        at_14 = make_recipe("Test stew B")
        set_last_cooked(at_14, "2029-12-31T00:00:00+00:00")  # d - 14
        self.assertIn("2030-01-14", self._picked_days(at_14))
        self.assertEqual(d, HOUSEHOLD_TODAY)

    def test_cooked_after_planned_day_is_recent_and_days_since_clamped(self):
        # Cooked Wednesday 2030-01-16 (after Monday the 14th, within the
        # week): recent for Monday; it stays recent through the window.
        only = make_recipe("Test stew")
        set_last_cooked(only, "2030-01-16T00:00:00+00:00")
        with mock.patch.object(
            solver, "_score_details", wraps=solver._score_details
        ) as score:
            picked = self._picked_days(only)
        # Free again from 2030-01-30 (16 + 14), so no pick
        # inside this week, and never scored.
        self.assertEqual(picked, set())
        self.assertEqual(score.call_count, 0)

    def test_favourite_cooked_after_planned_day_scores_days_since_zero(self):
        # A favourite bypasses rotation, so it is scored on Monday even
        # though it is cooked on the 16th: (14th - 16th) clamps to 0.
        fav = make_recipe("Test stew")
        set_last_cooked(fav, "2030-01-16T00:00:00+00:00")
        db.kv_set("favorites_bypass_mode", "always")
        db.update_preferences(favorites=[fav])
        with mock.patch.object(
            solver, "_score_details", wraps=solver._score_details
        ) as score:
            solver.plan_week("2030-01-14")
        days = [c.kwargs["days_since_cook"] for c in score.call_args_list
                if c.args[0].id == fav]
        self.assertTrue(days)
        self.assertEqual(days[0], 0)

    def test_days_since_is_measured_from_planned_day(self):
        # Cooked 2030-01-04: 10 days before today (Monday), but it is first
        # eligible on Friday the 18th, where days_since is 14, not 10.
        only = make_recipe("Test stew")
        set_last_cooked(only, "2030-01-04T00:00:00+00:00")
        with mock.patch.object(
            solver, "_score_details", wraps=solver._score_details
        ) as score:
            solver.plan_week("2030-01-14", allow_repeats=False)
        days = [c.kwargs["days_since_cook"] for c in score.call_args_list
                if c.args[0].id == only]
        self.assertEqual(days[0], 14)


def make_recipe_with(name: str, ingredients: list[tuple]) -> int:
    """ingredients: (display_name, ingredient_key or None, display_name_it)."""
    return recipes_dao.create(
        name=name, name_it=None, source="manual", source_url=None,
        servings=2, total_time_min=None, active_time_min=None,
        difficulty=None, cuisine=None, meal_slot=None, equipment=[],
        steps=["Cook it."], notes=None,
        ingredients=[
            {
                "display_name": display_name,
                "ingredient_key": key,
                "display_name_it": name_it,
                "quantity": 1, "unit": "piece",
            }
            for display_name, key, name_it in ingredients
        ],
    )


class AllergyDislikeMatchingTests(unittest.TestCase):
    """B1 step 2: allergy terms match as substrings, dislike terms as whole
    words with simple plurals, both over ingredient_key, display_name and
    display_name_it."""

    def setUp(self):
        reset_database()
        db.mark_setup_completed()

    def set_terms(self, *, allergies=(), dislikes=()):
        db.update_preferences(allergies=list(allergies), dislikes=list(dislikes))

    def candidate(self, recipe_id: int) -> solver.Candidate:
        return next(c for c in solver._load_candidates() if c.id == recipe_id)

    def verdict(self, recipe_id: int, *, using_prepared: bool = False
                ) -> tuple[bool, str]:
        allergies, dislikes = solver.preference_terms(db.get_preferences())
        return solver._eligible(
            self.candidate(recipe_id), slot="dinner", dow="mon",
            time_budget_min=999, user_equipment=set(),
            dislikes=dislikes, allergies=allergies,
            cooked_recently=set(), favorites=set(), planned_this_week=set(),
            favorites_bypass="always", using_prepared=using_prepared,
        )

    def term_matches(self) -> dict:
        response = flask_app.test_client().get("/api/preferences/term-matches")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()

    def excluded_ids(self, listing: list[dict], term: str) -> set[int]:
        entry = next(e for e in listing if e["term"] == term)
        return {recipe["id"] for recipe in entry["recipes"]}

    # --- where a term can match ------------------------------------------

    def test_off_keyed_ingredient_display_name_is_matched(self):
        # The barcode key says nothing; the name is the only trace.
        blocked = make_recipe_with(
            "Test flatbread", [("Toasted sesame paste", "off:0000000000017", None)]
        )
        plain = make_recipe_with(
            "Test plain bread", [("Plain flour", "off:0000000000024", None)]
        )
        self.set_terms(allergies=["sesame"])
        self.assertEqual(self.verdict(blocked), (False, "allergy: sesame"))
        self.assertEqual(self.verdict(plain), (True, "ok"))
        listing = self.term_matches()["allergies"]
        self.assertEqual(self.excluded_ids(listing, "sesame"), {blocked})
        self.assertEqual(
            listing[0]["recipes"][0]["matched"], ["Toasted sesame paste"]
        )

    def test_display_name_it_alone_triggers_a_match(self):
        blocked = make_recipe_with(
            "Test lasagne", [("Pasta sheets", "off:0000000000031", "Sfoglia all'uovo")]
        )
        self.set_terms(allergies=["uovo"], dislikes=["sfoglia"])
        hits = self.candidate(blocked).term_hits(
            allergies=("uovo",), dislikes=("sfoglia",)
        )
        self.assertEqual(
            [(h.kind, h.term, h.matched) for h in hits],
            [("allergy", "uovo", "Sfoglia all'uovo"),
             ("dislike", "sfoglia", "Sfoglia all'uovo")],
        )
        self.assertEqual(self.verdict(blocked), (False, "allergy: uovo"))
        payload = self.term_matches()
        self.assertEqual(self.excluded_ids(payload["allergies"], "uovo"), {blocked})
        self.assertEqual(self.excluded_ids(payload["dislikes"], "sfoglia"), {blocked})

    def test_ingredient_key_alone_triggers_a_match(self):
        blocked = make_recipe_with(
            "Test salad", [("Crunchy topping", "custom:walnut-pieces", None)]
        )
        self.set_terms(allergies=["walnut"])
        self.assertEqual(self.verdict(blocked), (False, "allergy: walnut"))

    # --- how a term matches ----------------------------------------------

    def test_allergy_egg_excludes_eggs_and_matches_inside_words(self):
        eggs = make_recipe_with("Test scramble", [("Eggs", None, None)])
        peanut = make_recipe_with("Test noodles", [("Peanut butter", None, None)])
        other = make_recipe_with("Test rice", [("Rice", None, None)])
        # Stored in mixed case: compared in lowercase.
        self.set_terms(allergies=["Egg", "nut"])
        self.assertEqual(self.verdict(eggs), (False, "allergy: egg"))
        # A substring inside a word, not a plural: whole-word matching
        # would miss it.
        self.assertEqual(self.verdict(peanut), (False, "allergy: nut"))
        self.assertEqual(self.verdict(other), (True, "ok"))
        listing = self.term_matches()["allergies"]
        self.assertEqual(self.excluded_ids(listing, "egg"), {eggs})
        self.assertEqual(self.excluded_ids(listing, "nut"), {peanut})

    def test_dislike_pea_excludes_peas_but_not_pear(self):
        pear = make_recipe_with("Test tart", [("Pear", None, None)])
        peas = make_recipe_with("Test risotto", [("Frozen peas", None, None)])
        self.set_terms(dislikes=["pea"])
        self.assertEqual(self.verdict(pear), (True, "ok"))
        self.assertEqual(self.verdict(peas), (False, "dislike: pea"))
        listing = self.term_matches()["dislikes"]
        self.assertEqual(self.excluded_ids(listing, "pea"), {peas})

    def test_dislike_simple_plural_rule(self):
        cases = [
            # (term, ingredient name, excluded?)
            ("egg", "Eggs", True),
            ("eggs", "Egg yolk", True),          # either side may be plural
            ("tomato", "Tinned tomatoes", True),
            ("berry", "Mixed berries", True),
            ("berries", "Berry jam", True),
            ("cookie", "Cookies", True),
            ("green bean", "Green beans", True),  # several words in sequence
            ("pea", "Chickpeas", False),          # not a whole word
            ("bean", "Beansprouts", False),
            ("green bean", "Green tea and beans", False),
        ]
        for term, name, excluded in cases:
            with self.subTest(term=term, name=name):
                names = solver.IngredientNames(key="test:x", name=name, name_it=None)
                self.assertEqual(
                    names.match(solver.DISLIKE, term) is not None, excluded
                )

    def test_folding_ignores_case_accents_and_punctuation(self):
        names = solver.IngredientNames(
            key="name:peanut-butter", name="Caffè latte", name_it=None
        )
        self.assertEqual(names.match(solver.ALLERGY, "CAFFE"), "Caffè latte")
        self.assertEqual(
            names.match(solver.ALLERGY, "peanut butter"), "name:peanut-butter"
        )
        self.assertEqual(names.match(solver.DISLIKE, "latté"), "Caffè latte")
        # A term with no letters or digits matches nothing (not everything).
        self.assertIsNone(names.match(solver.ALLERGY, " -- "))
        self.assertIsNone(names.match(solver.DISLIKE, " -- "))
        # Invisible format characters (soft hyphen, zero-width space) vanish
        # instead of splitting the word, on an off:-keyed line.
        soft = make_recipe_with(
            "Test fruit cup A", [("Ki\u00adwi", "off:0000000000062", None)]
        )
        zero_width = make_recipe_with(
            "Test fruit cup B", [("ki\u200bwi", "off:0000000000079", None)]
        )
        self.set_terms(allergies=["kiwi"])
        self.assertEqual(self.verdict(soft), (False, "allergy: kiwi"))
        self.assertEqual(self.verdict(zero_width), (False, "allergy: kiwi"))
        listing = self.term_matches()["allergies"]
        self.assertEqual(self.excluded_ids(listing, "kiwi"), {soft, zero_width})

    def test_planner_folds_terms_before_matching(self):
        # Through _eligible and the endpoint, not only IngredientNames.match:
        # the planner path folds each term once in term_hits.
        cases = [
            # (term as typed, term as stored and reported, ingredient line)
            ("CAFFE", "caffe", ("Caffè latte", "off:0000000000093", None)),
            ("latté", "latté", ("Caffe latte", "off:0000000000109", None)),
            ("peanut-butter", "peanut-butter", ("Peanut butter", None, None)),
            ("peanut  butter", "peanut  butter", ("Peanut butter", None, None)),
        ]
        for index, (typed, stored, line) in enumerate(cases):
            with self.subTest(term=typed):
                recipe = make_recipe_with(f"Test folding {index}", [line])
                self.set_terms(allergies=[typed])
                self.assertEqual(
                    self.verdict(recipe), (False, f"allergy: {stored}")
                )
                listing = self.term_matches()["allergies"]
                self.assertIn(recipe, self.excluded_ids(listing, stored))

    def test_key_namespace_prefix_is_not_matched(self):
        rice = make_recipe_with("Test pilaf", [("Rice", None, None)])
        flour = make_recipe_with(
            "Test flatbread", [("Plain flour", "off:0000000000086", None)]
        )
        named = make_recipe_with("Test cake", [("Name day sprinkles", None, None)])
        self.assertEqual(
            self.candidate(rice).ingredients[0].key, "name:rice"
        )
        self.set_terms(allergies=["off"], dislikes=["name"])
        self.assertEqual(self.verdict(rice), (True, "ok"))
        self.assertEqual(self.verdict(flour), (True, "ok"))
        # The word itself still matches where it is part of the food's name.
        self.assertEqual(self.verdict(named), (False, "dislike: name"))
        payload = self.term_matches()
        self.assertEqual(self.excluded_ids(payload["allergies"], "off"), set())
        self.assertEqual(self.excluded_ids(payload["dislikes"], "name"), {named})
        # An unknown prefix is part of the key and is still matched.
        barcode = make_recipe_with(
            "Test spread A", [("Crunchy spread", "barcode:peanut", None)]
        )
        colon = make_recipe_with(
            "Test spread B", [("Smooth spread", "peanut:butter", None)]
        )
        self.set_terms(allergies=["peanut"])
        self.assertEqual(self.verdict(barcode), (False, "allergy: peanut"))
        self.assertEqual(self.verdict(colon), (False, "allergy: peanut"))
        self.assertEqual(
            self.excluded_ids(self.term_matches()["allergies"], "peanut"),
            {barcode, colon},
        )

    # --- what the planner and the endpoint report ------------------------

    def test_reason_names_the_kind_and_term_and_allergy_wins(self):
        both = make_recipe_with(
            "Test curry", [("Cashew nuts", None, None), ("Peas", None, None)]
        )
        disliked = make_recipe_with("Test soup", [("Peas", None, None)])
        self.set_terms(allergies=["cashew"], dislikes=["pea"])
        self.assertEqual(self.verdict(both), (False, "allergy: cashew"))
        self.assertEqual(self.verdict(disliked), (False, "dislike: pea"))

    def test_term_matching_nothing_returns_empty_list(self):
        make_recipe_with("Test toast", [("Bread", None, None)])
        self.set_terms(allergies=["test-unmatched-term"], dislikes=["kumquat"])
        payload = self.term_matches()
        self.assertEqual(
            payload["allergies"], [{"term": "test-unmatched-term", "recipes": []}]
        )
        self.assertEqual(payload["dislikes"], [{"term": "kumquat", "recipes": []}])
        self.assertEqual(
            payload["notice"], "This is a planning filter, not a medical safeguard."
        )

    def test_endpoint_lists_active_recipes_only(self):
        kept = make_recipe_with("Test omelette", [("Eggs", None, None)])
        archived = make_recipe_with("Test frittata", [("Eggs", None, None)])
        recipes_dao.delete(archived)
        self.set_terms(allergies=["egg"])
        listing = self.term_matches()["allergies"]
        self.assertEqual(
            listing,
            [{"term": "egg", "recipes": [
                {"id": kept, "name": "Test omelette", "matched": ["Eggs"],
                 "allowed": False}
            ]}],
        )

    def test_prepared_portions_do_not_bypass_an_allergy(self):
        allergen = make_recipe_with("Test stew", [("Sesame oil", None, None)])
        other = make_recipe_with("Test broth", [("Carrots", None, None)])
        with db.tx() as c:
            event = c.execute(
                "INSERT INTO cook_events "
                "(event_key, date, slot, recipe_id, servings, cooked_at) "
                "VALUES ('test-batch', ?, 'dinner', ?, 1, ?)",
                (clock.today_iso(), allergen, prepared._now()),
            ).lastrowid
            prepared.create_batch(
                c, recipe_id=allergen, source_cook_event_id=event,
                portions_total=6, portions_remaining=6,
            )
        self.assertGreater(prepared.available(allergen), 0)
        today = clock.today()
        monday = (today - timedelta(days=today.weekday())).isoformat()

        def picked() -> list[int]:
            plan = solver.plan_week(monday)["plan"]
            return [
                item["recipe_id"]
                for slots in plan.values() for item in slots.values()
                if item and not item.get("empty")
            ]

        # Control: with no terms, the ready portions are planned.
        self.assertIn(allergen, picked())
        self.set_terms(allergies=["sesame"])
        self.assertEqual(
            self.verdict(allergen, using_prepared=True),
            (False, "allergy: sesame"),
        )
        week = picked()
        self.assertNotIn(allergen, week)
        self.assertIn(other, week)

    def test_plan_week_never_picks_an_excluded_recipe(self):
        # Created first, so on equal scores they would be picked first.
        excluded = {
            make_recipe_with("Test bake A", [("Sesame seeds", "off:0000000000048", None)]),
            make_recipe_with("Test bake B", [("Rye bread", "off:0000000000055", "Pane con uova")]),
            make_recipe_with("Test bake C", [("Garden peas", None, None)]),
            make_recipe_with("Test bake D", [("Scrambled eggs", None, None)]),
        }
        allowed = {
            make_recipe_with(f"Test bowl {n}", [("Pearl barley", None, None)])
            for n in range(6)
        }
        self.set_terms(allergies=["sesame", "uova", "egg"], dislikes=["pea"])
        plan = solver.plan_week("2030-01-14")["plan"]
        picked = {
            item["recipe_id"]
            for slots in plan.values() for item in slots.values()
                if item and not item.get("empty")
        }
        self.assertFalse(picked & excluded, picked)
        self.assertTrue(picked & allowed)
        # Without the terms, the same week does pick them.
        self.set_terms()
        plan = solver.plan_week("2030-01-14")["plan"]
        picked = {
            item["recipe_id"]
            for slots in plan.values() for item in slots.values()
                if item and not item.get("empty")
        }
        self.assertTrue(excluded <= picked, picked)


class AllergyExceptionTests(unittest.TestCase):
    """B1 step 3: a per-recipe exception lifts one allergy term for one
    saved recipe; nothing else."""

    def setUp(self):
        reset_database()
        db.mark_setup_completed()
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {
            "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token,
        }
        # X has two allergens; Y shares one of them; Z is safe.
        self.x = make_recipe_with(
            "Test satay", [("Peanut sauce", None, None), ("Sesame seeds", None, None)]
        )
        self.y = make_recipe_with("Test brittle", [("Peanut pieces", None, None)])
        self.z = make_recipe_with("Test rice", [("Rice", None, None)])
        self.set_terms(allergies=["nut"])

    # --- helpers ----------------------------------------------------------

    def set_terms(self, *, allergies=(), dislikes=()):
        db.update_preferences(allergies=list(allergies), dislikes=list(dislikes))

    def patch_exceptions(self, value):
        return self.client.patch(
            "/api/settings/kv/allergy_exceptions",
            json={"value": value}, headers=self.headers,
        )

    def write_exceptions(self, value):
        response = self.patch_exceptions(value)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return response.get_json()["value"]

    def verdict(self, recipe_id: int) -> tuple[bool, str]:
        allergies, dislikes = solver.preference_terms(db.get_preferences())
        exceptions = solver.load_allergy_exceptions(allergies)
        candidate = next(
            c for c in solver._load_candidates() if c.id == recipe_id
        )
        return solver._eligible(
            candidate, slot="dinner", dow="mon",
            time_budget_min=999, user_equipment=set(),
            dislikes=dislikes, allergies=allergies,
            cooked_recently=set(), favorites=set(), planned_this_week=set(),
            favorites_bypass="always",
            allergy_exceptions=exceptions.get(recipe_id, frozenset()),
        )

    def week_picks(self) -> dict[int, list[str]]:
        plan = solver.plan_week("2030-01-14")["plan"]
        picks: dict[int, list[str]] = {}
        for slots in plan.values():
            for item in slots.values():
                if item and not item.get("empty"):
                    picks.setdefault(item["recipe_id"], item["reasons"])
        return picks

    def allergy_listing(self) -> dict[str, dict[int, bool]]:
        response = self.client.get("/api/preferences/term-matches")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        return {
            entry["term"]: {r["id"]: r["allowed"] for r in entry["recipes"]}
            for entry in response.get_json()["allergies"]
        }

    # --- effect -----------------------------------------------------------

    def test_exception_makes_recipe_eligible_with_reason(self):
        self.assertEqual(self.verdict(self.x), (False, "allergy: nut"))
        self.write_exceptions({str(self.x): ["nut"]})
        self.assertEqual(
            self.verdict(self.x), (True, "allowed by exception: nut")
        )
        self.assertEqual(self.verdict(self.z), (True, "ok"))

    def test_exception_written_in_other_case_matches_term(self):
        self.set_terms(allergies=["Nut"])
        stored = self.write_exceptions({str(self.x): ["Nut"]})
        self.assertEqual(stored, {str(self.x): ["nut"]})
        self.assertEqual(
            self.verdict(self.x), (True, "allowed by exception: nut")
        )

    def test_other_allergy_term_still_excludes(self):
        self.set_terms(allergies=["nut", "sesame"])
        self.write_exceptions({str(self.x): ["nut"]})
        self.assertEqual(self.verdict(self.x), (False, "allergy: sesame"))
        self.write_exceptions({str(self.x): ["nut", "sesame"]})
        self.assertEqual(
            self.verdict(self.x), (True, "allowed by exception: nut, sesame")
        )

    def test_exception_does_not_affect_other_recipes(self):
        self.write_exceptions({str(self.x): ["nut"]})
        self.assertEqual(self.verdict(self.y), (False, "allergy: nut"))

    def test_dislike_is_not_lifted(self):
        # The same word as allergy and dislike: the exception lifts the
        # allergy only.
        self.set_terms(allergies=["peanut"], dislikes=["peanut"])
        self.write_exceptions({str(self.x): ["peanut"]})
        self.assertEqual(self.verdict(self.x), (False, "dislike: peanut"))
        # A term that is only a dislike cannot be written as an exception.
        self.set_terms(allergies=["nut"], dislikes=["peanut sauce"])
        response = self.patch_exceptions({str(self.x): ["peanut sauce"]})
        self.assertEqual(response.status_code, 422, response.get_data(as_text=True))

    def test_cached_hits_are_not_mutated(self):
        self.write_exceptions({str(self.x): ["nut"]})
        candidate = next(c for c in solver._load_candidates() if c.id == self.x)
        kwargs = dict(
            slot="dinner", dow="mon", time_budget_min=999, user_equipment=set(),
            dislikes=(), allergies=("nut",), cooked_recently=set(),
            favorites=set(), planned_this_week=set(), favorites_bypass="always",
        )
        self.assertEqual(
            solver._eligible(candidate, allergy_exceptions=frozenset({"nut"}), **kwargs),
            (True, "allowed by exception: nut"),
        )
        # Same candidate object (same cache), no exception: still blocked.
        self.assertEqual(
            solver._eligible(candidate, **kwargs), (False, "allergy: nut")
        )

    def test_plan_week_picks_recipe_only_with_exception(self):
        picks = self.week_picks()
        self.assertNotIn(self.x, picks)
        self.assertNotIn(self.y, picks)
        self.assertIn(self.z, picks)
        self.write_exceptions({str(self.x): ["nut"]})
        picks = self.week_picks()
        self.assertIn(self.x, picks)
        self.assertEqual(picks[self.x][0], "allowed by exception: nut")
        self.assertNotIn(self.y, picks)
        self.assertNotIn("allowed by exception: nut", picks[self.z])

    def test_endpoint_shows_allowed_recipes(self):
        # "peanut" is both an allergy and a dislike; X is excepted on both
        # allergy terms. The dislike entry is never "allowed".
        self.set_terms(allergies=["nut", "peanut"], dislikes=["peanut"])
        self.write_exceptions({str(self.x): ["nut", "peanut"]})
        self.assertEqual(
            self.allergy_listing(),
            {"nut": {self.x: True, self.y: False},
             "peanut": {self.x: True, self.y: False}},
        )
        payload = self.client.get("/api/preferences/term-matches").get_json()
        self.assertEqual(
            payload["allergy_exceptions"], {str(self.x): ["nut", "peanut"]}
        )
        dislike = payload["dislikes"]
        self.assertEqual([entry["term"] for entry in dislike], ["peanut"])
        self.assertEqual(
            {r["id"]: r["allowed"] for r in dislike[0]["recipes"]},
            {self.x: False, self.y: False},
        )

    def test_endpoint_lists_every_exception_in_force(self):
        # An exception whose recipe no longer matches the term must stay
        # visible (it would lift the term again if the ingredient came back).
        self.write_exceptions({str(self.x): ["nut"], str(self.y): ["nut"]})
        recipes_dao.update(self.x, fields={}, ingredients=[
            {"display_name": "Rice", "quantity": 1, "unit": "piece"},
        ])
        recipes_dao.delete(self.y)
        payload = self.client.get("/api/preferences/term-matches").get_json()
        self.assertEqual(self.allergy_listing(), {"nut": {}})
        self.assertEqual(payload["exceptions_in_force"], [
            {"id": self.x, "name": "Test satay", "archived": False, "terms": ["nut"]},
            {"id": self.y, "name": "Test brittle", "archived": True, "terms": ["nut"]},
        ])

    # --- validation -------------------------------------------------------

    def test_unknown_recipe_is_rejected(self):
        response = self.patch_exceptions({"999999": ["nut"]})
        self.assertEqual(response.status_code, 422, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["error"], "contains an unknown recipe ID")
        self.assertEqual(db.kv_get("allergy_exceptions"), {})

    def test_archived_recipe_keeps_its_exception(self):
        self.write_exceptions({str(self.x): ["nut"]})
        recipes_dao.delete(self.y)
        stored = self.write_exceptions({str(self.x): ["nut"], str(self.y): ["nut"]})
        self.assertEqual(stored, {str(self.x): ["nut"], str(self.y): ["nut"]})

    def test_term_that_is_not_an_allergy_is_rejected(self):
        response = self.patch_exceptions({str(self.x): ["sesame"]})
        self.assertEqual(response.status_code, 422, response.get_data(as_text=True))
        self.assertEqual(
            response.get_json()["error"], "is not one of your allergy terms"
        )

    def test_malformed_values_are_rejected(self):
        for value in (
            [], "nut", None, {"abc": ["nut"]}, {"0": ["nut"]}, {"-1": ["nut"]},
            {"\u00b2": ["nut"]}, {"0" + str(self.x): ["nut"]},
            {str(self.x): "nut"}, {str(self.x): [1]}, {str(self.x): {"nut": 1}},
        ):
            with self.subTest(value=value):
                response = self.patch_exceptions(value)
                self.assertEqual(
                    response.status_code, 422, response.get_data(as_text=True)
                )
        self.assertEqual(db.kv_get("allergy_exceptions"), {})

    def test_size_limits(self):
        self.set_terms(allergies=[f"test term {n}" for n in range(21)])
        terms = [f"test term {n}" for n in range(21)]
        self.write_exceptions({str(self.x): terms[:20]})
        response = self.patch_exceptions({str(self.x): terms})
        self.assertEqual(response.status_code, 422, response.get_data(as_text=True))
        ids = [make_recipe("Test filler %d" % n) for n in range(51)]
        self.write_exceptions({str(i): [terms[0]] for i in ids[:50]})
        response = self.patch_exceptions({str(i): [terms[0]] for i in ids})
        self.assertEqual(response.status_code, 422, response.get_data(as_text=True))

    def test_stale_stored_exception_lifts_nothing(self):
        # Written behind the validator's back: a term that is not an
        # allergy and a malformed entry lift nothing.
        db.kv_set("allergy_exceptions", {str(self.x): ["sesame"], "bad": 3})
        self.assertEqual(self.verdict(self.x), (False, "allergy: nut"))
        # The UI edits what the endpoint reports, which must hold only valid
        # entries (or the next write would be rejected).
        response = self.client.get("/api/preferences/term-matches")
        self.assertEqual(response.get_json()["allergy_exceptions"], {})
        db.kv_set("allergy_exceptions", ["nut"])
        self.assertEqual(self.verdict(self.x), (False, "allergy: nut"))
        # Keys the writer rejects lift nothing and break nothing: "²" passes
        # str.isdigit() but int() raises; "0<id>" would alias recipe <id>.
        db.kv_set("allergy_exceptions", {
            "\u00b2": ["nut"], "0" + str(self.x): ["nut"], "abc": ["nut"],
            " " + str(self.x): ["nut"], str(self.x) + "\n": ["nut"],
        })
        allergies, _ = solver.preference_terms(db.get_preferences())
        self.assertEqual(solver.load_allergy_exceptions(allergies), {})
        self.assertEqual(self.verdict(self.x), (False, "allergy: nut"))
        self.assertNotIn(self.x, self.week_picks())
        response = self.client.get("/api/preferences/term-matches")
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.get_json()["allergy_exceptions"], {})
        self.assertEqual(response.get_json()["exceptions_in_force"], [])

    # --- removing a term --------------------------------------------------

    def patch_allergies(self, allergies):
        return self.client.patch(
            "/api/settings/preferences",
            json={"allergies": allergies}, headers=self.headers,
        )

    def test_removing_term_drops_its_exceptions(self):
        self.set_terms(allergies=["nut", "sesame"])
        self.write_exceptions({str(self.x): ["nut", "sesame"], str(self.y): ["nut"]})
        response = self.patch_allergies(["Sesame"])
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(db.kv_get("allergy_exceptions"), {str(self.x): ["sesame"]})
        # Adding "nut" back does not bring its exceptions back.
        self.patch_allergies(["sesame", "nut"])
        self.assertEqual(self.verdict(self.y), (False, "allergy: nut"))

    def test_removing_term_is_atomic(self):
        self.write_exceptions({str(self.x): ["nut"]})
        with mock.patch.object(db, "kv_set", side_effect=RuntimeError("test failure")):
            try:
                response = self.patch_allergies([])
            except RuntimeError:
                response = None
            if response is not None:
                self.assertEqual(response.status_code, 500)
        # Neither write landed: the term and its exception are both intact.
        self.assertEqual(db.get_preferences()["allergies"], ["nut"])
        self.assertEqual(db.kv_get("allergy_exceptions"), {str(self.x): ["nut"]})
        # And without the failure both change together.
        self.assertEqual(self.patch_allergies([]).status_code, 200)
        self.assertEqual(db.get_preferences()["allergies"], [])
        self.assertEqual(db.kv_get("allergy_exceptions"), {})


def make_recipe_with_nutrition(name: str, lines: list[tuple]) -> int:
    """lines: (display_name, kcal or None, protein_g or None[, optional]),
    servings 2.

    recipes.kcal / protein_g are computed from the lines
    (recipes_dao.compute_totals): NULL when no line has a value.
    """
    return recipes_dao.create(
        name=name, name_it=None, source="manual", source_url=None,
        servings=2, total_time_min=None, active_time_min=None,
        difficulty=None, cuisine=None, meal_slot=None, equipment=[],
        steps=["Cook it."], notes=None,
        ingredients=[
            {
                "display_name": line[0], "quantity": 1, "unit": "piece",
                "kcal": line[1], "protein_g": line[2],
                "optional": bool(line[3]) if len(line) > 3 else False,
            }
            for line in lines
        ],
    )


class UnknownNutritionTests(unittest.TestCase):
    """B1 step 4: unknown kcal / protein stay None (JSON null), each macro
    is scored on its own (unknown = relative error 1, known as before), the
    proposal carries a note, the UI data never turns unknown into 0."""

    MONDAY = "2030-01-14"

    def setUp(self):
        reset_database()
        db.mark_setup_completed()

    def candidate(self, recipe_id: int) -> solver.Candidate:
        return next(c for c in solver._load_candidates() if c.id == recipe_id)

    def details(self, recipe_id: int, *, kcal_target=600, protein_target=40):
        return solver._score_details(
            self.candidate(recipe_id),
            slot_target_kcal=kcal_target, slot_target_protein=protein_target,
            days_since_cook=9999,
            is_weekday=True,
        )

    @staticmethod
    def head_macro_fit(kcal, protein_g, *, kcal_target=600, protein_target=40):
        """HEAD's formula, with HEAD's `or 0` substitution for unknown."""
        fit_kcal = abs((kcal or 0) - kcal_target) / max(1, kcal_target)
        fit_prot = abs((protein_g or 0) - protein_target) / max(1, protein_target)
        return (fit_kcal**2 + fit_prot**2) ** 0.5

    # --- loading ----------------------------------------------------------

    def test_null_macros_load_as_none(self):
        both = make_recipe_with_nutrition("Test plain broth", [("Water", None, None)])
        kcal_only = make_recipe_with_nutrition("Test tofu bowl", [("Tofu", None, 24.0)])
        protein_only = make_recipe_with_nutrition("Test rice bowl", [("Rice", 520.0, None)])
        self.assertIsNone(self.candidate(both).kcal)
        self.assertIsNone(self.candidate(both).protein_g)
        self.assertIsNone(self.candidate(kcal_only).kcal)
        self.assertEqual(self.candidate(kcal_only).protein_g, 12.0)
        self.assertEqual(self.candidate(protein_only).kcal, 260.0)
        self.assertIsNone(self.candidate(protein_only).protein_g)

    def test_item_nutrition_for_each_unknown_case(self):
        kcal_only = make_recipe_with_nutrition("Test tofu bowl", [("Tofu", None, 24.0)])
        protein_only = make_recipe_with_nutrition("Test rice bowl", [("Rice", 520.0, None)])
        both = make_recipe_with_nutrition("Test plain broth", [("Water", None, None)])
        cases = {
            kcal_only: {"kcal": None, "protein_g": 24,
                        "nutrition_note": "nutrition unknown"},
            protein_only: {"kcal": 520, "protein_g": None,
                           "nutrition_note": "nutrition unknown"},
            both: {"kcal": None, "protein_g": None,
                   "nutrition_note": "nutrition unknown"},
        }
        for rid, expected in cases.items():
            self.assertEqual(
                solver._item_nutrition(self.candidate(rid), 2.0), expected
            )
        # No saved recipe (e.g. a kept row whose recipe is archived).
        self.assertEqual(
            solver._item_nutrition(None, 1.0),
            {"kcal": None, "protein_g": None,
             "nutrition_note": "nutrition unknown"},
        )

    def test_optional_line_without_kcal_counts_as_incomplete(self):
        # recipes.kcal sums optional lines too (compute_totals), so an
        # optional line with no kcal makes the total a subtotal: counted in
        # both n and m.
        rid = make_recipe_with_nutrition(
            "Test rice bowl",
            [("Rice", 900.0, 30.0), ("Chilli flakes", None, None, True)],
        )
        optional = db._conn().execute(
            "SELECT optional FROM recipe_ingredients WHERE recipe_id = ? "
            "ORDER BY position", (rid,),
        ).fetchall()
        self.assertEqual([row["optional"] for row in optional], [0, 1])
        self.assertEqual(
            solver._item_nutrition(self.candidate(rid), 1.0),
            {"kcal": 450, "protein_g": 15,
             "nutrition_note": "nutrition incomplete (1 of 2 ingredients)"},
        )

    # --- scoring, each macro on its own ----------------------------------

    def test_kcal_unknown_scores_error_one_and_protein_as_before(self):
        rid = make_recipe_with_nutrition("Test tofu bowl", [("Tofu", None, 60.0)])
        # protein 30 g per serving against 40 g: |30 - 40| / 40 = 0.25.
        expected = (1.0**2 + 0.25**2) ** 0.5
        details = self.details(rid)
        self.assertAlmostEqual(details["macro_fit"], expected, places=12)
        self.assertAlmostEqual(
            details["macro_fit"], self.head_macro_fit(None, 30.0), places=12
        )
        # The rest of the score is untouched: never cooked = full rotation bonus.
        self.assertAlmostEqual(details["total"], expected - 0.2, places=12)

    def test_protein_unknown_scores_error_one_and_kcal_as_before(self):
        rid = make_recipe_with_nutrition("Test rice bowl", [("Rice", 900.0, None)])
        # kcal 450 per serving against 600: |450 - 600| / 600 = 0.25.
        expected = (0.25**2 + 1.0**2) ** 0.5
        details = self.details(rid)
        self.assertAlmostEqual(details["macro_fit"], expected, places=12)
        self.assertAlmostEqual(
            details["macro_fit"], self.head_macro_fit(450.0, None), places=12
        )

    def test_both_unknown_score_error_one_each(self):
        rid = make_recipe_with_nutrition("Test plain broth", [("Water", None, None)])
        details = self.details(rid)
        self.assertAlmostEqual(details["macro_fit"], 2 ** 0.5, places=12)
        self.assertAlmostEqual(
            details["macro_fit"], self.head_macro_fit(None, None), places=12
        )

    def test_unknown_macro_error_does_not_depend_on_serving_count(self):
        rid = make_recipe_with_nutrition("Test tofu bowl", [("Tofu", None, 60.0)])
        details = solver._score_details(
            self.candidate(rid), slot_target_kcal=600, slot_target_protein=40,
            days_since_cook=9999,
            is_weekday=True, serving_count=2.0,
        )
        # protein 30 g x 2 = 60 g against 40 g: 0.5; kcal unknown: 1.
        self.assertAlmostEqual(
            details["macro_fit"], (1.0**2 + 0.5**2) ** 0.5, places=12
        )

    def test_unknown_macro_is_never_a_perfect_fit_for_a_zero_target(self):
        # HEAD's `or 0` made an unknown macro a perfect fit (error 0) for a
        # zero target; it now keeps error 1. A known 0 is still exact.
        unknown = make_recipe_with_nutrition("Test plain broth", [("Water", None, None)])
        zero = make_recipe_with_nutrition("Test still water", [("Water", 0.0, 0.0)])
        self.assertAlmostEqual(
            self.details(unknown, kcal_target=0, protein_target=0)["macro_fit"],
            2 ** 0.5, places=12,
        )
        self.assertEqual(
            self.details(zero, kcal_target=0, protein_target=0)["macro_fit"], 0.0
        )

    def test_full_data_ordering_is_unchanged_from_head(self):
        # Expected values were produced by running HEAD's planner/solver.py
        # (commit 825d108, `kcal=r["kcal"] or 0` and the same _score_details)
        # on this exact fixture: default profile (2000 kcal / 130 g),
        # default slot split and servings, nothing cooked, empty pantry.
        a = make_recipe_with_nutrition(
            "Test porridge", [("Oat flakes", 700.0, 20.0), ("Milk", 300.0, 16.0)]
        )
        b = make_recipe_with_nutrition(
            "Test lentil stew", [("Red lentils", 900.0, 70.0), ("Tomato", 100.0, 4.0)]
        )
        c = make_recipe_with_nutrition(
            "Test frittata", [("Hen eggs", 600.0, 52.0), ("Spinach", 60.0, 6.0)]
        )
        # _score_details totals against 600 kcal / 40 g (HEAD output).
        head_totals = {
            a: 0.37469798831888895,
            b: -0.017235731671155774,
            c: 0.3273755777432246,
        }
        for rid, total in head_totals.items():
            self.assertAlmostEqual(self.details(rid)["total"], total, places=12)
        self.assertEqual(
            sorted(head_totals, key=lambda rid: self.details(rid)["total"]),
            [b, c, a],
        )
        # plan_week picks: day, slot, recipe, score, kcal, protein. Recipes,
        # kcal and protein are HEAD's output, identical. The lunch and
        # dinner scores come from HEAD's scoring formula applied to step
        # 10's running day-balance targets (HEAD scored against the fixed
        # shares: -0.026, 0.472, -1.276, -0.778): breakfast's 330 kcal /
        # 29 g against 400 / 26 and lunch's 500 / 37 against 626 / 38 move
        # the later targets, checked below.
        head_picks = [
            ("2030-01-14", "breakfast", c, 0.01, 330, 29),
            ("2030-01-14", "lunch", b, 0.003, 500, 37),
            ("2030-01-14", "dinner", a, 0.523, 500, 18),
            ("2030-01-15", "breakfast", c, -1.24, 330, 29),
            ("2030-01-15", "lunch", b, -1.247, 500, 37),
            ("2030-01-15", "dinner", a, -0.727, 500, 18),
        ]
        # Without the flagged repeats of B1 step 8, which fill Wednesday on.
        week = solver.plan_week(self.MONDAY, allow_repeats=False)
        plan = week["plan"]
        # The targets the picks were scored against (step 10).
        for day in ("2030-01-14", "2030-01-15"):
            slots = week["targets"][day]["slots"]
            self.assertEqual(
                [(slots[s]["kcal"], slots[s]["protein_g"])
                 for s in ("breakfast", "lunch", "dinner")],
                [(400, 26), (626, 38), (819, 46)], day,
            )
        picks = [
            (day, slot, item["recipe_id"], item["score"],
             item["kcal"], item["protein_g"])
            for day in sorted(plan)
            for slot, item in plan[day].items()
            if item and not item.get("empty")
        ]
        self.assertEqual(picks, head_picks)
        # With the running balance switched off (step 6 targets only), the
        # same picks carry HEAD's own scores.
        with DayBalanceTests.without_running_balance():
            step6 = solver.plan_week(self.MONDAY, allow_repeats=False)["plan"]
        self.assertEqual(
            [
                (day, slot, item["recipe_id"], item["score"],
                 item["kcal"], item["protein_g"])
                for day in sorted(step6)
                for slot, item in step6[day].items()
                if item and not item.get("empty")
            ],
            [
                ("2030-01-14", "breakfast", c, 0.01, 330, 29),
                ("2030-01-14", "lunch", b, -0.026, 500, 37),
                ("2030-01-14", "dinner", a, 0.472, 500, 18),
                ("2030-01-15", "breakfast", c, -1.24, 330, 29),
                ("2030-01-15", "lunch", b, -1.276, 500, 37),
                ("2030-01-15", "dinner", a, -0.778, 500, 18),
            ],
        )
        # The default path (repeats on, B1 step 8) leaves Monday and Tuesday
        # as they were: repeats only fill Wednesday on.
        default = solver.plan_week(self.MONDAY)["plan"]
        self.assertEqual(
            [
                (day, slot, item["recipe_id"], item["score"],
                 item["kcal"], item["protein_g"])
                for day in ("2030-01-14", "2030-01-15")
                for slot, item in default[day].items()
                if item and not item.get("empty")
            ],
            head_picks,
        )
        self.assertTrue(all(
            not item.get("repeat")
            for day in ("2030-01-14", "2030-01-15")
            for item in default[day].values()
        ))
        self.assertTrue(any(
            item.get("repeat")
            for slots in default.values() for item in slots.values()
        ))
        # Full data: no nutrition note.
        self.assertTrue(all(
            item["nutrition_note"] is None
            for slots in plan.values() for item in slots.values()
                if item and not item.get("empty")
        ))

    def test_unknown_recipe_ranks_as_with_head_substitution(self):
        # The plan_week ranking of a full recipe against unknown ones is what
        # HEAD's `or 0` produced: every unknown macro costs exactly 1.
        full = make_recipe_with_nutrition("Test porridge", [("Oat flakes", 1000.0, 36.0)])
        kcal_unknown = make_recipe_with_nutrition("Test tofu bowl", [("Tofu", None, 60.0)])
        both_unknown = make_recipe_with_nutrition("Test plain broth", [("Water", None, None)])
        order = sorted(
            [full, kcal_unknown, both_unknown],
            key=lambda rid: self.details(rid)["total"],
        )
        head_order = sorted(
            [(full, 500.0, 18.0), (kcal_unknown, None, 30.0),
             (both_unknown, None, None)],
            key=lambda t: self.head_macro_fit(t[1], t[2]),
        )
        self.assertEqual(order, [t[0] for t in head_order])

    # --- proposal payload and commit -------------------------------------

    def client_and_headers(self):
        client = flask_app.test_client()
        token = client.get("/api/csrf-token").get_json()["csrf_token"]
        return client, {
            "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token,
        }

    def test_proposal_carries_null_and_note_and_commits(self):
        unknown = make_recipe_with_nutrition("Test plain broth", [("Water", None, None)])
        partial = make_recipe_with_nutrition(
            "Test rice bowl", [("Rice", 900.0, 30.0), ("Mystery sauce", None, None)]
        )
        full = make_recipe_with_nutrition("Test porridge", [("Oat flakes", 1000.0, 36.0)])
        client, headers = self.client_and_headers()
        response = client.post(
            "/api/plan/week/proposal", json={"start": self.MONDAY},
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        proposal = response.get_json()
        by_recipe = {}
        for slots in proposal["plan"].values():
            for item in slots.values():
                if item and not item.get("empty"):
                    by_recipe.setdefault(item["recipe_id"], item)
        self.assertEqual(set(by_recipe), {unknown, partial, full})

        item = by_recipe[unknown]
        self.assertIn("kcal", item)
        self.assertIsNone(item["kcal"])
        self.assertIn("protein_g", item)
        self.assertIsNone(item["protein_g"])
        self.assertEqual(item["nutrition_note"], "nutrition unknown")

        item = by_recipe[partial]
        self.assertEqual(item["kcal"], 450)         # the known subtotal
        self.assertEqual(item["protein_g"], 15)
        self.assertEqual(
            item["nutrition_note"], "nutrition incomplete (1 of 2 ingredients)"
        )

        item = by_recipe[full]
        self.assertEqual((item["kcal"], item["protein_g"]), (500, 18))
        self.assertIsNone(item["nutrition_note"])

        # Commit works with a null-nutrition pick.
        response = client.post(
            "/api/plan/week/commit",
            json={
                "proposal_id": proposal["proposal_id"],
                "expected_version": proposal["expected_version"],
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        saved = {
            row["recipe_id"] for row in db._conn().execute(
                "SELECT recipe_id FROM meal_plan WHERE date >= ? AND date < ?",
                (self.MONDAY, "2030-01-21"),
            ).fetchall()
        }
        self.assertIn(unknown, saved)
        # The saved week (Week page data) shows null, not 0, for unknown.
        week = response.get_json()["plan"]
        cells = [
            cell for slots in week.values() for cell in slots.values()
            if cell and cell["recipe_id"] == unknown
        ]
        self.assertTrue(cells)
        self.assertTrue(all(cell["kcal"] is None for cell in cells))
        self.assertTrue(all(
            cell["kcal"] == 500 for slots in week.values()
            for cell in slots.values() if cell and cell["recipe_id"] == full
        ))

    def test_preserved_row_with_unknown_recipe_carries_null(self):
        unknown = make_recipe_with_nutrition("Test plain broth", [("Water", None, None)])
        make_recipe_with_nutrition("Test porridge", [("Oat flakes", 1000.0, 36.0)])
        db._conn().execute(
            "INSERT INTO meal_plan (date, slot, recipe_id, servings, status, "
            "is_training_day, origin, locked, version) "
            "VALUES (?, 'dinner', ?, 2, 'planned', 0, 'manual', 1, 1)",
            (self.MONDAY, unknown),
        )
        item = solver.plan_week(self.MONDAY)["plan"][self.MONDAY]["dinner"]
        self.assertTrue(item["preserved"])
        self.assertIsNone(item["kcal"])
        self.assertIsNone(item["protein_g"])
        self.assertEqual(item["nutrition_note"], "nutrition unknown")



# Tuesday 12:00 UTC is Wednesday 01:00 in Auckland.
WEDNESDAY_INSTANT = datetime(2030, 1, 15, 12, 0, tzinfo=timezone.utc)


class DatedPreparedPortionTests(unittest.TestCase):
    """B1 step 5: prepared portions are dated lots (portions, made_on,
    expires_on). Real lots are active batches, usable from the household's
    today until expires_on; a fresh pick on day d adds a virtual lot usable
    from d + 1, expiring on d + prepared_shelf_life_days. Earliest expiry is
    drawn first, and get_shopping allocates lots to rows by date."""

    MONDAY = "2030-01-14"
    DAYS = [date(2030, 1, 14) + timedelta(days=n) for n in range(7)]
    MON, TUE, WED, THU, FRI, SAT, SUN = DAYS

    def setUp(self):
        reset_database()
        db.mark_setup_completed()
        db.kv_set("timezone", HOUSEHOLD_ZONE)
        # Household today: Monday 2030-01-14 (UTC is still Sunday).
        self.clock = mock.patch.object(clock, "_utcnow", return_value=INSTANT)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.assertEqual(clock.today(), self.MON)
        self._events = 0

    # --- helpers ---------------------------------------------------------

    def make_recipe(self, name: str, *, servings: int, total_time_min=None,
                    grams: float = 100) -> int:
        return recipes_dao.create(
            name=name, name_it=None, source="manual", source_url=None,
            servings=servings, total_time_min=total_time_min,
            active_time_min=None, difficulty=None, cuisine=None,
            meal_slot=None, equipment=[], steps=["Cook it."], notes=None,
            ingredients=[{
                "display_name": f"{name} base", "quantity": grams,
                "unit": "g",
            }],
        )

    def add_batch(self, recipe_id: int, portions: float, expires_on: date,
                  *, frozen: bool = False) -> None:
        self._events += 1
        with db.tx() as c:
            event = c.execute(
                "INSERT INTO cook_events "
                "(event_key, date, slot, recipe_id, servings, cooked_at) "
                "VALUES (?, ?, 'dinner', ?, 1, ?)",
                # One cook event per (date, slot): a past day per batch.
                (f"test-lot-{self._events}",
                 (self.MON - timedelta(days=self._events)).isoformat(),
                 recipe_id, prepared._now()),
            ).lastrowid
            prepared.create_batch(
                c, recipe_id=recipe_id, source_cook_event_id=event,
                portions_total=portions, portions_remaining=portions,
                frozen=frozen, expires_on=expires_on.isoformat(),
            )

    def plan_rows(self, recipe_id: int, *,
                  allow_repeats: bool = True) -> dict[date, list[bool]]:
        """Day -> uses_prepared of each pick of the recipe that day."""
        plan = solver.plan_week(
            self.MONDAY, allow_repeats=allow_repeats
        )["plan"]
        out: dict[date, list[bool]] = {}
        for day, slots in plan.items():
            for item in slots.values():
                if item and item["recipe_id"] == recipe_id:
                    out.setdefault(date.fromisoformat(day), []).append(
                        item["uses_prepared"]
                    )
        return out

    def add_row(self, day: date, recipe_id: int, *, slot: str = "dinner",
                servings: float = 1) -> None:
        db._conn().execute(
            "INSERT INTO meal_plan (date, slot, recipe_id, servings, status, "
            "is_training_day, origin, locked, version) "
            "VALUES (?, ?, ?, ?, 'planned', 0, 'manual', 0, 1)",
            (day.isoformat(), slot, recipe_id, servings),
        )

    def shopping_grams(self, name: str) -> float:
        """Missing quantity of the ingredient on the shopping list, 0 if
        absent."""
        response = flask_app.test_client().get(
            f"/api/shopping?start={self.MONDAY}"
        )
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        for items in response.get_json()["aisles"].values():
            for item in items:
                if item["display_name"] == f"{name} base":
                    self.assertEqual(item["unit"], "g")
                    return item["missing"]
        return 0

    # --- the lot model ----------------------------------------------------

    def test_lots_are_drawn_chilled_first_then_earliest_expiry(self):
        # consume()'s order: chilled before frozen, then earliest expiry,
        # no expiry last.
        frozen = prepared.Lot(1, self.MON, self.MON, self.MON, frozen=True)
        no_expiry = prepared.Lot(1, self.MON, None, self.MON)
        late = prepared.Lot(1, self.MON, self.FRI, self.MON)
        early = prepared.Lot(1, self.MON, self.TUE, self.MON)
        lots = prepared.Lots([frozen, no_expiry, late, early])
        self.assertEqual(lots.available_on(self.MON), 4)
        taken = lots.draw(self.MON, 1.5)
        self.assertEqual([(lot, n) for lot, n in taken],
                         [(early, 1), (late, 0.5)])
        self.assertEqual(lots.draw(self.MON, 1.5),
                         [(late, 0.5), (no_expiry, 1)])
        self.assertEqual(lots.draw(self.MON, 1), [(frozen, 1)])
        # All or nothing: nothing left, a portion is not taken.
        with self.assertRaises(ValueError):
            lots.draw(self.MON, 1)

    def test_lot_boundaries(self):
        virtual = prepared.Lots()
        lot = virtual.add_fresh(self.MON, 5, shelf_life=2)
        self.assertEqual((lot.made_on, lot.usable_from, lot.expires_on),
                         (self.MON, self.TUE, self.WED))
        # Not on the day of the cook, then up to and including expires_on.
        self.assertEqual(
            [virtual.available_on(day) for day in self.DAYS[:4]],
            [0, 5, 5, 0],
        )
        self.assertIsNone(virtual.add_fresh(self.MON, 0, shelf_life=2))
        same_day = prepared.Lots()
        lot = same_day.add_fresh(self.MON, 5, shelf_life=2,
                                 usable_from=self.MON)
        self.assertEqual((lot.usable_from, lot.expires_on),
                         (self.MON, self.WED))
        self.assertEqual(
            [same_day.available_on(day) for day in self.DAYS[:4]],
            [5, 5, 5, 0],
        )
        real = prepared.Lot(2, self.MON, self.TUE, usable_from=self.MON)
        self.assertEqual(
            [real.usable_on(day) for day in self.DAYS[:3]],
            [True, True, False],
        )

    def test_batch_timestamps_follow_the_patched_clock(self):
        rid = self.make_recipe("Test soup", servings=4)
        with db.tx() as c:
            event = c.execute(
                "INSERT INTO cook_events "
                "(event_key, date, slot, recipe_id, servings, cooked_at) "
                "VALUES ('test-made', ?, 'dinner', ?, 1, ?)",
                (self.MON.isoformat(), rid, prepared._now()),
            ).lastrowid
            batch = prepared.create_batch(
                c, recipe_id=rid, source_cook_event_id=event,
                portions_total=3, portions_remaining=3,
            )
        self.assertEqual(batch["prepared_at"], INSTANT.isoformat())
        # Made on household Monday (UTC Sunday): 4 days of shelf life.
        self.assertEqual(batch["expires_on"], "2030-01-18")
        (lot,) = prepared.real_lots()[rid].lots
        self.assertEqual((lot.made_on, lot.usable_from), (self.MON, self.MON))

    def test_real_lots_come_from_active_batches(self):
        rid = self.make_recipe("Test soup", servings=4)
        self.add_batch(rid, 3, self.TUE)
        self.add_batch(rid, 2, self.SUN - timedelta(days=7))   # expired
        lots = prepared.real_lots()[rid]
        self.assertEqual(
            sorted((lot.portions, lot.expires_on, lot.usable_from)
                   for lot in lots.lots),
            [(2, self.SUN - timedelta(days=7), self.MON),
             (3, self.TUE, self.MON)],
        )
        self.assertTrue(all(lot.batch_id for lot in lots.lots))
        self.assertEqual(lots.available_on(self.MON), 3)
        self.assertEqual(lots.available_on(self.WED), 0)

    # --- the planner -------------------------------------------------------

    def test_fresh_pick_monday_covers_tuesday_and_wednesday_only(self):
        # Plan check: yield 6, shelf life 2. A favourite (bypass "always")
        # so rotation does not hide what expiry decides.
        db.kv_set("prepared_shelf_life_days", 2)
        db.kv_set("favorites_bypass_mode", "always")
        rid = self.make_recipe("Test chili", servings=6)
        db.update_preferences(favorites=[rid])
        self.assertEqual(self.plan_rows(rid), {
            self.MON: [False],            # cooked fresh, 5 portions left
            self.TUE: [True],             # usable from Monday + 1
            self.WED: [True],             # Monday + 2: last usable day
            self.THU: [False],            # expired: cooked fresh again
            self.FRI: [True],
            self.SAT: [True],
            self.SUN: [False],
        })

    def test_fresh_pick_without_favourite_is_not_planned_after_expiry(self):
        db.kv_set("prepared_shelf_life_days", 2)
        rid = self.make_recipe("Test chili", servings=6)
        # Without the flagged repeat (B1 step 8), which cooks it again
        # on Thursday.
        self.assertEqual(self.plan_rows(rid, allow_repeats=False), {
            self.MON: [False], self.TUE: [True], self.WED: [True],
        })

    def test_real_batch_expiring_tuesday_is_not_planned_for_thursday(self):
        # Too slow to cook on any day: it can only be planned from portions.
        rid = self.make_recipe("Test roast", servings=6, total_time_min=999)
        self.add_batch(rid, 6, self.TUE)
        self.assertEqual(self.plan_rows(rid),
                         {self.MON: [True], self.TUE: [True]})

    def test_planner_shopping_and_cook_draw_in_one_order(self):
        # A frozen portion expiring Monday and a chilled one expiring
        # Friday. The cook (consume) takes the chilled one first, so the
        # frozen one expires unused: Tuesday has nothing. The planner and
        # shopping must count the same way.
        rid = self.make_recipe("Test roast", servings=2, total_time_min=999)
        self.add_batch(rid, 1, self.MON, frozen=True)
        self.add_batch(rid, 1, self.FRI)
        self.assertEqual(self.plan_rows(rid), {self.MON: [True]})
        self.add_row(self.MON, rid)
        self.assertEqual(self.shopping_grams("Test roast"), 0)
        self.add_row(self.TUE, rid)
        self.assertEqual(self.shopping_grams("Test roast"), 100)
        # The cook on Monday takes the chilled batch, as counted.
        with db.tx() as c:
            event = c.execute(
                "INSERT INTO cook_events "
                "(event_key, date, slot, recipe_id, servings, cooked_at) "
                "VALUES ('test-eat', ?, 'dinner', ?, 1, ?)",
                (self.MON.isoformat(), rid, prepared._now()),
            ).lastrowid
            taken = prepared.consume(
                c, recipe_id=rid, portions=1, cook_event_id=event,
            )
        self.assertEqual([(t["frozen"], t["expires_on"]) for t in taken],
                         [(False, self.FRI.isoformat())])

    def test_planner_draws_earliest_expiry_first(self):
        rid = self.make_recipe("Test roast", servings=6, total_time_min=999)
        self.add_batch(rid, 1, self.FRI)
        self.add_batch(rid, 1, self.MON)
        # Monday takes the portion expiring Monday, Tuesday the other one.
        # Latest first would leave only Monday.
        self.assertEqual(self.plan_rows(rid),
                         {self.MON: [True], self.TUE: [True]})

    def test_household_clock_sets_today_for_real_lots(self):
        rid = self.make_recipe("Test roast", servings=6, total_time_min=999)
        self.add_batch(rid, 6, self.FRI)
        self.clock.stop()
        with mock.patch.object(clock, "_utcnow",
                               return_value=WEDNESDAY_INSTANT):
            # UTC says Tuesday; the household says Wednesday.
            self.assertEqual(clock.today(), self.WED)
            rows = self.plan_rows(rid)
            self.assertEqual(rows, {self.WED: [True], self.THU: [True],
                                    self.FRI: [True]})
            # Shopping: Thursday is covered, Saturday is past expiry.
            self.add_row(self.THU, rid)
            self.assertEqual(self.shopping_grams("Test roast"), 0)
            self.add_row(self.SAT, rid)
            self.assertEqual(self.shopping_grams("Test roast"), 100)
        self.clock.start()

    def test_prepared_portions_still_obey_allergies(self):
        rid = recipes_dao.create(
            name="Test stew", name_it=None, source="manual", source_url=None,
            servings=6, total_time_min=999, active_time_min=None,
            difficulty=None, cuisine=None, meal_slot=None, equipment=[],
            steps=["Cook it."], notes=None,
            ingredients=[{"display_name": "Sesame oil", "quantity": 1,
                          "unit": "piece"}],
        )
        self.add_batch(rid, 6, self.SUN)
        self.assertTrue(self.plan_rows(rid))
        db.update_preferences(allergies=["sesame"])
        self.assertEqual(self.plan_rows(rid), {})

    # --- shopping ----------------------------------------------------------

    def test_shopping_thursday_row_after_tuesday_expiry_produces_demand(self):
        rid = self.make_recipe("Test roast", servings=2)
        self.add_batch(rid, 6, self.TUE)
        self.add_row(self.MON, rid)
        self.add_row(self.TUE, rid)
        # Both rows are on days the batch covers: nothing to buy.
        self.assertEqual(self.shopping_grams("Test roast"), 0)
        # One subtraction (6 portions - 3 servings) would also say nothing.
        self.add_row(self.THU, rid)
        self.assertEqual(self.shopping_grams("Test roast"), 100)

    def test_shopping_allocates_earliest_expiry_first(self):
        rid = self.make_recipe("Test roast", servings=2)
        self.add_batch(rid, 1, self.FRI)
        self.add_batch(rid, 1, self.MON)
        self.add_row(self.MON, rid)
        self.add_row(self.TUE, rid)
        self.assertEqual(self.shopping_grams("Test roast"), 0)
        self.add_row(self.WED, rid)
        self.assertEqual(self.shopping_grams("Test roast"), 100)

    def test_shopping_fresh_surplus_expires_too(self):
        db.kv_set("prepared_shelf_life_days", 2)
        rid = self.make_recipe("Test chili", servings=6)
        for day in (self.MON, self.TUE, self.WED):
            self.add_row(day, rid)
        # One batch: Monday's surplus covers Tuesday and Wednesday.
        self.assertEqual(self.shopping_grams("Test chili"), 100)
        # Thursday is past that surplus: a second batch, though 4 servings
        # fit in one batch of 6.
        self.add_row(self.THU, rid)
        self.assertEqual(self.shopping_grams("Test chili"), 200)

    def test_shopping_partial_cover_cooks_the_whole_row_fresh(self):
        # As a cook does (meal_service.patch_slot): a row the lots cannot
        # cover is cooked fresh and leaves the lots for a later row.
        db.kv_set("prepared_shelf_life_days", 1)
        rid = self.make_recipe("Test roast", servings=2)
        self.add_batch(rid, 1, self.SUN)
        self.add_row(self.MON, rid, servings=2)
        # One portion cannot serve two: Monday is one fresh batch.
        self.assertEqual(self.shopping_grams("Test roast"), 100)
        # Wednesday eats the real portion, still whole.
        self.add_row(self.WED, rid, servings=1)
        self.assertEqual(self.shopping_grams("Test roast"), 100)

    def test_shopping_same_day_surplus_serves_a_later_meal(self):
        # As at HEAD: one batch of 4 serves lunch and dinner on Monday.
        rid = self.make_recipe("Test stew", servings=4)
        self.add_row(self.MON, rid, slot="lunch")
        self.add_row(self.MON, rid, slot="dinner")
        self.assertEqual(self.shopping_grams("Test stew"), 100)

    def test_shopping_surplus_when_servings_exceed_yield(self):
        # Monday eats 3 of a yield-2 recipe: two batches to buy, but a cook
        # makes 3 servings (meal_service: max(yield, servings)), leaving no
        # surplus for Tuesday, which needs a third batch.
        rid = self.make_recipe("Test stew", servings=2)
        self.add_row(self.MON, rid, servings=3)
        self.assertEqual(self.shopping_grams("Test stew"), 200)
        self.add_row(self.TUE, rid, servings=1)
        self.assertEqual(self.shopping_grams("Test stew"), 300)

    def test_shopping_scaled_cooks_round_up_once(self):
        # A cook scales exactly (meal_service: max(yield, servings)):
        # 1.5 + 1.5 batches is 3 to buy, as at HEAD, not 2 + 2.
        rid = self.make_recipe("Test stew", servings=2)
        self.add_row(self.MON, rid, servings=3)
        self.add_row(self.FRI, rid, servings=3)
        self.assertEqual(self.shopping_grams("Test stew"), 300)

    def test_shopping_walks_rows_in_date_and_slot_order(self):
        db.kv_set("prepared_shelf_life_days", 2)
        rid = self.make_recipe("Test chili", servings=6)
        # Saved out of order: Monday's surplus still covers Wednesday.
        self.add_row(self.WED, rid)
        self.add_row(self.MON, rid)
        self.assertEqual(self.shopping_grams("Test chili"), 100)

    def test_shopping_walks_a_day_in_meal_order(self):
        rid = self.make_recipe("Test roast", servings=2)
        self.add_batch(rid, 2, self.MON)
        self.add_row(self.MON, rid, slot="dinner", servings=1)
        self.add_row(self.MON, rid, slot="lunch", servings=2)
        self.add_row(self.TUE, rid, slot="lunch", servings=1)
        # Lunch eats the 2 portions; dinner is cooked fresh and its surplus
        # serves Tuesday. Dinner first (alphabetical) would leave Tuesday
        # with an expired portion and buy a second batch.
        self.assertEqual(self.shopping_grams("Test roast"), 100)


def household_instant(day: date) -> datetime:
    """01:00 on `day` in Auckland (NZDT, UTC+13): UTC is still the day
    before, so a test only passes if the planner uses the household date."""
    return datetime(day.year, day.month, day.day, 12, 0,
                    tzinfo=timezone.utc) - timedelta(days=1)


class PastDaysAndPlannerSlotsTests(unittest.TestCase):
    """B1 step 6: the planner never plans the past, fills only the slots
    `planner_slots` lists, keeps every row it does not plan (never emitting
    a slot as None), and spreads a switched-off slot's share over the
    day's planned slots [owner O8]."""

    MONDAY = "2030-01-14"
    DAYS = [date(2030, 1, 14) + timedelta(days=n) for n in range(7)]
    MON, TUE, WED, THU, FRI, SAT, SUN = DAYS
    ALL_SLOTS = list(solver.SLOTS)
    LUNCH_DINNER = {day: ["lunch", "dinner"] for day in solver.DAY_OF_WEEK}

    def setUp(self):
        reset_database()
        db.mark_setup_completed()
        db.kv_set("timezone", HOUSEHOLD_ZONE)
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {
            "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token,
        }
        self.set_today(self.MON)

    # --- helpers ---------------------------------------------------------

    def set_today(self, day: date) -> None:
        self.set_instant(household_instant(day))
        self.assertEqual(clock.today(), day)

    def set_instant(self, instant: datetime) -> None:
        if getattr(self, "_clock", None):
            self._clock.stop()
        self._clock = mock.patch.object(clock, "_utcnow", return_value=instant)
        self._clock.start()
        self.addCleanup(self._clock.stop)

    def rewrite_payload(self, proposal_id: str, change) -> None:
        """Tamper with a stored proposal: change(payload) edits it in place."""
        stored = db._conn().execute(
            "SELECT payload_json FROM plan_proposals WHERE id = ?",
            (proposal_id,),
        ).fetchone()
        payload = json.loads(stored["payload_json"])
        change(payload)
        db._conn().execute(
            "UPDATE plan_proposals SET payload_json = ? WHERE id = ?",
            (json.dumps(payload), proposal_id),
        )

    def commit_response(self, proposal: dict):
        return self.client.post(
            "/api/plan/week/commit",
            json={"proposal_id": proposal["proposal_id"],
                  "expected_version": proposal["expected_version"]},
            headers=self.headers,
        )

    def make_meal(self, name: str, *, kcal: float = 500, protein: float = 30,
                  servings: int = 1, meal_slot=None,
                  total_time_min=None) -> int:
        """kcal / protein per serving."""
        return recipes_dao.create(
            name=name, name_it=None, source="manual", source_url=None,
            servings=servings, total_time_min=total_time_min,
            active_time_min=None, difficulty=None, cuisine=None,
            meal_slot=meal_slot, equipment=[], steps=["Cook it."],
            notes=None,
            ingredients=[{
                "display_name": f"{name} base", "quantity": 100,
                "unit": "g", "kcal": kcal * servings,
                "protein_g": protein * servings,
            }],
        )

    def add_row(self, day: date, slot: str, recipe_id, *,
                origin: str = "planner", locked: int = 0,
                status: str = "planned", servings: float = 1,
                training: int = 0) -> None:
        db._conn().execute(
            "INSERT INTO meal_plan (date, slot, recipe_id, servings, status, "
            "is_training_day, origin, locked, version) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (day.isoformat(), slot, recipe_id, servings, status, training,
             origin, locked),
        )

    def rows(self) -> dict[tuple[str, str], tuple]:
        return {
            (row["date"], row["slot"]): (
                row["recipe_id"], row["servings"], row["status"],
                row["origin"], row["locked"], row["version"],
                row["cooked_at"], row["is_training_day"],
            )
            for row in db._conn().execute("SELECT * FROM meal_plan")
        }

    def patch_slots(self, value):
        return self.client.patch(
            "/api/settings/kv/planner_slots",
            json={"value": value}, headers=self.headers,
        )

    def set_slots(self, value) -> None:
        response = self.patch_slots(value)
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))

    def propose(self) -> dict:
        response = self.client.post(
            "/api/plan/week/proposal", json={"start": self.MONDAY},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        return response.get_json()

    def commit(self, proposal: dict) -> dict:
        response = self.client.post(
            "/api/plan/week/commit",
            json={"proposal_id": proposal["proposal_id"],
                  "expected_version": proposal["expected_version"]},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        return response.get_json()

    def fillers(self, n: int = 12) -> list[int]:
        return [self.make_meal(f"Test filler {i}") for i in range(n)]

    def assert_no_falsy_slot(self, proposal: dict) -> None:
        for day, slots in proposal["plan"].items():
            for slot, item in slots.items():
                self.assertIn(slot, solver.SLOTS)
                self.assertIsInstance(item, dict, f"{day} {slot}")
                self.assertTrue(item, f"{day} {slot}")

    # --- the past ----------------------------------------------------------

    def test_wednesday_commit_keeps_monday_row_and_monday_lends_nothing(self):
        # Plan check. Yield 6, shelf life 4: were Monday re-planned (or did
        # its row lend portions), Thursday could eat Monday's surplus.
        db.kv_set("prepared_shelf_life_days", 4)
        batch = self.make_meal("Test chili", servings=6)
        self.fillers(24)
        self.add_row(self.MON, "dinner", batch)       # planner-made
        self.set_today(self.WED)
        before = self.rows()[(self.MON.isoformat(), "dinner")]

        proposal = self.propose()
        self.assert_no_falsy_slot(proposal)
        monday = proposal["plan"][self.MON.isoformat()]
        # Empty past slots are omitted; the row is kept as "past". (The
        # API sorts JSON keys, so slots are compared as sets.)
        self.assertEqual(set(monday), {"dinner"})
        self.assertTrue(monday["dinner"]["preserved"])
        self.assertEqual(monday["dinner"]["preserve_reason"], "past")
        self.assertEqual(proposal["plan"][self.TUE.isoformat()], {})
        self.assertIn(
            {"date": self.MON.isoformat(), "slot": "dinner",
             "reason": "past"},
            proposal["conflicts"],
        )
        self.assertNotIn(self.MON.isoformat(), proposal["targets"])
        self.assertNotIn(self.TUE.isoformat(), proposal["targets"])
        # Monday supplies no prepared portions to any later day.
        for day, slots in proposal["plan"].items():
            for item in slots.values():
                if day > self.MON.isoformat():
                    self.assertNotEqual(item["recipe_id"], batch, day)
                    self.assertFalse(item.get("uses_prepared"), day)

        self.commit(proposal)
        after = self.rows()
        self.assertEqual(after[(self.MON.isoformat(), "dinner")], before)
        self.assertEqual(
            {key for key in after if key[0] < self.WED.isoformat()},
            {(self.MON.isoformat(), "dinner")},
        )
        # Today and later are planned.
        for day in self.DAYS[2:]:
            self.assertIn((day.isoformat(), "dinner"), after)

    def test_past_rows_are_kept_as_past_whatever_made_them(self):
        meals = self.fillers(4)
        self.add_row(self.MON, "breakfast", meals[0], status="cooked")
        self.add_row(self.MON, "lunch", meals[1], locked=1)
        self.add_row(self.TUE, "dinner", meals[2], origin="manual",
                     training=1)
        self.add_row(self.TUE, "snack", None)              # placeholder
        self.set_today(self.WED)
        before = self.rows()
        proposal = solver.create_proposal(self.MONDAY, preserve_manual=False)
        plan = proposal["plan"]
        self.assertEqual(list(plan[self.MON.isoformat()]),
                         ["breakfast", "lunch"])
        self.assertEqual(list(plan[self.TUE.isoformat()]), ["dinner", "snack"])
        for day in (self.MON, self.TUE):
            for item in plan[day.isoformat()].values():
                self.assertTrue(item["preserved"])
                self.assertEqual(item["preserve_reason"], "past")
        solver.commit_proposal(proposal["proposal_id"],
                               proposal["expected_version"])
        after = self.rows()
        # Every past row unchanged, its training flag included (commit's
        # per-date training sync leaves the past alone too).
        for key, row in before.items():
            self.assertEqual(after[key], row)

    def test_commit_never_writes_or_clears_the_past(self):
        # Even a proposal that names past slots (made before midnight, or
        # an older payload) leaves them alone; None never clears a slot.
        meals = self.fillers(4)
        self.add_row(self.MON, "dinner", meals[0])
        self.add_row(self.MON, "lunch", meals[1])
        self.add_row(self.THU, "dinner", meals[2])
        self.add_row(self.FRI, "dinner", meals[3])
        self.set_today(self.WED)
        before = self.rows()
        proposal = solver.create_proposal(self.MONDAY)
        stored = db._conn().execute(
            "SELECT payload_json FROM plan_proposals WHERE id = ?",
            (proposal["proposal_id"],),
        ).fetchone()
        payload = json.loads(stored["payload_json"])
        payload["plan"][self.MON.isoformat()] = {
            "dinner": None,
            "lunch": {"empty": True, "recipe_id": None, "preserved": False},
            "breakfast": {"recipe_id": meals[3], "servings": 1,
                          "preserved": False},
        }
        payload["plan"][self.THU.isoformat()]["dinner"] = None
        payload["plan"][self.FRI.isoformat()]["dinner"] = {
            "empty": True, "recipe_id": None, "preserved": False,
        }
        db._conn().execute(
            "UPDATE plan_proposals SET payload_json = ? WHERE id = ?",
            (json.dumps(payload), proposal["proposal_id"]),
        )
        result = solver.commit_proposal(proposal["proposal_id"],
                                        proposal["expected_version"])
        after = self.rows()
        for key in [(self.MON.isoformat(), "dinner"),
                    (self.MON.isoformat(), "lunch"),
                    (self.THU.isoformat(), "dinner")]:
            self.assertEqual(after[key], before[key], key)
        self.assertNotIn((self.MON.isoformat(), "breakfast"), after)
        # An explicit empty item still clears a replaceable future row.
        self.assertNotIn((self.FRI.isoformat(), "dinner"), after)
        self.assertEqual(result["cleared"], 1)

    def test_empty_item_never_clears_a_kept_row(self):
        # A tampered payload asks to clear a cooked, a locked and a manual
        # row (one each): the replaceable guard refuses, nothing changes.
        meals = self.fillers(4)
        kept = {
            "cooked": (self.THU, {"status": "cooked"}),
            "locked": (self.FRI, {"locked": 1}),
            "manual": (self.SAT, {"origin": "manual"}),
        }
        for n, (day, kwargs) in enumerate(kept.values()):
            self.add_row(day, "dinner", meals[n], **kwargs)
        before = self.rows()
        version = solver.plan_version(self.MONDAY)
        for kind, (day, _kwargs) in kept.items():
            with self.subTest(row=kind):
                proposal = solver.create_proposal(self.MONDAY,
                                                  preserve_manual=True)
                self.assertTrue(
                    proposal["plan"][day.isoformat()]["dinner"]["preserved"]
                )

                def clear(payload, day=day):
                    payload["plan"][day.isoformat()]["dinner"] = {
                        "empty": True, "recipe_id": None, "preserved": False,
                    }

                self.rewrite_payload(proposal["proposal_id"], clear)
                response = self.commit_response(proposal)
                self.assertEqual(response.status_code, 409,
                                 response.get_data(as_text=True))
                self.assertTrue(response.get_json()["conflict"])
                with self.assertRaisesRegex(solver.PlanConflictError,
                                            "conflict at"):
                    solver.commit_proposal(proposal["proposal_id"],
                                           proposal["expected_version"])
                self.assertEqual(self.rows(), before)
                self.assertEqual(solver.plan_version(self.MONDAY), version)

    def test_proposal_from_before_midnight_is_stale(self):
        # Made on Tuesday 23:30, committed on Wednesday 00:30 (household
        # time): Tuesday became past after it lent portions to later picks.
        self.fillers(24)
        self.set_instant(datetime(2030, 1, 15, 10, 30, tzinfo=timezone.utc))
        self.assertEqual(clock.today(), self.TUE)
        proposal = self.propose()
        self.assertEqual(proposal["planned_on"], self.TUE.isoformat())
        self.assertIn("dinner", proposal["plan"][self.TUE.isoformat()])
        before = self.rows()
        self.set_instant(datetime(2030, 1, 15, 11, 30, tzinfo=timezone.utc))
        self.assertEqual(clock.today(), self.WED)
        response = self.commit_response(proposal)
        self.assertEqual(response.status_code, 422,
                         response.get_data(as_text=True))
        self.assertEqual(response.get_json()["error"],
                         "proposal expired; generate a new one")
        with self.assertRaisesRegex(solver.ProposalError,
                                    "generate a new one"):
            solver.commit_proposal(proposal["proposal_id"],
                                   proposal["expected_version"])
        self.assertEqual(self.rows(), before)
        # A proposal made on Wednesday commits, and plans no Tuesday.
        self.commit(self.propose())
        self.assertFalse(
            [key for key in self.rows() if key[0] < self.WED.isoformat()]
        )
        # An older payload without the date counts as stale.
        proposal = solver.create_proposal(self.MONDAY)
        self.rewrite_payload(proposal["proposal_id"],
                             lambda payload: payload.pop("planned_on"))
        with self.assertRaisesRegex(solver.ProposalError,
                                    "generate a new one"):
            solver.commit_proposal(proposal["proposal_id"],
                                   proposal["expected_version"])

    # --- slots to plan -------------------------------------------------------

    def test_breakfast_and_snack_off_plans_only_lunch_and_dinner(self):
        # Plan check: no rows in the switched-off slots.
        self.fillers(20)
        self.set_slots(self.LUNCH_DINNER)
        proposal = self.propose()
        self.assert_no_falsy_slot(proposal)
        self.assertEqual(proposal["skipped"], [])
        for day in self.DAYS:
            slots = proposal["plan"][day.isoformat()]
            self.assertEqual(set(slots), {"lunch", "dinner"})
            self.assertTrue(all(item["recipe_id"] for item in slots.values()))
            targets = proposal["targets"][day.isoformat()]
            self.assertEqual((targets["kcal"], targets["protein_g"]),
                             (2000, 130))
            by_slot = targets["slots"]
            # A switched-off slot's base is 0; its share is spread over
            # lunch (0.30) and dinner (0.35) in proportion:
            # 2000 * 0.30 / 0.65 = 923.08, 2000 * 0.35 / 0.65 = 1076.92.
            self.assertEqual(
                {s: (by_slot[s]["base_kcal"], by_slot[s]["base_protein_g"])
                 for s in solver.SLOTS},
                {"breakfast": (0, 0), "lunch": (923, 60),
                 "dinner": (1077, 70), "snack": (0, 0)},
            )
            self.assertEqual(
                by_slot["lunch"]["base_kcal"] + by_slot["dinner"]["base_kcal"],
                2000,
            )
            self.assertIsNone(by_slot["breakfast"]["kcal"])
            self.assertIsNone(by_slot["snack"]["kcal"])
        self.commit(proposal)
        self.assertEqual(
            {slot for _day, slot in self.rows()}, {"lunch", "dinner"}
        )

    def test_switched_off_share_reaches_the_pick(self):
        # Two lunch-only recipes: one fits lunch's own share (600 kcal,
        # 39 g), the other lunch's share once breakfast and snack are off
        # (923 kcal, 60 g). The scored target decides the pick.
        own_share = self.make_meal("Test small lunch", kcal=600, protein=39,
                                   meal_slot="lunch")
        spread_share = self.make_meal("Test big lunch", kcal=923,
                                      protein=60, meal_slot="lunch")
        monday = self.MON.isoformat()
        self.assertEqual(
            solver.plan_week(self.MONDAY)["plan"][monday]["lunch"]["recipe_id"],
            own_share,
        )
        self.set_slots(self.LUNCH_DINNER)
        self.assertEqual(
            solver.plan_week(self.MONDAY)["plan"][monday]["lunch"]["recipe_id"],
            spread_share,
        )

    def test_kept_breakfast_in_switched_off_slot_survives_and_balances(self):
        # Plan check: breakfasts off, a kept 400 kcal breakfast row. Monday
        # also has snacks off (lunch + dinner = day - 400); Tuesday plans
        # snacks (lunch + dinner + snack = day - 400).
        self.fillers(20)
        breakfast = self.make_meal("Test oats", kcal=400, protein=20)
        slots = {day: ["lunch", "dinner", "snack"]
                 for day in solver.DAY_OF_WEEK}
        slots["mon"] = ["lunch", "dinner"]
        self.set_slots(slots)
        self.add_row(self.MON, "breakfast", breakfast)     # planner-made
        self.add_row(self.TUE, "breakfast", breakfast, origin="manual")
        before = self.rows()

        proposal = self.propose()
        self.assert_no_falsy_slot(proposal)
        for day, planned in ((self.MON, ["lunch", "dinner"]),
                             (self.TUE, ["lunch", "dinner", "snack"])):
            items = proposal["plan"][day.isoformat()]
            self.assertEqual(set(items), {"breakfast", *planned})
            self.assertTrue(items["breakfast"]["preserved"])
            self.assertEqual(items["breakfast"]["preserve_reason"],
                             "not planned")
            self.assertEqual(
                (items["breakfast"]["kcal"], items["breakfast"]["protein_g"]),
                (400, 20),
            )
            by_slot = proposal["targets"][day.isoformat()]["slots"]
            self.assertEqual(by_slot["breakfast"]["base_kcal"], 0)
            self.assertEqual(
                sum(by_slot[s]["base_kcal"] for s in planned), 2000
            )
            self.assertEqual(
                sum(by_slot[s]["base_protein_g"] for s in planned), 130
            )
            # The balanced targets, before any pick (step 10's running
            # balance then moves the later ones by each pick's error).
            self.assertEqual(
                sum(by_slot[s]["balanced_kcal"] for s in planned), 2000 - 400
            )
            self.assertEqual(
                sum(by_slot[s]["balanced_protein_g"] for s in planned),
                130 - 20,
            )
        # Monday, in proportion to the shares: 923 - 184.6, 1077 - 215.4.
        monday = proposal["targets"][self.MON.isoformat()]["slots"]
        self.assertEqual(
            (monday["lunch"]["balanced_kcal"],
             monday["dinner"]["balanced_kcal"]),
            (738, 862),
        )

        self.commit(proposal)
        after = self.rows()
        for day in (self.MON, self.TUE):
            key = (day.isoformat(), "breakfast")
            self.assertEqual(after[key], before[key])

    def test_kept_row_balance_reaches_the_pick(self):
        # Breakfasts and snacks off; lunch-only recipes. Without a kept
        # breakfast, lunch's target is its base (923 kcal, 60 g); with a
        # kept 400 kcal / 20 g breakfast it is 738 kcal, 51 g.
        base_fit = self.make_meal("Test big lunch", kcal=923, protein=60,
                                  meal_slot="lunch")
        balanced_fit = self.make_meal("Test lighter lunch", kcal=738,
                                      protein=51, meal_slot="lunch")
        oats = self.make_meal("Test oats", kcal=400, protein=20,
                              meal_slot="breakfast")
        self.set_slots(self.LUNCH_DINNER)
        monday = self.MON.isoformat()
        week = solver.plan_week(self.MONDAY)
        self.assertEqual(week["plan"][monday]["lunch"]["recipe_id"], base_fit)
        self.add_row(self.MON, "breakfast", oats)
        week = solver.plan_week(self.MONDAY)
        self.assertEqual(
            (week["targets"][monday]["slots"]["lunch"]["kcal"],
             week["targets"][monday]["slots"]["lunch"]["protein_g"]),
            (738, 51),
        )
        self.assertEqual(week["plan"][monday]["lunch"]["recipe_id"],
                         balanced_fit)

    def test_kept_unknown_row_gets_no_share_of_the_balance(self):
        # Breakfast off with a kept 400 kcal breakfast; a locked dinner of
        # unknown nutrition. The dinner slot is filled, so the -400 is
        # spread over lunch and snack only (0.30 : 0.15); dinner has no
        # target. Bases: 750, 875, 375 (breakfast's share spread).
        self.fillers(12)
        oats = self.make_meal("Test oats", kcal=400, protein=20)
        unknown = make_recipe_with_nutrition("Test plain broth",
                                             [("Water", None, None)])
        self.set_slots({day: ["lunch", "dinner", "snack"]
                        for day in solver.DAY_OF_WEEK})
        self.add_row(self.MON, "breakfast", oats)
        self.add_row(self.MON, "dinner", unknown, locked=1)
        week = solver.plan_week(self.MONDAY)
        item = week["plan"][self.MON.isoformat()]["dinner"]
        self.assertEqual((item["preserved"], item["kcal"]), (True, None))
        slots = week["targets"][self.MON.isoformat()]["slots"]
        self.assertEqual(
            [slots[s]["base_kcal"] for s in solver.SLOTS], [0, 750, 875, 375]
        )
        self.assertIsNone(slots["dinner"]["kcal"])
        self.assertIsNone(slots["dinner"]["protein_g"])
        self.assertIsNone(slots["dinner"]["balanced_kcal"])
        # -266.7 and -133.3, rounded to sum to -400 (before any pick).
        self.assertEqual(
            (slots["lunch"]["balanced_kcal"], slots["snack"]["balanced_kcal"]),
            (483, 242),
        )
        self.assertEqual(
            slots["lunch"]["balanced_kcal"] + slots["snack"]["balanced_kcal"],
            750 + 375 - 400,
        )

    def test_kept_row_in_a_planned_slot_counts_its_error(self):
        # Every slot planned; a locked 400 kcal dinner (base 700) leaves
        # 300 kcal for breakfast, lunch and snack in proportion.
        self.fillers(20)
        dinner = self.make_meal("Test stew", kcal=400, protein=46)
        self.add_row(self.MON, "dinner", dinner, locked=1)
        targets = solver.plan_week(self.MONDAY)["targets"]
        monday = targets[self.MON.isoformat()]["slots"]
        self.assertEqual(monday["dinner"]["base_kcal"], 700)
        self.assertIsNone(monday["dinner"]["kcal"])
        self.assertEqual(
            {s: monday[s]["balanced_kcal"]
             for s in ("breakfast", "lunch", "snack")},
            # 400 + 92.3, 600 + 138.5, 300 + 69.2 (300 * share / 0.65),
            # rounded to sum exactly: the spare unit goes to the largest
            # fraction.
            {"breakfast": 492, "lunch": 739, "snack": 369},
        )
        # Tuesday has no kept row: balanced = base = the fixed shares.
        tuesday = targets[self.TUE.isoformat()]["slots"]
        self.assertEqual(
            {s: (tuesday[s]["balanced_kcal"], tuesday[s]["balanced_protein_g"])
             for s in solver.SLOTS},
            {"breakfast": (400, 26), "lunch": (600, 39),
             "dinner": (700, 46), "snack": (300, 19)},
        )

    def test_switched_off_slot_keeps_rows_whatever_made_them(self):
        meals = self.fillers(12)
        self.set_slots(self.LUNCH_DINNER)
        self.add_row(self.WED, "breakfast", meals[0])                # planner
        self.add_row(self.WED, "snack", meals[1], origin="manual")
        self.add_row(self.THU, "breakfast", meals[2], locked=1)
        self.add_row(self.THU, "snack", None)                    # placeholder
        before = self.rows()
        proposal = solver.create_proposal(self.MONDAY, preserve_manual=False)
        for day in (self.WED, self.THU):
            items = proposal["plan"][day.isoformat()]
            self.assertEqual(list(items),
                             ["breakfast", "lunch", "dinner", "snack"])
            for slot in ("breakfast", "snack"):
                self.assertTrue(items[slot]["preserved"])
                self.assertEqual(items[slot]["preserve_reason"],
                                 "not planned")
        solver.commit_proposal(proposal["proposal_id"],
                               proposal["expected_version"])
        after = self.rows()
        for key, row in before.items():
            self.assertEqual(after[key], row, key)

    def test_no_slot_is_ever_none(self):
        # Over clock positions, slot settings and saved rows, every emitted
        # slot is a non-empty dict; past and switched-off rows survive
        # commit unchanged.
        positions = [
            self.MON - timedelta(days=7),   # the whole week is ahead
            self.MON, self.WED, self.SUN,
            self.MON + timedelta(days=7),   # the whole week is past
        ]
        settings = [
            None,                                       # default: all four
            self.LUNCH_DINNER,
            {**{d: [] for d in solver.DAY_OF_WEEK}, "fri": ["dinner"]},
            {**{d: self.ALL_SLOTS for d in solver.DAY_OF_WEEK},
             "sat": [], "sun": ["snack"]},
        ]
        for today in positions:
            for slots in settings:
                with self.subTest(today=today, slots=slots):
                    reset_database()
                    db.mark_setup_completed()
                    db.kv_set("timezone", HOUSEHOLD_ZONE)
                    meals = [self.make_meal(f"Test dish {i}")
                             for i in range(3)]
                    if slots is not None:
                        db.kv_set("planner_slots", slots)
                    # Mon breakfast, Tue lunch, Wed dinner, Thu snack, ...
                    # planner-made, plus a placeholder without a recipe.
                    for n, day in enumerate(self.DAYS):
                        self.add_row(day, solver.SLOTS[n % 4],
                                     meals[n % 3])
                    self.add_row(self.TUE, "snack", None)
                    self.set_today(today)
                    planned = solver.load_planner_slots()
                    before = self.rows()
                    proposal = solver.create_proposal(self.MONDAY)
                    self.assert_no_falsy_slot(proposal)
                    empties = [
                        {"date": day, "slot": slot,
                         "reason": "no eligible recipe"}
                        for day, items in proposal["plan"].items()
                        for slot, item in items.items() if item.get("empty")
                    ]
                    self.assertEqual(empties, proposal["skipped"])
                    solver.commit_proposal(proposal["proposal_id"],
                                           proposal["expected_version"])
                    after = self.rows()
                    for (day, slot), row in before.items():
                        dow = solver.DAY_OF_WEEK[
                            date.fromisoformat(day).weekday()
                        ]
                        if day < today.isoformat() or slot not in planned[dow]:
                            self.assertEqual(after.get((day, slot)), row,
                                             (day, slot))

    # --- the setting -------------------------------------------------------

    def test_default_plans_all_four_slots_every_day(self):
        self.assertEqual(
            db.kv_get("planner_slots"),
            {day: self.ALL_SLOTS for day in solver.DAY_OF_WEEK},
        )
        self.assertEqual(
            solver.load_planner_slots(),
            {day: frozenset(solver.SLOTS) for day in solver.DAY_OF_WEEK},
        )

    def test_invalid_planner_slots_answer_422(self):
        valid = {day: ["dinner", "lunch"] for day in solver.DAY_OF_WEEK}
        invalid = [
            {**valid, "mon": ["brunch"]},                 # unknown slot
            {**valid, "mon": ["Lunch"]},                  # names are exact
            {**valid, "funday": ["lunch"]},               # unknown weekday
            {**valid, "mon": ["lunch", "lunch"]},         # duplicate
            {**valid, "mon": "lunch"},                    # not a list
            {**valid, "mon": None},
            {**valid, "mon": [1]},
            {day: v for day, v in valid.items() if day != "sun"},  # missing
            ["lunch"],
            None,
        ]
        for value in invalid:
            with self.subTest(value=value):
                response = self.patch_slots(value)
                self.assertEqual(response.status_code, 422,
                                 response.get_data(as_text=True))
        # The answer names the problem.
        for value, error, field in (
            ({**valid, "funday": ["lunch"]},
             "weekdays must be mon, tue, wed, thu, fri, sat, sun", "value"),
            ({day: v for day, v in valid.items() if day != "sun"},
             "must define all seven days", "value"),
            ({**valid, "tue": ["dinner", "brunch"]},
             "must be breakfast, lunch, dinner or snack", "value.tue[1]"),
            ({**valid, "tue": ["dinner", "dinner"]},
             "is listed twice", "value.tue[1]"),
        ):
            self.assertEqual(self.patch_slots(value).get_json(),
                             {"error": error, "field": field})
        self.assertEqual(db.kv_get("planner_slots"),
                         {day: self.ALL_SLOTS for day in solver.DAY_OF_WEEK})
        # A valid value is stored in meal order; an empty day is allowed.
        response = self.patch_slots({**valid, "sun": []})
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        expected = {**{day: ["lunch", "dinner"]
                       for day in solver.DAY_OF_WEEK}, "sun": []}
        self.assertEqual(response.get_json()["value"], expected)
        self.assertEqual(db.kv_get("planner_slots"), expected)
        # And reset restores the default.
        response = self.client.post("/api/settings/kv/planner_slots/reset",
                                    json={}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(db.kv_get("planner_slots"),
                         {day: self.ALL_SLOTS for day in solver.DAY_OF_WEEK})

    def test_reader_treats_a_missing_or_malformed_weekday_as_all_slots(self):
        db.kv_set("planner_slots", {"mon": ["dinner", "brunch"],
                                    "tue": "lunch", "wed": []})
        slots = solver.load_planner_slots()
        self.assertEqual(slots["mon"], frozenset({"dinner"}))
        self.assertEqual(slots["tue"], frozenset(solver.SLOTS))
        self.assertEqual(slots["wed"], frozenset())
        self.assertEqual(slots["sun"], frozenset(solver.SLOTS))
        db.kv_set("planner_slots", ["lunch"])
        self.assertEqual(
            solver.load_planner_slots(),
            {day: frozenset(solver.SLOTS) for day in solver.DAY_OF_WEEK},
        )

    def test_targets_sum_exactly_and_training_deltas_follow_the_shares(self):
        shares = {"breakfast": 0.20, "lunch": 0.30, "dinner": 0.35,
                  "snack": 0.15}
        for planned in (solver.SLOTS, ("lunch",), ("breakfast", "snack"),
                        ("lunch", "dinner", "snack")):
            for day_kcal, day_protein in ((2000, 130), (2345, 151),
                                          (1999, 97)):
                targets = solver.day_slot_targets(
                    day_kcal=day_kcal, day_protein=day_protein,
                    shares=shares, planned=planned, kept={},
                    slot_deltas={"breakfast": (100, 10), "dinner": (50, 5)},
                )
                slots = targets["slots"]
                self.assertEqual(
                    (targets["kcal"], targets["protein_g"]),
                    (day_kcal + 150, day_protein + 15),
                )
                for macro, total in (("kcal", day_kcal + 150),
                                     ("protein_g", day_protein + 15)):
                    self.assertEqual(
                        sum(slots[s][f"base_{macro}"] for s in solver.SLOTS),
                        total,
                    )
                    self.assertEqual(
                        sum(slots[s][macro] for s in planned), total
                    )
                for slot in solver.SLOTS:
                    if slot not in planned:
                        self.assertEqual(slots[slot]["base_kcal"], 0)
                        self.assertIsNone(slots[slot]["kcal"])
        # Kept rows beyond the day's total: targets stop at 0.
        slots = solver.day_slot_targets(
            day_kcal=2000, day_protein=130, shares=shares,
            planned=solver.SLOTS, kept={"dinner": (2500, 200)},
        )["slots"]
        self.assertEqual(
            [(slots[s]["kcal"], slots[s]["protein_g"])
             for s in ("breakfast", "lunch", "snack")],
            [(0, 0)] * 3,
        )
        # Breakfast off: its 400 kcal and its 90 training kcal are spread
        # as 0.30 : 0.35 : 0.15 over lunch, dinner and snack:
        # 2000 -> 750, 875, 375; 90 -> 33.75, 39.375, 16.875 -> 34, 39, 17.
        slots = solver.day_slot_targets(
            day_kcal=2000, day_protein=130, shares=shares,
            planned=("lunch", "dinner", "snack"), kept={},
            slot_deltas={"breakfast": (90, 10)},
        )["slots"]
        self.assertEqual(
            [slots[s]["base_kcal"] for s in solver.SLOTS],
            [0, 750 + 34, 875 + 39, 375 + 17],
        )


class EmptySlotsAndRepeatsTests(unittest.TestCase):
    """B1 step 8 [owner O10]: one function, rank_slot, judges a slot's
    candidates for plan_week (and later Swap). An empty slot carries the
    count per exclusion kind and a hint for the largest; when nothing is
    eligible but some recipes fail on rotation alone, the best of them is a
    real pick flagged "repeat — nothing else fits this slot"."""

    MONDAY = "2030-01-14"
    MON = date(2030, 1, 14)
    RECENT = "2030-01-10T12:00:00+00:00"   # 4 days before Monday

    def setUp(self):
        reset_database()
        db.mark_setup_completed()
        db.kv_set("timezone", HOUSEHOLD_ZONE)
        patcher = mock.patch.object(clock, "_utcnow", return_value=INSTANT)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(clock.today(), self.MON)
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {
            "X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token,
        }

    # --- helpers ---------------------------------------------------------

    def only_slots(self, mapping: dict) -> None:
        value = {dow: [] for dow in solver.DAY_OF_WEEK}
        value.update(mapping)
        db.kv_set("planner_slots", value)

    def monday_dinner_only(self) -> None:
        self.only_slots({"mon": ["dinner"]})

    def dinner(self, name: str, *, lines=None, total_time_min=None,
               equipment=(), meal_slot="dinner", kcal=600,
               protein=40, servings=1) -> int:
        """Yield 1 by default, so a fresh cook leaves no prepared portion."""
        lines = lines or [(f"{name} base", None, None)]
        return recipes_dao.create(
            name=name, name_it=None, source="manual", source_url=None,
            servings=servings, total_time_min=total_time_min, active_time_min=None,
            difficulty=None, cuisine=None, meal_slot=meal_slot,
            equipment=list(equipment), steps=["Cook it."], notes=None,
            ingredients=[
                {
                    "display_name": display_name, "ingredient_key": key,
                    "display_name_it": name_it, "quantity": 100,
                    "unit": "g", "kcal": kcal / len(lines),
                    "protein_g": protein / len(lines),
                }
                for display_name, key, name_it in lines
            ],
        )

    def propose(self) -> dict:
        response = self.client.post(
            "/api/plan/week/proposal", json={"start": self.MONDAY},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        return response.get_json()

    def monday_dinner(self) -> dict:
        return solver.plan_week(self.MONDAY)["plan"][self.MONDAY]["dinner"]

    def recorded_rankings(self, **plan_kwargs):
        """plan_week's result and every rank_slot call it made:
        [(day, slot, SlotRanking)]."""
        real = solver.rank_slot
        calls = []

        def spy(ctx, day, slot, **kwargs):
            ranking = real(ctx, day, slot, **kwargs)
            calls.append((day, slot, ranking))
            return ranking

        with mock.patch.object(solver, "rank_slot", side_effect=spy):
            result = solver.plan_week(self.MONDAY, **plan_kwargs)
        return result, calls

    def mixed_fixture(self) -> None:
        """Recipes of every kind: eligible, recent, allergen, allergen with
        an exception, too slow, wrong slot, needing equipment."""
        for i, (kcal, protein) in enumerate(
            [(300, 20), (550, 35), (700, 50), (900, 30), (250, 10)]
        ):
            self.dinner(f"Test meal {i}", meal_slot=None, kcal=kcal,
                        protein=protein)
        recent = self.dinner("Test recent", meal_slot=None)
        set_last_cooked(recent, self.RECENT)
        self.dinner("Test brittle", meal_slot=None,
                    lines=[("Peanut pieces", None, None)])
        excepted = self.dinner("Test satay", meal_slot=None,
                               lines=[("Peanut sauce", None, None)])
        self.dinner("Test roast", meal_slot=None, total_time_min=999)
        self.dinner("Test porridge", meal_slot="breakfast")
        self.dinner("Test smoked fish", meal_slot=None,
                    equipment=["Test smoker"])
        db.update_preferences(allergies=["nut"])
        db.kv_set("allergy_exceptions", {str(excepted): ["nut"]})

    # --- empty slots -------------------------------------------------------

    def test_every_recipe_too_slow_empty_slot_reports_too_slow(self):
        self.monday_dinner_only()
        ids = [self.dinner(f"Test roast {i}", total_time_min=999)
               for i in range(3)]
        # Cooked recently as well: a repeat never lifts the time budget.
        set_last_cooked(ids[0], self.RECENT)
        proposal = self.propose()
        item = proposal["plan"][self.MONDAY]["dinner"]
        self.assertTrue(item["empty"])
        self.assertIsNone(item["recipe_id"])
        self.assertNotIn("repeat", item)
        self.assertEqual(item["reason"], solver.NO_ELIGIBLE_REASON)
        self.assertEqual(item["excluded"], {"too slow": 3})
        self.assertEqual(item["considered"], 3)
        self.assertEqual(
            item["hint"],
            "3 recipes over the 30 min cooking time — raise it in "
            "Settings or add quicker recipes",
        )
        self.assertEqual(
            proposal["skipped"],
            [{"date": self.MONDAY, "slot": "dinner",
              "reason": solver.NO_ELIGIBLE_REASON}],
        )

    def test_empty_slot_hint_names_the_largest_kind(self):
        self.monday_dinner_only()
        self.dinner("Test satay", lines=[("Peanut sauce", None, None)])
        self.dinner("Test brittle", lines=[("Peanut pieces", None, None)])
        self.dinner("Test roast", total_time_min=999)
        self.dinner("Test porridge", meal_slot="breakfast")
        db.update_preferences(allergies=["nut"])
        item = self.monday_dinner()
        self.assertTrue(item["empty"])
        self.assertEqual(
            item["excluded"],
            {"allergy": 2, "too slow": 1, "wrong slot": 1},
        )
        self.assertEqual(sum(item["excluded"].values()), item["considered"])
        self.assertEqual(item["considered"], 4)
        self.assertEqual(
            item["hint"],
            "2 recipes blocked by an allergy — check matches and "
            "exceptions in Settings",
        )

    def test_hint_texts_ties_and_singular(self):
        def ranking(excluded, considered=None):
            return solver.SlotRanking(
                slot="lunch", time_budget=20,
                considered=sum(excluded.values()) if considered is None
                else considered,
                ranked=[], excluded=excluded,
            )
        # A tie is broken in EXCLUSION_KINDS order, not alphabetically:
        # "too slow" before "rotation".
        slow = ranking({"rotation": 1, "too slow": 1})
        self.assertEqual(slow.largest_kind(), "too slow")
        self.assertEqual(
            slow.hint(),
            "1 recipe over the 20 min cooking time — raise it in Settings "
            "or add quicker recipes",
        )
        # Dislike before slot.
        tie = ranking({"wrong slot": 1, "dislike: pea": 1})
        self.assertEqual(tie.excluded_by_kind(),
                         {"wrong slot": 1, "dislike": 1})
        self.assertEqual(tie.largest_kind(), "dislike")
        self.assertEqual(
            tie.hint(),
            "1 recipe with a disliked ingredient — check matches in Settings",
        )
        # Terms of one kind add up.
        many = ranking({"allergy: nut": 2, "allergy: egg": 1,
                        "wrong slot": 2})
        self.assertEqual(many.excluded_by_kind(),
                         {"allergy": 3, "wrong slot": 2})
        self.assertEqual(many.largest_kind(), "allergy")
        self.assertEqual(
            ranking({"wrong slot": 2}).hint(),
            "2 recipes not meant for lunch — add lunch recipes",
        )
        self.assertEqual(
            ranking({"too slow": 1}).hint(),
            "1 recipe over the 20 min cooking time — raise it in Settings "
            "or add quicker recipes",
        )
        self.assertEqual(
            ranking({"rotation": 12}).hint(),
            "12 recipes skipped for rotation — shorten the rotation window "
            "or add recipes",
        )
        self.assertEqual(ranking({}, considered=0).hint(),
                         solver.NO_RECIPES_HINT)

    def test_no_recipes_at_all(self):
        self.monday_dinner_only()
        item = self.monday_dinner()
        self.assertTrue(item["empty"])
        self.assertEqual(item["excluded"], {})
        self.assertEqual(item["considered"], 0)
        self.assertEqual(item["hint"], solver.NO_RECIPES_HINT)

    # --- flagged repeats ---------------------------------------------------

    def test_two_recipes_fill_seven_dinners_and_repeats_carry_the_reason(self):
        # Plan A's Check.
        self.only_slots({dow: ["dinner"] for dow in solver.DAY_OF_WEEK})
        a = self.dinner("Test stew")
        b = self.dinner("Test curry")
        proposal = solver.plan_week(self.MONDAY)
        dinners = [proposal["plan"][day]["dinner"]
                   for day in sorted(proposal["plan"])]
        self.assertEqual(len(dinners), 7)
        self.assertEqual(proposal["skipped"], [])
        self.assertTrue(all(not item.get("empty") for item in dinners))
        self.assertEqual({item["recipe_id"] for item in dinners[:2]}, {a, b})
        for item in dinners[:2]:
            self.assertNotIn("repeat", item)
            self.assertNotIn(solver.REPEAT_REASON, item["reasons"])
        for item in dinners[:2]:
            # Never cooked: a first pick is new to the rotation...
            self.assertIn("New to your rotation", item["reasons"])
        for item in dinners[2:]:
            self.assertIn(item["recipe_id"], {a, b})
            self.assertIs(item["repeat"], True)
            self.assertEqual(item["reasons"][0], solver.REPEAT_REASON)
            # ...a repeat is not.
            self.assertNotIn("New to your rotation", item["reasons"])
            self.assertLessEqual(len(item["reasons"]), 4)
            self.assertFalse(item["preserved"])
        # Without repeats the same week leaves those five dinners empty,
        # each counting both recipes under rotation.
        quiet = solver.plan_week(self.MONDAY, allow_repeats=False)
        self.assertEqual(len(quiet["skipped"]), 5)
        for day in sorted(quiet["plan"])[2:]:
            self.assertEqual(quiet["plan"][day]["dinner"]["excluded"],
                             {"rotation": 2})

    def test_only_recipe_cooked_recently_is_picked_once_as_repeat(self):
        self.monday_dinner_only()
        rid = self.dinner("Test stew")
        set_last_cooked(rid, self.RECENT)
        proposal = self.propose()
        picks = [
            (day, slot, item)
            for day, slots in proposal["plan"].items()
            for slot, item in slots.items()
            if not item.get("empty")
        ]
        self.assertEqual(len(picks), 1)
        day, slot, item = picks[0]
        self.assertEqual((day, slot, item["recipe_id"]),
                         (self.MONDAY, "dinner", rid))
        self.assertIs(item["repeat"], True)
        self.assertEqual(item["reasons"][0], solver.REPEAT_REASON)
        # Not "New to your rotation" / "Due for rotation" on a repeat.
        self.assertFalse(any("rotation" in r for r in item["reasons"][1:]))
        self.assertEqual(proposal["skipped"], [])
        # A real pick: it commits.
        response = self.client.post(
            "/api/plan/week/commit",
            json={"proposal_id": proposal["proposal_id"],
                  "expected_version": proposal["expected_version"]},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        row = db._conn().execute(
            "SELECT recipe_id, origin FROM meal_plan "
            "WHERE date = ? AND slot = 'dinner'", (self.MONDAY,),
        ).fetchone()
        self.assertEqual((row["recipe_id"], row["origin"]), (rid, "planner"))

    def test_allergy_blocks_a_repeat_and_an_exception_allows_it(self):
        self.monday_dinner_only()
        x = self.dinner("Test satay", lines=[("Peanut sauce", None, None)])
        set_last_cooked(x, self.RECENT)
        # Many selection reasons, so the cap is exercised.
        recipes_dao.set_feedback(x, rating=5, preference="make_again")
        db.update_preferences(allergies=["nut"])
        item = self.monday_dinner()
        self.assertTrue(item["empty"])
        self.assertEqual(item["excluded"], {"allergy": 1})
        db.kv_set("allergy_exceptions", {str(x): ["nut"]})
        item = self.monday_dinner()
        self.assertEqual(item["recipe_id"], x)
        self.assertIs(item["repeat"], True)
        self.assertEqual(
            item["reasons"][:2],
            [solver.REPEAT_REASON, "allowed by exception: nut"],
        )
        self.assertEqual(len(item["reasons"]), 4)

    def test_dislike_equipment_time_and_avoid_still_hold_for_repeats(self):
        self.monday_dinner_only()
        ids = [
            self.dinner("Test pea soup", lines=[("Green peas", None, None)]),
            self.dinner("Test smoked fish", equipment=["Test smoker"]),
            self.dinner("Test roast", total_time_min=999),
            self.dinner("Test stew"),
        ]
        recipes_dao.set_feedback(ids[3], rating=1, preference="avoid")
        for rid in ids:
            set_last_cooked(rid, self.RECENT)
        db.update_preferences(dislikes=["pea"])
        item = self.monday_dinner()
        self.assertTrue(item["empty"])
        self.assertEqual(
            item["excluded"],
            {"dislike": 1, "needs equipment": 1, "too slow": 1,
             "avoided": 1},
        )
        # The control: with nothing in the way, the recent one is a repeat.
        stew = self.dinner("Test plain stew")
        set_last_cooked(stew, self.RECENT)
        item = self.monday_dinner()
        self.assertEqual(item["recipe_id"], stew)
        self.assertIs(item["repeat"], True)

    def test_repeat_fresh_cook_leaves_portions_for_later_days(self):
        # Yield 6, shelf life 2, dinners only: Monday fresh, Tuesday and
        # Wednesday from its portions; Thursday they have expired and the
        # recipe is a repeat, cooked fresh, whose portions serve Friday and
        # Saturday; Sunday is a repeat again.
        db.kv_set("prepared_shelf_life_days", 2)
        self.only_slots({dow: ["dinner"] for dow in solver.DAY_OF_WEEK})
        rid = self.dinner("Test chili", servings=6)
        plan = solver.plan_week(self.MONDAY)["plan"]
        dinners = [plan[day]["dinner"] for day in sorted(plan)]
        self.assertTrue(all(item["recipe_id"] == rid for item in dinners))
        self.assertEqual(
            [(item["uses_prepared"], bool(item.get("repeat")))
             for item in dinners],
            [(False, False), (True, False), (True, False),
             (False, True), (True, False), (True, False), (False, True)],
        )

    def test_once_a_week_favourite_is_not_repeated(self):
        # Owner's decision: the weekly limit wins over the repeat rule.
        self.only_slots({dow: ["dinner"] for dow in solver.DAY_OF_WEEK})
        fav = self.dinner("Test favourite stew")
        db.update_preferences(favorites=[fav])
        db.kv_set("favorites_bypass_mode", "max_once_per_week")
        proposal = solver.plan_week(self.MONDAY)
        dinners = [proposal["plan"][day]["dinner"]
                   for day in sorted(proposal["plan"])]
        self.assertEqual(dinners[0]["recipe_id"], fav)
        self.assertNotIn("repeat", dinners[0])
        for item in dinners[1:]:
            self.assertTrue(item["empty"])
            self.assertNotIn("repeat", item)
            self.assertEqual(item["excluded"], {"favourite limit": 1})
            self.assertEqual(
                item["hint"],
                "1 favourite already used this week (once-a-week limit) — "
                "add recipes or change the favourites setting",
            )
        self.assertEqual(len(proposal["skipped"]), 6)
        # Control: the same recipe, not a favourite, is repeated.
        db.update_preferences(favorites=[])
        dinners = [item["dinner"] for _day, item in
                   sorted(solver.plan_week(self.MONDAY)["plan"].items())]
        self.assertTrue(all(item["recipe_id"] == fav for item in dinners))
        self.assertTrue(all(item.get("repeat") for item in dinners[1:]))
        # Mode "off": a favourite has no bypass, so it is any recipe and
        # the general repeat rule applies.
        db.update_preferences(favorites=[fav])
        db.kv_set("favorites_bypass_mode", "off")
        dinners = [item["dinner"] for _day, item in
                   sorted(solver.plan_week(self.MONDAY)["plan"].items())]
        self.assertTrue(all(item["recipe_id"] == fav for item in dinners))
        self.assertTrue(all(item.get("repeat") for item in dinners[1:]))

    def test_capped_favourite_leaves_room_for_another_repeat(self):
        # A capped favourite and a non-favourite planned this week: the
        # non-favourite is the repeat, the favourite is counted apart.
        self.only_slots({dow: ["dinner"] for dow in solver.DAY_OF_WEEK})
        fav = self.dinner("Test favourite stew", kcal=700, protein=45)
        other = self.dinner("Test plain stew", kcal=100, protein=5)
        db.update_preferences(favorites=[fav])
        db.kv_set("favorites_bypass_mode", "max_once_per_week")
        ctx = solver.build_plan_context()
        ranking = solver.rank_slot(ctx, self.MON, "dinner",
                                   target_kcal=700, target_protein=45,
                                   planned_this_week={fav, other})
        self.assertTrue(ranking.repeat)
        self.assertEqual([r.candidate.id for r in ranking.ranked], [other])
        self.assertEqual(ranking.excluded,
                         {"favourite limit": 1, "rotation": 1})

    def test_equal_scores_keep_candidate_order(self):
        # As the old scan (`s < best_score`): of equal candidates the first
        # loaded wins, and rank_slot lists them in that order.
        self.monday_dinner_only()
        first = self.dinner("Test stew A")
        second = self.dinner("Test stew B")
        ctx = solver.build_plan_context()
        self.assertEqual([c.id for c in ctx.candidates], [first, second])
        ranking = solver.rank_slot(ctx, self.MON, "dinner",
                                   target_kcal=700, target_protein=45)
        self.assertEqual(ranking.ranked[0].score, ranking.ranked[1].score)
        self.assertEqual([r.candidate.id for r in ranking.ranked],
                         [first, second])
        self.assertEqual(self.monday_dinner()["recipe_id"], first)

    def test_same_day_recipe_is_not_a_repeat(self):
        # One recipe for every slot of one day: it fills the first slot;
        # the others are empty ("same day"), never the same recipe again.
        self.only_slots({"mon": list(solver.SLOTS)})
        rid = self.dinner("Test stew", meal_slot=None)
        day = solver.plan_week(self.MONDAY)["plan"][self.MONDAY]
        self.assertEqual(day["breakfast"]["recipe_id"], rid)
        for slot in ("lunch", "dinner", "snack"):
            self.assertTrue(day[slot]["empty"])
            self.assertEqual(day[slot]["excluded"], {"same day": 1})
            self.assertEqual(
                day[slot]["hint"],
                "1 recipe already planned this day — add recipes",
            )

    # --- rank_slot ----------------------------------------------------------

    def test_rank_slot_never_offers_an_allergen(self):
        x = self.dinner("Test satay", lines=[("Peanut sauce", None, None)])
        z = self.dinner("Test rice")
        db.update_preferences(allergies=["nut"])
        ctx = solver.build_plan_context()
        self.assertEqual(ctx.household_today, self.MON)

        def ids(ranking):
            return [r.candidate.id for r in ranking.ranked]

        ranking = solver.rank_slot(ctx, self.MON, "dinner",
                                   target_kcal=700, target_protein=45)
        self.assertEqual(ids(ranking), [z])
        self.assertFalse(ranking.repeat)
        self.assertEqual(ranking.excluded, {"allergy: nut": 1})
        # Nothing eligible: the repeats are the rotation-only ones, never
        # the allergen.
        set_last_cooked(x, self.RECENT)
        ranking = solver.rank_slot(ctx, self.MON, "dinner",
                                   target_kcal=700, target_protein=45,
                                   planned_this_week={z})
        self.assertTrue(ranking.repeat)
        self.assertEqual(ids(ranking), [z])
        self.assertEqual(ranking.excluded, {"allergy: nut": 1, "rotation": 1})
        self.assertEqual(
            solver.rank_slot(ctx, self.MON, "dinner", target_kcal=700,
                             target_protein=45, planned_this_week={z},
                             allow_repeat=False).ranked,
            [],
        )
        # With the exception, X is offered as a repeat, with its reason...
        db.kv_set("allergy_exceptions", {str(x): ["nut"]})
        ctx = solver.build_plan_context()
        ranking = solver.rank_slot(ctx, self.MON, "dinner",
                                   target_kcal=700, target_protein=45,
                                   planned_this_week={z})
        self.assertTrue(ranking.repeat)
        self.assertEqual(sorted(ids(ranking)), sorted([x, z]))
        reasons = {r.candidate.id: r.reason for r in ranking.ranked}
        self.assertEqual(reasons[x], "allowed by exception: nut")
        self.assertEqual(ranking.excluded, {"rotation": 2})
        # ...and, not cooked recently, as a normal candidate.
        db._conn().execute(
            "UPDATE recipes SET last_cooked_at = NULL WHERE id = ?", (x,)
        )
        ctx = solver.build_plan_context()
        ranking = solver.rank_slot(ctx, self.MON, "dinner",
                                   target_kcal=700, target_protein=45)
        self.assertFalse(ranking.repeat)
        self.assertEqual(sorted(ids(ranking)), sorted([x, z]))
        reasons = {r.candidate.id: r.reason for r in ranking.ranked}
        self.assertEqual(reasons[x], "allowed by exception: nut")
        self.assertEqual(reasons[z], "ok")
        self.assertEqual(ranking.excluded, {})

    def test_plan_week_pick_is_rank_slot_top_candidate(self):
        self.mixed_fixture()
        result, calls = self.recorded_rankings()
        plan = result["plan"]
        ranked_slots = {(day.isoformat(), slot) for day, slot, _ in calls}
        fresh_slots = {
            (day, slot) for day, slots in plan.items()
            for slot, item in slots.items() if not item["preserved"]
        }
        self.assertEqual(ranked_slots, fresh_slots)
        self.assertGreater(len(calls), 20)
        kinds = set()
        for day, slot, ranking in calls:
            item = plan[day.isoformat()][slot]
            scores = [r.score for r in ranking.ranked]
            self.assertEqual(scores, sorted(scores))
            best = ranking.best
            if best is None:
                self.assertTrue(item["empty"])
                self.assertEqual(item["excluded"],
                                 ranking.excluded_by_kind())
                self.assertEqual(item["hint"], ranking.hint())
                continue
            kinds.add("repeat" if ranking.repeat else "pick")
            self.assertEqual(item["recipe_id"], best.candidate.id)
            self.assertEqual(item["score"], round(best.score, 3))
            self.assertEqual(item["uses_prepared"], best.using_prepared)
            self.assertEqual(item.get("repeat", False), ranking.repeat)
        self.assertEqual(kinds, {"pick", "repeat"})
        # And independently of plan_week's own call: a fresh context and
        # Monday breakfast's targets give the same top candidate.
        targets = result["targets"][self.MONDAY]["slots"]["breakfast"]
        ranking = solver.rank_slot(
            solver.build_plan_context(), self.MON, "breakfast",
            target_kcal=targets["kcal"], target_protein=targets["protein_g"],
        )
        self.assertEqual(plan[self.MONDAY]["breakfast"]["recipe_id"],
                         ranking.best.candidate.id)

    def test_exclusion_counts_sum_to_candidates_considered(self):
        self.mixed_fixture()
        result, calls = self.recorded_rankings()
        total = result["candidates_total"]
        self.assertEqual(total, 11)
        seen = set()
        for _day, _slot, ranking in calls:
            self.assertEqual(ranking.considered, total)
            eligible = 0 if ranking.repeat else len(ranking.ranked)
            self.assertEqual(sum(ranking.excluded.values()) + eligible,
                             total)
            self.assertEqual(sum(ranking.excluded_by_kind().values()),
                             sum(ranking.excluded.values()))
            seen.update(ranking.excluded_by_kind())
        self.assertTrue({"allergy", "too slow", "wrong slot",
                         "needs equipment", "rotation",
                         "same day"} <= seen, seen)
        empties = [
            item for slots in result["plan"].values()
            for item in slots.values() if item.get("empty")
        ]
        for item in empties:
            self.assertEqual(sum(item["excluded"].values()), total)
            self.assertEqual(item["considered"], total)


class QuantityAwarePantryTests(unittest.TestCase):
    """B1 step 9 (Decision 5): pantry overlap counts the share of
    non-optional lines whose batch quantity is in stock that no earlier
    claim took. A virtual pantry is depleted first by the kept future rows,
    then by each fresh pick; a line in a dimension with no stock row falls
    back to key presence; stock expiring this week on or after the day
    gives a bonus scaled by the share of the row the batch uses."""

    MONDAY = "2030-01-14"
    DAYS = [date(2030, 1, 14) + timedelta(days=n) for n in range(7)]
    MON, TUE, WED, THU, FRI, SAT, SUN = DAYS
    LATER = "2031-06-30"   # an expiry well after the planned week

    def setUp(self):
        reset_database()
        db.mark_setup_completed()
        db.kv_set("timezone", HOUSEHOLD_ZONE)
        patcher = mock.patch.object(clock, "_utcnow", return_value=INSTANT)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.assertEqual(clock.today(), self.MON)

    # --- helpers ---------------------------------------------------------

    def only_slots(self, mapping: dict) -> None:
        value = {dow: [] for dow in solver.DAY_OF_WEEK}
        value.update(mapping)
        db.kv_set("planner_slots", value)

    def meal(self, name: str, lines: list[tuple], *, servings: int = 1,
             kcal: float = 600, protein: float = 40) -> int:
        """A dinner of yield `servings` (1: a fresh cook leaves no prepared
        portion). lines: (display_name, quantity, unit[, optional])."""
        return recipes_dao.create(
            name=name, name_it=None, source="manual", source_url=None,
            servings=servings, total_time_min=None, active_time_min=None,
            difficulty=None, cuisine=None, meal_slot="dinner", equipment=[],
            steps=["Cook it."], notes=None,
            ingredients=[
                {
                    "display_name": line[0], "quantity": line[1],
                    "unit": line[2],
                    "optional": bool(line[3]) if len(line) > 3 else False,
                    "kcal": kcal * servings / len(lines),
                    "protein_g": protein * servings / len(lines),
                }
                for line in lines
            ],
        )

    def stock(self, name: str, quantity: float, unit: str, *,
              expires_on: str = LATER) -> int:
        return pantry_dao.add(
            ingredient_key="", display_name=name, quantity=quantity,
            unit=unit, expires_on=expires_on,
        )

    def add_row(self, day: date, recipe_id: int, *, status: str = "planned",
                origin: str = "manual", servings: float = 1) -> None:
        db._conn().execute(
            "INSERT INTO meal_plan (date, slot, recipe_id, servings, status, "
            "origin) VALUES (?, 'dinner', ?, ?, ?, ?)",
            (day.isoformat(), recipe_id, servings, status, origin),
        )

    def rankings(self, **plan_kwargs):
        """plan_week's result and {(day, slot): SlotRanking} it ranked."""
        real = solver.rank_slot
        calls = {}

        def spy(ctx, day, slot, **kwargs):
            ranking = real(ctx, day, slot, **kwargs)
            calls[(day, slot)] = ranking
            return ranking

        with mock.patch.object(solver, "rank_slot", side_effect=spy):
            result = solver.plan_week(self.MONDAY, **plan_kwargs)
        return result, calls

    @staticmethod
    def details(ranking, recipe_id: int) -> dict:
        return next(r.details for r in ranking.ranked
                    if r.candidate.id == recipe_id)

    def context(self) -> solver.PlanContext:
        return solver.build_plan_context(week_start=self.MON)

    def candidate(self, ctx: solver.PlanContext, recipe_id: int):
        return next(c for c in ctx.candidates if c.id == recipe_id)

    def fit(self, ctx, recipe_id: int, day: date):
        return ctx.pantry_fit(self.candidate(ctx, recipe_id), day,
                              using_prepared=False)

    # --- one bag, credited once ------------------------------------------

    def test_one_bag_of_rice_is_credited_to_the_first_rice_recipe_only(self):
        self.stock("Test rice", 500, "g")
        first = self.meal("Test rice bowl", [("Test rice", 400, "g")])
        second = self.meal("Test rice salad", [("Test rice", 400, "g")])
        self.only_slots({"mon": ["dinner"], "thu": ["dinner"]})
        result, calls = self.rankings()
        plan = result["plan"]
        monday = plan["2030-01-14"]["dinner"]
        thursday = plan["2030-01-17"]["dinner"]
        self.assertEqual(monday["recipe_id"], first)
        self.assertEqual(thursday["recipe_id"], second)
        # On Monday both are fully covered (the bag holds 400 g for either).
        mon_ranking = calls[(self.MON, "dinner")]
        self.assertEqual(self.details(mon_ranking, first)["pantry_overlap"], 1.0)
        self.assertEqual(self.details(mon_ranking, second)["pantry_overlap"], 1.0)
        self.assertIn("Uses pantry stock", monday["reasons"])
        # Monday's batch claimed 400 g; the 100 g left do not cover 400 g.
        thu_ranking = calls[(self.THU, "dinner")]
        self.assertEqual(self.details(thu_ranking, second)["pantry_overlap"], 0.0)
        self.assertNotIn("Uses pantry stock", thursday["reasons"])

    def test_kept_tuesday_row_leaves_no_rice_for_a_thursday_pick(self):
        self.stock("Test rice", 500, "g")
        kept = self.meal("Test kept risotto", [("Test rice", 400, "g")])
        fresh = self.meal("Test rice bowl", [("Test rice", 400, "g")])
        self.only_slots({"tue": ["dinner"], "thu": ["dinner"]})
        self.add_row(self.TUE, kept)   # manual, kept
        result, calls = self.rankings()
        self.assertEqual(
            result["plan"]["2030-01-15"]["dinner"]["preserve_reason"], "manual"
        )
        self.assertEqual(result["plan"]["2030-01-17"]["dinner"]["recipe_id"], fresh)
        self.assertEqual(
            self.details(calls[(self.THU, "dinner")], fresh)["pantry_overlap"],
            0.0,
        )

    def test_kept_row_above_yield_claims_servings_over_yield_batches(self):
        # Yield 2, 400 g of rice a batch; kept for 4 servings: cooking
        # draws max(yield, servings) / yield = 2 batches, 800 g of 1 kg.
        self.stock("Test rice", 1, "kg")
        kept = self.meal("Test kept risotto", [("Test rice", 400, "g")],
                         servings=2)
        fresh = self.meal("Test rice bowl", [("Test rice", 300, "g")])
        self.only_slots({"tue": ["dinner"], "thu": ["dinner"]})
        self.add_row(self.TUE, kept, servings=4)
        result, calls = self.rankings()
        self.assertEqual(result["plan"]["2030-01-17"]["dinner"]["recipe_id"], fresh)
        # 200 g left: not enough for 300 g (one batch, 400 g, would leave 600 g).
        self.assertEqual(
            self.details(calls[(self.THU, "dinner")], fresh)["pantry_overlap"],
            0.0,
        )
        ctx = self.context()
        ctx.claim_row(self.TUE, kept, 4)
        self.assertAlmostEqual(ctx.pantry.rows[0].remaining, 200.0, places=9)

    def test_manual_row_not_preserved_claims_nothing(self):
        # preserve_manual=False: the manual Tuesday row is replaced by a
        # fresh pick, which claims the rice; the row must not claim it too.
        self.stock("Test rice", 500, "g")
        manual = self.meal("Test kept risotto", [("Test rice", 400, "g")])
        other = self.meal("Test rice bowl", [("Test rice", 400, "g")])
        self.only_slots({"tue": ["dinner"]})
        self.add_row(self.TUE, manual)
        result, calls = self.rankings(preserve_manual=False)
        self.assertFalse(result["plan"]["2030-01-15"]["dinner"]["preserved"])
        tuesday = calls[(self.TUE, "dinner")]
        self.assertEqual(self.details(tuesday, manual)["pantry_overlap"], 1.0)
        self.assertEqual(self.details(tuesday, other)["pantry_overlap"], 1.0)

    def test_prepared_pick_in_plan_week_leaves_the_pantry_unchanged(self):
        self.stock("Test rice", 500, "g")
        ready = self.meal("Test rice bowl", [("Test rice", 400, "g")])
        fresh = self.meal("Test rice salad", [("Test rice", 400, "g")])
        # One real prepared portion of the bowl, good until Tuesday.
        with db.tx() as c:
            event = c.execute(
                "INSERT INTO cook_events "
                "(event_key, date, slot, recipe_id, servings, cooked_at) "
                "VALUES ('test-lot', '2030-01-13', 'dinner', ?, 1, ?)",
                (ready, prepared._now()),
            ).lastrowid
            prepared.create_batch(
                c, recipe_id=ready, source_cook_event_id=event,
                portions_total=1, portions_remaining=1,
                expires_on="2030-01-15",
            )
        self.only_slots({"mon": ["dinner"], "thu": ["dinner"]})
        result, calls = self.rankings()
        monday = result["plan"]["2030-01-14"]["dinner"]
        self.assertEqual(monday["recipe_id"], ready)
        self.assertTrue(monday["uses_prepared"])
        # Monday's portion drew no rice: Thursday is still fully covered.
        self.assertEqual(
            self.details(calls[(self.THU, "dinner")], fresh)["pantry_overlap"],
            1.0,
        )

    def test_cooked_kept_row_claims_nothing(self):
        # Its stock already left the real pantry when it was cooked.
        self.stock("Test rice", 500, "g")
        kept = self.meal("Test kept risotto", [("Test rice", 400, "g")])
        fresh = self.meal("Test rice bowl", [("Test rice", 400, "g")])
        self.only_slots({"tue": ["dinner"], "thu": ["dinner"]})
        self.add_row(self.TUE, kept, status="cooked")
        result, calls = self.rankings()
        self.assertEqual(result["plan"]["2030-01-17"]["dinner"]["recipe_id"], fresh)
        self.assertEqual(
            self.details(calls[(self.THU, "dinner")], fresh)["pantry_overlap"],
            1.0,
        )

    def test_kept_rows_claim_before_any_fresh_pick_even_an_earlier_one(self):
        self.stock("Test rice", 500, "g")
        kept = self.meal("Test kept risotto", [("Test rice", 400, "g")])
        fresh = self.meal("Test rice bowl", [("Test rice", 400, "g")])
        self.only_slots({"mon": ["dinner"], "thu": ["dinner"]})
        self.add_row(self.THU, kept)
        _result, calls = self.rankings()
        # Thursday's kept batch holds 400 g of the 500 g before Monday is
        # ranked, so neither recipe is covered on Monday.
        monday = calls[(self.MON, "dinner")]
        self.assertEqual(self.details(monday, fresh)["pantry_overlap"], 0.0)
        self.assertEqual(self.details(monday, kept)["pantry_overlap"], 0.0)

    def test_past_row_claims_nothing(self):
        # Clock on Wednesday: Monday's uncooked planner row is past.
        wednesday = datetime(2030, 1, 15, 12, 0, tzinfo=timezone.utc)
        with mock.patch.object(clock, "_utcnow", return_value=wednesday):
            self.assertEqual(clock.today(), self.WED)
            self.stock("Test rice", 500, "g")
            old = self.meal("Test old risotto", [("Test rice", 400, "g")])
            fresh = self.meal("Test rice bowl", [("Test rice", 400, "g")])
            self.only_slots({"thu": ["dinner"]})
            # Manual and uncooked: kept and claimed if it were not past.
            self.add_row(self.MON, old)
            result, calls = self.rankings()
        self.assertEqual(
            result["plan"]["2030-01-14"]["dinner"]["preserve_reason"], "past"
        )
        self.assertEqual(
            self.details(calls[(self.THU, "dinner")], fresh)["pantry_overlap"],
            1.0,
        )

    # --- past-dated stock, expiry bonus ----------------------------------

    def test_past_dated_row_covers_but_gives_no_expiry_bonus(self):
        # Expired on Sunday, before the week: still counted in B1.
        self.stock("Test rice", 500, "g", expires_on="2030-01-13")
        bowl = self.meal("Test rice bowl", [("Test rice", 400, "g")])
        self.only_slots({"mon": ["dinner"]})
        result, calls = self.rankings()
        details = self.details(calls[(self.MON, "dinner")], bowl)
        self.assertEqual(details["pantry_overlap"], 1.0)
        self.assertEqual(details["expiry_bonus"], 0.0)
        self.assertIsNone(details["expiry_reason"])
        reasons = result["plan"]["2030-01-14"]["dinner"]["reasons"]
        self.assertIn("Uses pantry stock", reasons)
        self.assertFalse([r for r in reasons if r.startswith("uses ")], reasons)

    def test_row_dated_before_the_planned_day_covers_without_bonus(self):
        # Expires Tuesday: a bonus on Monday, none on Thursday, where it
        # still covers the line until B3.
        self.stock("Test rice", 500, "g", expires_on="2030-01-15")
        bowl = self.meal("Test rice bowl", [("Test rice", 400, "g")])
        ctx = self.context()
        monday = self.fit(ctx, bowl, self.MON)
        self.assertEqual(monday.overlap, 1.0)
        self.assertAlmostEqual(monday.expiry_share, 0.8, places=12)
        self.assertEqual(monday.expiry_reason, "uses Test rice before Tuesday")
        thursday = self.fit(ctx, bowl, self.THU)
        self.assertEqual(thursday.overlap, 1.0)
        self.assertEqual(thursday.expiry_share, 0.0)
        self.assertIsNone(thursday.expiry_reason)

    def test_ten_grams_of_an_expiring_kilo_get_one_percent_of_the_bonus(self):
        self.stock("Test cream", 1, "kg", expires_on="2030-01-16")
        sauce = self.meal("Test sauce", [("Test cream", 10, "g")])
        ctx = self.context()
        fit = self.fit(ctx, sauce, self.MON)
        self.assertAlmostEqual(fit.expiry_share, 0.01, places=12)
        self.assertEqual(fit.expiry_reason, "uses Test cream before Wednesday")
        c = self.candidate(ctx, sauce)
        kwargs = dict(slot_target_kcal=600, slot_target_protein=40,
                      days_since_cook=9999, is_weekday=True)
        plain = solver._score_details(c, **kwargs)
        scored = solver._score_details(c, pantry_fit=fit, **kwargs)
        self.assertAlmostEqual(scored["expiry_bonus"], 0.01, places=12)
        self.assertAlmostEqual(
            plain["total"] - scored["total"],
            solver.PANTRY_OVERLAP_WEIGHT * 1.0
            + solver.EXPIRY_BONUS_WEIGHT * 0.01,
            places=12,
        )
        # The pick carries the reason.
        self.only_slots({"mon": ["dinner"]})
        reasons = solver.plan_week(self.MONDAY)["plan"]["2030-01-14"]["dinner"]["reasons"]
        self.assertIn("uses Test cream before Wednesday", reasons)

    def test_stock_expiring_on_the_planned_day_gets_the_bonus(self):
        self.stock("Test cream", 1, "kg", expires_on="2030-01-14")
        sauce = self.meal("Test sauce", [("Test cream", 250, "g")])
        fit = self.fit(self.context(), sauce, self.MON)
        self.assertAlmostEqual(fit.expiry_share, 0.25, places=12)
        self.assertEqual(fit.expiry_reason, "uses Test cream before Monday")

    def test_expiry_bonus_changes_the_pick(self):
        # Equal in every other way, both fully covered; the butter pasta
        # comes first, so it wins a tie. The cream expires on Wednesday.
        self.stock("Test butter", 200, "g")
        self.stock("Test cream", 200, "ml", expires_on="2030-01-16")
        butter = self.meal("Test butter pasta", [("Test butter", 200, "g")])
        cream = self.meal("Test cream pasta", [("Test cream", 200, "ml")])
        self.only_slots({"mon": ["dinner"]})
        result, calls = self.rankings()
        monday = calls[(self.MON, "dinner")]
        self.assertEqual(self.details(monday, butter)["pantry_overlap"], 1.0)
        self.assertEqual(self.details(monday, cream)["pantry_overlap"], 1.0)
        self.assertEqual(monday.ranked[0].candidate.id, cream)
        self.assertAlmostEqual(
            self.details(monday, butter)["total"]
            - self.details(monday, cream)["total"],
            solver.EXPIRY_BONUS_WEIGHT, places=12,
        )
        pick = result["plan"]["2030-01-14"]["dinner"]
        self.assertEqual(pick["recipe_id"], cream)
        self.assertIn("uses Test cream before Wednesday", pick["reasons"])

    def test_no_bonus_for_stock_expiring_after_the_planned_week(self):
        # Next Monday is the first day after the week.
        self.stock("Test cream", 1, "kg", expires_on="2030-01-21")
        sauce = self.meal("Test sauce", [("Test cream", 500, "g")])
        fit = self.fit(self.context(), sauce, self.MON)
        self.assertEqual(fit.overlap, 1.0)
        self.assertEqual(fit.expiry_share, 0.0)

    def test_expiry_bonus_stops_once_the_stock_is_claimed_and_caps_at_one(self):
        self.stock("Test cream", 500, "g", expires_on="2030-01-18")
        self.stock("Test cream", 500, "g", expires_on="2030-01-19")
        first = self.meal("Test cream soup", [("Test cream", 1, "kg")])
        second = self.meal("Test cream pie", [("Test cream", 1, "kg")])
        self.only_slots({"mon": ["dinner"], "tue": ["dinner"]})
        result, calls = self.rankings()
        mon = self.details(calls[(self.MON, "dinner")], first)
        # Two rows, each used whole: 1 + 1, capped at 1. The reason names
        # the earlier of the two equal shares.
        self.assertEqual(mon["expiry_bonus"], 1.0)
        self.assertEqual(mon["expiry_reason"], "uses Test cream before Friday")
        self.assertEqual(result["plan"]["2030-01-15"]["dinner"]["recipe_id"], second)
        tue = self.details(calls[(self.TUE, "dinner")], second)
        self.assertEqual(tue["expiry_bonus"], 0.0)
        self.assertEqual(tue["pantry_overlap"], 0.0)
        self.assertIsNone(tue["expiry_reason"])

    def test_prepared_pick_gets_no_expiry_bonus_and_claims_nothing(self):
        self.stock("Test cream", 1, "kg", expires_on="2030-01-18")
        sauce = self.meal("Test sauce", [("Test cream", 100, "g")])
        ctx = self.context()
        c = self.candidate(ctx, sauce)
        fit = ctx.pantry_fit(c, self.MON, using_prepared=True)
        self.assertEqual(fit.overlap, 1.0)
        self.assertEqual(fit.expiry_share, 0.0)

    # --- fallback, lines, batch ------------------------------------------

    def test_line_in_a_dimension_with_no_stock_row_falls_back_to_presence(self):
        self.stock("Test eggs", 6, "piece")
        self.stock("Test salt", 1, "kg")
        by_mass = self.meal("Test omelette", [("Test eggs", 120, "g")])
        by_count = self.meal("Test big omelette", [("Test eggs", 12, "piece")])
        absent = self.meal("Test bread", [("Test flour", 100, "g")])
        unmeasured = self.meal("Test brine", [("Test salt", None, None)])
        ctx = self.context()
        # No egg row in grams: key presence, as before.
        self.assertEqual(self.fit(ctx, by_mass, self.MON).overlap, 1.0)
        # A count row exists, so quantity decides: 6 pieces < 12.
        self.assertEqual(self.fit(ctx, by_count, self.MON).overlap, 0.0)
        # No flour at all.
        self.assertEqual(self.fit(ctx, absent, self.MON).overlap, 0.0)
        # No quantity ("to taste"): key presence.
        self.assertEqual(self.fit(ctx, unmeasured, self.MON).overlap, 1.0)
        # A fallback line claims nothing: the 6 pieces are all still there.
        ctx.claim(self.candidate(ctx, by_mass), self.MON, 1)
        self.assertEqual(self.fit(ctx, by_mass, self.TUE).overlap, 1.0)
        egg_row = next(r for r in ctx.pantry.rows if r.name == "Test eggs")
        self.assertEqual(egg_row.remaining, 6.0)

    def test_lines_sharing_a_key_and_dimension_count_as_each_line(self):
        # Cooking sums them into one need; that need counts for both lines,
        # covered by quantity or by the presence fallback alike.
        self.stock("Test rice", 500, "g")
        self.stock("Test eggs", 6, "piece")
        by_quantity = self.meal("Test rice bowl", [
            ("Test rice", 200, "g"), ("Test rice", 100, "g"),
            ("Test flour", 100, "g"),
        ])
        by_presence = self.meal("Test omelette", [
            ("Test eggs", 50, "g"), ("Test eggs", 60, "g"),
            ("Test flour", 100, "g"),
        ])
        ctx = self.context()
        fit = self.fit(ctx, by_quantity, self.MON)
        self.assertEqual((fit.covered, fit.lines), (2, 3))
        self.assertAlmostEqual(fit.overlap, 2 / 3, places=12)
        fit = self.fit(ctx, by_presence, self.MON)
        self.assertEqual((fit.covered, fit.lines), (2, 3))

    def test_presence_fallback_sees_claimed_stock_as_gone(self):
        # Rice in grams only; a recipe measuring it in cups falls back to
        # presence, and once a batch has claimed all the rice there is none.
        self.stock("Test rice", 400, "g")
        by_mass = self.meal("Test rice bowl", [("Test rice", 400, "g")])
        by_volume = self.meal("Test rice pudding", [("Test rice", 1, "cup")])
        ctx = self.context()
        self.assertEqual(self.fit(ctx, by_volume, self.MON).overlap, 1.0)
        ctx.claim(self.candidate(ctx, by_mass), self.MON, 1)
        self.assertEqual(self.fit(ctx, by_volume, self.TUE).overlap, 0.0)

    def test_overlap_is_the_share_of_non_optional_lines(self):
        self.stock("Test rice", 1, "kg")
        self.stock("Test chilli", 50, "g")
        bowl = self.meal("Test rice bowl", [
            ("Test rice", 200, "g"),
            ("Test flour", 100, "g"),
            ("Test chilli", 5, "g", True),   # optional: not counted
        ])
        fit = self.fit(self.context(), bowl, self.MON)
        self.assertEqual((fit.covered, fit.lines), (1, 2))
        self.assertEqual(fit.overlap, 0.5)

    def test_virtual_claim_draws_what_cooking_draws(self):
        # Yield 4, cooked fresh for one portion: one whole batch, as
        # meal_service passes max(yield, servings) to consume_for_recipe.
        rows = [
            self.stock("Test rice", 300, "g", expires_on="2030-01-20"),
            self.stock("Test rice", 1, "kg", expires_on="2030-01-16"),
            self.stock("Test milk", 1, "l"),
            self.stock("Test eggs", 6, "piece"),
        ]
        stew = self.meal("Test stew", [
            ("Test rice", 0.5, "kg"),
            ("Test rice", 700, "g"),          # same key and dimension: summed
            ("Test milk", 2, "cup"),
            ("Test eggs", 2, "piece"),
            ("Test eggs", 3, "piece", True),  # optional: not drawn
        ], servings=4)
        ctx = self.context()
        c = self.candidate(ctx, stew)
        self.assertEqual(ctx.batch_scale(c, 1), 1.0)
        ctx.claim(c, self.MON, 1)
        virtual = {r.id: r.remaining for r in ctx.pantry.rows}
        pantry_dao.consume_for_recipe(stew, 4)
        real = {
            row["id"]: float(row["canonical_quantity"])
            for row in db._conn().execute(
                "SELECT id, canonical_quantity FROM pantry_items"
            ).fetchall()
        }
        self.assertEqual(set(virtual), set(rows))
        for rid in rows:
            self.assertAlmostEqual(virtual[rid], real[rid], places=9)
        # 1.2 kg of rice from the 1 kg row expiring first, then 200 g.
        self.assertAlmostEqual(virtual[rows[1]], 0.0, places=9)
        self.assertAlmostEqual(virtual[rows[0]], 100.0, places=9)

    # --- determinism, empty pantry, agreement -----------------------------

    def pantry_fixture(self) -> list[int]:
        self.stock("Test rice", 900, "g", expires_on="2030-01-17")
        self.stock("Test rice", 500, "g", expires_on="2030-01-17")
        self.stock("Test cream", 400, "ml", expires_on="2030-01-16")
        self.stock("Test eggs", 6, "piece")
        self.stock("Test spinach", 200, "g", expires_on="2030-01-15")
        recipes = [
            self.meal("Test risotto", [("Test rice", 300, "g"),
                                       ("Test cream", 100, "ml")], kcal=650),
            self.meal("Test rice bowl", [("Test rice", 400, "g"),
                                         ("Test eggs", 2, "piece")], kcal=600),
            self.meal("Test frittata", [("Test eggs", 4, "piece"),
                                        ("Test spinach", 150, "g")], kcal=500),
            self.meal("Test cream pasta", [("Test pasta", 200, "g"),
                                           ("Test cream", 200, "ml")], kcal=700),
            self.meal("Test spinach rice", [("Test rice", 300, "g"),
                                            ("Test spinach", 100, "g")], kcal=550),
            self.meal("Test bean stew", [("Test beans", 400, "g")], kcal=600),
            self.meal("Test omelette", [("Test eggs", 3, "piece")], kcal=450),
            self.meal("Test lentils", [("Test lentils", 250, "g")], kcal=620),
        ]
        self.only_slots({dow: ["dinner"] for dow in solver.DAY_OF_WEEK})
        return recipes

    def test_ordering_is_deterministic_over_two_runs(self):
        self.pantry_fixture()
        first = solver.plan_week(self.MONDAY)
        second = solver.plan_week(self.MONDAY)
        self.assertEqual(json.dumps(first, sort_keys=True),
                         json.dumps(second, sort_keys=True))
        reasons = [r for day in first["plan"].values()
                   for item in day.values() for r in item.get("reasons", [])]
        self.assertTrue(any(r.startswith("uses ") for r in reasons), reasons)

    def test_pantry_of_unused_keys_plans_as_an_empty_pantry(self):
        self.pantry_fixture()
        db._conn().execute("DELETE FROM pantry_items")
        empty = solver.plan_week(self.MONDAY)
        self.stock("Test saffron", 1, "g", expires_on="2030-01-15")
        self.stock("Test vinegar", 1, "l")
        unrelated = solver.plan_week(self.MONDAY)
        self.assertEqual(json.dumps(empty, sort_keys=True),
                         json.dumps(unrelated, sort_keys=True))

    def test_rank_slot_and_plan_week_agree_on_picks(self):
        self.pantry_fixture()
        result = solver.plan_week(self.MONDAY)
        # Replay with a fresh context: each slot's rank_slot top candidate,
        # scored against the pantry as the earlier picks left it, is the
        # pick plan_week made.
        ctx = self.context()
        planned, picks = set(), 0
        for d in self.DAYS:
            item = result["plan"][d.isoformat()]["dinner"]
            targets = result["targets"][d.isoformat()]["slots"]["dinner"]
            ranking = solver.rank_slot(
                ctx, d, "dinner", target_kcal=targets["kcal"],
                target_protein=targets["protein_g"],
                planned_this_week=planned,
            )
            if item.get("empty"):
                self.assertIsNone(ranking.best)
                continue
            best = ranking.best
            self.assertEqual(item["recipe_id"], best.candidate.id)
            self.assertEqual(item["score"], round(best.score, 3))
            self.assertFalse(best.using_prepared)
            ctx.claim(best.candidate, d, ctx.default_servings)
            planned.add(best.candidate.id)
            picks += 1
        self.assertGreaterEqual(picks, 5)


class DayBalanceTests(unittest.TestCase):
    """B1 step 10: a day's targets start from step 6's base targets and
    kept-row balance; then each fresh pick's error against the target it
    was scored on is spread over the day's later unfilled planned slots, in
    proportion to their shares, before the next pick is ranked. The
    proposal's targets show the target each pick was scored against.

    Default profile: 2000 kcal / 130 g; split 0.20 / 0.30 / 0.35 / 0.15, so
    with every slot planned the bases are 400/26, 600/39, 700/46, 300/19;
    with lunch and dinner only, 923/60 and 1077/70."""

    MONDAY = PastDaysAndPlannerSlotsTests.MONDAY
    DAYS = PastDaysAndPlannerSlotsTests.DAYS
    MON, TUE = DAYS[0], DAYS[1]
    SHARES = {"breakfast": 0.20, "lunch": 0.30, "dinner": 0.35,
              "snack": 0.15}

    setUp = PastDaysAndPlannerSlotsTests.setUp
    set_today = PastDaysAndPlannerSlotsTests.set_today
    set_instant = PastDaysAndPlannerSlotsTests.set_instant
    make_meal = PastDaysAndPlannerSlotsTests.make_meal
    add_row = PastDaysAndPlannerSlotsTests.add_row
    patch_slots = PastDaysAndPlannerSlotsTests.patch_slots
    set_slots = PastDaysAndPlannerSlotsTests.set_slots

    # --- helpers ---------------------------------------------------------

    def only(self, **days) -> None:
        """Plan only the given weekdays' slots; every other day nothing."""
        self.set_slots({**{d: [] for d in solver.DAY_OF_WEEK}, **days})

    def monday(self, week: dict) -> tuple[dict, dict]:
        day = self.MON.isoformat()
        return week["plan"][day], week["targets"][day]["slots"]

    @staticmethod
    def scored(slots: dict, slot: str) -> tuple:
        return (slots[slot]["kcal"], slots[slot]["protein_g"])

    @staticmethod
    def without_running_balance():
        """plan_week as at step 6: kept rows balanced, picks ignored."""
        original = solver.day_slot_targets

        def step6_only(**kwargs):
            kwargs.pop("picked", None)
            return original(**kwargs)

        return mock.patch.object(solver, "day_slot_targets",
                                 side_effect=step6_only)

    def delete_row(self, day: date, slot: str) -> None:
        db._conn().execute("DELETE FROM meal_plan WHERE date = ? AND slot = ?",
                           (day.isoformat(), slot))

    # --- Plan A's check ----------------------------------------------------

    def test_manual_lunch_far_above_its_share_makes_dinner_the_lighter(self):
        # Plan check. Lunch and dinner planned (923/60, 1077/70).
        fitted = self.make_meal("Test fitted lunch", kcal=923, protein=60,
                                meal_slot="lunch")
        feast = self.make_meal("Test feast", kcal=1500, protein=90,
                               meal_slot="lunch")
        light = self.make_meal("Test light dinner", kcal=500, protein=40,
                               meal_slot="dinner")
        heavy = self.make_meal("Test heavy dinner", kcal=1077, protein=70,
                               meal_slot="dinner")
        self.only(mon=["lunch", "dinner"])
        self.add_row(self.MON, "lunch", feast, origin="manual")
        plan, slots = self.monday(solver.plan_week(self.MONDAY))
        self.assertEqual(
            (plan["lunch"]["recipe_id"], plan["lunch"]["preserve_reason"]),
            (feast, "manual"),
        )
        # 2000 - 1500, 130 - 90.
        self.assertEqual(self.scored(slots, "dinner"), (500, 40))
        self.assertEqual(plan["dinner"]["recipe_id"], light)
        # The lunch removed: lunch is picked fresh at its base, error 0,
        # and the heavier dinner wins.
        self.delete_row(self.MON, "lunch")
        plan, slots = self.monday(solver.plan_week(self.MONDAY))
        self.assertEqual(plan["lunch"]["recipe_id"], fitted)
        self.assertEqual(self.scored(slots, "dinner"), (1077, 70))
        self.assertEqual(plan["dinner"]["recipe_id"], heavy)

    # --- running error of fresh picks ----------------------------------------

    def test_high_breakfast_pick_lowers_later_targets_and_day_sums(self):
        big = self.make_meal("Test big breakfast", kcal=1000, protein=50,
                             meal_slot="breakfast")
        lunch = self.make_meal("Test lunch bowl", kcal=375, protein=30,
                               meal_slot="lunch")
        light = self.make_meal("Test light dinner", kcal=400, protein=30,
                               meal_slot="dinner")
        heavy = self.make_meal("Test heavy dinner", kcal=700, protein=46,
                               meal_slot="dinner")
        snack = self.make_meal("Test snack bar", kcal=100, protein=5,
                               meal_slot="snack")
        self.only(mon=list(solver.SLOTS))
        week = solver.plan_week(self.MONDAY)
        plan, slots = self.monday(week)
        self.assertEqual(
            [plan[s]["recipe_id"] for s in solver.SLOTS],
            [big, lunch, light, snack],
        )
        # Breakfast is scored on its base; its error (400 - 1000 = -600,
        # 26 - 50 = -24) is spread 0.30 : 0.35 : 0.15 over lunch, dinner
        # and snack: -225, -262, -113 and -9, -10, -5.
        self.assertEqual(self.scored(slots, "breakfast"), (400, 26))
        self.assertEqual(self.scored(slots, "lunch"), (375, 30))
        # Lunch fits exactly (error 0); dinner's target drops by 262 / 10.
        self.assertEqual(self.scored(slots, "dinner"), (438, 36))
        # Dinner's own error (+38, +6) goes to the snack alone.
        self.assertEqual(self.scored(slots, "snack"), (187 + 38, 14 + 6))
        # The last slot's target is what the day has left: the picks
        # before it plus its target are the day's total.
        for macro, total in (("kcal", 2000), ("protein_g", 130)):
            self.assertEqual(
                sum(plan[s][macro] for s in ("breakfast", "lunch", "dinner"))
                + slots["snack"][macro],
                total,
            )
            self.assertEqual(
                sum(slots[s][f"balanced_{macro}"] for s in solver.SLOTS),
                total,
            )
        # Without the running balance dinner is scored on its base (700/46)
        # and the heavier one wins.
        with self.without_running_balance():
            plain = solver.plan_week(self.MONDAY)
        plain_plan, plain_slots = self.monday(plain)
        self.assertEqual(self.scored(plain_slots, "dinner"), (700, 46))
        self.assertEqual(plain_plan["dinner"]["recipe_id"], heavy)
        # rank_slot against the targets the proposal shows, replayed with a
        # fresh context, gives every pick and its score.
        ctx = solver.build_plan_context(week_start=self.MON)
        used: set[int] = set()
        for slot in solver.SLOTS:
            ranking = solver.rank_slot(
                ctx, self.MON, slot,
                target_kcal=slots[slot]["kcal"],
                target_protein=slots[slot]["protein_g"],
                planned_this_week=used, used_today=used,
            )
            self.assertEqual(ranking.best.candidate.id,
                             plan[slot]["recipe_id"], slot)
            self.assertEqual(round(ranking.best.score, 3),
                             plan[slot]["score"], slot)
            ctx.claim(ranking.best.candidate, self.MON, ctx.default_servings)
            used.add(ranking.best.candidate.id)

    def test_unknown_pick_does_not_shift_later_targets(self):
        broth = make_recipe_with_nutrition("Test plain broth",
                                           [("Water", None, None)])
        self.make_meal("Test lunch bowl", kcal=500, protein=30,
                       meal_slot="lunch")
        self.make_meal("Test supper", kcal=500, protein=30,
                       meal_slot="dinner")
        self.make_meal("Test snack bar", kcal=200, protein=10,
                       meal_slot="snack")
        self.only(mon=list(solver.SLOTS))
        plan, slots = self.monday(solver.plan_week(self.MONDAY))
        self.assertEqual(plan["breakfast"]["recipe_id"], broth)
        self.assertEqual(
            (plan["breakfast"]["kcal"], plan["breakfast"]["protein_g"]),
            (None, None),
        )
        # Lunch is scored on its base, as if breakfast were on target ...
        self.assertEqual(self.scored(slots, "lunch"), (600, 39))
        # ... while lunch's own error (+100, +9) moves dinner and snack.
        self.assertEqual(self.scored(slots, "dinner"), (700 + 70, 46 + 6))

        # Each macro on its own: an unknown one moves nothing for itself.
        def targets(picked):
            return solver.day_slot_targets(
                day_kcal=2000, day_protein=130, shares=self.SHARES,
                planned=solver.SLOTS, kept={}, picked=picked,
            )["slots"]

        later = ("lunch", "dinner", "snack")
        none = targets({})
        self.assertEqual(targets({"breakfast": (None, None)}), none)
        kcal_only = targets({"breakfast": (1000, None)})
        self.assertEqual([kcal_only[s]["kcal"] for s in later],
                         [375, 438, 187])
        self.assertEqual([kcal_only[s]["protein_g"] for s in later],
                         [none[s]["protein_g"] for s in later])
        protein_only = targets({"breakfast": (None, 50)})
        self.assertEqual([protein_only[s]["kcal"] for s in later],
                         [none[s]["kcal"] for s in later])
        self.assertEqual([protein_only[s]["protein_g"] for s in later],
                         [30, 36, 14])
        # A pick never moves its own or an earlier slot's target, and the
        # last slot's error has nowhere to go.
        self.assertEqual(targets({"snack": (900, 90)}), none)
        moved = targets({"breakfast": (1000, 50), "lunch": (100, 1)})
        self.assertEqual(self.scored(moved, "breakfast"), (400, 26))
        self.assertEqual(self.scored(moved, "lunch"), (375, 30))

    def test_running_targets_are_carried_below_zero_and_shown_at_zero(self):
        # A training day (+500 kcal at dinner): bases 400, 600, 1200, 300.
        # A 2240 kcal breakfast (error -1840) leaves lunch at -90, dinner
        # at 395 and snack at -45. A 100 kcal lunch is then 190 under what
        # the day has left for it (not 100 under the 0 it was shown), so
        # dinner and snack share -190: dinner 395 - 133 = 262.
        def targets(picked):
            return solver.day_slot_targets(
                day_kcal=2000, day_protein=130, shares=self.SHARES,
                planned=solver.SLOTS, kept={}, picked=picked,
                slot_deltas={"dinner": (500, 0)},
            )["slots"]

        slots = targets({"breakfast": (2240, None)})
        self.assertEqual(
            [slots[s]["kcal"] for s in ("lunch", "dinner", "snack")],
            [0, 395, 0],
        )
        slots = targets({"breakfast": (2240, None), "lunch": (100, None)})
        self.assertEqual(
            [slots[s]["kcal"] for s in ("lunch", "dinner", "snack")],
            [0, 262, 0],
        )
        # Swamped: every later target stops at 0.
        slots = targets({"breakfast": (4000, 400), "lunch": (0, 0)})
        self.assertEqual(
            [self.scored(slots, s) for s in ("lunch", "dinner", "snack")],
            [(0, 0)] * 3,
        )

    def test_prepared_portion_pick_counts_in_the_balance(self):
        # Monday cooks a batch of 2 (1000 kcal / 65 g a portion); Tuesday's
        # lunch eats the second portion. Its error (923 - 1000, 60 - 65)
        # moves Tuesday's dinner: 1077 - 77, 70 - 5.
        batch = self.make_meal("Test batch curry", kcal=1000, protein=65,
                               servings=2)
        plate = self.make_meal("Test plate", kcal=300, protein=20,
                               meal_slot="dinner")
        self.only(mon=["dinner"], tue=["lunch", "dinner"])
        week = solver.plan_week(self.MONDAY)
        self.assertEqual(
            week["plan"][self.MON.isoformat()]["dinner"]["recipe_id"], batch
        )
        tuesday = week["plan"][self.TUE.isoformat()]
        slots = week["targets"][self.TUE.isoformat()]["slots"]
        self.assertEqual(tuesday["lunch"]["recipe_id"], batch)
        self.assertIs(tuesday["lunch"]["uses_prepared"], True)
        self.assertEqual(self.scored(slots, "lunch"), (923, 60))
        self.assertEqual(tuesday["dinner"]["recipe_id"], plate)
        self.assertEqual(self.scored(slots, "dinner"), (1000, 65))

    def test_empty_slot_moves_no_later_target(self):
        # Lunch and dinner planned; no recipe fits lunch, one fits dinner.
        # An empty slot holds no meal, so dinner is scored on its balanced
        # target (1077 / 70), not on it plus lunch's unmet 923 / 60.
        supper = self.make_meal("Test supper", kcal=900, protein=60,
                                meal_slot="dinner")
        self.only(mon=["lunch", "dinner"])
        plan, slots = self.monday(solver.plan_week(self.MONDAY))
        self.assertIs(plan["lunch"]["empty"], True)
        self.assertEqual(plan["dinner"]["recipe_id"], supper)
        self.assertEqual(
            self.scored(slots, "dinner"),
            (slots["dinner"]["balanced_kcal"],
             slots["dinner"]["balanced_protein_g"]),
        )
        self.assertEqual(self.scored(slots, "dinner"), (1077, 70))

    def test_repeat_pick_counts_in_the_balance(self):
        feast = self.make_meal("Test feast", kcal=1200, protein=80,
                               meal_slot="lunch")
        set_last_cooked(feast, "2030-01-10T12:00:00+00:00")
        self.make_meal("Test supper", kcal=500, protein=30,
                       meal_slot="dinner")
        self.only(mon=["lunch", "dinner"])
        plan, slots = self.monday(solver.plan_week(self.MONDAY))
        self.assertEqual(plan["lunch"]["recipe_id"], feast)
        self.assertIs(plan["lunch"]["repeat"], True)
        # 1077 + (923 - 1200), 70 + (60 - 80).
        self.assertEqual(self.scored(slots, "dinner"), (800, 50))

    # --- kept rows with the running balance --------------------------------

    def test_kept_snack_after_dinner_reduces_dinner_by_its_kcal(self):
        # Plan check, where it holds literally: snacks switched off with a
        # kept snack row, breakfast off, lunch off with a kept manual lunch;
        # dinner is the day's only unfilled planned slot, so its target is
        # the day's total minus every kept row.
        self.make_meal("Test supper", kcal=900, protein=60,
                       meal_slot="dinner")
        yoghurt = self.make_meal("Test yoghurt", kcal=300, protein=20,
                                 meal_slot="snack")
        sandwich = self.make_meal("Test sandwich", kcal=500, protein=30,
                                  meal_slot="lunch")
        self.only(mon=["dinner"])
        self.add_row(self.MON, "lunch", sandwich, origin="manual")
        self.add_row(self.MON, "snack", yoghurt)
        plan, slots = self.monday(solver.plan_week(self.MONDAY))
        self.assertEqual(plan["snack"]["preserve_reason"], "not planned")
        self.assertEqual(slots["dinner"]["base_kcal"], 2000)
        self.assertEqual(self.scored(slots, "dinner"),
                         (2000 - 500 - 300, 130 - 30 - 20))
        # Without the snack row the dinner target is 300 kcal higher.
        self.delete_row(self.MON, "snack")
        _plan, slots = self.monday(solver.plan_week(self.MONDAY))
        self.assertEqual(self.scored(slots, "dinner"), (2000 - 500, 130 - 30))

    def test_kept_snack_in_a_planned_slot_is_netted_against_its_share(self):
        # Every slot planned and a locked 500 kcal / 25 g snack: the row
        # first uses its own slot's base (300 / 19); only the excess, -200
        # and -6, is spread 0.20 : 0.30 : 0.35 over breakfast, lunch and
        # dinner. Dinner drops by 82, not by the snack's 500.
        slots = solver.day_slot_targets(
            day_kcal=2000, day_protein=130, shares=self.SHARES,
            planned=solver.SLOTS, kept={"snack": (500, 25)},
        )["slots"]
        self.assertEqual(
            [slots[s]["balanced_kcal"] for s in ("breakfast", "lunch",
                                                 "dinner")],
            [400 - 47, 600 - 71, 700 - 82],
        )
        self.assertEqual(
            [slots[s]["balanced_protein_g"] for s in ("breakfast", "lunch",
                                                      "dinner")],
            [26 - 1, 39 - 2, 46 - 3],
        )
        self.assertEqual(
            sum(slots[s]["balanced_kcal"] for s in ("breakfast", "lunch",
                                                    "dinner")),
            2000 - 500,
        )
        # In a plan, with breakfast and lunch picked before it, dinner (the
        # last open slot) gets what the day has left.
        self.make_meal("Test oats", kcal=450, protein=28,
                       meal_slot="breakfast")
        self.make_meal("Test lunch bowl", kcal=650, protein=41,
                       meal_slot="lunch")
        self.make_meal("Test supper", kcal=500, protein=30,
                       meal_slot="dinner")
        bar = self.make_meal("Test protein bar", kcal=500, protein=25,
                             meal_slot="snack")
        self.only(mon=list(solver.SLOTS))
        self.add_row(self.MON, "snack", bar, locked=1)
        plan, slots = self.monday(solver.plan_week(self.MONDAY))
        self.assertEqual(plan["snack"]["preserve_reason"], "locked")
        self.assertIsNone(slots["snack"]["kcal"])
        self.assertEqual(self.scored(slots, "breakfast"), (353, 25))
        self.assertEqual(self.scored(slots, "dinner"),
                         (2000 - 500 - 450 - 650, 130 - 25 - 28 - 41))

    # --- nothing moves when the running error is zero ------------------------

    def test_zero_running_error_leaves_targets_and_picks_unchanged(self):
        # Every slot planned every day, an exact fit per slot per day plus
        # a decoy per slot: every pick hits its base, so every target is
        # its base and the week is what step 6 alone plans.
        bases = {"breakfast": (400, 26), "lunch": (600, 39),
                 "dinner": (700, 46), "snack": (300, 19)}
        for slot, (kcal, protein) in bases.items():
            for n in range(7):
                self.make_meal(f"Test {slot} {n}", kcal=kcal,
                               protein=protein, meal_slot=slot)
            self.make_meal(f"Test {slot} decoy", kcal=kcal * 1.3,
                           protein=protein * 0.7, meal_slot=slot)
        week = solver.plan_week(self.MONDAY)
        for day in self.DAYS:
            items = week["plan"][day.isoformat()]
            slots = week["targets"][day.isoformat()]["slots"]
            for slot, (kcal, protein) in bases.items():
                self.assertEqual(
                    (slots[slot]["base_kcal"], slots[slot]["base_protein_g"],
                     slots[slot]["kcal"], slots[slot]["protein_g"],
                     items[slot]["kcal"], items[slot]["protein_g"]),
                    (kcal, protein) * 3, (day, slot),
                )
                self.assertNotIn("decoy", items[slot]["name"])
        with self.without_running_balance():
            plain = solver.plan_week(self.MONDAY)
        self.assertEqual(json.dumps(week, sort_keys=True),
                         json.dumps(plain, sort_keys=True))


class DayAndWeekTotalsTests(unittest.TestCase):
    """B1 step 11: per-day and per-week kcal / protein_g of the plan's
    items against the targets. Only known values are added; an unknown is
    counted in `count` but never in `*_known`, and is never read as 0.

    An item's kcal / protein_g is the recipe's per-serving value times the
    row's servings, the same number the proposal and the Week cell show;
    the totals add those numbers as they are."""

    MONDAY = PastDaysAndPlannerSlotsTests.MONDAY
    MON, TUE = PastDaysAndPlannerSlotsTests.DAYS[:2]

    setUp = PastDaysAndPlannerSlotsTests.setUp
    set_today = PastDaysAndPlannerSlotsTests.set_today
    set_instant = PastDaysAndPlannerSlotsTests.set_instant
    make_meal = PastDaysAndPlannerSlotsTests.make_meal
    add_row = PastDaysAndPlannerSlotsTests.add_row
    patch_slots = PastDaysAndPlannerSlotsTests.patch_slots
    set_slots = PastDaysAndPlannerSlotsTests.set_slots
    propose = PastDaysAndPlannerSlotsTests.propose

    def keep_everything(self) -> None:
        """No slot is planned, so every row is kept as it is."""
        self.set_slots({d: [] for d in solver.DAY_OF_WEEK})

    def week_from_api(self) -> dict:
        response = self.client.get(f"/api/plan/week?start={self.MONDAY}")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def seed_week(self) -> None:
        """Mon: 400/20 + 2 servings of 300/25 (600/50) + an unknown recipe.
        Tue: 500/40 and an unknown recipe."""
        known_a = self.make_meal("Test known A", kcal=400, protein=20)
        known_b = self.make_meal("Test known B", kcal=300, protein=25)
        known_c = self.make_meal("Test known C", kcal=500, protein=40)
        unknown = make_recipe("Test unknown")
        self.add_row(self.MON, "breakfast", known_a, origin="manual")
        self.add_row(self.MON, "lunch", known_b, origin="manual", servings=2)
        self.add_row(self.MON, "dinner", unknown, origin="manual")
        self.add_row(self.TUE, "lunch", known_c, origin="manual")
        self.add_row(self.TUE, "dinner", unknown, origin="manual")
        self.keep_everything()

    def test_day_with_one_unknown_recipe_shows_known_subtotal(self):
        self.seed_week()
        day = solver.plan_week(self.MONDAY)["totals"]["days"][self.MON.isoformat()]
        self.assertEqual(
            {k: day[k] for k in ("kcal", "protein_g", "kcal_known",
                                 "protein_known", "count")},
            {"kcal": 1000, "protein_g": 70, "kcal_known": 2,
             "protein_known": 2, "count": 3},
        )

    def test_servings_scale_the_item_and_the_total_adds_that_number(self):
        self.seed_week()
        week = solver.plan_week(self.MONDAY)
        lunch = week["plan"][self.MON.isoformat()]["lunch"]
        self.assertEqual((lunch["kcal"], lunch["protein_g"]), (600, 50))
        self.assertEqual(
            week["totals"]["days"][self.MON.isoformat()]["kcal"],
            400 + lunch["kcal"],
        )

    def test_week_total_equals_sum_of_known_values(self):
        self.seed_week()
        totals = solver.plan_week(self.MONDAY)["totals"]
        known = [
            item
            for slots in solver.plan_week(self.MONDAY)["plan"].values()
            for item in slots.values() if item["kcal"] is not None
        ]
        self.assertEqual(totals["week"]["kcal"], sum(i["kcal"] for i in known))
        self.assertEqual(totals["week"]["kcal"], 1500)
        self.assertEqual(totals["week"]["protein_g"], 110)
        self.assertEqual(totals["week"]["kcal_known"], 3)
        # 3 recipes with values, 2 rows of an unknown recipe.
        self.assertEqual(totals["week"]["count"], 5)

    def test_kept_unknown_row_counts_but_is_not_known(self):
        self.seed_week()
        tue = solver.plan_week(self.MONDAY)["totals"]["days"][self.TUE.isoformat()]
        self.assertEqual((tue["kcal"], tue["kcal_known"], tue["count"]),
                         (500, 1, 2))

    def test_all_unknown_day_is_none_not_zero(self):
        unknown = make_recipe("Test unknown")
        unknown2 = make_recipe("Test unknown two")
        self.add_row(self.MON, "lunch", unknown, origin="manual")
        self.add_row(self.MON, "dinner", unknown2, origin="manual")
        self.keep_everything()
        for totals in (
            solver.plan_week(self.MONDAY)["totals"],
            solver.week_totals(self.MONDAY),
        ):
            day = totals["days"][self.MON.isoformat()]
            self.assertIsNone(day["kcal"])
            self.assertIsNone(day["protein_g"])
            self.assertEqual((day["kcal_known"], day["protein_known"],
                              day["count"]), (0, 0, 2))
            self.assertIsNone(totals["week"]["kcal"])
            # A day with no meal at all: None, not 0, and a count of 0.
            empty = totals["days"][self.TUE.isoformat()]
            self.assertEqual((empty["kcal"], empty["count"]), (None, 0))

    def test_helper_ignores_empty_skipped_and_none_items(self):
        result = solver.nutrition_totals([
            None,
            {"recipe_id": None, "empty": True, "kcal": None},
            {"recipe_id": 1, "kcal": 100, "protein_g": None},
            {"recipe_id": 2, "kcal": None, "protein_g": 10,
             "status": "skipped"},
            {"recipe_id": None, "free_text": "x", "kcal": None,
             "protein_g": None},
        ])
        self.assertEqual(result, {"kcal": 100, "protein_g": None,
                                  "kcal_known": 1, "protein_known": 0,
                                  "count": 2})
        self.assertEqual(
            solver.nutrition_totals([]),
            {"kcal": None, "protein_g": None, "kcal_known": 0,
             "protein_known": 0, "count": 0},
        )

    def test_fresh_picks_total_against_the_proposal_targets(self):
        self.make_meal("Test lunch pick", kcal=700, protein=45)
        self.set_slots({
            **{d: [] for d in solver.DAY_OF_WEEK}, "mon": ["lunch"],
        })
        proposal = self.propose()
        monday = proposal["totals"]["days"][self.MON.isoformat()]
        self.assertEqual((monday["kcal"], monday["protein_g"], monday["count"]),
                         (700, 45, 1))
        targets = proposal["targets"][self.MON.isoformat()]
        self.assertEqual(
            (monday["target_kcal"], monday["target_protein_g"]),
            (targets["kcal"], targets["protein_g"]),
        )
        week = proposal["totals"]["week"]
        self.assertEqual(week["target_kcal"], sum(
            d["target_kcal"] for d in proposal["totals"]["days"].values()
        ))

    def test_past_day_target_is_the_full_day_target(self):
        self.set_today(self.TUE)
        meal = self.make_meal("Test past meal", kcal=800, protein=50)
        self.add_row(self.MON, "lunch", meal, origin="manual")
        proposal = self.propose()
        monday = proposal["totals"]["days"][self.MON.isoformat()]
        self.assertNotIn(self.MON.isoformat(), proposal["targets"])
        self.assertEqual((monday["kcal"], monday["target_kcal"],
                          monday["target_protein_g"]), (800, 2000, 130))

    def test_list_week_returns_protein_and_totals(self):
        self.seed_week()
        data = self.week_from_api()
        monday = data["plan"][self.MON.isoformat()]
        self.assertEqual(monday["lunch"]["protein_g"], 50)
        self.assertEqual(monday["lunch"]["kcal"], 600)
        self.assertIsNone(monday["dinner"]["kcal"])
        self.assertIsNone(monday["dinner"]["protein_g"])
        totals = data["totals"]
        mon = totals["days"][self.MON.isoformat()]
        self.assertEqual((mon["kcal"], mon["protein_g"], mon["kcal_known"],
                          mon["count"]), (1000, 70, 2, 3))
        self.assertEqual((mon["target_kcal"], mon["target_protein_g"]),
                         (2000, 130))
        self.assertEqual((totals["week"]["kcal"], totals["week"]["count"],
                          totals["week"]["target_kcal"]), (1500, 5, 14000))

    def test_list_week_totals_match_the_proposal_totals(self):
        self.seed_week()
        saved = self.week_from_api()["totals"]
        proposed = solver.plan_week(self.MONDAY)["totals"]
        for day, totals in saved["days"].items():
            for key in ("kcal", "protein_g", "kcal_known", "count"):
                self.assertEqual(totals[key], proposed["days"][day][key], key)

    def test_training_day_target_adds_the_training_delta(self):
        meal = self.make_meal("Test training meal")
        self.add_row(self.MON, "lunch", meal, origin="manual", training=1)
        self.keep_everything()
        totals = solver.week_totals(self.MONDAY)["days"]
        self.assertGreater(totals[self.MON.isoformat()]["target_kcal"],
                           totals[self.TUE.isoformat()]["target_kcal"])


    # --- review fixes: skipped rows, training targets, commit --------------

    commit = PastDaysAndPlannerSlotsTests.commit
    TOTAL_KEYS = ("kcal", "protein_g", "kcal_known", "protein_known", "count")

    def test_skipped_rows_are_not_counted_and_both_paths_agree(self):
        self.set_today(self.TUE)
        meal = self.make_meal("Test eaten", kcal=500, protein=30)
        skipped = self.make_meal("Test skipped", kcal=900, protein=60)
        self.add_row(self.MON, "lunch", skipped, origin="manual",
                     status="skipped")
        self.add_row(self.MON, "dinner", meal, origin="manual")
        self.add_row(self.TUE, "lunch", skipped, origin="manual",
                     status="skipped")
        self.add_row(self.TUE, "dinner", meal, origin="manual")
        self.keep_everything()
        proposed = solver.plan_week(self.MONDAY)["totals"]
        saved = solver.week_totals(self.MONDAY)
        for day in (self.MON, self.TUE):
            iso = day.isoformat()
            self.assertEqual(proposed["days"][iso]["count"], 1)
            self.assertEqual(proposed["days"][iso]["kcal"], 500)
        for day, totals in saved["days"].items():
            for key in self.TOTAL_KEYS + ("target_kcal", "target_protein_g"):
                self.assertEqual(totals[key], proposed["days"][day][key],
                                 (day, key))
        for key in self.TOTAL_KEYS + ("target_kcal", "target_protein_g"):
            self.assertEqual(saved["week"][key], proposed["week"][key], key)
        self.assertEqual(proposed["week"]["count"], 2)

    def test_skipped_row_is_not_a_kept_amount_in_the_day_balance(self):
        # Lunch and dinner planned (923 / 1077). A kept manual skipped
        # lunch of 900 kcal was not eaten: it brings 0, so dinner makes up
        # the whole day (2000), not 1077 + (923 - 900).
        self.set_slots({**{d: [] for d in solver.DAY_OF_WEEK},
                        "mon": ["lunch", "dinner"]})
        lunch = self.make_meal("Test skipped lunch", kcal=900, protein=60)
        self.add_row(self.MON, "lunch", lunch, origin="manual",
                     status="skipped")
        week = solver.plan_week(self.MONDAY)
        day = self.MON.isoformat()
        self.assertTrue(week["plan"][day]["lunch"]["preserved"])
        self.assertEqual(week["plan"][day]["lunch"]["recipe_id"], lunch)
        slots = week["targets"][day]["slots"]
        self.assertEqual(slots["dinner"]["balanced_kcal"], 2000)
        self.assertEqual(slots["dinner"]["balanced_protein_g"], 130)
        self.assertIsNone(slots["lunch"]["kcal"])

    def set_training_deltas(self, kcal=300, protein=40, per_slot=None):
        db.update_user_profile(training_kcal_delta=kcal,
                               training_protein_delta=protein)
        if per_slot is not None:
            db.kv_set("training_delta_per_slot", per_slot)

    def test_week_target_sums_days_with_one_training_day(self):
        self.set_training_deltas()
        meal = self.make_meal("Test training meal")
        self.add_row(self.MON, "lunch", meal, origin="manual", training=1)
        self.keep_everything()
        for totals in (solver.week_totals(self.MONDAY),
                       solver.plan_week(self.MONDAY)["totals"]):
            self.assertEqual(totals["days"][self.MON.isoformat()]
                             ["target_kcal"], 2300)
            self.assertEqual(totals["days"][self.MON.isoformat()]
                             ["target_protein_g"], 170)
            self.assertEqual(totals["week"]["target_kcal"], 6 * 2000 + 2300)
            self.assertEqual(totals["week"]["target_protein_g"],
                             6 * 130 + 170)

    def test_past_training_day_target_includes_the_delta(self):
        self.set_training_deltas()
        self.set_today(self.TUE)
        meal = self.make_meal("Test past training meal")
        self.add_row(self.MON, "lunch", meal, origin="manual", training=1)
        self.keep_everything()
        proposal = solver.plan_week(self.MONDAY)
        self.assertNotIn(self.MON.isoformat(), proposal["targets"])
        monday = proposal["totals"]["days"][self.MON.isoformat()]
        self.assertEqual((monday["target_kcal"], monday["target_protein_g"]),
                         (2300, 170))

    def test_per_slot_training_delta_is_in_the_day_target(self):
        self.set_training_deltas(per_slot={
            "lunch": {"kcal": 100, "protein_g": 7},
            "dinner": {"kcal": 50, "protein_g": 3},
        })
        meal = self.make_meal("Test slot delta meal")
        self.add_row(self.MON, "lunch", meal, origin="manual", training=1)
        self.keep_everything()
        for totals in (solver.week_totals(self.MONDAY),
                       solver.plan_week(self.MONDAY)["totals"]):
            monday = totals["days"][self.MON.isoformat()]
            self.assertEqual((monday["target_kcal"],
                              monday["target_protein_g"]),
                             (2000 + 300 + 150, 130 + 40 + 10))

    def test_week_totals_include_a_past_days_items(self):
        self.set_today(self.TUE)
        past = self.make_meal("Test past", kcal=800, protein=50)
        later = self.make_meal("Test later", kcal=600, protein=40)
        self.add_row(self.MON, "lunch", past, origin="manual")
        self.add_row(self.TUE, "lunch", later, origin="manual")
        self.keep_everything()
        week = solver.plan_week(self.MONDAY)["totals"]["week"]
        self.assertEqual((week["kcal"], week["protein_g"], week["count"]),
                         (1400, 90, 2))

    def test_commit_response_carries_totals(self):
        self.make_meal("Test lunch pick", kcal=700, protein=45)
        self.set_slots({**{d: [] for d in solver.DAY_OF_WEEK},
                        "mon": ["lunch"]})
        result = self.commit(self.propose())
        monday = result["totals"]["days"][self.MON.isoformat()]
        self.assertEqual((monday["kcal"], monday["protein_g"],
                          monday["count"]), (700, 45, 1))
        self.assertEqual(result["totals"]["week"]["target_kcal"], 14000)



class SwapAlternativesTests(unittest.TestCase):
    """B1 step 12: GET /api/plan/<date>/<slot>/alternatives lists the best
    SWAP_ALTERNATIVES candidates rank_slot gives for one slot of the
    committed week (its other rows kept: they claim the virtual pantry,
    count for rotation and the day, and balance the slot's target), never
    the slot's current recipe; choosing one is the existing PATCH (origin
    "manual"). Today is Monday 14 January 2030 (household date)."""

    MONDAY = PastDaysAndPlannerSlotsTests.MONDAY
    DAYS = PastDaysAndPlannerSlotsTests.DAYS
    MON, TUE, WED, THU, FRI, SAT, SUN = DAYS

    setUp = PastDaysAndPlannerSlotsTests.setUp
    set_today = PastDaysAndPlannerSlotsTests.set_today
    set_instant = PastDaysAndPlannerSlotsTests.set_instant
    make_meal = PastDaysAndPlannerSlotsTests.make_meal
    add_row = PastDaysAndPlannerSlotsTests.add_row
    rows = PastDaysAndPlannerSlotsTests.rows
    patch_slots = PastDaysAndPlannerSlotsTests.patch_slots
    set_slots = PastDaysAndPlannerSlotsTests.set_slots
    pantry_meal = QuantityAwarePantryTests.meal
    stock = QuantityAwarePantryTests.stock

    # --- helpers ---------------------------------------------------------

    def get(self, day, slot: str = "dinner"):
        day = day.isoformat() if isinstance(day, date) else day
        return self.client.get(f"/api/plan/{day}/{slot}/alternatives")

    def alternatives(self, day, slot: str = "dinner") -> dict:
        response = self.get(day, slot)
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        return response.get_json()

    @staticmethod
    def ids(result: dict) -> list[int]:
        return [item["recipe_id"] for item in result["alternatives"]]

    def dinners(self, count: int) -> list[int]:
        """count dinners, 600/40 down to lighter ones: ranked heaviest
        first against the 700/46 dinner share."""
        return [
            self.make_meal(f"Test dinner {n}", kcal=600 - 50 * n,
                           protein=40 - 2 * n, meal_slot="dinner")
            for n in range(count)
        ]

    def only_dinners(self) -> None:
        self.set_slots({d: ["dinner"] for d in solver.DAY_OF_WEEK})

    def add_batch(self, recipe_id: int, portions: float,
                  expires_on: date) -> None:
        """A real prepared batch, from a cook event on a past day."""
        self._batches = getattr(self, "_batches", 0) + 1
        with db.tx() as c:
            event = c.execute(
                "INSERT INTO cook_events "
                "(event_key, date, slot, recipe_id, servings, cooked_at) "
                "VALUES (?, ?, 'dinner', ?, 1, ?)",
                (f"test-swap-lot-{self._batches}",
                 (self.MON - timedelta(days=self._batches)).isoformat(),
                 recipe_id, prepared._now()),
            ).lastrowid
            prepared.create_batch(
                c, recipe_id=recipe_id, source_cook_event_id=event,
                portions_total=portions, portions_remaining=portions,
                expires_on=expires_on.isoformat(),
            )

    def eligible_ids(self, day: date, slot: str, *, planned=(),
                     used=()) -> set[int]:
        """Recipes _eligible accepts, checked here one by one."""
        allergies, dislikes = solver.preference_terms(db.get_preferences())
        exceptions = solver.load_allergy_exceptions(allergies)
        return {
            c.id for c in solver._load_candidates()
            if c.id not in used and solver._eligible(
                c, slot=slot, dow=solver.DAY_OF_WEEK[day.weekday()],
                time_budget_min=30, user_equipment=set(),
                dislikes=dislikes, allergies=allergies,
                cooked_recently=set(planned), favorites=set(),
                planned_this_week=set(planned), favorites_bypass="always",
                allergy_exceptions=exceptions.get(c.id, frozenset()),
            )[0]
        }

    # --- Plan A's check ----------------------------------------------------

    def test_five_eligible_ranked_alternatives_with_reasons_not_current(self):
        meals = self.dinners(8)
        current = meals[0]   # the best fit: it would top the list
        self.add_row(self.WED, "dinner", current)
        result = self.alternatives(self.WED)
        self.assertEqual(solver.SWAP_ALTERNATIVES, 5)
        self.assertEqual(len(result["alternatives"]), 5)
        self.assertNotIn(current, self.ids(result))
        # Eligible, in score order (lowest first), each with reasons.
        self.assertLessEqual(
            set(self.ids(result)),
            self.eligible_ids(self.WED, "dinner", used={current}),
        )
        self.assertEqual(self.ids(result), meals[1:6])
        scores = [item["score"] for item in result["alternatives"]]
        self.assertEqual(scores, sorted(scores))
        for item in result["alternatives"]:
            self.assertTrue(item["reasons"], item)
            self.assertFalse(item["repeat"])
        self.assertEqual(result["current"]["recipe_id"], current)
        self.assertFalse(result["repeat"])
        self.assertIsNone(result["hint"])
        # The current recipe is not counted as excluded or considered.
        self.assertEqual(result["considered"], 7)
        self.assertEqual(result["excluded"], {})

    def test_fewer_than_five_eligible_lists_only_those(self):
        meals = self.dinners(3)
        self.add_row(self.WED, "dinner", meals[0])
        self.assertEqual(self.ids(self.alternatives(self.WED)), meals[1:])

    def test_kcal_is_for_the_rows_servings_and_unknown_is_null(self):
        known = self.make_meal("Test known", kcal=300, protein=20,
                               meal_slot="dinner")
        unknown = make_recipe("Test unknown nutrition")   # NULL kcal
        current = self.make_meal("Test current", meal_slot="dinner")
        self.add_row(self.WED, "dinner", current, servings=2)
        items = {item["recipe_id"]: item
                 for item in self.alternatives(self.WED)["alternatives"]}
        self.assertEqual((items[known]["kcal"], items[known]["protein_g"],
                          items[known]["servings"]), (600, 40, 2.0))
        self.assertIsNone(items[unknown]["kcal"])
        self.assertIsNone(items[unknown]["protein_g"])
        self.assertIn("nutrition unknown", items[unknown]["nutrition_note"])

    # --- the final plan's check: exceptions ---------------------------------

    def test_exception_lists_blocked_recipe_with_its_reason(self):
        satay = make_recipe_with("Test satay", [("Peanut sauce", None, None)])
        rice = make_recipe_with("Test rice", [("Rice", None, None)])
        db.update_preferences(allergies=["nut"], dislikes=[])
        without = self.alternatives(self.WED)
        self.assertNotIn(satay, self.ids(without))
        self.assertIn(rice, self.ids(without))
        self.assertEqual(without["excluded"], {"allergy": 1})
        response = self.client.patch(
            "/api/settings/kv/allergy_exceptions",
            json={"value": {str(satay): ["nut"]}}, headers=self.headers,
        )
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        with_exception = self.alternatives(self.WED)
        self.assertIn(satay, self.ids(with_exception))
        item = next(i for i in with_exception["alternatives"]
                    if i["recipe_id"] == satay)
        self.assertEqual(item["reasons"][0], "allowed by exception: nut")
        rice_item = next(i for i in with_exception["alternatives"]
                         if i["recipe_id"] == rice)
        self.assertNotIn("allowed by exception: nut", rice_item["reasons"])

    def test_exception_for_another_term_does_not_list_the_recipe(self):
        satay = make_recipe_with(
            "Test satay", [("Peanut sauce", None, None),
                           ("Sesame seeds", None, None)],
        )
        db.update_preferences(allergies=["nut", "sesame"], dislikes=[])
        db.kv_set("allergy_exceptions", {str(satay): ["nut"]})
        result = self.alternatives(self.WED)
        self.assertNotIn(satay, self.ids(result))
        self.assertEqual(result["excluded"], {"allergy": 1})

    # --- never listed ----------------------------------------------------------

    def test_allergen_dislike_slow_wrong_slot_and_equipment_never_listed(self):
        safe = self.make_meal("Test safe dinner", meal_slot="dinner")
        nut = self.make_meal("Test peanut stew", meal_slot="dinner")
        olive = self.make_meal("Test olive pasta", meal_slot="dinner")
        slow = self.make_meal("Test slow roast", meal_slot="dinner",
                              total_time_min=90)
        breakfast = self.make_meal("Test porridge", meal_slot="breakfast")
        gadget = recipes_dao.create(
            name="Test sous vide", name_it=None, source="manual",
            source_url=None, servings=1, total_time_min=None,
            active_time_min=None, difficulty=None, cuisine=None,
            meal_slot="dinner", equipment=["sous vide"],
            steps=["Cook it."], notes=None, ingredients=[],
        )
        avoided = self.make_meal("Test avoided dinner", meal_slot="dinner")
        recipes_dao.set_feedback(avoided, rating=None, preference="avoid")
        db.update_preferences(allergies=["nut"], dislikes=["olive"])
        result = self.alternatives(self.WED)
        self.assertEqual(self.ids(result), [safe])
        for blocked in (nut, olive, slow, breakfast, gadget, avoided):
            self.assertNotIn(blocked, self.ids(result))
        self.assertEqual(result["excluded"], {
            "allergy": 1, "dislike": 1, "too slow": 1, "wrong slot": 1,
            "needs equipment": 1, "avoided": 1,
        })

    def test_nothing_eligible_answers_empty_with_a_hint(self):
        self.make_meal("Test peanut stew", meal_slot="dinner")
        db.update_preferences(allergies=["nut"], dislikes=[])
        result = self.alternatives(self.WED)
        self.assertEqual(result["alternatives"], [])
        self.assertEqual(result["excluded"], {"allergy": 1})
        self.assertIn("blocked by an allergy", result["hint"])

    # --- the committed week ----------------------------------------------------

    def test_other_rows_count_for_rotation_and_the_day(self):
        meals = self.dinners(4)
        lunch = self.make_meal("Test any-slot meal")
        self.add_row(self.TUE, "dinner", meals[1])   # rotation (this week)
        self.add_row(self.WED, "lunch", lunch)        # same day
        self.add_row(self.WED, "dinner", meals[0])    # current
        result = self.alternatives(self.WED)
        self.assertEqual(self.ids(result), meals[2:])
        self.assertNotIn(lunch, self.ids(result))
        self.assertEqual(result["excluded"], {"rotation": 1, "same day": 1})

    def test_repeats_only_when_nothing_else_is_eligible(self):
        current, other = self.dinners(2)
        self.add_row(self.TUE, "dinner", other)
        self.add_row(self.WED, "dinner", current)
        result = self.alternatives(self.WED)
        self.assertEqual(self.ids(result), [other])
        self.assertTrue(result["repeat"])
        item = result["alternatives"][0]
        self.assertTrue(item["repeat"])
        self.assertEqual(item["reasons"][0], solver.REPEAT_REASON)
        # One eligible recipe: listed alone, the repeat not added.
        fresh = self.make_meal("Test fresh dinner", meal_slot="dinner")
        result = self.alternatives(self.WED)
        self.assertEqual(self.ids(result), [fresh])
        self.assertFalse(result["repeat"])
        self.assertFalse(result["alternatives"][0]["repeat"])

    def test_favourite_cap_wins_over_a_repeat(self):
        current, favourite = self.dinners(2)
        db.update_preferences(favorites=[favourite])
        db.kv_set("favorites_bypass_mode", "max_once_per_week")
        self.add_row(self.TUE, "dinner", favourite)
        self.add_row(self.WED, "dinner", current)
        result = self.alternatives(self.WED)
        self.assertEqual(result["alternatives"], [])
        self.assertEqual(result["excluded"], {"favourite limit": 1})
        self.assertIn("once-a-week", result["hint"])

    def test_other_rows_claim_the_virtual_pantry(self):
        self.stock("Test rice", 400, "g", expires_on="2030-01-18")
        bowl = self.pantry_meal("Test rice bowl", [("Test rice", 400, "g")])
        salad = self.pantry_meal("Test rice salad", [("Test rice", 400, "g")])
        current = self.make_meal("Test current", meal_slot="dinner")
        self.add_row(self.WED, "dinner", current)
        result = self.alternatives(self.WED)
        bonus = "uses Test rice before Friday"
        self.assertIn(bonus, result["alternatives"][0]["reasons"])
        # Tuesday's committed bowl takes the 400 g first: no bonus (and no
        # pantry overlap) left for Wednesday.
        self.add_row(self.TUE, "dinner", bowl)
        result = self.alternatives(self.WED)
        self.assertEqual(self.ids(result), [salad])
        self.assertNotIn(bonus, result["alternatives"][0]["reasons"])
        # A cooked row already left the real pantry: it claims nothing.
        db._conn().execute(
            "UPDATE meal_plan SET status = 'cooked' WHERE date = ?",
            (self.TUE.isoformat(),),
        )
        self.assertIn(bonus, self.alternatives(self.WED)
                      ["alternatives"][0]["reasons"])

    def test_past_uncooked_rows_claim_nothing_but_count_for_rotation(self):
        self.stock("Test rice", 400, "g", expires_on="2030-01-18")
        bowl = self.pantry_meal("Test rice bowl", [("Test rice", 400, "g")])
        salad = self.pantry_meal("Test rice salad", [("Test rice", 400, "g")])
        current = self.make_meal("Test current", meal_slot="dinner")
        self.set_today(self.TUE)
        self.add_row(self.MON, "dinner", bowl)    # past, never cooked
        self.add_row(self.WED, "dinner", current)
        result = self.alternatives(self.WED)
        self.assertEqual(self.ids(result), [salad])
        self.assertEqual(result["excluded"], {"rotation": 1})
        self.assertIn("uses Test rice before Friday",
                      result["alternatives"][0]["reasons"])

    def test_skipped_row_claims_nothing(self):
        self.stock("Test rice", 400, "g", expires_on="2030-01-18")
        bowl = self.pantry_meal("Test rice bowl", [("Test rice", 400, "g")])
        salad = self.pantry_meal("Test rice salad", [("Test rice", 400, "g")])
        current = self.make_meal("Test current", meal_slot="dinner")
        self.add_row(self.TUE, "dinner", bowl, status="skipped")
        self.add_row(self.WED, "dinner", current)
        result = self.alternatives(self.WED)
        self.assertEqual(self.ids(result), [salad])
        self.assertIn("uses Test rice before Friday",
                      result["alternatives"][0]["reasons"])

    def test_rows_claim_at_their_own_servings(self):
        self.stock("Test rice", 800, "g", expires_on="2030-01-18")
        bowl = self.pantry_meal("Test rice bowl", [("Test rice", 400, "g")])
        self.pantry_meal("Test rice salad", [("Test rice", 400, "g")])
        current = self.make_meal("Test current", meal_slot="dinner")
        self.add_row(self.WED, "dinner", current)
        self.add_row(self.TUE, "dinner", bowl, servings=1)   # takes 400 g
        bonus = "uses Test rice before Friday"
        self.assertIn(bonus, self.alternatives(self.WED)
                      ["alternatives"][0]["reasons"])
        db._conn().execute(   # two portions of a 1-portion recipe: 800 g
            "UPDATE meal_plan SET servings = 2 WHERE date = ?",
            (self.TUE.isoformat(),),
        )
        self.assertNotIn(bonus, self.alternatives(self.WED)
                         ["alternatives"][0]["reasons"])

    def test_expiry_bonus_window_ends_on_sunday(self):
        rice = self.stock("Test rice", 400, "g", expires_on="2030-01-20")
        self.pantry_meal("Test rice salad", [("Test rice", 400, "g")])
        current = self.make_meal("Test current", meal_slot="dinner")
        self.add_row(self.WED, "dinner", current)
        self.assertIn("uses Test rice before Sunday",
                      self.alternatives(self.WED)["alternatives"][0]["reasons"])
        # Next Monday is the first day after the week: no bonus.
        db._conn().execute(
            "UPDATE pantry_items SET expires_on = '2030-01-21' WHERE id = ?",
            (rice,),
        )
        reasons = self.alternatives(self.WED)["alternatives"][0]["reasons"]
        self.assertFalse([r for r in reasons if r.startswith("uses ")],
                         reasons)

    def test_other_rows_eat_their_prepared_portions_first(self):
        # Fix for R12: a slow dinner whose two real portions are planned on
        # Tuesday and Wednesday is not offered "uses prepared" on Thursday
        # (prepared portions skip the time check).
        slow = self.make_meal("Test slow stew", meal_slot="dinner",
                              total_time_min=90, servings=2)
        quick = self.make_meal("Test quick dinner", meal_slot="dinner")
        self.add_batch(slow, 2, self.SUN)
        self.add_row(self.TUE, "dinner", slow)
        self.add_row(self.WED, "dinner", slow)
        result = self.alternatives(self.THU)
        self.assertEqual(self.ids(result), [quick])
        self.assertEqual(result["excluded"], {"too slow": 1})
        # Wednesday's row gone: one portion is left for Thursday.
        db._conn().execute(
            "DELETE FROM meal_plan WHERE date = ?", (self.WED.isoformat(),)
        )
        items = {item["recipe_id"]: item
                 for item in self.alternatives(self.THU)["alternatives"]}
        self.assertIn(slow, items)
        self.assertTrue(items[slow]["uses_prepared"])
        self.assertIn("Prepared portion ready", items[slow]["reasons"])

    def test_a_row_eating_prepared_portions_claims_no_pantry(self):
        self.stock("Test rice", 400, "g", expires_on="2030-01-18")
        stew = self.pantry_meal("Test rice stew", [("Test rice", 400, "g")])
        self.pantry_meal("Test rice salad", [("Test rice", 400, "g")])
        current = self.make_meal("Test current", meal_slot="dinner")
        self.add_batch(stew, 1, self.SUN)
        self.add_row(self.TUE, "dinner", stew)    # eats the portion
        self.add_row(self.WED, "dinner", current)
        self.assertIn("uses Test rice before Friday",
                      self.alternatives(self.WED)["alternatives"][0]["reasons"])

    def test_a_row_the_lots_do_not_cover_draws_nothing(self):
        # All or nothing: two portions planned, one in the batch, so the
        # row is cooked fresh and Thursday still finds the portion.
        slow = self.make_meal("Test slow stew", meal_slot="dinner",
                              total_time_min=90, servings=2)
        self.add_batch(slow, 1, self.SUN)
        self.add_row(self.TUE, "dinner", slow, servings=2)
        items = {item["recipe_id"]: item
                 for item in self.alternatives(self.THU)["alternatives"]}
        self.assertIn(slow, items)
        self.assertTrue(items[slow]["uses_prepared"])

    def test_plan_week_kept_rows_eat_their_prepared_portions_first(self):
        # The same gap in plan_week: kept Tuesday and Wednesday rows eat
        # the batch before any pick, so Thursday's pick cannot be the slow
        # stew via prepared portions.
        slow = self.make_meal("Test slow stew", meal_slot="dinner",
                              total_time_min=90, servings=2)
        quick = self.make_meal("Test quick dinner", meal_slot="dinner")
        self.add_batch(slow, 2, self.SUN)
        self.set_slots({**{d: [] for d in solver.DAY_OF_WEEK},
                        "thu": ["dinner"]})
        self.add_row(self.TUE, "dinner", slow, origin="manual")
        self.add_row(self.WED, "dinner", slow, origin="manual")
        thursday = solver.plan_week(self.MONDAY)["plan"][
            self.THU.isoformat()]["dinner"]
        self.assertEqual((thursday["recipe_id"], thursday["uses_prepared"]),
                         (quick, False))
        # Without Wednesday's row a portion is left, and it wins Thursday.
        db._conn().execute(
            "DELETE FROM meal_plan WHERE date = ?", (self.WED.isoformat(),)
        )
        thursday = solver.plan_week(self.MONDAY)["plan"][
            self.THU.isoformat()]["dinner"]
        self.assertEqual((thursday["recipe_id"], thursday["uses_prepared"]),
                         (slow, True))

    def test_target_balances_the_days_other_rows(self):
        feast = self.make_meal("Test feast", kcal=1500, protein=90,
                               meal_slot="lunch")
        self.make_meal("Test light dinner", kcal=500, protein=40,
                       meal_slot="dinner")
        self.make_meal("Test heavy dinner", kcal=1077, protein=70,
                       meal_slot="dinner")
        self.set_slots({d: ["lunch", "dinner"] for d in solver.DAY_OF_WEEK})
        self.assertEqual(self.alternatives(self.WED)["target"],
                         {"kcal": 1077, "protein_g": 70})
        self.add_row(self.WED, "lunch", feast)
        # 2000 - 1500, 130 - 90.
        self.assertEqual(self.alternatives(self.WED)["target"],
                         {"kcal": 500, "protein_g": 40})
        # Skipped: it brings nothing, so dinner gets the whole day.
        db._conn().execute("UPDATE meal_plan SET status = 'skipped'")
        self.assertEqual(self.alternatives(self.WED)["target"],
                         {"kcal": 2000, "protein_g": 130})

    def test_kept_rows_nutrition_scales_by_their_servings(self):
        lunch = self.make_meal("Test half feast", kcal=750, protein=45,
                               meal_slot="lunch")
        current = self.make_meal("Test current", meal_slot="dinner")
        self.set_slots({d: ["lunch", "dinner"] for d in solver.DAY_OF_WEEK})
        self.add_row(self.WED, "lunch", lunch, servings=2)
        self.add_row(self.WED, "dinner", current)
        # 2000 - 2 * 750, 130 - 2 * 45.
        self.assertEqual(self.alternatives(self.WED)["target"],
                         {"kcal": 500, "protein_g": 40})

    def test_one_training_row_marks_the_day(self):
        db.update_user_profile(training_kcal_delta=300,
                               training_protein_delta=40)
        lunch = self.make_meal("Test lunch", kcal=500, protein=30,
                               meal_slot="lunch")
        current = self.make_meal("Test current", meal_slot="dinner")
        self.set_slots({d: ["lunch", "dinner"] for d in solver.DAY_OF_WEEK})
        self.add_row(self.WED, "lunch", lunch)
        self.add_row(self.WED, "dinner", current)
        self.assertEqual(self.alternatives(self.WED)["target"],
                         {"kcal": 1500, "protein_g": 100})
        for flagged in ("dinner", "lunch"):   # the current row, then another
            with self.subTest(flagged=flagged):
                db._conn().execute(
                    "UPDATE meal_plan SET is_training_day = "
                    "CASE WHEN slot = ? THEN 1 ELSE 0 END", (flagged,),
                )
                # 2300 - 500, 170 - 30.
                self.assertEqual(self.alternatives(self.WED)["target"],
                                 {"kcal": 1800, "protein_g": 140})

    def test_counts_when_the_current_recipe_is_also_elsewhere_that_day(self):
        anywhere = self.make_meal("Test any-slot meal")
        meals = self.dinners(2)
        self.add_row(self.WED, "lunch", anywhere)
        self.add_row(self.WED, "dinner", anywhere)   # current
        result = self.alternatives(self.WED)
        self.assertEqual(self.ids(result), meals)
        # Excluded once, as already in the day; still considered.
        self.assertEqual(result["excluded"], {"same day": 1})
        self.assertEqual(result["considered"], 3)

    def test_target_matches_plan_weeks_with_the_other_rows_kept(self):
        # A training day (+300 / +40) with a manual lunch plan_week keeps:
        # the dinner target is the one plan_week scores its dinner on.
        db.update_user_profile(training_kcal_delta=300,
                               training_protein_delta=40)
        feast = self.make_meal("Test feast", kcal=1500, protein=90,
                               meal_slot="lunch")
        meals = self.dinners(3)
        self.set_slots({d: ["lunch", "dinner"] for d in solver.DAY_OF_WEEK})
        self.add_row(self.WED, "lunch", feast, origin="manual", training=1)
        self.add_row(self.WED, "dinner", meals[0], origin="planner",
                     training=1)
        planned = solver.plan_week(self.MONDAY)["targets"][
            self.WED.isoformat()]["slots"]["dinner"]
        result = self.alternatives(self.WED)
        self.assertEqual(result["target"], {
            "kcal": planned["balanced_kcal"],
            "protein_g": planned["balanced_protein_g"],
        })
        # 2300 - 1500, 170 - 90.
        self.assertEqual(result["target"], {"kcal": 800, "protein_g": 80})

    def test_favourite_alternative_says_so(self):
        current, favourite = self.dinners(2)
        db.update_preferences(favorites=[favourite])
        self.add_row(self.WED, "dinner", current)
        item = self.alternatives(self.WED)["alternatives"][0]
        self.assertEqual(item["recipe_id"], favourite)
        self.assertIn("Favorite", item["reasons"])

    def test_top_alternative_is_rank_slots_top_computed_independently(self):
        feast = self.make_meal("Test feast", kcal=1500, protein=90,
                               meal_slot="lunch")
        light = self.make_meal("Test light dinner", kcal=500, protein=40,
                               meal_slot="dinner")
        heavy = self.make_meal("Test heavy dinner", kcal=1077, protein=70,
                               meal_slot="dinner")
        middle = self.make_meal("Test middle dinner", kcal=800, protein=55,
                                meal_slot="dinner")
        current = self.make_meal("Test current dinner", kcal=900,
                                 protein=60, meal_slot="dinner")
        self.set_slots({d: ["lunch", "dinner"] for d in solver.DAY_OF_WEEK})
        self.add_row(self.WED, "lunch", feast, origin="manual")
        self.add_row(self.WED, "dinner", current)
        result = self.alternatives(self.WED)
        ctx = solver.build_plan_context(week_start=self.MON)
        ranking = solver.rank_slot(
            ctx, self.WED, "dinner", target_kcal=500, target_protein=40,
            planned_this_week={feast}, used_today={feast, current},
        )
        self.assertEqual(ranking.best.candidate.id, light)
        self.assertEqual(self.ids(result)[0], ranking.best.candidate.id)
        self.assertEqual(self.ids(result),
                         [r.candidate.id for r in ranking.ranked[:5]])
        self.assertEqual(self.ids(result), [light, middle, heavy])
        self.assertEqual(result["alternatives"][0]["score"],
                         round(ranking.best.score, 3))

    def test_deterministic(self):
        meals = self.dinners(7)
        self.add_row(self.TUE, "dinner", meals[3])
        self.add_row(self.WED, "dinner", meals[0])
        first = self.alternatives(self.WED)
        self.assertEqual(first, self.alternatives(self.WED))
        self.assertEqual(first, self.alternatives(self.WED))

    def test_empty_slot_lists_alternatives(self):
        meals = self.dinners(2)
        result = self.alternatives(self.WED)
        self.assertIsNone(result["current"])
        self.assertEqual(self.ids(result), meals)

    def test_read_only(self):
        meals = self.dinners(3)
        self.add_row(self.WED, "dinner", meals[0])
        before = (self.rows(), solver.plan_version(self.MONDAY))
        self.alternatives(self.WED)
        self.assertEqual((self.rows(), solver.plan_version(self.MONDAY)),
                         before)

    # --- choosing one: the existing PATCH ------------------------------------

    def test_choosing_one_through_patch_sets_manual_and_replaces_the_row(self):
        meals = self.dinners(3)
        self.add_row(self.WED, "dinner", meals[0], origin="planner")
        version_before = solver.plan_version(self.MONDAY)
        result = self.alternatives(self.WED)
        choice = result["alternatives"][0]["recipe_id"]
        response = self.client.patch(
            f"/api/plan/{self.WED.isoformat()}/dinner",
            json={"recipe_id": choice,
                  "expected_version": result["current"]["version"]},
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 200,
                         response.get_data(as_text=True))
        row = self.rows()[(self.WED.isoformat(), "dinner")]
        self.assertEqual((row[0], row[2], row[3], row[5]),
                         (choice, "planned", "manual", 2))
        self.assertEqual(solver.plan_version(self.MONDAY), version_before + 1)
        # The new recipe is now the current one; the old one is offered.
        after = self.alternatives(self.WED)
        self.assertNotIn(choice, self.ids(after))
        self.assertIn(meals[0], self.ids(after))

    # --- validation ------------------------------------------------------------

    def test_past_day_answers_422(self):
        meals = self.dinners(2)
        self.add_row(self.MON, "dinner", meals[0])
        self.set_today(self.TUE)
        response = self.get(self.MON)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json(), {
            "error": "past days can't be swapped", "field": "date",
        })
        # Today is not past.
        self.assertEqual(self.get(self.TUE).status_code, 200)

    def test_bad_slot_or_date_answers_422(self):
        for path, field in (
            ("/api/plan/2030-01-16/brunch/alternatives", "slot"),
            ("/api/plan/2030-13-01/dinner/alternatives", "date"),
            ("/api/plan/next-week/dinner/alternatives", "date"),
        ):
            response = self.client.get(path)
            self.assertEqual(response.status_code, 422, path)
            self.assertEqual(response.get_json()["field"], field, path)

    def test_cooked_row_answers_422(self):
        meals = self.dinners(2)
        self.add_row(self.WED, "dinner", meals[0], status="cooked")
        response = self.get(self.WED)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json()["field"], "slot")

    def test_switched_off_slot_swaps_a_row_but_not_an_empty_slot(self):
        meals = self.dinners(3)
        self.set_slots({d: ["lunch"] for d in solver.DAY_OF_WEEK})
        response = self.get(self.WED)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.get_json(), {
            "error": "this slot is not planned on that day", "field": "slot",
        })
        self.add_row(self.WED, "dinner", meals[0])
        result = self.alternatives(self.WED)
        self.assertEqual(self.ids(result), meals[1:])
        # Its target: the day planned as lunch and the swapped dinner, the
        # off slots' shares spread over the two (2000 * 0.35 / 0.65).
        self.assertEqual(result["target"], {"kcal": 1077, "protein_g": 70})

    def test_setup_gate(self):
        with mock.patch.object(db, "setup_completed", return_value=False):
            response = self.get(self.WED)
        self.assertEqual(response.status_code, 409)


if __name__ == "__main__":
    unittest.main()
