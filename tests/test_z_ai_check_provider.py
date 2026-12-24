"""R2.7: scripts/check-ai-provider.py and its golden samples in
tests/fixtures/ai/. The script is manual and never runs in CI; these tests
cover its checks against a stubbed `ai.run` (no network), that every
fixture is a valid input of a registered task, and that the fixtures are
generic (no IPs, no URLs but example.com)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # every test module fences the test database first

import contextlib
import importlib.util
import io
import json
import re
import subprocess
import types
import unittest
from unittest import mock

import ai
from ai import registry
from ai.router import AIResult, AIUnavailable, Availability
from ai.tasks import ingredient_normalize as NORM  # noqa: E402
from ai.tasks import nutrition_estimate as EST  # noqa: E402
from ai.tasks import nutrition_pick as PK  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
FIXTURES = REPO / "tests" / "fixtures" / "ai"
SCRIPT = REPO / "scripts" / "check-ai-provider.py"

_spec = importlib.util.spec_from_file_location("check_ai_provider", SCRIPT)
S = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(S)


def result(task, data):
    return AIResult(data=data, task=task, privacy="generic", provider_label="gw",
                    provider_kind="openai_compat", locality="local",
                    model="model-x", run_id="r1", duration_ms=5)


GOOD_IMPORT = {"name": "Soup", "servings": 4, "ingredients": ["800 g Tomato", "1 Onion"] * 3,
               "steps": ["a", "b", "c"]}


class FixtureTests(unittest.TestCase):

    def test_every_list_sample_fits_one_call(self):
        limit = {"ingredient_normalize": NORM.BATCH_MAX, "nutrition_estimate": EST.BATCH_MAX,
                 "nutrition_pick": PK.BATCH_MAX}
        for path in sorted(FIXTURES.glob("*.json")):
            doc = json.loads(path.read_text(encoding="utf-8"))
            if doc["task"] not in limit:
                continue
            for sample in doc["samples"]:
                with self.subTest(sample["id"]):
                    items = sample["inputs"].get("lines") or sample["inputs"].get("foods")
                    self.assertLessEqual(len(items), limit[doc["task"]])

    def samples(self):
        samples = S.load_samples(FIXTURES)
        self.assertTrue(samples)
        return samples

    def test_every_task_has_samples(self):
        # Except household_self_test (R3.4): it reads the household's own
        # pantry (no invented sample can be its input) and its route checks
        # the counted answer itself (Settings, "Test with household data").
        # And recipe_generate_local (R3.6): recipe_generate's own prompt,
        # schema and check (the same objects), so recipe_generate's samples
        # are its samples; a default run of this script also stays at 2 of
        # the 5 generations the two tasks share each day.
        have = {s["task"] for s in self.samples()}
        self.assertEqual(have, {t.name for t in ai.registered_tasks()}
                         - {"household_self_test", "recipe_generate_local"})

    def test_samples_are_valid_inputs_of_registered_tasks(self):
        ids = set()
        for s in self.samples():
            with self.subTest(sample=s["id"]):
                self.assertNotIn(s["id"], ids)
                ids.add(s["id"])
                registry.get(s["task"]).check_inputs(s["inputs"])
                self.assertIsInstance(s["checks"], dict)
                self.assertTrue(set(s["checks"]) <= set(S.CHECKS))

    def test_the_long_page_is_near_the_limit(self):
        long = next(s for s in self.samples() if s["id"] == "import-long")
        self.assertGreater(len(long["inputs"]["page_text"]), 7000)

    def test_fixtures_are_generic(self):
        for path in FIXTURES.glob("*.json"):
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=path.name):
                self.assertIsNone(re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text))
                self.assertIsNone(re.search(r"(?i)\b[0-9a-f]{0,4}(:[0-9a-f]{0,4}){3,}\b", text))
                for url in re.findall(r"(?i)(?:https?://|www\.)([^\s/\"']+)", text):
                    self.assertEqual(url, "example.com")


class CheckResultTests(unittest.TestCase):

    def test_a_good_object_passes(self):
        checks = {"ingredients_min": 2, "steps_min": 3, "servings_min": 1,
                  "has_ingredient": ["tomato", "ONION"]}
        self.assertEqual(S.check_result(GOOD_IMPORT, {"page_text": "x"}, checks), [])

    def test_failures_carry_reasons(self):
        bad = {**GOOD_IMPORT, "servings": 0, "steps": []}
        reasons = S.check_result(bad, {"page_text": "x"}, {
            "steps_min": 1, "servings_min": 1, "has_ingredient": ["flour"],
            "ingredients_max": 2, "nonsense": 1})
        self.assertEqual(len(reasons), 5)
        self.assertTrue(any("flour" in r for r in reasons))
        self.assertTrue(any("unknown check" in r for r in reasons))

    def test_translations(self):
        inputs = {"terms": ["tomato", "garlic"]}
        checks = {"no_nulls": True, "expect_any": {"0": ["pomodor"]}}
        self.assertEqual(S.check_result(["Pomodoro", "aglio"], inputs, checks), [])
        self.assertTrue(S.check_result(["Pomodoro", None], inputs, checks))
        self.assertTrue(S.check_result(["Mela", "aglio"], inputs, checks))
        self.assertTrue(S.check_result(["Pomodoro"], inputs, checks))  # wrong length
        self.assertTrue(S.check_result({"a": 1}, inputs, checks))

    def test_ingredient_lines(self):
        inputs = {"servings": "2", "lines": ["200 g petto di pollo", "sale q.b."]}
        checks = {"food_en_any": {"0": ["chicken"], "1": ["salt"]},
                  "grams_range": {"0": [190, 210], "1": [0.1, 20]},
                  "grams_estimated": {"0": False, "1": True}}
        good = [{"food_en": "Chicken breast, raw", "grams": 200.0, "grams_estimated": False},
                {"food_en": "salt, table", "grams": 3.0, "grams_estimated": True}]
        self.assertEqual(S.check_result(good, inputs, checks), [])
        for label, change, needle in (
            ("food", (0, "food_en", "turkey, raw"), "food_en"),
            ("grams", (0, "grams", 250.0), "grams out of range"),
            ("estimate flag", (1, "grams_estimated", False), "grams_estimated"),
        ):
            with self.subTest(label):
                bad = json.loads(json.dumps(good))
                bad[change[0]][change[1]] = change[2]
                reasons = S.check_result(bad, inputs, checks)
                self.assertEqual(len(reasons), 1, reasons)
                self.assertIn(needle, reasons[0])
        self.assertEqual(S.check_result(good[:1], inputs, checks),
                         ["result is not one entry per item of lines"])

    def test_per_100g_ranges(self):
        inputs = {"foods": ["olive oil"]}
        checks = {"per_100g_range": {"0": {"kcal": [800, 900], "fat_g": [90, 100]}}}
        good = [{"kcal": 884.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 100.0,
                 "fiber_g": 0.0}]
        self.assertEqual(S.check_result(good, inputs, checks), [])
        bad = [{**good[0], "fat_g": 14.0}]
        self.assertEqual(S.check_result(bad, inputs, checks),
                         ["per-100 g value out of range at 0.fat_g"])
        self.assertEqual(S.check_result(good * 2, inputs, checks),
                         ["result is not one entry per item of foods"])

    def test_entry_numbers(self):
        inputs = {"foods": ["a", "b"], "options": ["X\nY", "Z"]}
        checks = {"entry_any": {"0": [1, 2], "1": [0]}}
        self.assertEqual(S.check_result([2, 0], inputs, checks), [])
        self.assertEqual(S.check_result([2, 1], inputs, checks),
                         ["unexpected entry at index 1"])
        self.assertEqual(S.check_result([None, None], inputs, checks),
                         ["unexpected entry at index 0, 1"])
        self.assertEqual(S.check_result([2], inputs, checks),
                         ["result is not one entry per item of foods"])

    def samples(self):
        return {s["id"]: s for s in S.load_samples(FIXTURES)}

    def test_every_fixture_passes_its_own_checks_with_a_plausible_answer(self):
        # The new samples' checks are reachable and lenient: an answer a
        # good model gives passes them (no real provider is called).
        samples = self.samples()
        for sid, rows in PLAUSIBLE_LINES.items():
            with self.subTest(sid):
                self.assertEqual(S.check_result(normalized(rows), samples[sid]["inputs"],
                                                samples[sid]["checks"]), [])
        for sid in ("estimate-basic", "estimate-mixed"):
            with self.subTest(sid):
                s = samples[sid]
                data = estimated(s["inputs"]["foods"], PLAUSIBLE_FOODS)
                self.assertEqual(S.check_result(data, s["inputs"], s["checks"]), [])
        for sid, answer in PLAUSIBLE_PICKS.items():
            with self.subTest(sid):
                s = samples[sid]
                self.assertEqual(S.check_result(answer, s["inputs"], s["checks"]), [])

    def test_every_new_fixture_refuses_a_wrong_answer(self):
        # The checks are pinned: each wrong answer, otherwise plausible,
        # fails its sample's checks. At least one per sample.
        samples = self.samples()
        lines_wrong = (
            ("normalize-basic", "per-serving grams", 0, ("chicken breast, raw", 100, False)),
            ("normalize-basic", "flipped estimate flag", 1, ("rice, white, raw", 160, False)),
            ("normalize-no-amounts-a", "per-serving oil", 1, ("olive oil", 7, True)),
            ("normalize-no-amounts-b", "raw for a cooked line", 1,
             ("chickpeas, mature seeds, raw", 400, False)),
            ("normalize-no-amounts-b", "raw for a canned line", 2,
             ("chickpeas, mature seeds, raw", 400, False)),
            ("normalize-no-amounts-a", "flipped estimate flag", 3, ("basil, fresh", 5, False)),
            ("normalize-no-amounts-a", "potato not mashed", 5, ("potatoes, raw", 300, False)),
            ("normalize-no-amounts-b", "margarine for butter", 3, ("margarine", 125, False)),
            ("normalize-no-amounts-b", "parsnip for carrot", 4, ("parsnips, raw", 150, False)),
            ("normalize-no-amounts-b", "half a can", 2, ("chickpeas, canned, drained", 200, False)),
        )
        for sid, label, index, row in lines_wrong:
            with self.subTest(sample=sid, wrong=label):
                rows = list(PLAUSIBLE_LINES[sid])
                rows[index] = row
                self.assertNotEqual(S.check_result(normalized(rows), samples[sid]["inputs"],
                                                   samples[sid]["checks"]), [])
        foods_wrong = (
            ("estimate-basic", "kJ for kcal", "chicken breast, raw", (502, 22.5, 0, 2.6, 0)),
            ("estimate-basic", "cooked chicken", "chicken breast, raw", (165, 31, 0, 3.6, 0)),
            ("estimate-basic", "kJ for kcal", "olive oil", (3700, 0, 0, 100, 0)),
            ("estimate-mixed", "dried chickpeas for canned", "chickpeas, canned, drained",
             (364, 19, 61, 6, 17)),
            ("estimate-mixed", "kJ for kcal", "sugar, granulated", (1619, 0, 100, 0, 0)),
        )
        for sid, label, food, values in foods_wrong:
            with self.subTest(sample=sid, wrong=label):
                s = samples[sid]
                data = estimated(s["inputs"]["foods"], {**PLAUSIBLE_FOODS, food: values})
                self.assertNotEqual(S.check_result(data, s["inputs"], s["checks"]), [])
        picks_wrong = (
            ("pick-beans-and-none", "baked beans with beef for borlotti", 0, 1),
            ("pick-beans-and-none", "a beans entry for chicken", 1, 3),
            ("pick-basic", "brown rice for white rice", 0, 9),
        )
        for sid, label, index, entry in picks_wrong:
            with self.subTest(sample=sid, wrong=label):
                s = samples[sid]
                answer = list(PLAUSIBLE_PICKS[sid])
                answer[index] = entry
                self.assertNotEqual(S.check_result(answer, s["inputs"], s["checks"]), [])


# Plausible answers for the new samples (test_every_fixture_passes_...):
# per sample, (food_en, grams, grams_estimated) per line; per food, (kcal,
# protein, carbs, fat, fiber) per 100 g.
PLAUSIBLE_LINES = {
    "normalize-basic": [("chicken breast, raw", 200, False), ("rice, white, raw", 160, True),
                        ("salt, table", 2, True), ("egg, whole, raw", 100, False)],
    "normalize-no-amounts-a": [("onions, raw", 110, False), ("olive oil", 30, True),
                               ("tomatoes, canned", 400, False), ("basil, fresh", 5, True),
                               ("spaghetti, dry", 320, False),
                               ("potatoes, mashed", 300, False)],
    "normalize-no-amounts-b": [("cheese, parmesan, grated", 40, True),
                               ("chickpeas, mature seeds, cooked, boiled", 400, False),
                               ("chickpeas, canned, drained", 240, False),
                               ("butter, salted", 125, False),
                               ("carrots, raw", 150, False)],
}
PLAUSIBLE_FOODS = {
    "chicken breast, raw": (120, 22.5, 0, 2.6, 0), "olive oil": (884, 0, 0, 100, 0),
    "rice, white, long-grain, raw": (365, 7.1, 80, 0.7, 1.3),
    "spinach, raw": (23, 2.9, 3.6, 0.4, 2.2),
    "lentils, red, raw": (358, 24, 63, 2.2, 11),
    "egg, whole, raw": (143, 12.6, 0.7, 9.5, 0),
    "sugar, granulated": (387, 0, 100, 0, 0),
    "chickpeas, canned, drained": (139, 7, 22.5, 2.6, 7),
}
# Per pick sample, the entry number per food.
PLAUSIBLE_PICKS = {"pick-basic": [1, 1, 3], "pick-beans-and-none": [12, 0]}
KEYS = ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g")


def normalized(rows):
    return [{"food_en": f, "grams": float(g), "grams_estimated": e} for f, g, e in rows]


def estimated(foods, table):
    return [dict(zip(KEYS, map(float, table[f]))) for f in foods]


class RunSampleTests(unittest.TestCase):
    SAMPLE = {"task": "recipe_import_page", "id": "s1", "inputs": {"page_text": "x"},
              "checks": {"ingredients_min": 2}}

    def run_with(self, **kw):
        with mock.patch.object(ai, "run", **kw):
            return S.run_sample(self.SAMPLE)

    def test_pass(self):
        row = self.run_with(return_value=result("recipe_import_page", GOOD_IMPORT))
        self.assertEqual((row["outcome"], row["reasons"]), ("PASS", []))
        self.assertEqual((row["provider"], row["model"]), ("gw", "model-x"))

    def test_fail_with_reason(self):
        row = self.run_with(return_value=result("recipe_import_page", {**GOOD_IMPORT, "ingredients": []}))
        self.assertEqual(row["outcome"], "FAIL")
        self.assertTrue(row["reasons"])

    def test_too_long_is_its_own_outcome(self):
        row = self.run_with(side_effect=AIUnavailable("too_long"))
        self.assertEqual((row["outcome"], row["reasons"]), ("TOO_LONG", ["too_long"]))

    def test_cap_reached_fails(self):
        row = self.run_with(side_effect=AIUnavailable("cap_reached"))
        self.assertEqual((row["outcome"], row["reasons"]), ("FAIL", ["cap_reached"]))

    def test_other_errors_do_not_raise(self):
        row = self.run_with(side_effect=ValueError("secret page text"))
        self.assertEqual(row["outcome"], "FAIL")
        self.assertNotIn("secret", " ".join(row["reasons"]))


class MainTests(unittest.TestCase):

    def main(self, argv, run=None, state=Availability("ready")):
        out = io.StringIO()
        patches = [mock.patch.dict(sys.modules, {"app": types.ModuleType("app")}),
                   mock.patch.object(ai, "available", return_value=state)]
        if run is not None:
            patches.append(mock.patch.object(ai, "run", **run))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            with contextlib.redirect_stdout(out):
                code = S.main(argv)
        return code, out.getvalue()

    def test_missing_or_empty_samples_folder(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            for folder in (Path(d) / "missing", Path(d)):
                err = io.StringIO()
                with mock.patch.object(S, "FIXTURES", folder), contextlib.redirect_stderr(err):
                    self.assertEqual(S.main([]), 2)
                self.assertIn("Cannot read the golden samples in", err.getvalue())

    def test_no_ai_needs_every_task_off(self):
        states = {"recipe_generate": Availability("off", "not_configured"),
                  "translate_terms": Availability("ready")}
        with mock.patch.object(ai, "available", side_effect=lambda t: states[t]):
            self.assertFalse(S.no_ai(set(states)))
            self.assertTrue(S.no_ai({"recipe_generate"}))

    def test_no_ai(self):
        code, out = self.main([], state=Availability("off", "not_configured"))
        self.assertEqual(code, 2)
        self.assertIn("AI is not set up", out)

    def test_all_pass_exits_zero(self):
        def fake(task, **inputs):
            return result(task, ["Pomodoro", "aglio", "olio", "coscia di pollo"])
        code, out = self.main(["--sample", "translate-basic"], run={"side_effect": fake})
        self.assertEqual(code, 0)
        self.assertIn("1/1 samples passed", out)

    def test_a_failure_exits_nonzero_and_table_shows_too_long(self):
        code, out = self.main(["--task", "recipe_import_page"],
                              run={"side_effect": AIUnavailable("too_long")})
        self.assertEqual(code, 1)
        self.assertIn("TOO_LONG", out)

    def test_selection(self):
        calls = []
        def fake(task, **inputs):
            calls.append(task)
            raise AIUnavailable("cap_reached")
        self.main(["--task", "recipe_generate", "--task", "translate_terms"], run={"side_effect": fake})
        self.assertEqual(sorted(set(calls)), ["recipe_generate", "translate_terms"])


class ScriptTests(unittest.TestCase):

    def test_help_runs_and_says_manual(self):
        proc = subprocess.run([sys.executable, str(SCRIPT), "--help"], cwd=REPO,
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("MANUAL ONLY", proc.stdout)
        self.assertIn("never run it in CI", proc.stdout)
        self.assertIn("hosted", proc.stdout)

    def test_script_uses_only_ai_run(self):
        source = SCRIPT.read_text(encoding="utf-8")
        for needle in ("ai.router", "ai.transport", "ai.adapters", "httpx", "from ai import"):
            self.assertNotIn(needle, source)


if __name__ == "__main__":
    unittest.main()
