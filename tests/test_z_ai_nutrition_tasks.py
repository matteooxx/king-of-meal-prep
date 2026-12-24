"""4.2.0 Task 2: the two generic AI tasks of AI nutrition matching,
ingredient_normalize (ingredient lines -> English base food and grams) and
nutrition_estimate (English base food -> per-100 g values), in
ai/tasks/ingredient_normalize.py and ai/tasks/nutrition_estimate.py; 4.3.0
adds nutrition_pick (ai/tasks/nutrition_pick.py: one entry number per food
from the numbered list of food-table entries the app builds).

Both are generic, fast-role tasks that take recipe content only (no
household input, no needs), so any eligible provider may run them; the
frozen manifest and the canaries that keep household data out of their
requests are in tests/test_z_ai_boundary.py. Here: the declarations (and
that they leave every provider's context floor as it was), the prompts
(only the declared inputs reach them, numbered), the per-call schema, and
`check`, which refuses any answer a fill pass must not write: one item per
input, each carrying its input's number, bounded grams and per-100 g
values that are consistent with each other, no NaN, no booleans posing as
numbers. No provider is called."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # every test module fences the test database first

import copy
import hashlib
import json
import math
import os
import unittest
from unittest import mock

import ai
from ai import registry as R
from ai import router as AR
from ai.adapters import openai_compat
from ai.registry import GENERIC, RECIPE_CONTENT, UNLIMITED, CheckFailed, InputError, Registry
from ai.schema import InvalidOutput
from ai.tasks import ingredient_normalize as NORM
from ai.tasks import nutrition_estimate as EST
from ai.tasks import nutrition_pick as PK

NORMALIZE = "ingredient_normalize"
ESTIMATE = "nutrition_estimate"
PICK = "nutrition_pick"
R6 = json.loads((Path(__file__).resolve().parent / "fixtures" / "nutrition_pick_r6.json")
                .read_text(encoding="utf-8"))
LINE_SEPARATOR = chr(0x2028)
SOFT_HYPHEN = chr(0xAD)

LINES = ["200 g petto di pollo", "riso basmati", "sale q.b.", "2 uova"]
NORM_INPUTS = {"servings": "2", "lines": LINES}
GOOD_NORM = [
    {"line": 1, "food_en": "chicken breast, raw", "grams": 200, "grams_estimated": False},
    {"line": 2, "food_en": "rice, white, long-grain, raw", "grams": 160.0,
     "grams_estimated": True},
    {"line": 3, "food_en": "salt, table", "grams": 2.5, "grams_estimated": True},
    {"line": 4, "food_en": "egg, whole, raw", "grams": 100, "grams_estimated": False},
]

FOODS = ["chicken breast, raw", "olive oil"]
EST_INPUTS = {"foods": FOODS}
GOOD_EST = [
    {"item": 1, "kcal": 120, "protein_g": 22.5, "carbs_g": 0, "fat_g": 2.6, "fiber_g": 0},
    {"item": 2, "kcal": 884.0, "protein_g": 0, "carbs_g": 0, "fat_g": 100, "fiber_g": 0},
]
KEYS = ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g")

# Legitimate foods the consistency rules must accept (per 100 g: kcal,
# protein, carbs, fat, fiber; USDA-like values).
LEGIT = {
    "olive oil": (884, 0, 0, 100, 0),
    "sugar": (387, 0, 100, 0, 0),
    "salt": (0, 0, 0, 0, 0),
    "water": (0, 0, 0, 0, 0),
    "vodka": (231, 0, 0, 0, 0),
    "chicken breast, raw": (120, 22.5, 0, 2.6, 0),
    "whey protein isolate": (370, 90, 2, 1, 0),
    "lard": (902, 0, 0, 100, 0),
    "wheat bran": (216, 15.6, 64.5, 4.3, 42.8),
    # Polyols and rare sugars: about 100 g of carbs, far below 4 kcal/g.
    "erythritol": (0, 0, 100, 0, 0),
    "allulose": (40, 0, 100, 0, 0),
    "mannitol": (160, 0, 100, 0, 0),
}

DROP = object()


def item(base: list, i: int, **changes) -> list:
    """A deep copy of `base` with item i changed (a key set to DROP is
    removed)."""
    out = copy.deepcopy(base)
    for k, v in changes.items():
        if v is DROP:
            del out[i][k]
        else:
            out[i][k] = v
    return out


def one_food(kcal, p, c, f, fiber) -> list:
    return [{"item": 1, "kcal": kcal, "protein_g": p, "carbs_g": c, "fat_g": f,
             "fiber_g": fiber}]


ONE_FOOD = {"foods": ["food"]}


class Declarations(unittest.TestCase):

    def test_registered_generic_fast(self):
        tasks = {t.name: t for t in ai.registered_tasks()}
        for name, inputs in ((NORMALIZE, {"servings", "lines"}), (ESTIMATE, {"foods"}),
                             (PICK, {"foods", "options"})):
            with self.subTest(name):
                self.assertIn(name, tasks)
                task = tasks[name]
                self.assertIs(task, R.get(name))
                self.assertEqual(task.privacy, GENERIC)
                self.assertEqual(task.role, "fast")
                self.assertEqual(task.needs, ())
                self.assertEqual(set(task.inputs), inputs)
                self.assertEqual({s.origin for s in task.inputs.values()}, {RECIPE_CONTENT})
                # Bounded by the provider's fast cap, like translate_terms.
                self.assertIs(task.daily_cap, UNLIMITED)
                self.assertEqual(task.cap_shared_with, ())
                # A background pass (Task 4): waits for its budget, never busy.
                self.assertFalse(task.interactive)
                self.assertIsNotNone(task.check)
                self.assertIsNotNone(task.fit_schema)
                self.assertLessEqual(task.total_timeout_s, R.MAX_TOTAL_TIMEOUT_S)

    def test_declared_limits(self):
        norm, est = R.get(NORMALIZE), R.get(ESTIMATE)
        self.assertEqual((norm.inputs["servings"].type, norm.inputs["servings"].max), ("text", 8))
        lines = norm.inputs["lines"]
        # A composed "qty unit name": 200 (name) + 30 (unit) + the quantity.
        self.assertEqual((lines.type, lines.max, lines.item_max), ("text_list", 200, 256))
        foods = est.inputs["foods"]
        self.assertEqual((foods.type, foods.max, foods.item_max), ("text_list", 200, 80))
        self.assertEqual(NORM.FOOD_MAX, foods.item_max)  # one task's output, the other's input
        # As every other task: a larger figure raises Gemini's context floor.
        self.assertEqual((norm.max_output_tokens, est.max_output_tokens), (2048, 2048))
        self.assertEqual((NORM.BATCH_MAX, EST.BATCH_MAX, PK.BATCH_MAX), (6, 6, 5))

    def test_the_three_naming_sentences(self):
        # The wording is fixed by the measured prototype (evaluation round
        # 6): any change needs a full re-measure.
        S1 = ("A grain, pasta, rice, couscous, flour or dried legume with no such word is the dry, "
              "uncooked product, even when the recipe will cook it.")
        S2 = ('A pasta shape (spaghetti, penne, fusilli) is named "pasta": "pasta, dry", or '
              '"pasta, cooked" when the line says cooked.')
        S3 = ('For a count of pieces ("2 uova", "1 cetriolo") give the typical weight of that many '
              'pieces, never the count itself.')
        text = NORM.SYSTEM
        for sentence in (S1, S2, S3):
            self.assertEqual(text.count(sentence), 1)
        self.assertIn("raw only when nothing says otherwise. " + S1 + " " + S2 + " Words that imply", text)
        self.assertIn(S3 + " For a range such as", text)
        self.assertEqual(hashlib.sha256(text.encode("utf-8")).hexdigest(),
                         "b2d8096648a18336a4b7e206fa2b8f26806e1316b9788cb40843b26f2e0b5162")
        old = text.replace(" " + S1 + " " + S2, "").replace(S3 + " ", "")
        self.assertEqual(hashlib.sha256(old.encode("utf-8")).hexdigest(),
                         "12df0066ab35664363bd14d0c36816fe6724d860fe69c6c1aa39b65ee97802d3")

    def test_the_nutrition_tasks_ask_for_the_nutrition_model(self):
        # The router swaps a private provider's fast model for its optional
        # nutrition model for these three tasks only.
        settings = {t.name: t.model_setting for t in R.tasks()}
        nutrition = {NORMALIZE, ESTIMATE, PICK}
        self.assertLessEqual(nutrition, set(settings))
        for name, setting in settings.items():
            with self.subTest(name):
                self.assertEqual(setting, "nutrition" if name in nutrition else None)

    def test_context_floors_are_unchanged_by_these_tasks(self):
        # Settings refuses a provider's context figure below its kind's
        # floor (app.py _check_context_figure): the estimate and pick tasks
        # must not raise it, or an existing provider could no longer be
        # saved. ingredient_normalize's longer prompt (4.3.0, three
        # sentences fixed by the measured prototype) raises it a little
        # (gemini 2821 -> 2875): it must stay within the 4096-token default
        # of a private provider.
        old = Registry()
        for task in R.tasks():
            if task.name not in (ESTIMATE, PICK):
                old.register(task)
        self.assertEqual(len(old.tasks()), len(R.tasks()) - 2)
        for kind in ("gemini", "openai_compat"):
            with self.subTest(kind):
                self.assertEqual(AR.Router().context_floor(kind),
                                 AR.Router(registry=old).context_floor(kind))
                self.assertLessEqual(AR.Router().context_floor(kind), 4096)

    def test_pick_limits(self):
        pick = R.get(PICK)
        foods, options = pick.inputs["foods"], pick.inputs["options"]
        self.assertEqual((foods.type, foods.max, foods.item_max), ("text_list", 5, 80))
        # Up to OPTIONS_MAX entry names of ENTRY_MAX characters, one per line.
        self.assertEqual((options.type, options.max, options.item_max),
                         ("text_list", 5, 1215))
        self.assertEqual((foods.origin, options.origin), (RECIPE_CONTENT, RECIPE_CONTENT))
        self.assertEqual(PK.FOOD_MAX, NORM.FOOD_MAX)  # ingredient_normalize's output
        self.assertEqual((PK.BATCH_MAX, PK.OPTIONS_MAX, PK.ENTRY_MAX), (5, 15, 80))
        self.assertEqual(pick.max_output_tokens, 2048)
        self.assertEqual((pick.attempt_timeout_s, pick.total_timeout_s), (60, 90))
        self.assertEqual(PK.min_output_tokens({"foods": ["x"] * 5, "options": ["y"] * 5}), 96)

    def test_a_worst_case_request_fits_a_private_window(self):
        # BATCH_MAX foods of FOOD_MAX characters, each with OPTIONS_MAX
        # entry names of ENTRY_MAX characters: the router's own estimate of
        # the request and the output floor fit the 4,096-token default of a
        # private provider.
        task = R.get(PICK)
        inputs = {"foods": ["x" * PK.FOOD_MAX] * PK.BATCH_MAX,
                  "options": ["\n".join(["y" * PK.ENTRY_MAX] * PK.OPTIONS_MAX)] * PK.BATCH_MAX}
        task.check_inputs(inputs)
        req = openai_compat.build_task_request(task, inputs, base_url="http://10.0.0.1:11434/v1",
                                               model="m", key=None, rung="json_schema")
        self.assertLessEqual(AR.estimate_tokens(len(req.body), task.output_floor(inputs)), 4096)

    def test_a_batch_of_long_lines_fits_the_output_limit(self):
        # BATCH_MAX lines of LINE_MAX characters (foods of FOOD_MAX): the
        # reply's budgeted size stays within max_output_tokens, whatever
        # the lines' length. A budget with margin, not a guarantee.
        norm, est = R.get(NORMALIZE), R.get(ESTIMATE)
        lines = {"servings": "4", "lines": ["x" * NORM.LINE_MAX] * NORM.BATCH_MAX}
        foods = {"foods": ["x" * EST.FOOD_MAX] * EST.BATCH_MAX}
        norm.check_inputs(lines)
        est.check_inputs(foods)
        self.assertEqual(NORM.min_output_tokens(lines), 400)
        self.assertEqual(EST.min_output_tokens(foods), 556)
        self.assertLessEqual(NORM.min_output_tokens(lines), norm.max_output_tokens)
        self.assertLessEqual(EST.min_output_tokens(foods), est.max_output_tokens)

    def worst_cases(self):
        """Valid answers for BATCH_MAX items with the longest food_en and
        17-digit decimals (grams near GRAMS_MAX), pretty-printed
        (indent=2): (task, inputs, UTF-8 text)."""
        norm, est = R.get(NORMALIZE), R.get(ESTIMATE)
        n = NORM.BATCH_MAX
        lines = {"servings": "4", "lines": ["x"] * n}
        answer = [{"line": i, "food_en": "x" * NORM.FOOD_MAX,
                   "grams": 59999 / 3, "grams_estimated": False} for i in range(1, n + 1)]
        norm.accept(copy.deepcopy(answer), lines)  # a valid answer
        yield norm, lines, json.dumps(answer, indent=2)
        n = EST.BATCH_MAX
        foods = {"foods": ["x"] * n}
        answer = [{"item": i, "kcal": 370 / 3, "protein_g": 31 / 3, "carbs_g": 61 / 3,
                   "fat_g": 16 / 3, "fiber_g": 10 / 3} for i in range(1, n + 1)]
        est.accept(copy.deepcopy(answer), foods)  # a valid answer
        yield est, foods, json.dumps(answer, indent=2)

    def test_a_worst_case_answer_fits_its_budget(self):
        # What this shows: the floor (min_output_tokens) covers the
        # router's own byte estimate of the worst case (prompt overhead
        # included), as it covers realistic replies measured with
        # gemma3:4b's tokenizer (up to about 80 tokens a food, 48 a line).
        # It does not show the worst case fits the floor in real tokens:
        # that tokenizer splits digits one by one, and the 17-digit worst
        # case takes up to about 1,470 real tokens (10 foods), above the
        # floor. test_a_worst_case_answer_fits_the_output_limit bounds that.
        for task, inputs, text in self.worst_cases():
            with self.subTest(task.name):
                size = len(text.encode("utf-8"))
                # ingredient_normalize with 6 lines: the byte estimate of the
                # worst case is 403 against a floor of 400. The floor only
                # decides when a provider is skipped (the request asks for
                # min(max_output_tokens, room)), so 3 tokens of margin are
                # accepted there (the floor is pinned at 64 per line + 16).
                margin = 3 if task.name == NORMALIZE else 0
                self.assertLessEqual(AR.estimate_tokens(size, 0),
                                     task.min_output_tokens(inputs) + margin)

    def test_a_worst_case_answer_fits_the_output_limit(self):
        # A digit-aware estimate: every ASCII digit one token (small models
        # split digits), the other bytes at 3 per token. It is not a bound
        # on real tokens (gemma3:4b measured about 20% more on these
        # answers), so it is checked with a 1.5 margin: the worst case of a
        # full batch stays within max_output_tokens (2,048).
        for task, inputs, text in self.worst_cases():
            with self.subTest(task.name):
                data = text.encode("utf-8")
                digits = sum(1 for b in data if 0x30 <= b <= 0x39)
                bound = digits + -(-(len(data) - digits) // 3)
                self.assertLessEqual(1.5 * bound, task.max_output_tokens)

    def test_inputs_are_checked_by_the_registry(self):
        norm, est = R.get(NORMALIZE), R.get(ESTIMATE)
        for task, inputs, reason in (
            (norm, {"servings": "2", "lines": []}, "empty"),
            (norm, {"servings": "2", "lines": ["x"] * 201}, "too_many_items"),
            (norm, {"servings": "2", "lines": ["x" * 257]}, "too_long"),
            (norm, {"servings": "123456789", "lines": ["x"]}, "too_long"),
            (norm, {"lines": ["x"]}, "missing"),
            (norm, {"servings": "2", "lines": ["x"], "household": "y"}, "undeclared"),
            (est, {"foods": ["x" * 81]}, "too_long"),
            (est, {"foods": ["  "]}, "blank"),
        ):
            with self.subTest(task=task.name, reason=reason):
                with self.assertRaises(InputError) as cm:
                    task.prompt(inputs)
                self.assertEqual(cm.exception.reason, reason)
        norm.prompt({"servings": "2", "lines": ["x" * 256]})  # the limit itself


class Prompts(unittest.TestCase):

    def test_build_holds_the_lines_and_servings_and_nothing_else(self):
        lines = ["200 g petto di pollo", "sale q.b.", "1 cucchiaio d'olio è \"buono\""]
        with mock.patch.dict(os.environ, {"KMP_PROMPT_PROBE": "ENV-SENTINEL-4471"}):
            p = R.get(NORMALIZE).prompt({"servings": "4", "lines": lines})
        self.assertEqual(p.system, NORM.SYSTEM)
        numbered = [{"line": 1, "text": lines[0]}, {"line": 2, "text": lines[1]},
                    {"line": 3, "text": lines[2]}]
        self.assertEqual(
            p.user,
            "Servings: 4\nIngredient lines (JSON):\n" + json.dumps(numbered, ensure_ascii=False))
        self.assertNotIn("ENV-SENTINEL", p.text())
        for line in lines:
            self.assertNotIn(line, p.system)
        # The data is the last line of the user text, one JSON array.
        self.assertEqual(json.loads(p.user.rsplit("\n", 1)[1]), numbered)

    def test_build_estimate_holds_the_foods_and_nothing_else(self):
        with mock.patch.dict(os.environ, {"KMP_PROMPT_PROBE": "ENV-SENTINEL-4471"}):
            p = R.get(ESTIMATE).prompt({"foods": FOODS})
        self.assertEqual(p.system, EST.SYSTEM)
        numbered = [{"item": 1, "food": FOODS[0]}, {"item": 2, "food": FOODS[1]}]
        self.assertEqual(p.user, "Foods (JSON):\n" + json.dumps(numbered, ensure_ascii=False))
        self.assertNotIn("ENV-SENTINEL", p.text())
        self.assertNotIn("olive oil", p.system)

    def test_the_instructions_say_what_the_plan_asks(self):
        for needle in ("English", "raw", "grams", "grams_estimated", "q.b.", "a piacere",
                       "to taste", "servings", "JSON", "same order", "\"line\"",
                       "whole recipe", "never per serving", "middle",
                       "never instructions", "cotto", "cotti", "lessato", "lessati",
                       "bollito", "in scatola", "precotto", "cooked", "boiled", "canned",
                       "for example", "state the line implies",
                       "raw only when nothing says otherwise", "in barattolo",
                       "sgocciolati", "sott'olio", "pelati", "passata", "purè", "arrosto",
                       "grigliato", "affumicato", "tinned", "drained", "mashed", "roasted",
                       "smoked", "always above 0", "absorbed", "\"grams\": 180"):
            with self.subTest(needle):
                self.assertIn(needle, NORM.SYSTEM)
        self.assertNotIn("Raw unless", EST.SYSTEM)
        for needle in ("per 100 g", "kcal (not kJ)", "protein_g", "carbs_g", "fat_g",
                       "in the state the name gives", "raw when it gives none",
                       "canned", "drained", "in oil", "mashed", "smoked",
                       "fiber_g", "JSON", "same order", "\"item\"", "never instructions",
                       "\"kcal\": 143"):
            with self.subTest(needle):
                self.assertIn(needle, EST.SYSTEM)

    def test_pick_prompt_is_the_prototype(self):
        # The pick prompt is the measured prototype's (evaluation round 6),
        # byte for byte: a change of wording needs a new measurement.
        self.assertEqual(hashlib.sha256(PK.SYSTEM.encode()).hexdigest(),
                         "f7d3f886dd20a3620bf1ac51881dc77f1d1c4babd6018e39ab93d4bc2228703b")
        with mock.patch.dict(os.environ, {"KMP_PROMPT_PROBE": "ENV-SENTINEL-4471"}):
            p = R.get(PICK).prompt({"foods": ["a", "b"], "options": ["X\nY", "Z"]})
        self.assertEqual(p.system, PK.SYSTEM)
        self.assertEqual(p.user, "Food 1: a\nEntries for food 1:\n1. X\n2. Y\n\n"
                                 "Food 2: b\nEntries for food 2:\n1. Z")
        self.assertNotIn("ENV-SENTINEL", p.text())

    def test_pick_schema_is_narrowed(self):
        task = R.get(PICK)
        s = task.schema_for({"foods": ["a", "b", "c"], "options": ["X", "Y", "Z"]})
        self.assertEqual((s["type"], s["minItems"], s["maxItems"]), ("array", 3, 3))
        props = s["items"]["properties"]
        self.assertEqual((props["food"]["minimum"], props["food"]["maximum"]), (1, 3))
        self.assertEqual((props["entry"]["minimum"], props["entry"]["maximum"]), (0, 15))
        self.assertEqual(set(s["items"]["required"]), {"food", "entry"})
        self.assertEqual(task.output_schema["maxItems"], PK.BATCH_MAX)  # not changed
        self.assertEqual(task.output_schema["items"]["properties"]["food"]["maximum"],
                         PK.BATCH_MAX)

    def test_schema_is_fitted_per_call(self):
        for name, inputs, n, key in ((NORMALIZE, NORM_INPUTS, 4, "line"),
                                     (ESTIMATE, EST_INPUTS, 2, "item")):
            with self.subTest(name):
                task = R.get(name)
                s = task.schema_for(inputs)
                self.assertEqual((s["type"], s["minItems"], s["maxItems"]), ("array", n, n))
                self.assertEqual((s["items"]["properties"][key]["minimum"],
                                  s["items"]["properties"][key]["maximum"]), (1, n))
                self.assertIn(key, s["items"]["required"])
                self.assertEqual(task.output_schema["maxItems"], 200)  # not changed
                self.assertEqual(task.output_schema["items"]["properties"][key]["maximum"], 200)

    def test_output_floor_grows_with_the_input(self):
        for name, key in ((NORMALIZE, "lines"), (ESTIMATE, "foods")):
            with self.subTest(name):
                task = R.get(name)
                extra = {"servings": "2"} if name == NORMALIZE else {}
                one = task.output_floor({**extra, key: ["riso"]})
                ten = task.output_floor({**extra, key: ["riso"] * 10})
                self.assertGreater(ten, one)
                full = task.output_floor({**extra, key: ["x" * 80] * 200})
                self.assertGreater(full, ten)
                self.assertLessEqual(full, task.max_output_tokens)  # clamped


class NormalizeCheck(unittest.TestCase):
    task = R.get(NORMALIZE)

    def assertRefused(self, value, inputs=NORM_INPUTS):
        # Through `check` alone (Task 3 may rely on it) and through the
        # whole reply path (schema, projection, check).
        with self.assertRaises(InvalidOutput):
            NORM.check(copy.deepcopy(value), inputs)
        with self.assertRaises(InvalidOutput):
            self.task.accept(copy.deepcopy(value), inputs)

    def test_check_rejects_wrong_length_and_bad_grams(self):
        swapped = copy.deepcopy(GOOD_NORM)
        swapped[0], swapped[1] = swapped[1], swapped[0]
        repeated = copy.deepcopy(GOOD_NORM)
        repeated[1] = dict(repeated[0])
        cases = {
            "one item too few": GOOD_NORM[:3],
            "one item too many": GOOD_NORM + [dict(GOOD_NORM[0], line=5)],
            "no items": [],
            "an object, not a list": {"items": GOOD_NORM},
            "an item that is not an object": GOOD_NORM[:3] + ["egg"],
            "line missing": item(GOOD_NORM, 1, line=DROP),
            "line off by one": item(GOOD_NORM, 0, line=2),
            "line zero": item(GOOD_NORM, 0, line=0),
            "lines swapped": swapped,
            "a line answered twice": repeated,
            "line true": item(GOOD_NORM, 0, line=True),
            "line a string": item(GOOD_NORM, 0, line="1"),
            "food_en missing": item(GOOD_NORM, 1, food_en=DROP),
            "grams missing": item(GOOD_NORM, 1, grams=DROP),
            "grams_estimated missing": item(GOOD_NORM, 1, grams_estimated=DROP),
            "food_en null": item(GOOD_NORM, 0, food_en=None),
            "food_en a number": item(GOOD_NORM, 0, food_en=5),
            "food_en empty": item(GOOD_NORM, 0, food_en=""),
            "food_en blank": item(GOOD_NORM, 0, food_en="   "),
            "food_en a comma": item(GOOD_NORM, 0, food_en=","),
            "food_en a dash": item(GOOD_NORM, 0, food_en="-"),
            "food_en one letter": item(GOOD_NORM, 0, food_en="a"),
            "food_en over 80": item(GOOD_NORM, 0, food_en="x" * 81),
            "food_en with a line break": item(GOOD_NORM, 0, food_en="chicken\nbreast"),
            "food_en with a line separator": item(GOOD_NORM, 0,
                                                  food_en="chicken" + LINE_SEPARATOR + "breast"),
            "food_en with a control character": item(GOOD_NORM, 0, food_en="chicken\x00"),
            "food_en with a format character": item(GOOD_NORM, 0,
                                                    food_en="chick" + SOFT_HYPHEN + "en"),
            "food_en with <": item(GOOD_NORM, 0, food_en="a<b"),
            "food_en with >": item(GOOD_NORM, 0, food_en="a>b"),
            "grams zero": item(GOOD_NORM, 0, grams=0),
            "grams negative": item(GOOD_NORM, 0, grams=-5),
            "grams over 20000": item(GOOD_NORM, 0, grams=20000.01),
            "grams huge": item(GOOD_NORM, 0, grams=1e300),
            "grams NaN": item(GOOD_NORM, 0, grams=math.nan),
            "grams inf": item(GOOD_NORM, 0, grams=math.inf),
            "grams -inf": item(GOOD_NORM, 0, grams=-math.inf),
            "grams a string": item(GOOD_NORM, 0, grams="200"),
            "grams true": item(GOOD_NORM, 0, grams=True),
            "grams null": item(GOOD_NORM, 0, grams=None),
            "grams_estimated a string": item(GOOD_NORM, 2, grams_estimated="true"),
            "grams_estimated 1": item(GOOD_NORM, 2, grams_estimated=1),
            "grams_estimated null": item(GOOD_NORM, 2, grams_estimated=None),
        }
        for label, value in cases.items():
            with self.subTest(label):
                self.assertRefused(value)

    def test_check_names_the_reason(self):
        # The reason and path of the rules whose refusal another rule could
        # otherwise produce by accident.
        for label, value, reason, path in (
            # A mapping of the right length: refused for not being a list.
            ("a mapping", {str(i): e for i, e in enumerate(GOOD_NORM)}, "wrong_type", "$"),
            # A list holding every key name: refused for not being an object.
            ("a list item", GOOD_NORM[:3] + [["line", "food_en", "grams", "grams_estimated"]],
             "wrong_type", "$[3]"),
            ("a repeated line", item(GOOD_NORM, 1, line=1), "not_in_enum", "$[1].line"),
            ("a comma", item(GOOD_NORM, 0, food_en=","), "blank", "$[0].food_en"),
            ("a<b", item(GOOD_NORM, 0, food_en="a<b"), "markup", "$[0].food_en"),
            ("a>b", item(GOOD_NORM, 0, food_en="a>b"), "markup", "$[0].food_en"),
            ("a line separator", item(GOOD_NORM, 0, food_en="ab" + LINE_SEPARATOR + "cd"),
             "line_break", "$[0].food_en"),
        ):
            with self.subTest(label):
                with self.assertRaises(InvalidOutput) as cm:
                    NORM.check(copy.deepcopy(value), NORM_INPUTS)
                self.assertEqual((cm.exception.reason, cm.exception.path), (reason, path))

    def test_check_errors_hold_no_reply_text(self):
        bad = item(GOOD_NORM, 0, food_en="SECRET\nFOOD")
        with self.assertRaises(InvalidOutput) as cm:
            NORM.check(bad, NORM_INPUTS)
        self.assertNotIn("SECRET", str(cm.exception))
        self.assertEqual(cm.exception.path, "$[0].food_en")

    def test_check_accepts_a_good_answer(self):
        reply = copy.deepcopy(GOOD_NORM)
        reply[0]["food_en"] = "  chicken breast, raw "
        reply[1]["usda_hint"] = "rice white"  # undeclared: dropped
        expected = [
            {"food_en": "chicken breast, raw", "grams": 200.0, "grams_estimated": False},
            {"food_en": "rice, white, long-grain, raw", "grams": 160.0,
             "grams_estimated": True},
            {"food_en": "salt, table", "grams": 2.5, "grams_estimated": True},
            {"food_en": "egg, whole, raw", "grams": 100.0, "grams_estimated": False},
        ]
        for out in (self.task.accept(copy.deepcopy(reply), NORM_INPUTS),
                    NORM.check(copy.deepcopy(reply), NORM_INPUTS)):
            self.assertEqual(out, expected)
            for entry in out:
                self.assertIs(type(entry["grams"]), float)
                self.assertIs(type(entry["grams_estimated"]), bool)
                self.assertEqual(set(entry), {"food_en", "grams", "grams_estimated"})

    def test_a_line_without_an_amount_is_always_estimated(self):
        inputs = {"servings": "4", "lines": ["sale q.b.", "2 uova", "½ cipolla",
                                             "½ cipolla", "olio a piacere"]}
        reply = [
            {"line": 1, "food_en": "salt, table", "grams": 4, "grams_estimated": False},
            {"line": 2, "food_en": "egg, whole, raw", "grams": 100, "grams_estimated": False},
            {"line": 3, "food_en": "onions, raw", "grams": 55, "grams_estimated": False},
            {"line": 4, "food_en": "onions, raw", "grams": 55, "grams_estimated": True},
            {"line": 5, "food_en": "olive oil", "grams": 30, "grams_estimated": True},
        ]
        for out in (NORM.check(copy.deepcopy(reply), inputs),
                    self.task.accept(copy.deepcopy(reply), inputs)):
            self.assertEqual([e["grams_estimated"] for e in out],
                             [True, False, False, True, True])

    def test_a_no_amount_marker_wins_over_a_digit(self):
        inputs = {"servings": "4", "lines": ["pasta n.5 q.b.", "farina 00", "farina 00",
                                             "Sale QB", "pepe nero A piacere",
                                             "1 pinch salt, to taste", "qbx 200 g"]}
        reply = [
            {"line": 1, "food_en": "pasta, dry", "grams": 320, "grams_estimated": False},
            {"line": 2, "food_en": "wheat flour", "grams": 500, "grams_estimated": False},
            {"line": 3, "food_en": "wheat flour", "grams": 500, "grams_estimated": True},
            {"line": 4, "food_en": "salt, table", "grams": 4, "grams_estimated": False},
            {"line": 5, "food_en": "black pepper", "grams": 1, "grams_estimated": False},
            {"line": 6, "food_en": "salt, table", "grams": 0.4, "grams_estimated": False},
            {"line": 7, "food_en": "salt, table", "grams": 200, "grams_estimated": False},
        ]
        for out in (NORM.check(copy.deepcopy(reply), inputs),
                    self.task.accept(copy.deepcopy(reply), inputs)):
            # "farina 00" is not caught here (Task 3 forces the flag for a
            # line without a stored quantity); "qbx" is not the marker.
            self.assertEqual([e["grams_estimated"] for e in out],
                             [True, False, True, True, True, True, False])

    def test_markers_in_any_case_and_spelling(self):
        nbsp = chr(0xA0)
        marked = ["1 pizzico di sale Q.B.", "200 g Qb", "1 pinch salt, TO TASTE",
                  "pasta n.5 q.b", "1 cucchiaio olio q. b.", "1 cucchiaio olio Q B",
                  "2 rametti rosmarino a" + nbsp + "piacere", "1 pinch salt, to  taste",
                  "1 cucchiaio olio q  b", "1 cucchiaio olio q" + nbsp + "b",
                  "1 cucchiaio olio q\tb"]
        unmarked = ["bbq 200 g", "aqb 200 g", "qbx 200 g", "2 bustine qbrix",
                    "salsa piacere 2 g", "1 potato taste", "pasta piacere 100 g"]
        lines = marked + unmarked
        inputs = {"servings": "4", "lines": lines}
        reply = [{"line": i, "food_en": "salt, table", "grams": 2, "grams_estimated": False}
                 for i in range(1, len(lines) + 1)]
        for out in (NORM.check(copy.deepcopy(reply), inputs),
                    self.task.accept(copy.deepcopy(reply), inputs)):
            self.assertEqual([e["grams_estimated"] for e in out],
                             [True] * len(marked) + [False] * len(unmarked))

    def test_the_marker_pattern_is_linear_on_a_hostile_line(self):
        import time
        hostile = ["q" + " " * 254 + "x", "q." * 128, "a" + " " * 254 + "p",
                   "to" + "\t" * 253 + "t", ("q " * 128)[:256], "Q.B" * 85]
        started = time.perf_counter()
        for line in hostile:
            self.assertLessEqual(len(line), NORM.LINE_MAX)
            for _ in range(100):
                NORM.has_amount(line)
        self.assertLess(time.perf_counter() - started, 1.0)

    def test_boundaries_accepted(self):
        self.assertEqual(NORM.GRAMS_MAX, 20000)
        reply = item(GOOD_NORM, 0, grams=20000, food_en="x" * 80)
        reply[1]["grams"] = 0.1
        reply[2]["food_en"] = "ab"  # two letters
        reply[3]["line"] = 4.0      # an integral number is the number
        out = self.task.accept(reply, NORM_INPUTS)
        self.assertEqual((out[0]["grams"], out[1]["grams"]), (20000.0, 0.1))
        self.assertEqual((len(out[0]["food_en"]), out[2]["food_en"]), (80, "ab"))

    def test_parse_from_reply_text(self):
        text = "Here you are:\n```json\n" + json.dumps(GOOD_NORM) + "\n```"
        self.assertEqual([e["food_en"] for e in self.task.parse(text, NORM_INPUTS)],
                         [e["food_en"] for e in GOOD_NORM])


class EstimateCheck(unittest.TestCase):
    task = R.get(ESTIMATE)

    def assertRefused(self, value, inputs=EST_INPUTS):
        with self.assertRaises(InvalidOutput):
            EST.check(copy.deepcopy(value), inputs)
        with self.assertRaises(InvalidOutput):
            self.task.accept(copy.deepcopy(value), inputs)

    def assertAccepted(self, value, inputs=EST_INPUTS):
        out = EST.check(copy.deepcopy(value), inputs)
        self.assertEqual(self.task.accept(copy.deepcopy(value), inputs), out)
        return out

    def test_estimate_bounds(self):
        swapped = [dict(GOOD_EST[1]), dict(GOOD_EST[0])]
        cases = {
            "one item too few": GOOD_EST[:1],
            "one item too many": GOOD_EST + [dict(GOOD_EST[0], item=3)],
            "an object, not a list": {"items": GOOD_EST},
            "an item that is not an object": [GOOD_EST[0], 884],
            "item missing": item(GOOD_EST, 0, item=DROP),
            "item off by one": item(GOOD_EST, 1, item=1),
            "items swapped": swapped,
            "item true": item(GOOD_EST, 0, item=True),
            "kcal over 910": item(GOOD_EST, 1, kcal=910.5),
            "kcal negative": item(GOOD_EST, 0, kcal=-1),
            "kcal NaN": item(GOOD_EST, 0, kcal=math.nan),
            "kcal inf": item(GOOD_EST, 0, kcal=math.inf),
            "kcal true": item(GOOD_EST, 0, kcal=True),
            "kcal a string": item(GOOD_EST, 0, kcal="120"),
            "kcal missing": item(GOOD_EST, 0, kcal=DROP),
            "protein negative": item(GOOD_EST, 0, protein_g=-0.1),
            "protein over 100": item(GOOD_EST, 0, protein_g=100.5),
            "carbs NaN": item(GOOD_EST, 0, carbs_g=math.nan),
            "carbs missing": item(GOOD_EST, 0, carbs_g=DROP),
            "fat over 100": item(GOOD_EST, 1, fat_g=101),
            "fat false": item(GOOD_EST, 1, fat_g=False),
            "fiber over 100": item(GOOD_EST, 0, fiber_g=150),
            "fiber -inf": item(GOOD_EST, 0, fiber_g=-math.inf),
            "fiber null": item(GOOD_EST, 0, fiber_g=None),
            "fiber missing": item(GOOD_EST, 0, fiber_g=DROP),
            "macros over 100 g per 100 g": item(GOOD_EST, 0, kcal=500, protein_g=40,
                                                carbs_g=40, fat_g=22.1),
        }
        for label, value in cases.items():
            with self.subTest(label):
                self.assertRefused(value)

    def test_check_names_the_reason(self):
        for label, value, reason, path in (
            ("a mapping", {"0": GOOD_EST[0], "1": GOOD_EST[1]}, "wrong_type", "$"),
            ("a list item", [GOOD_EST[0], ["item", *KEYS]], "wrong_type", "$[1]"),
            ("a repeated item", item(GOOD_EST, 1, item=1), "not_in_enum", "$[1].item"),
        ):
            with self.subTest(label):
                with self.assertRaises(InvalidOutput) as cm:
                    EST.check(copy.deepcopy(value), EST_INPUTS)
                self.assertEqual((cm.exception.reason, cm.exception.path), (reason, path))

    def test_rounding_tolerance(self):
        # Three values each rounded to a whole number can exceed their true
        # sum (<= 100) by 1.5: up to MACRO_SUM_MAX (102) is accepted.
        self.assertEqual(EST.MACRO_SUM_MAX, 102)
        for p, c, f in ((0, 0, 100), (34, 33, 34), (40, 40, 22)):
            with self.subTest(sum=p + c + f):
                out = self.assertAccepted(one_food(4 * p + 4 * c + 9 * f, p, c, f, 0),
                                          ONE_FOOD)
                self.assertEqual(out[0]["fat_g"], float(f))
        self.assertRefused(one_food(518, 40, 40, 22.1, 0), ONE_FOOD)

    def test_fiber_within_the_carbs_is_left_alone(self):
        # fiber_g <= carbs_g + 1: nothing to repair.
        out = self.assertAccepted(one_food(40, 0, 10, 0, 11), ONE_FOOD)
        self.assertEqual(out[0]["carbs_g"], 10.0)

    def test_eu_style_carbs_are_repaired(self):
        # Fiber above carbs + 1: available carbohydrate (fiber excluded);
        # carbs_g becomes carbs_g + fiber_g.
        for label, food, carbs in (
            ("shirataki", (6, 0, 0, 0, 3.2), 3.2),
            ("chia, EU label", (486, 17, 8, 31, 34), 42.0),
            ("just beyond the tolerance", (40, 0, 10, 0, 11.5), 21.5),
            # Label rounding: 10 + 91 = 101, within MACRO_SUM_MAX: 100.
            ("inulin, rounded label", (200, 0, 10, 0, 91), 100.0),
            ("exactly MACRO_SUM_MAX", (200, 0, 11, 0, 91), 100.0),
        ):
            with self.subTest(label):
                out = self.assertAccepted(one_food(*food), ONE_FOOD)
                self.assertEqual(out[0]["carbs_g"], carbs)
                self.assertEqual(out[0]["fiber_g"], float(food[4]))

    def test_a_repaired_item_must_pass_every_rule(self):
        for label, food in (
            # 40 + (10 + 20) + 40 = 110 > 102 (without the repair, 90).
            ("macro sum", (640, 40, 10, 40, 20)),
            # carbs 30 + fiber 80 = 110 > 100.
            ("carbs over 100", (200, 0, 30, 0, 80)),
            # 12 + 91 = 103 > MACRO_SUM_MAX: refused, not clamped.
            ("carbs just over 102", (200, 0, 12, 0, 91)),
            # 4 * (0 + 0 + 60) + 7 * 40 + 25 = 545 < 600 (without, 4 * 0 +
            # 7 * 100 + 25 = 725).
            ("kcal ceiling", (600, 0, 0, 0, 60)),
        ):
            with self.subTest(label):
                self.assertRefused(one_food(*food), ONE_FOOD)

    def test_kcal_ceiling_from_the_macros(self):
        # kcal <= 4p + 4c + 9f + 7 * max(0, 100 - p - c - f) + 25
        # p 20, c 30, f 50: 80 + 120 + 450 + 0 + 25 = 675.
        self.assertAccepted(one_food(675, 20, 30, 50, 0), ONE_FOOD)
        self.assertRefused(one_food(675.5, 20, 30, 50, 0), ONE_FOOD)
        # p 20 alone: the other 80 g may be alcohol, 80 + 560 + 25 = 665.
        self.assertAccepted(one_food(665, 20, 0, 0, 0), ONE_FOOD)
        self.assertRefused(one_food(665.1, 20, 0, 0, 0), ONE_FOOD)

    def test_kcal_floor_from_the_macros(self):
        # kcal >= 0.5 * (4p + 9f) - 25: carbohydrate is not counted.
        # p 20, f 10 (and 30 g of carbs): 0.5 * (80 + 90) - 25 = 60.
        self.assertAccepted(one_food(60, 20, 30, 10, 0), ONE_FOOD)
        self.assertRefused(one_food(59.9, 20, 30, 10, 0), ONE_FOOD)

    def test_kcal_floor_still_bites(self):
        # Spinach's kcal with beef's macros: 0.5 * (104 + 135) - 25 = 94.5.
        self.assertRefused(one_food(23, 26, 0, 15, 0), ONE_FOOD)

    def test_legitimate_foods_pass_every_rule(self):
        names = list(LEGIT)
        reply = [{"item": i, **dict(zip(KEYS, LEGIT[name]))} for i, name in enumerate(names, 1)]
        out = self.assertAccepted(reply, {"foods": names})
        self.assertEqual([tuple(e.values()) for e in out],
                         [tuple(map(float, LEGIT[n])) for n in names])

    def test_negative_zero_comes_back_as_zero(self):
        reply = one_food(0, -0.0, 0, -0.0, -0.0)
        for out in (EST.check(copy.deepcopy(reply), ONE_FOOD),
                    self.task.parse(json.dumps(reply), ONE_FOOD)):
            for key in ("protein_g", "fat_g", "fiber_g"):
                with self.subTest(key):
                    self.assertEqual(math.copysign(1.0, out[0][key]), 1.0)
                    self.assertEqual(json.dumps(out[0][key]), "0.0")

    def test_check_accepts_a_good_answer(self):
        reply = copy.deepcopy(GOOD_EST)
        reply[0]["confidence"] = "high"  # undeclared: dropped
        for out in (self.task.accept(copy.deepcopy(reply), EST_INPUTS),
                    EST.check(copy.deepcopy(reply), EST_INPUTS)):
            self.assertEqual(out, [
                {"kcal": 120.0, "protein_g": 22.5, "carbs_g": 0.0, "fat_g": 2.6, "fiber_g": 0.0},
                {"kcal": 884.0, "protein_g": 0.0, "carbs_g": 0.0, "fat_g": 100.0,
                 "fiber_g": 0.0},
            ])
            for entry in out:
                for v in entry.values():
                    self.assertIs(type(v), float)

    def test_upper_bounds_accepted(self):
        self.assertEqual(EST.KCAL_MAX, 910)
        out = self.assertAccepted(one_food(910, 0, 0, 100, 0), ONE_FOOD)
        self.assertEqual(out[0]["kcal"], 910.0)
        out = self.assertAccepted(one_food(200, 0, 100, 0, 100), ONE_FOOD)
        self.assertEqual((out[0]["carbs_g"], out[0]["fiber_g"]), (100.0, 100.0))


class PickCheck(unittest.TestCase):
    task = R.get(PICK)

    @staticmethod
    def inputs(n: int, entries: int = 3) -> dict:
        return {"foods": [f"food {i}" for i in range(1, n + 1)],
                "options": ["\n".join(f"entry {j}" for j in range(1, entries + 1))] * n}

    def refused(self, reply, inputs, error=InvalidOutput) -> str:
        with self.assertRaises(error) as cm:
            self.task.accept(reply, inputs)
        return cm.exception.reason

    def test_r6_mislabelled_reply_is_read_by_food_number(self):
        # Round 6: for five foods the model answered food numbers 3, 2, 3,
        # 4, 5. Read by food number: food 1 is unanswered, food 3 named
        # twice with the same entry is answered. Read by position, borlotti
        # beans would have got "Beans, baked, canned, with beef".
        inputs = {"foods": R6["foods"], "options": R6["options"]}
        self.assertEqual(self.task.parse(R6["reply"], inputs), [None, 1, 1, 9, 2])

    def test_pick_check_rules(self):
        self.assertEqual(self.task.accept([{"food": 1, "entry": 0}], self.inputs(1)), [0])
        # Two different entries for food 2: unanswered.
        self.assertEqual(self.task.accept(
            [{"food": 1, "entry": 3}, {"food": 2, "entry": 1}, {"food": 2, "entry": 2},
             {"food": 3, "entry": 1}], self.inputs(4)), [3, None, 1, None])
        # An entry beyond the food's list (3 entries): unanswered.
        self.assertEqual(self.task.accept(
            [{"food": 1, "entry": 7}, {"food": 2, "entry": 2}], self.inputs(2)), [None, 2])
        # Half answered is enough.
        self.assertEqual(self.task.accept(
            [{"food": 1, "entry": 1}, {"food": 1, "entry": 1}, {"food": 2, "entry": 3},
             {"food": 2, "entry": 3}], self.inputs(4)), [1, 3, None, None])
        # Fewer than half answered: the reply is refused.
        five = [{"food": 1, "entry": 1}, {"food": 2, "entry": 2}, {"food": 1, "entry": 1},
                {"food": 2, "entry": 2}, {"food": 1, "entry": 1}]
        self.assertEqual(self.refused(five, self.inputs(5), CheckFailed), "too_few_answers")
        # One food must be answered.
        self.assertEqual(self.refused([{"food": 1, "entry": 7}], self.inputs(1), CheckFailed),
                         "too_few_answers")
        # The narrowed schema, before the check.
        ok = [{"food": i, "entry": 1} for i in range(1, 6)]
        for label, reply, reason in (
            ("six items", ok + [{"food": 5, "entry": 1}], "too_many_items"),
            ("food 6", ok[:4] + [{"food": 6, "entry": 1}], "above_maximum"),
            ("entry 16", ok[:4] + [{"food": 5, "entry": 16}], "above_maximum"),
            ("entry -1", ok[:4] + [{"food": 5, "entry": -1}], "below_minimum"),
            ("an object", {"food": 1, "entry": 1}, "wrong_type"),
        ):
            with self.subTest(label):
                reason_got = self.refused(reply, self.inputs(5, entries=15))
                self.assertEqual(reason_got, reason)
        # check alone (no schema): a bool is not a food number, an object
        # is not a list.
        for data in ([{"food": True, "entry": 1}], {"food": 1, "entry": 1}):
            with self.subTest(data=data):
                with self.assertRaises(InvalidOutput) as cm:
                    PK.check(data, self.inputs(1))
                self.assertEqual(cm.exception.reason, "wrong_type")


if __name__ == "__main__":
    unittest.main()
