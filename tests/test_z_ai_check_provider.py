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
