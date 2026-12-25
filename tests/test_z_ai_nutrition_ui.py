"""The AI nutrition UI and the owner-picked marker (4.2.0, Task 5).

- the owner-picked marker: a dataset entry picked in the recipe review is
  sent as `nutrition_picked: true` (only a real true counts), stored, never
  eligible for the AI and never given the carry-over of an older line;
- a payload cannot store an `ai_*` nutrition_basis: only
  ai_fill.keep_provenance carries one;
- /api/nutrition/ingredients/preview with `recipe_id` applies the carry-over,
  so the edit review shows stored values, and PATCHing its items stores
  exactly the stored lines again;
- POST /api/recipes/<id>/nutrition/recalculate (mark pending with force,
  kick, answer at once);
- the recipe GET's provenance fields, matched dataset name and the AI
  booleans (no provider name, URL or key);
- source checks of the static files (badges via textContent only, the
  Recalculate button never `disabled`, the task labels, the sw bump).

Helpers come from tests/test_z_ai_nutrition_worker.py (RouteCase: the Flask
test client with CSRF headers, the AI worker driven through run_once) and
tests/test_z_ai_nutrition_fill.py (the invented nutrition dataset, FakeAI).
No provider, no network. Test data is invented (docs/PUBLIC-GIT.md).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory

import json  # noqa: E402
import logging  # noqa: E402
import os  # noqa: E402
import re  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import unittest  # noqa: E402
from unittest import mock  # noqa: E402

os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import config  # noqa: E402

if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import ai  # noqa: E402
import app as app_module  # noqa: E402
import db  # noqa: E402
from nutrition import ai_fill, ai_worker  # noqa: E402

# The modules, not their classes: a TestCase imported by name would run
# here a second time.
import test_z_ai_nutrition_fill as F  # noqa: E402
import test_z_ai_nutrition_worker as W  # noqa: E402

VALUES, FakeAI, lines_of, recipe = F.VALUES, F.FakeAI, F.lines_of, F.recipe
NEW_LINE, PROVENANCE, FORM_FIELDS, SCRIPT = W.NEW_LINE, W.PROVENANCE, W.FORM_FIELDS, W.SCRIPT
REPO = Path(__file__).resolve().parents[1]
PREVIEW = "/api/nutrition/ingredients/preview"
OWNER = {"kcal": 300.0, "protein_g": 10.0, "carbs_g": 20.0, "fat_g": 5.0, "fiber_g": 1.0}
GET_FIELDS = (*PROVENANCE, "grams_estimated", "nutrition_match_name")


def tearDownModule():
    alive = [t for t in threading.enumerate() if t.name == ai_worker.THREAD_NAME]
    for _ in alive:
        ai_worker.stop()
    assert not alive, "a test left the AI nutrition worker thread running"


def source(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def stored_rows(rid: int) -> list[dict]:
    """Every column of every line but the row id (a save re-inserts)."""
    return [{k: v for k, v in row.items() if k != "id"} for row in lines_of(rid)]


class UICase(W.RouteCase):

    filled_recipe = W.ProvenanceTests.filled_recipe
    form_rows = W.ProvenanceTests.form_rows
    get_lines = W.ProvenanceTests.get_lines
    kept = staticmethod(W.ProvenanceTests.kept)

    def get(self, rid, expect=200):
        response = self.client.get(f"/api/recipes/{rid}")
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response.get_json()

    def preview(self, ingredients, expect=200, **extra):
        return self.post(PREVIEW, {"ingredients": ingredients, **extra}, expect)

    def edit_rows(self, rid) -> tuple[dict, list[dict]]:
        """What the edit form does (static/js/recipes.js): maybeOpenEdit maps
        the GET lines, the first preview (with recipe_id) draws the rows;
        collectIngredientRows reads them back (nutrition_picked only for a
        row the owner picked now: a draft whose nutrition_picked is true)."""
        got = self.get(rid)
        mapped = [{**{k: i[k] for k in FORM_FIELDS}, "optional": bool(i["optional"])}
                  for i in got["ingredients"]]
        first = self.preview(mapped, recipe_id=rid)
        rows = []
        for d in first["items"]:
            row = {"display_name": d["display_name"],
                   "quantity": None if d["quantity"] is None else float(str(d["quantity"])),
                   "unit": d["unit"] or None, "ingredient_key": d["ingredient_key"] or None,
                   "optional": bool(d.get("optional"))}
            if d.get("nutrition_picked") is True:
                row["nutrition_picked"] = True
            rows.append(row)
        return first, rows

    def five_kinds(self) -> int:
        """An AI estimate, an AI-mapped USDA line, an owner-typed 'user'
        line, a 'manual' line with values and a picked dataset line."""
        rid = self.create([
            "200 g zorblax paste",
            "100 g potatoes",
            {"display_name": "zorblax jam", "quantity": 300, "unit": "g", **OWNER},
            "150 g zorblax cream",
            {"display_name": "onions", "quantity": 50, "unit": "g",
             "ingredient_key": "usda:onion"},
        ])
        c = db._conn()
        c.execute("UPDATE recipe_ingredients SET kcal = 210.0, protein_g = 3.0, "
                  "carbs_g = 4.0, fat_g = 20.0, fiber_g = 0.0, nutrition_confidence = 'low', "
                  "nutrition_basis = 'manual_entry' WHERE recipe_id = ? AND position = 3",
                  (rid,))
        c.execute("UPDATE recipe_ingredients SET nutrition_picked = 1 "
                  "WHERE recipe_id = ? AND position = 4", (rid,))
        with mock.patch.object(ai, "run", FakeAI(normalize=SCRIPT)):
            self.assertEqual(ai_fill.fill_recipe(rid, allow_hosted=True), "done")
        rows = lines_of(rid)
        self.assertEqual(
            [(r["nutrition_source"], r["nutrition_basis"], r["nutrition_picked"]) for r in rows],
            [("ai", "ai_estimate", 0), ("usda", "ai_mapped_exact_name", 0),
             ("user", "user_entered", 0), ("manual", "manual_entry", 0),
             ("usda", "user_selected", 1)])
        return rid


# --------------------------------------------------- 1. the owner-picked marker


class PickedMarkerTests(UICase):

    PICK = {"display_name": "onions", "quantity": 50, "unit": "g",
            "ingredient_key": "usda:onion", "nutrition_picked": True}

    def test_picked_marker_round_trip(self):
        rid = self.create([dict(self.PICK), "200 g zorblax paste"])
        picked, plain = lines_of(rid)
        self.assertEqual((picked["nutrition_picked"], picked["nutrition_source"],
                          picked["nutrition_basis"], picked["kcal"]),
                         (1, "usda", "user_selected", 20.0))
        self.assertEqual(plain["nutrition_picked"], 0)
        self.assertFalse(ai_fill.eligible(picked))
        # The AI pass sends only the other line.
        fake = FakeAI()
        with mock.patch.object(ai, "run", fake):
            ai_fill.fill_recipe(rid, allow_hosted=True)
        self.assertEqual(fake.inputs("ingredient_normalize")[0]["lines"],
                         ["200 g zorblax paste"])
        # An unchanged edit-form save keeps the marker (the rows carry no
        # pick: it was made earlier), and the GET shows it.
        before = stored_rows(rid)
        _, rows = self.edit_rows(rid)
        self.assertNotIn("nutrition_picked", rows[0])
        items = self.preview(rows, recipe_id=rid)["items"]
        self.patch(f"/api/recipes/{rid}", {"ingredients": items})
        self.assertEqual(stored_rows(rid), before)
        self.assertEqual(self.get(rid)["ingredients"][0]["nutrition_picked"], 1)

    def test_only_a_real_true_is_a_pick(self):
        for value in (1, "true", "1", False, None, 0, [True], {"x": True}):
            with self.subTest(value=value):
                rid = self.create([{**self.PICK, "nutrition_picked": value}])
                self.assertEqual(lines_of(rid)[0]["nutrition_picked"], 0)
                self.assertTrue(ai_fill.eligible(lines_of(rid)[0]))

    def test_the_preview_and_patch_carry_a_new_pick(self):
        rid = self.create(["200 g zorblax paste"])
        rows = [{"display_name": "zorblax paste", "quantity": 200.0, "unit": "g",
                 "ingredient_key": "zorblax_paste"}, dict(self.PICK)]
        items = self.preview(rows, recipe_id=rid)["items"]
        self.assertNotIn(items[0].get("nutrition_picked"), (True, 1))
        self.assertIs(items[1]["nutrition_picked"], True)
        self.patch(f"/api/recipes/{rid}", {"ingredients": items,
                                           "accept_incomplete_nutrition": True})
        plain, picked = lines_of(rid)
        self.assertEqual((plain["nutrition_picked"], picked["nutrition_picked"],
                          picked["nutrition_basis"]), (0, 1, "user_selected"))

    def test_a_pick_never_takes_the_carry_over(self):
        # The same identity as stored AI-filled lines: picked now, so the
        # owner's choice is stored, not the AI's values.
        rid = self.filled_recipe()
        rows = self.form_rows(rid)
        rows[0] = {**rows[0], "nutrition_picked": True}  # the AI estimate
        rows[1] = {**rows[1], "nutrition_picked": True}  # the AI-mapped USDA line
        preview = self.preview(rows, recipe_id=rid)
        for item in preview["items"][:2]:
            self.assertFalse((item["nutrition_basis"] or "").startswith("ai_"))
            self.assertNotEqual(item["nutrition_source"], "ai")
        self.patch(f"/api/recipes/{rid}", {"ingredients": preview["items"],
                                           "accept_incomplete_nutrition": True})
        estimate, mapped = lines_of(rid)[:2]
        self.assertEqual((estimate["nutrition_picked"], estimate["nutrition_source"],
                          estimate["kcal"], estimate["nutrition_grams"]),
                         (1, "manual", None, None))
        self.assertEqual((mapped["nutrition_picked"], mapped["nutrition_source"],
                          mapped["nutrition_basis"], mapped["nutrition_key"],
                          mapped["nutrition_grams"]),
                         (1, "usda", "user_selected", None, None))
        for row in (estimate, mapped):
            self.assertFalse(ai_fill.eligible(row))
            self.assertFalse(ai_fill.already_done(row))


    def test_a_pick_uses_up_the_stored_line_it_matches(self):
        # One stored AI line, two payload lines of its identity, the first
        # picked now: the second does not take the AI line's values.
        rid = F.make_recipe(pending=None)
        W.ProvenanceTests.ai_line(self, rid, 0, 100.0)
        row = {"display_name": "zorblax paste", "quantity": 200.0, "unit": "g",
               "ingredient_key": "zorblax_paste"}
        items = self.preview([{**row, "nutrition_picked": True}, dict(row)],
                             recipe_id=rid)["items"]
        self.assertEqual([i["nutrition_source"] for i in items], ["manual", "manual"])
        self.patch(f"/api/recipes/{rid}", {"ingredients": items,
                                           "accept_incomplete_nutrition": True})
        self.assertEqual([(r["nutrition_source"], r["nutrition_picked"], r["kcal"])
                          for r in lines_of(rid)],
                         [("manual", 1, None), ("manual", 0, None)])


# ------------------------------------------------- 2. no ai_* basis from a payload


class AiBasisFromPayloadTests(UICase):

    def claimed(self, name="zorblax paste", **over):
        return {"display_name": name, "quantity": 200.0, "unit": "g", **OWNER,
                "nutrition_source": "usda", "nutrition_confidence": "medium",
                "nutrition_basis": "ai_mapped_checked", **over}

    def test_post_and_patch_store_no_ai_basis(self):
        for basis in ("ai_mapped_checked", "ai_estimate", "ai_mapped_exact_name",
                      "ai_mapped_by_name", "ai_"):
            with self.subTest(basis=basis):
                rid = self.create([self.claimed(nutrition_basis=basis),
                                   self.claimed("zorblax jam", nutrition_source="off",
                                                nutrition_basis=basis)])
                for row in lines_of(rid):
                    self.assertEqual(row["nutrition_basis"], "imported_profile")
                    self.assertEqual(row["kcal"], 300.0)
                # An update with no matching stored line.
                other = self.filled_recipe()
                lines = self.get_lines(other) + [self.claimed("zorblax spread",
                                                              nutrition_basis=basis)]
                self.patch(f"/api/recipes/{other}", {"ingredients": lines})
                self.assertEqual(lines_of(other)[3]["nutrition_basis"], "imported_profile")

    def test_a_payload_cannot_store_the_carried_columns(self):
        # nutrition_key, nutrition_grams and grams_estimated are accepted (the
        # preview's carry-over returns them) and ignored: only the carry-over
        # stores them. Otherwise this line would read as already done.
        rid = self.create([self.claimed(nutrition_key="usda:onion", nutrition_grams=200.0,
                                        grams_estimated=True)])
        row = lines_of(rid)[0]
        self.assertEqual({k: row[k] for k in NEW_LINE}, NEW_LINE)
        self.assertFalse(ai_fill.already_done(row))
        self.assertEqual(row["nutrition_basis"], "imported_profile")

    def test_an_unchanged_get_style_patch_keeps_the_ai_basis(self):
        rid = self.filled_recipe()
        before = lines_of(rid)
        self.patch(f"/api/recipes/{rid}", {"ingredients": self.get_lines(rid)})
        after = lines_of(rid)
        self.assertEqual(after[1]["nutrition_basis"], "ai_mapped_exact_name")
        self.assertEqual(after[0]["nutrition_basis"], "ai_estimate")
        self.assertEqual(self.kept(after), self.kept(before))


# ----------------------------------------------- 3. the preview with recipe_id


class PreviewWithRecipeTests(UICase):

    def test_the_edit_review_shows_stored_values_and_asks_for_no_gaps(self):
        rid = self.five_kinds()
        stored = lines_of(rid)
        first, rows = self.edit_rows(rid)
        # Without recipe_id, as before: the AI estimate is a gap.
        bare = self.preview(rows)
        self.assertFalse(bare["summary"]["complete"])
        for preview in (first, self.preview(rows, recipe_id=rid)):
            self.assertTrue(preview["summary"]["complete"], preview["summary"])
            for item, row in zip(preview["items"], stored, strict=True):
                self.assertEqual({k: item.get(k) for k in (*VALUES, *PROVENANCE)},
                                 {k: row[k] for k in (*VALUES, *PROVENANCE)})
                self.assertEqual(item["nutrition_status"], "counted")

    def test_preview_items_patched_store_exactly_the_stored_lines(self):
        rid = self.five_kinds()
        before = stored_rows(rid)
        totals = {k: recipe(rid)[k] for k in VALUES}
        _, rows = self.edit_rows(rid)
        preview = self.preview(rows, recipe_id=rid)
        # saveSteps: accept_incomplete_nutrition is false when complete.
        self.patch(f"/api/recipes/{rid}", {
            "name": "Test dish", "servings": 2, "ingredients": preview["items"],
            "accept_incomplete_nutrition": not preview["summary"]["complete"]})
        self.assertEqual(stored_rows(rid), before)
        self.assertEqual({k: recipe(rid)[k] for k in VALUES}, totals)

    def test_a_changed_row_takes_the_new_resolution(self):
        for position in range(5):
            with self.subTest(position=position):
                rid = self.five_kinds()
                before = stored_rows(rid)
                _, rows = self.edit_rows(rid)
                rows[position] = {**rows[position], "quantity": 999.0}
                preview = self.preview(rows, recipe_id=rid)
                self.patch(f"/api/recipes/{rid}", {
                    "ingredients": preview["items"], "accept_incomplete_nutrition": True})
                after = stored_rows(rid)
                changed = after[position]
                self.assertEqual(changed["quantity"], 999.0)
                self.assertEqual({k: changed[k] for k in NEW_LINE}, NEW_LINE)
                self.assertNotEqual(changed["nutrition_source"], "ai")
                self.assertFalse((changed["nutrition_basis"] or "").startswith("ai_"))
                self.assertNotIn(changed["nutrition_source"], ("user",))
                fresh = app_module.nutrition_resolve.resolve_fields(
                    display_name=changed["display_name"], quantity=999.0,
                    unit=changed["unit"], ingredient_key=rows[position]["ingredient_key"])
                self.assertEqual({k: changed[k] for k in (*VALUES, "nutrition_source",
                                                           "nutrition_basis")},
                                 {k: fresh[k] for k in (*VALUES, "nutrition_source",
                                                         "nutrition_basis")})
                self.assertEqual(after[:position] + after[position + 1:],
                                 before[:position] + before[position + 1:])

    def test_recipe_id_must_be_an_existing_recipe(self):
        rid = self.filled_recipe()
        rows = self.form_rows(rid)
        for bad in ("1", str(rid), True, False, 0, -1, 1.5, float(rid), [rid], {"id": rid}):
            with self.subTest(recipe_id=bad):
                self.preview(rows, recipe_id=bad, expect=422)
        self.preview(rows, recipe_id=rid + 100, expect=404)
        archived = self.filled_recipe()
        self.assertEqual(self.client.delete(f"/api/recipes/{archived}",
                                            headers=self.headers).status_code, 200)
        self.preview(rows, recipe_id=archived, expect=404)
        # null or absent: as before (no carry-over).
        for extra in ({"recipe_id": None}, {}):
            with self.subTest(extra=extra):
                got = self.preview(rows, **extra)
                self.assertNotEqual(got["items"][0]["nutrition_source"], "ai")
                self.assertFalse(got["summary"]["complete"])


# ---------------------------------------------------------- 4. Recalculate


def recalc_path(rid) -> str:
    return f"/api/recipes/{rid}/nutrition/recalculate"


class RecalculateTests(UICase):

    def recalc(self, rid, expect=202):
        return self.post(recalc_path(rid), {}, expect)

    def test_recalculate_route_marks_pending_rate_limited_and_not_on_setup_allowlist(self):
        self.available()  # no AI at all
        rid = self.filled_recipe()
        self.set_row(rid, nutrition_ai_pending_at=None, nutrition_ai_attempts=3,
                     nutrition_ai_error="unavailable")
        ai_worker.reset()
        self.assertEqual(self.recalc(rid), {"pending": True, "ai_ready": False})
        row = recipe(rid)
        self.assertEqual((row["nutrition_ai_pending_at"], row["nutrition_ai_attempts"],
                          row["nutrition_ai_error"]), (W.T0.isoformat(), 0, None))
        self.assertEqual(list(ai_worker._front), [rid])
        self.assertIn(rid, ai_worker._force)
        # 10 per hour.
        for _ in range(9):
            self.recalc(rid)
        response = self.client.post(recalc_path(rid), json={}, headers=self.headers)
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.get_json(), {"error": app_module.TOO_MANY_REQUESTS})
        # Not open during setup.
        path = recalc_path(rid)
        self.assertFalse(app_module._setup_api_allowed("POST", path))
        self.assertNotIn(path, app_module._SETUP_API_ALLOWED)
        limiter_reset = W.limiter.reset
        limiter_reset()
        db._conn().execute("DELETE FROM settings_kv WHERE key = 'setup_completed_at'")
        self.assertFalse(db.setup_completed())
        response = self.client.post(path, json={}, headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json(), {"error": "setup_required"})

    def test_csrf_is_required(self):
        rid = self.filled_recipe()
        ai_worker.reset()
        self.set_row(rid, nutrition_ai_pending_at=None)
        for headers in ({}, {"X-Requested-With": "XMLHttpRequest"},
                        {**self.headers, "X-CSRF-Token": "wrong"}):
            with self.subTest(headers=sorted(headers)):
                response = self.client.post(recalc_path(rid), json={}, headers=headers)
                self.assertEqual(response.status_code, 403)
        self.assertIsNone(recipe(rid)["nutrition_ai_pending_at"])
        self.assertEqual(list(ai_worker._front), [])

    def test_a_missing_or_archived_recipe_is_404(self):
        rid = self.filled_recipe()
        ai_worker.reset()
        self.recalc(rid + 100, expect=404)
        self.assertEqual(self.client.delete(f"/api/recipes/{rid}",
                                            headers=self.headers).status_code, 200)
        self.set_row(rid, nutrition_ai_pending_at=None)
        self.recalc(rid, expect=404)
        self.assertIsNone(recipe(rid)["nutrition_ai_pending_at"])
        self.assertEqual((list(ai_worker._front), ai_worker._force), ([], set()))

    def test_ai_ready_reports_any_provider(self):
        rid = self.filled_recipe()
        for kw, ready in (({"hosted": True}, True), ({"private": True}, True), ({}, False)):
            with self.subTest(**kw):
                self.available(**kw)
                self.assertEqual(self.recalc(rid), {"pending": True, "ai_ready": ready})

    def test_answers_at_once_and_the_kicked_pass_is_forced_and_may_use_hosted(self):
        self.available(hosted=True)
        rid = self.filled_recipe()
        ai_worker.reset()
        calls = []

        def slow_ai(task, /, **kw):
            calls.append(task)
            time.sleep(3)
            raise ai.AIUnavailable("busy")
        with mock.patch.object(ai, "run", slow_ai):
            started = time.monotonic()
            self.recalc(rid)
            self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(calls, [])
        rec = self.recorder()
        self.assertEqual(ai_worker.run_once(), "done")
        self.assertEqual(rec.calls, [(rid, True, True)])

    def test_recalculate_respects_manual_and_picked_lines(self):
        self.available(hosted=True)
        rid = self.five_kinds()
        ai_worker.reset()
        self.recalc(rid)
        fake = FakeAI(normalize=SCRIPT)
        with mock.patch.object(ai, "run", fake):
            self.assertEqual(ai_worker.run_once(), "done")
        # Forced: the two AI-filled lines again; never the owner's three.
        self.assertEqual(fake.inputs("ingredient_normalize")[0]["lines"],
                         ["200 g zorblax paste", "100 g potatoes"])
        rows = lines_of(rid)
        self.assertEqual([(r["nutrition_source"], r["kcal"]) for r in rows[2:4]],
                         [("user", 300.0), ("manual", 210.0)])
        self.assertEqual(rows[4]["nutrition_picked"], 1)

    def test_no_ai_configured_nothing_fails(self):
        send = self.real_router(key=None)
        rid = self.filled_recipe()
        logger = logging.getLogger("king-of-meal-prep")
        with self.assertNoLogs(logger, "WARNING"):
            self.assertEqual(self.recalc(rid), {"pending": True, "ai_ready": False})
            for _ in range(5):
                self.assertIsNone(ai_worker.run_once())
            got = self.get(rid)
        self.assertEqual(send.sent, [])
        self.assertEqual(got["nutrition_ai"], {"pending": True, "retrying": False,
                                               "completes_in_background": False,
                                               "can_recalculate": False})


# ------------------------------------------------------------ 5. the recipe GET


class RecipeGetTests(UICase):

    def test_recipe_get_exposes_provenance(self):
        rid = self.five_kinds()
        db._conn().execute("UPDATE recipe_ingredients SET grams_estimated = 1 "
                           "WHERE recipe_id = ? AND position = 0", (rid,))
        got = self.get(rid)
        stored = lines_of(rid)
        for item, row in zip(got["ingredients"], stored, strict=True):
            for key in PROVENANCE:
                self.assertEqual(item[key], row[key], key)
        self.assertEqual(got["ingredients"][0]["grams_estimated"], 1)
        self.assertEqual(got["ingredients"][0]["nutrition_grams"], 200.0)
        self.assertEqual([i["nutrition_match_name"] for i in got["ingredients"]],
                         [None, "Potatoes, flesh and skin, raw", None, None, None])

    def test_a_missing_dataset_row_or_dataset_gives_no_name_and_no_error(self):
        rid = self.filled_recipe()
        db._conn().execute("UPDATE recipe_ingredients SET nutrition_key = 'usda:gone' "
                           "WHERE recipe_id = ? AND position = 1", (rid,))
        self.assertIsNone(self.get(rid)["ingredients"][1]["nutrition_match_name"])
        db._conn().execute("UPDATE recipe_ingredients SET nutrition_key = 'usda:potato' "
                           "WHERE recipe_id = ? AND position = 1", (rid,))
        broken = Path(self.dataset).with_name("broken.db")
        broken.write_bytes(b"zorblax paste, not a database" * 100)
        for path in (str(Path(self.dataset).with_name("missing.db")), str(broken)):
            with self.subTest(path=Path(path).name):
                app_module.nutrition_resolve.close_thread_conn()
                with mock.patch.object(config, "NUTRITION_DB", path):
                    got = self.get(rid)
                self.assertEqual([i["nutrition_match_name"] for i in got["ingredients"]],
                                 [None, None, None])
                app_module.nutrition_resolve.close_thread_conn()

    def pending_recipe(self) -> int:
        """filled_recipe, waiting for a pass again (its pass cleared it)."""
        rid = self.filled_recipe()
        self.set_row(rid, nutrition_ai_pending_at=F.MARKER)
        return rid

    def test_the_ai_booleans(self):
        rid = self.pending_recipe()
        cases = (({}, False, False), ({"hosted": True}, False, True),
                 ({"private": True}, True, True),
                 ({"hosted": True, "private": True}, True, True))
        for kw, background, any_ai in cases:
            with self.subTest(**kw):
                fake = self.available(**kw)
                self.assertEqual(self.get(rid)["nutrition_ai"],
                                 {"pending": True, "retrying": False,
                                  "completes_in_background": background,
                                  "can_recalculate": any_ai})
                self.assertEqual(sorted(fake.calls, key=repr),
                                 sorted([("ingredient_normalize", False),
                                         ("ingredient_normalize", True)], key=repr))
        self.set_row(rid, nutrition_ai_pending_at=None)
        self.assertFalse(self.get(rid)["nutrition_ai"]["pending"])

    def test_ai_available_failing_does_not_fail_the_page(self):
        rid = self.pending_recipe()
        with mock.patch.object(ai, "available", side_effect=RuntimeError("zorblax paste")), \
                self.assertLogs("king-of-meal-prep", "WARNING") as logs:
            got = self.get(rid)
        self.assertEqual(got["nutrition_ai"], {"pending": True, "retrying": False,
                                               "completes_in_background": False,
                                               "can_recalculate": False})
        self.assertIn("RuntimeError", "\n".join(logs.output))
        self.assertNotIn("zorblax", "\n".join(logs.output))

    def test_no_provider_name_url_or_key(self):
        send = self.real_router(key=W.KEY)
        rid = self.pending_recipe()
        got = self.get(rid)
        self.assertEqual(got["nutrition_ai"], {"pending": True, "retrying": False,
                                               "completes_in_background": False,
                                               "can_recalculate": True})
        text = json.dumps(got)
        for secret in (W.KEY, "Gemini", "gemini", "generativelanguage", "http"):
            self.assertNotIn(secret, text)
        self.assertEqual(send.sent, [])


# ------------------------------------------------ fix round (after the review)


class RetryingFlagTests(UICase):
    """A. nutrition_ai.retrying: pending and 3 or more failed attempts, the
    attempts read as nutrition.ai_worker reads them."""

    def flag(self, rid):
        return self.get(rid)["nutrition_ai"]["retrying"]

    def test_the_flag_follows_the_attempts(self):
        rid = self.filled_recipe()
        self.set_row(rid, nutrition_ai_pending_at=F.MARKER)
        for value, expected in ((0, False), (2, False), (3, True), (30, True),
                                (2.9, False), (3.0, True), ("abc", False), ("7", True),
                                ("inf", True), ("nan", False), (float("inf"), True),
                                ("", False), (7353, True)):
            with self.subTest(attempts=value):
                self.set_row(rid, nutrition_ai_attempts=value)
                self.assertIs(self.flag(rid), expected)
        # Not pending: never retrying.
        self.set_row(rid, nutrition_ai_pending_at=None, nutrition_ai_attempts=30)
        self.assertIs(self.flag(rid), False)

    def test_values_the_database_refuses_do_not_raise(self):
        retrying = app_module._nutrition_ai_retrying
        for value, expected in ((True, False), (False, False), (None, False), (-5, False),
                                (float("-inf"), False), (object(), False), (b"zz", False),
                                (10 ** 30, True),
                                ("1e400", True)):
            with self.subTest(attempts=value):
                self.assertIs(retrying({"nutrition_ai_pending_at": F.MARKER,
                                        "nutrition_ai_attempts": value}), expected)
                self.assertIs(retrying({"nutrition_ai_pending_at": None,
                                        "nutrition_ai_attempts": value}), False)
        # The worker's own reading is the one used.
        with mock.patch.object(ai_worker, "attempts_of", return_value=3) as read:
            self.assertIs(retrying({"nutrition_ai_pending_at": F.MARKER,
                                    "nutrition_ai_attempts": "zorblax"}), True)
        read.assert_called_once_with("zorblax")


POTATO = {"display_name": "potatoes", "quantity": 100.0, "unit": "g"}


class PickWithoutKeyTests(UICase):
    """B. A line sent without an ingredient_key (the raw-text view, an API
    client sending strings) keeps the stored picked line of the same name,
    amount and unit."""

    def picked_recipe(self) -> int:
        rid = self.create([{**POTATO, "ingredient_key": "usda:potato",
                            "nutrition_picked": True}, "50 g onions"])
        fresh = app_module.nutrition_resolve.resolve_fields(**POTATO)
        self.assertNotEqual(fresh["ingredient_key"], "usda:potato")  # not the resolver's
        row = lines_of(rid)[0]
        self.assertEqual((row["nutrition_picked"], row["ingredient_key"], row["kcal"]),
                         (1, "usda:potato", 77.0))
        return rid

    def test_string_lines_keep_the_pick(self):
        rid = self.picked_recipe()
        before = stored_rows(rid)
        self.patch(f"/api/recipes/{rid}", {"ingredients": ["100 g potatoes", "50 g onions"]})
        self.assertEqual(stored_rows(rid), before)
        fake = FakeAI()
        with mock.patch.object(ai, "run", fake):
            ai_fill.fill_recipe(rid, allow_hosted=True)
        self.assertEqual(fake.inputs("ingredient_normalize")[0]["lines"], ["50 g onions"])
        self.assertEqual(stored_rows(rid)[0], before[0])

    def test_form_objects_without_a_key(self):
        cases = {
            "no key": (dict(POTATO), True),
            "blank key": ({**POTATO, "ingredient_key": "  "}, True),
            "null key": ({**POTATO, "ingredient_key": None}, True),
            # way (b): what GET returned, without the key (not the resolver's values)
            "stored values, no key": ({**POTATO, "kcal": 77.0, "protein_g": 2.0,
                                       "carbs_g": 17.5, "fat_g": 0.1, "fiber_g": 2.1,
                                       "nutrition_source": "usda"}, True),
            "another key": ({**POTATO, "ingredient_key": "usda:potato-skin"}, False),
            "changed amount": ({**POTATO, "quantity": 150.0}, False),
            "changed unit": ({**POTATO, "unit": "oz"}, False),
            "renamed": ({**POTATO, "display_name": "red potatoes"}, False),
        }
        for name, (sent, kept) in cases.items():
            with self.subTest(case=name):
                rid = self.picked_recipe()
                before = stored_rows(rid)
                self.patch(f"/api/recipes/{rid}", {"ingredients": [sent, "50 g onions"],
                                                   "accept_incomplete_nutrition": True})
                row = stored_rows(rid)[0]
                if kept:
                    self.assertEqual(row, before[0])
                else:
                    self.assertEqual(row["nutrition_picked"], 0)
                    self.assertNotEqual(row["ingredient_key"], "usda:potato")
                    self.assertEqual({k: row[k] for k in NEW_LINE}, NEW_LINE)

    def test_a_new_pick_or_new_values_never_take_the_second_match(self):
        rid = self.picked_recipe()
        self.patch(f"/api/recipes/{rid}", {"ingredients": [
            {**POTATO, "nutrition_picked": True}, "50 g onions"],
            "accept_incomplete_nutrition": True})
        row = lines_of(rid)[0]
        self.assertNotEqual(row["ingredient_key"], "usda:potato")  # the owner's new pick
        self.assertEqual(row["nutrition_picked"], 1)
        rid = self.picked_recipe()
        self.patch(f"/api/recipes/{rid}", {"ingredients": [
            {**POTATO, **OWNER}, "50 g onions"]})
        row = lines_of(rid)[0]
        self.assertEqual((row["nutrition_source"], row["kcal"], row["nutrition_picked"]),
                         ("user", 300.0, 0))

    def test_two_lines_of_the_same_name_one_picked(self):
        for picked_first in (True, False):
            with self.subTest(picked_first=picked_first):
                specs = [{**POTATO, "ingredient_key": "usda:potato", "nutrition_picked": True},
                         "100 g potatoes"]
                if not picked_first:
                    specs.reverse()
                rid = self.create(specs)
                self.assertEqual(sorted(r["nutrition_picked"] for r in lines_of(rid)), [0, 1])
                self.patch(f"/api/recipes/{rid}",
                           {"ingredients": ["100 g potatoes", "100 g potatoes"]})
                rows = lines_of(rid)
                self.assertEqual(sorted(r["nutrition_picked"] for r in rows), [0, 1])
                picked = next(r for r in rows if r["nutrition_picked"])
                plain = next(r for r in rows if not r["nutrition_picked"])
                self.assertEqual((picked["ingredient_key"], picked["kcal"]),
                                 ("usda:potato", 77.0))
                self.assertNotEqual(plain["ingredient_key"], "usda:potato")

    def test_a_pick_on_a_name_the_resolver_cannot_match(self):
        # The kept line counts from its values: an unchanged save needs no
        # "save with gaps", and the preview says the same.
        paste = {"display_name": "zorblax paste", "quantity": 200.0, "unit": "g"}
        self.assertNotEqual(
            app_module.nutrition_resolve.resolve_fields(**paste).get("nutrition_status"),
            "counted")
        rid = self.create([{**paste, "ingredient_key": "usda:onion", "nutrition_picked": True}])
        before = stored_rows(rid)
        self.assertEqual((before[0]["nutrition_picked"], before[0]["ingredient_key"],
                          before[0]["kcal"]), (1, "usda:onion", 80.0))
        shown = self.preview(["200 g zorblax paste"], recipe_id=rid)
        self.assertTrue(shown["summary"]["complete"])
        self.patch(f"/api/recipes/{rid}", {"ingredients": ["200 g zorblax paste"]})
        self.assertEqual(stored_rows(rid), before)

    def test_an_identity_match_is_never_matched_again(self):
        # An AI-filled line and a pick of the same name, amount and unit,
        # re-sent as two strings: the first keeps its own line by identity
        # and must not also take the pick; both rows stay as they are.
        paste = {"display_name": "zorblax paste", "quantity": 200.0, "unit": "g"}
        rid = self.create(["200 g zorblax paste",
                           {**paste, "ingredient_key": "usda:onion", "nutrition_picked": True}])
        with mock.patch.object(ai, "run", FakeAI(normalize=SCRIPT)):
            self.assertEqual(ai_fill.fill_recipe(rid, allow_hosted=True), "done")
        before = stored_rows(rid)
        self.assertEqual([(r["nutrition_source"], r["nutrition_picked"]) for r in before],
                         [("ai", 0), ("usda", 1)])
        self.patch(f"/api/recipes/{rid}",
                   {"ingredients": ["200 g zorblax paste", "200 g zorblax paste"]})
        self.assertEqual(stored_rows(rid), before)

    def test_two_picks_of_the_same_name_are_kept_one_each(self):
        specs = [{**POTATO, "ingredient_key": "usda:potato", "nutrition_picked": True},
                 {**POTATO, "ingredient_key": "usda:sweet-potato-leaves",
                  "nutrition_picked": True}]
        rid = self.create(specs)
        before = stored_rows(rid)
        self.assertEqual([r["nutrition_picked"] for r in before], [1, 1])
        self.patch(f"/api/recipes/{rid}", {"ingredients": ["100 g potatoes"] * 3,
                                           "accept_incomplete_nutrition": True})
        rows = stored_rows(rid)
        self.assertEqual([r["nutrition_picked"] for r in rows], [1, 1, 0])
        self.assertEqual([{**r, "position": None} for r in rows[:2]],
                         [{**r, "position": None} for r in before])
        self.assertNotIn(rows[2]["ingredient_key"],
                         ("usda:potato", "usda:sweet-potato-leaves"))

    def test_only_a_picked_line_is_matched_again(self):
        # An owner-typed line with its own key, not picked: a bare string of
        # the same name and amount is a new line, not the owner's values.
        rid = self.create([{**POTATO, "ingredient_key": "usda:potato", **OWNER}])
        self.assertEqual((lines_of(rid)[0]["nutrition_source"],
                          lines_of(rid)[0]["nutrition_picked"]), ("user", 0))
        self.patch(f"/api/recipes/{rid}", {"ingredients": ["100 g potatoes"],
                                           "accept_incomplete_nutrition": True})
        row = lines_of(rid)[0]
        self.assertNotEqual(row["nutrition_source"], "user")
        self.assertNotEqual(row["ingredient_key"], "usda:potato")

    def test_an_ai_filled_line_is_not_matched_again(self):
        # The second match is for owner picks only: an AI-filled line whose
        # stored key is not the resolver's is new when re-sent as a string
        # (the next pass fills it again).
        rid = F.make_recipe(pending=None)
        W.ProvenanceTests.ai_line(self, rid, 0, 100.0)
        db._conn().execute("UPDATE recipe_ingredients SET ingredient_key = "
                           "'name:zorblax-paste' WHERE recipe_id = ?", (rid,))
        before = lines_of(rid)[0]
        self.assertTrue(ai_fill.already_done(before))
        text = f"{before['quantity']:g} {before['unit']} {before['display_name']}"
        self.patch(f"/api/recipes/{rid}", {"ingredients": [text],
                                           "accept_incomplete_nutrition": True})
        row = lines_of(rid)[0]
        self.assertEqual((row["display_name"], row["quantity"], row["unit"]),
                         (before["display_name"], before["quantity"], before["unit"]))
        self.assertNotEqual(row["ingredient_key"], "name:zorblax-paste")
        self.assertFalse(ai_fill.already_done(row))
        self.assertNotEqual(row["nutrition_source"], "ai")

    def test_a_picked_line_is_matched_again_once(self):
        rid = self.picked_recipe()
        self.patch(f"/api/recipes/{rid}", {"ingredients": [
            "100 g potatoes", "100 g potatoes", "50 g onions"],
            "accept_incomplete_nutrition": True})
        rows = lines_of(rid)
        self.assertEqual([r["nutrition_picked"] for r in rows], [1, 0, 0])
        self.assertEqual(rows[0]["ingredient_key"], "usda:potato")
        self.assertNotEqual(rows[1]["ingredient_key"], "usda:potato")

    def test_a_line_does_not_steal_a_pick_a_later_line_matches_by_identity(self):
        rid = self.picked_recipe()
        self.patch(f"/api/recipes/{rid}", {"ingredients": [
            "100 g potatoes", {**POTATO, "ingredient_key": "usda:potato"}],
            "accept_incomplete_nutrition": True})
        first, second = lines_of(rid)
        self.assertEqual((first["nutrition_picked"], second["nutrition_picked"]), (0, 1))
        self.assertEqual(second["ingredient_key"], "usda:potato")
        self.assertNotEqual(first["ingredient_key"], "usda:potato")

    def test_the_preview_shows_what_the_patch_stores(self):
        rid = self.picked_recipe()
        before = stored_rows(rid)
        strings = ["100 g potatoes", "50 g onions"]
        items = self.preview(strings, recipe_id=rid)["items"]
        self.assertEqual((items[0]["nutrition_picked"], items[0]["ingredient_key"],
                          items[0]["kcal"]), (1, "usda:potato", 77.0))
        self.patch(f"/api/recipes/{rid}", {"ingredients": items})
        self.assertEqual(stored_rows(rid), before)
        # Again through the preview's items: stable.
        items = self.preview(strings, recipe_id=rid)["items"]
        self.patch(f"/api/recipes/{rid}", {"ingredients": items})
        self.assertEqual(stored_rows(rid), before)
        self.patch(f"/api/recipes/{rid}", {"ingredients": strings})
        self.assertEqual(stored_rows(rid), before)


class FixRoundRouteTests(UICase):

    def test_recalculate_marks_before_it_kicks(self):
        self.available()
        rid = self.filled_recipe()
        ai_worker.reset()
        self.set_row(rid, nutrition_ai_pending_at=None)
        seen = []
        real_kick = ai_worker.kick

        def kick(r=None):
            seen.append((r, recipe(r)["nutrition_ai_pending_at"], r in ai_worker._force))
            real_kick(r)
        with mock.patch.object(ai_worker, "kick", kick):
            self.post(recalc_path(rid), {}, 202)
        self.assertEqual(seen, [(rid, W.T0.isoformat(), True)])

    def test_recalculate_when_the_database_is_locked(self):
        rid = self.filled_recipe()
        ai_worker.reset()
        broken = mock.patch.object(ai_worker, "mark_pending",
                                   side_effect=W.sqlite3.OperationalError("database is locked"))
        with broken, self.assertLogs("king-of-meal-prep", "WARNING") as logs:
            reply = self.post(recalc_path(rid), {}, 503)
        self.assertEqual(reply, {"error": app_module.RECALCULATE_UNAVAILABLE})
        self.assertIn("Try again", reply["error"])
        self.assertEqual(list(ai_worker._front), [])
        self.assertIn("OperationalError", "\n".join(logs.output))
        self.assertNotIn("locked", "\n".join(logs.output))

    def test_recalculate_answers_503_for_any_database_error(self):
        rid = self.filled_recipe()
        for error in (W.sqlite3.DatabaseError("file is not a database"),
                      W.sqlite3.IntegrityError("constraint")):
            with self.subTest(error=type(error).__name__):
                ai_worker.reset()
                broken = mock.patch.object(ai_worker, "mark_pending", side_effect=error)
                with broken, self.assertLogs("king-of-meal-prep", "WARNING") as logs:
                    reply = self.post(recalc_path(rid), {}, 503)
                self.assertEqual(reply, {"error": app_module.RECALCULATE_UNAVAILABLE})
                self.assertEqual(list(ai_worker._front), [])
                self.assertIn(type(error).__name__, "\n".join(logs.output))

    def test_recalculate_does_not_hide_other_errors(self):
        # Only a database error is "try again": anything else is a bug and
        # must not be answered as a 503.
        rid = self.filled_recipe()
        with mock.patch.object(ai_worker, "mark_pending",
                               side_effect=RuntimeError("zorblax")):
            try:
                response = self.client.post(recalc_path(rid), json={},
                                            headers=self.headers)
            except RuntimeError:
                return  # propagated by the test client: not hidden
        self.assertEqual(response.status_code, 500)

    def test_the_ai_basis_check_ignores_case_and_spaces(self):
        for basis in ("AI_estimate", "Ai_z", " ai_mapped_checked", "aI_"):
            with self.subTest(basis=basis):
                rid = self.create([{**POTATO, **OWNER, "nutrition_source": "usda",
                                    "nutrition_basis": basis}])
                self.assertEqual(lines_of(rid)[0]["nutrition_basis"], "imported_profile")
        rid = self.create([{**POTATO, **OWNER, "nutrition_source": "usda",
                            "nutrition_basis": "air_dried"}])  # not ai_: kept
        self.assertEqual(lines_of(rid)[0]["nutrition_basis"], "air_dried")

    def test_an_offline_ai_is_not_ready(self):
        rid = self.filled_recipe()
        offline = W.R.Availability("offline", "cap_reached")
        with mock.patch.object(ai, "available", return_value=offline):
            got = self.get(rid)
            reply = self.post(recalc_path(rid), {}, 202)
        self.assertEqual((got["nutrition_ai"]["completes_in_background"],
                          got["nutrition_ai"]["can_recalculate"]), (False, False))
        self.assertIs(reply["ai_ready"], False)

    def test_an_off_dataset_row_has_its_name(self):
        rid = self.filled_recipe()
        db._conn().execute("UPDATE recipe_ingredients SET nutrition_key = 'off:bar' "
                           "WHERE recipe_id = ? AND position = 0", (rid,))
        self.assertEqual(self.get(rid)["ingredients"][0]["nutrition_match_name"],
                         "Example bar")

    def test_a_non_database_error_is_not_hidden(self):
        rid = self.filled_recipe()
        with mock.patch.object(app_module.nutrition_resolve, "by_key",
                               side_effect=RuntimeError("zorblax")):
            try:
                response = self.client.get(f"/api/recipes/{rid}")
            except RuntimeError:
                return  # propagated by the test client: not hidden
        self.assertEqual(response.status_code, 500)

    def test_the_preview_carries_a_one_line_recipe(self):
        rid = F.make_recipe(pending=None)
        W.ProvenanceTests.ai_line(self, rid, 0, 100.0)
        row = {"display_name": "zorblax paste", "quantity": 200.0, "unit": "g",
               "ingredient_key": "zorblax_paste"}
        got = self.preview([row], recipe_id=rid)
        self.assertEqual((got["items"][0]["nutrition_source"], got["items"][0]["kcal"]),
                         ("ai", 100.0))
        self.assertTrue(got["summary"]["complete"])


# ------------------------------------------------------- 6-8. the static files


NEW_SECTION = re.compile(
    r"// ---- Nutrition provenance and the AI pass \(4\.2\.0\) ----\n(.*?)"
    r"// ---- end of nutrition provenance ----", re.S)


class StaticSourceTests(unittest.TestCase):
    # The exact pins below fail on any edit of the pinned functions, by
    # design (the container runs no JS): show the whole diff, review the
    # change in a browser (the ops repo's kmp-ui-check.sh) and update the
    # expected text with it.
    maxDiff = None

    def section(self) -> str:
        match = NEW_SECTION.search(source("static/js/recipe_detail.js"))
        self.assertIsNotNone(match, "the new section of recipe_detail.js is missing")
        return match.group(1)

    def test_badges_fixed_copy(self):
        body = self.section()
        for copy in ('usda: "USDA"', 'off: "Open Food Facts"', 'ai: "AI estimate"',
                     '`≈ ${Math.round(item.nutrition_grams)} g (estimate)`',
                     '"Manual"',
                     '"Nutrition is being completed by AI."',
                     '"Nutrition could not be completed by AI yet; it will be tried again."',
                     '"Not filled yet. Recalculate to complete it with AI."',
                     '"Recalculate nutrition with AI"'):
            self.assertIn(copy, body)

    def test_badges_via_textcontent_only(self):
        body = self.section()
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write",
                     "escapeHTML"):
            self.assertNotIn(sink, body)
        self.assertIn("node.textContent = v", body)  # el(): text is textContent
        whole = source("static/js/recipe_detail.js")
        # The ingredient lines' trust slot is filled by the section, and the
        # old HTML badge is no longer drawn for a line.
        self.assertIn('<span class="ing-trust" data-ing-trust="${index}"></span>', whole)
        self.assertNotIn("nutritionBadge(i, true)", whole)
        self.assertIn("mountIngredientTrust(r);", whole)
        self.assertIn("mountNutritionAi(r);", whole)

    # These pin the reviewed source text of the functions that decide what
    # the page shows; they do not run the JS (the test image has no JS
    # engine). Changing one of these functions fails its test until the
    # expected text here is reviewed and updated with it.

    def function(self, rel: str, name: str) -> str:
        text = source(rel)
        match = re.search(rf"\n  (?:async )?function {name}\(.*?\n  \}}\n", text, re.S)
        self.assertIsNotNone(match, f"{name} not found in {rel}")
        return match.group(0).strip("\n")

    def code(self) -> str:
        """The 4.2.0 section without its comments."""
        return re.sub(r"//[^\n]*", "", self.section())

    def test_manual_only_for_owner_typed_lines(self):
        body = self.section()
        self.assertIn('const SOURCE_BADGES = { usda: "USDA", off: "Open Food Facts", '
                      'ai: "AI estimate" };\n', body)
        self.assertEqual(body.count("SOURCE_BADGES"), 2)  # defined, read once
        self.assertEqual(self.function("static/js/recipe_detail.js", "ownerTyped"), (
            '  function ownerTyped(item) {\n'
            '    const source = item.nutrition_source;\n'
            '    return source === "user" ||\n'
            '      (source === "manual" && NUTRITION_VALUES.some((k) => item[k] != null));\n'
            '  }'))
        self.assertEqual(self.function("static/js/recipe_detail.js", "sourceLabel"), (
            '  function sourceLabel(item) {\n'
            '    return SOURCE_BADGES[item.nutrition_source] || '
            '(ownerTyped(item) ? "Manual" : null);\n'
            '  }'))
        self.assertIn('const NUTRITION_VALUES = ["kcal", "protein_g", "carbs_g", "fat_g", '
                      '"fiber_g"];\n', body)
        self.assertEqual(self.code().count('"Manual"'), 1)
        self.assertIn("if (item.grams_estimated && item.nutrition_grams != null) {", body)

    def test_the_note_hint_and_button_conditions(self):
        self.assertEqual(self.function("static/js/recipe_detail.js", "mountNutritionAi"), (
            '  function mountNutritionAi(r) {\n'
            '    const box = document.getElementById("nutritionAi");\n'
            '    const ai = r.nutrition_ai || {};\n'
            '    const children = [];\n'
            '    if (ai.pending && ai.completes_in_background && ai.retrying) {\n'
            '      children.push(el("p", { className: "nutrition-ai-note", '
            'text: AI_RETRYING_NOTE }));\n'
            '    } else if (ai.pending && ai.completes_in_background) {\n'
            '      children.push(el("p", { className: "nutrition-ai-note", '
            'text: AI_PENDING_NOTE }));\n'
            '    } else if (ai.pending && ai.can_recalculate) {\n'
            '      children.push(el("p", { className: "nutrition-ai-note", '
            'text: AI_NOT_FILLED_HINT }));\n'
            '    }\n'
            '    if (ai.can_recalculate) {\n'
            '      const button = el("button", { className: "btn", type: "button", '
            'id: "recalcNutritionBtn" },\n'
            '        [el("i", { "data-lucide": "refresh-cw" })]);\n'
            '      button.append(RECALCULATE_LABEL);\n'
            '      const status = el("span", { className: "result", '
            'id: "recalcNutritionStatus",\n'
            '        role: "status" });\n'
            '      button.addEventListener("click", () => recalculate(button, status));\n'
            '      children.push(el("div", { className: "nutrition-ai-actions" }, '
            '[button, status]));\n'
            '    }\n'
            '    box.replaceChildren(...children);\n'
            '    box.hidden = !children.length;\n'
            '  }'))
        code = self.code()
        for const in ("AI_RETRYING_NOTE", "AI_PENDING_NOTE", "AI_NOT_FILLED_HINT",
                      "RECALCULATE_LABEL"):
            self.assertEqual(code.count(const), 2, const)  # defined, used once
        self.assertEqual(code.count("mountNutritionAi"), 1)
        self.assertEqual(source("static/js/recipe_detail.js").count("mountNutritionAi(r);"), 1)
        self.assertIn('id="nutritionAi" hidden', source("static/js/recipe_detail.js"))

    def test_the_retrying_copy(self):
        self.assertIn('  const AI_RETRYING_NOTE =\n    "Nutrition could not be completed by AI '
                      'yet; it will be tried again.";\n', self.section())

    def test_the_recalculate_button_is_never_disabled(self):
        self.assertEqual(self.function("static/js/recipe_detail.js", "recalculate"), (
            '  async function recalculate(button, status) {\n'
            '    if (recalculating) return;\n'
            '    recalculating = true;\n'
            '    button.setAttribute("aria-disabled", "true");\n'
            '    try {\n'
            '      const reply = await king.fetchJSON(`/api/recipes/${rid}/nutrition/'
            'recalculate`, {\n'
            '        method: "POST", body: "{}",\n'
            '      });\n'
            '      if (reply.ai_ready) {\n'
            '        status.className = "result ok";\n'
            '        status.textContent =\n'
            '          "Recalculation started. Reload the page in a moment to see the new '
            'values.";\n'
            '      } else {\n'
            '        status.className = "result";\n'
            '        status.textContent = "AI is not available right now. The recipe stays '
            'pending.";\n'
            '      }\n'
            '    } catch (e) {\n'
            '      status.className = "result err";\n'
            '      status.textContent = e.message;\n'
            '    } finally {\n'
            '      recalculating = false;\n'
            '      button.removeAttribute("aria-disabled");\n'
            '    }\n'
            '  }'))
        code = self.code()
        self.assertNotRegex(code, r"\.disabled\b")
        self.assertNotRegex(code, r"""["'`]disabled["'`]""")
        # Every "dis" in the code is aria-disabled (no "dis" + "abled").
        self.assertEqual(code.count("dis"), code.count("aria-disabled"))
        self.assertEqual(code.count("recalculating"), 4)
        self.assertNotIn("button.textContent", code)
        self.assertNotIn("button.innerText", code)
        self.assertEqual(code.count("button.append("), 1)
        self.assertEqual(code.count("status.textContent ="), 3)

    def test_no_markup_or_indirect_sinks_in_the_section(self):
        code = self.code()
        for token in ("toggleAttribute", "insertAdjacent", "outerHTML", "innerHTML",
                      "innerText", "document.write", "createContextualFragment",
                      "DOMParser", "HTML", "inner", "eval(", "Function(", "Reflect"):
            self.assertNotIn(token, code)
        # No property access by a string literal (node["inner" + "HTML"]).
        self.assertNotRegex(code, r"""[\w\)\]]\s*\[\s*["'`]""")
        # el() sets attributes only from its call sites' literal keys:
        # nothing passes a "disabled" or event-handler key.
        self.assertNotRegex(code, r"""\bon\w+\s*:""")

    def test_recipes_js_sends_the_pick_and_the_recipe(self):
        js = source("static/js/recipes.js")
        # The pick handler marks the row (not only the redraw from drafts).
        self.assertIn('row.dataset.ingredientKey = option.dataset.matchKey;\n'
                      '          row.dataset.nutritionPicked = "true";\n'
                      '          await reviewIngredients(collectIngredientRows());\n', js)
        rows = self.function("static/js/recipes.js", "collectIngredientRows")
        self.assertIn('        if (row.dataset.nutritionPicked === "true") '
                      'item.nutrition_picked = true;\n        return item;\n', rows)
        self.assertEqual(js.count("nutrition_picked = true"), 1)
        self.assertEqual(js.count("nutrition_picked: true"), 0)
        bind = self.function("static/js/recipes.js", "bindIngredientReview")
        self.assertIn('      const index = Number(row.dataset.ingredientRow);\n'
                      '      if (ingredientDrafts[index]?.nutrition_picked === true) '
                      'row.dataset.nutritionPicked = "true";\n', bind)
        # nutrition_picked is read and written in those two lines only, and
        # the row flag is set in those two places only.
        self.assertEqual(js.count("nutrition_picked"), 2)
        self.assertEqual(js.count('nutritionPicked = "true"'), 2)
        self.assertEqual(js.count("nutritionPicked"), 3)
        review = self.function("static/js/recipes.js", "reviewIngredients")
        self.assertIn('      const body = { ingredients };\n'
                      '      if (editingRid) body.recipe_id = editingRid;\n'
                      '      const result = await king.fetchJSON('
                      '"/api/nutrition/ingredients/preview", {\n'
                      '        method: "POST",\n'
                      '        body: JSON.stringify(body),\n'
                      '      });\n', review)
        self.assertEqual(review.count("body"), 4)
        self.assertEqual(js.count("recipe_id"), 1)
        self.assertEqual(js.count("/api/nutrition/ingredients/preview"), 1)
        self.assertIn('ai: "AI estimate"', js)

    def test_settings_task_labels(self):
        js = source("static/js/settings.js")
        self.assertIn('ingredient_normalize: "Ingredient matching"', js)
        self.assertIn('nutrition_estimate: "Nutrition estimates"', js)
        self.assertIn('nutrition_pick: "Food table matching"', js)

    def test_the_service_worker_cache_is_bumped(self):
        self.assertRegex(source("static/sw.js"), r'^const VERSION = "5\.0\.0";\nconst CACHE = "king-static-" \+ VERSION;')


if __name__ == "__main__":
    unittest.main()
