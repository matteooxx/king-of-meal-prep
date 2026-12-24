"""The AI nutrition fill pass (4.2.0, "Approach A"; 4.3.0, the nutrition pick).

    fill_recipe(rid, *, allow_hosted, force=False) -> str
        "done" | "nothing_to_do" | "pending" | "stale"
    eligible(row) -> bool        the pass may fill this line
    already_done(row) -> bool    an earlier pass filled it, unchanged since
    record_failed_attempt(rid, code, marker)   a pass that did not write
    keep_provenance(stored, payload, resolved) -> list[dict]
                                 a save keeps what the owner did not change
                                 (at the end of this module)

For each line it may fill, the AI names the base food in English and its
grams (task `ingredient_normalize`). Then, per distinct food (compared
case-insensitively; the first spelling is used), the numbers per 100 g come
from (nutrition/resolve.py, "dataset matching"; order of 4.3.0, as the
measured prototype (evaluation round 6) runs it):
  1. a USDA row with the exact name (resolve.food_en_exact) and usable
     numbers (resolve.usable_numbers): taken as it is, basis
     'ai_mapped_exact_name', confidence as resolve._nutrition_metadata gives
     for exact_name. Nothing more is asked for it. With unusable numbers it
     goes on like a food without an exact name;
  2. every other food gets its option list (resolve.food_en_options, the
     first OPTIONS_MAX rows); the foods with a list go to the AI (task
     `nutrition_pick`), which answers one entry number per food. An entry
     of 1 or more is taken: that row, basis 'ai_mapped_by_name', confidence
     'medium'. The estimate is not a check on a pick;
  3. the foods left (entry 0, unanswered, or no list) get an AI estimate
     per 100 g (task `nutrition_estimate`). Then an OFF row with the exact
     name (resolve.food_en_off_exact), only when it is close enough to the
     estimate (resolve.closest_food): basis 'ai_mapped_exact_name',
     confidence as _nutrition_metadata gives for an OFF exact_name;
  4. else the estimate itself, labelled: source 'ai', basis 'ai_estimate',
     confidence 'low', nutrition_key NULL.
A dataset number scaled by estimated grams is stored with confidence 'low'.
The dataset is read outside any transaction: it is checked
(resolve.dataset_ready) before any AI call, the exact USDA lookups and the
option lists of steps 1-2 run after the normalize calls and before the pick
calls, and the OFF lookups of step 3 after the estimate calls. The AI is
reached through `ai.run` only, never inside a db transaction.

Lines (Global Constraints of the 4.2.0 plan):
- eligible: not owner-picked (`nutrition_picked`), not owner-typed
  (`nutrition_source` 'user', or 'manual' with any of the five values). A
  'manual' line with no values is what a save stores for an ingredient it
  could not match ('manual' / 'no_dataset_match'): it is eligible;
- a normal pass sends the eligible lines not already done; `force`
  (Recalculate) sends every eligible line;
- each line is sent as "qty unit name" from the stored quantity, unit and
  display_name (parts that are NULL left out, "200" for 200.0), cut to
  ingredient_normalize.LINE_MAX; a line whose text is blank is not sent;
- grams: the owner's amount when it converts without a guess
  (resolve.known_grams: a mass, a volume with a known density, a count with
  a typical piece weight), else a household measure of a food with a known
  density (resolve.household_grams: a spoon, glass or cup as the unit, or
  as the name's first word when there is no unit, and the model's English
  name), else the model's. `grams_estimated` is 1 when the stored quantity
  is not an amount (NULL, 0, negative or not finite: then it is also left
  out of the line text), 0 when the owner's grams or the household rule's
  are used, otherwise what the model said;
- only these columns are written: the five values, nutrition_source,
  nutrition_confidence, nutrition_basis, nutrition_key, nutrition_grams,
  grams_estimated. quantity, unit, ingredient_key, display_name, position
  and optional are never written.

Calls: ingredient_normalize in chunks of at most its BATCH_MAX lines, in
position order; then nutrition_pick for the distinct foods without an exact
USDA name that have an option list, in chunks of at most its BATCH_MAX (no
call when there is none); then nutrition_estimate for the foods left, in
chunks of at most its BATCH_MAX. Every call gets the pass's allow_hosted.
A pick reply that answers fewer than half of its foods is invalid output
(the task's check). Any failed call fails the pass: no line is
written, the recipe stays pending, and the failure is recorded
(nutrition_ai_attempted_at, nutrition_ai_attempts + 1, nutrition_ai_error)
only when the pending marker still holds the value the pass started with
(a newer marker is a new request, whose counters mark_pending reset). The
error code is 'invalid_answer' when ai.run ended `invalid_output` (a
provider answered and the reply failed validation) and 'unavailable' for
every other reason (not_configured, local_ai_required, local_ai_offline,
all_failed, cap_reached, busy, too_long) and when nutrition.db cannot be
read (resolve.dataset_ready before any AI call; any sqlite3.Error from the
dataset during the pass): no AI estimate is written in place of dataset
numbers it could not read.

The staleness guard. Before the AI calls the pass snapshots
recipes.servings, recipes.nutrition_ai_pending_at and every column of
every line except NOT_COMPARED (display_name_it, which the save's
translation thread writes while the pass runs), in position order. In the
write transaction it reads them
again: it writes only when the lines and the servings are equal to the
snapshot (the marker is not part of this condition). Otherwise it writes no
line, records nothing and returns "stale", leaving the marker as it is,
except that a NULL marker is set to now, so a changed recipe cannot end up
not pending. After writing it recomputes the recipe totals over all its
lines (recipes.dao.compute_totals), sets nutrition_ai_done_at, attempts 0
and error NULL, and clears the marker only when it still holds the
snapshotted value. Whole rows, not ids: a save deletes and re-inserts the
lines and SQLite may hand the same ids out again; and two passes over one
recipe (a post-save kick and the worker) are safe: the second sees the
first one's values and returns "stale".

A missing recipe id is "nothing_to_do" (nothing written). A recipe with no
line to send gets its marker cleared, attempts 0 and error NULL, without an
AI call.
"""
from __future__ import annotations

import logging
import math
import sqlite3
from datetime import datetime, timezone
from typing import Any, Mapping

import ai
import db
from ai.tasks.ingredient_normalize import BATCH_MAX as LINES_PER_CALL
from ai.tasks.ingredient_normalize import LINE_MAX, SERVINGS_MAX
from ai.tasks.nutrition_estimate import BATCH_MAX as FOODS_PER_CALL
from ai.tasks.nutrition_pick import BATCH_MAX as PICKS_PER_CALL
from ai.tasks.nutrition_pick import ENTRY_MAX, OPTIONS_MAX
from nutrition import resolve
from pantry.units import canonical_key
from recipes import dao as recipes_dao

log = logging.getLogger("king-of-meal-prep.nutrition.ai_fill")

VALUES = ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g")
# The dataset's per-100 g column for each value (resolve.PROFILE_MACROS).
_DATASET_COLUMN = {out: col for col, out in resolve.PROFILE_MACROS}

DONE, NOTHING_TO_DO, PENDING, STALE = "done", "nothing_to_do", "pending", "stale"
ERROR_UNAVAILABLE = "unavailable"
ERROR_INVALID_ANSWER = "invalid_answer"


class _Failed(Exception):
    """The pass cannot write: `code` is the nutrition_ai_error to record."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ------------------------------------------------------------------ lines


def eligible(row: Mapping[str, Any]) -> bool:
    """Whether the pass may fill this line (module docstring)."""
    if row["nutrition_picked"]:
        return False
    source = row["nutrition_source"]
    if source == "user":
        return False
    if source == "manual" and any(row[k] is not None for k in VALUES):
        return False
    return True


def already_done(row: Mapping[str, Any]) -> bool:
    """Filled by an earlier pass and not changed since: nutrition_basis
    starts with "ai_" and nutrition_grams is set."""
    basis = row["nutrition_basis"]
    return (isinstance(basis, str) and basis.startswith("ai_")
            and row["nutrition_grams"] is not None)


def _amount(quantity: Any) -> float | None:
    """The stored quantity as an amount: a finite number above 0; None for
    NULL, 0, a negative or non-finite value (all treated as "no amount")."""
    if quantity is None or isinstance(quantity, bool):
        return None
    try:
        q = float(quantity)
    except (TypeError, ValueError):
        return None
    return q if math.isfinite(q) and q > 0 else None


def _quantity_text(quantity: Any) -> str | None:
    q = _amount(quantity)
    if q is None:
        return None
    return str(int(q)) if q.is_integer() else repr(q)


def line_text(row: Mapping[str, Any]) -> str:
    """The owner's line as "qty unit name", cut to LINE_MAX; "" when blank."""
    parts = [
        _quantity_text(row["quantity"]),
        row["unit"].strip() if isinstance(row["unit"], str) else None,
        row["display_name"].strip() if isinstance(row["display_name"], str) else None,
    ]
    text = " ".join(p for p in parts if p)
    return text[:LINE_MAX].strip()


def servings_text(servings: Any) -> str:
    """str(int(servings)); "1" when there is none, or it is below 1 or
    longer than the task takes."""
    try:
        n = int(servings)
    except (TypeError, ValueError, OverflowError):
        return "1"
    text = str(n)
    return text if n >= 1 and len(text) <= SERVINGS_MAX else "1"


# ------------------------------------------------------------- snapshot


# Columns of recipe_ingredients the pass neither reads nor writes and that
# another writer owns: left out of the staleness snapshot, so that writer
# cannot make a pass stale. The save's translation thread
# (app._translate_recipe_in_background) writes display_name_it right after
# the save that kicked the pass. Every other column, including any added
# later, is compared.
NOT_COMPARED = ("display_name_it",)


def _read(c, rid: int) -> tuple[Mapping[str, Any] | None, list[dict]]:
    recipe = c.execute(
        "SELECT servings, nutrition_ai_pending_at FROM recipes WHERE id = ?",
        (rid,),
    ).fetchone()
    lines = [{k: v for k, v in dict(r).items() if k not in NOT_COMPARED}
             for r in c.execute(
        "SELECT * FROM recipe_ingredients WHERE recipe_id = ? ORDER BY position, id",
        (rid,),
    )]
    return (dict(recipe) if recipe else None), lines


# ---------------------------------------------------------------- AI calls


def _run(task: str, allow_hosted: bool, **inputs: Any) -> Any:
    try:
        return ai.run(task, allow_hosted=allow_hosted, **inputs).data
    except ai.AIUnavailable as e:
        log.info("ai fill: %s ended %s", task, e.reason)
        raise _Failed(ERROR_INVALID_ANSWER if e.reason == "invalid_output"
                      else ERROR_UNAVAILABLE) from None


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _option_text(rows) -> str:
    """A food's option list as nutrition_pick takes it: each entry name with
    line breaks replaced by a space, cut to ENTRY_MAX characters, one per
    line."""
    return "\n".join((r["name"] or "").replace("\r", " ").replace("\n", " ")[:ENTRY_MAX]
                     for r in rows)


def _off_match(food: str, estimate) -> tuple[Any, str, str] | None:
    """Step 3 of the module docstring for a food left to the estimate: (OFF
    row, nutrition_basis, confidence) or None (the estimate itself is
    used). Raises sqlite3.Error."""
    off = resolve.food_en_off_exact(food)
    if off is not None and resolve.closest_food([off], estimate) is not None:
        meta = resolve._nutrition_metadata(off, "exact_name", amount_known=True)
        return off, "ai_mapped_exact_name", meta["nutrition_confidence"]
    return None


def _plan(lines: list[dict], servings: Any, allow_hosted: bool) -> dict[int, dict]:
    """The AI calls and the dataset reads: line id -> the columns to write.
    Raises _Failed (an AI call failed, or nutrition.db could not be read)."""
    sent = [(row, text) for row, text in ((r, line_text(r)) for r in lines) if text]
    if not resolve.dataset_ready():
        raise _Failed(ERROR_UNAVAILABLE)
    mapped: list[dict] = []
    servings_in = servings_text(servings)
    for chunk in _chunks(sent, LINES_PER_CALL):
        answer = _run("ingredient_normalize", allow_hosted,
                      servings=servings_in, lines=[text for _, text in chunk])
        mapped.extend(answer)

    # One food per distinct food_en (case-insensitive; the first spelling).
    foods: dict[str, str] = {}
    for item in mapped:
        foods.setdefault(item["food_en"].lower(), item["food_en"])
    try:
        # 1. A USDA row with the exact name is taken as it is; the other
        # foods get their option list.
        matches: dict[str, tuple[Any, str, str] | None] = {}
        todo: list[str] = []
        options: dict[str, list] = {}
        for key, food in foods.items():
            exact = resolve.food_en_exact(food)
            if exact is not None and resolve.usable_numbers(exact):
                meta = resolve._nutrition_metadata(exact, "exact_name", amount_known=True)
                matches[key] = (exact, "ai_mapped_exact_name", meta["nutrition_confidence"])
            else:
                todo.append(food)
                options[key] = resolve.food_en_options(food)[:OPTIONS_MAX]
        # 2. The foods with a list: the model picks an entry by name.
        with_options = [food for food in todo if options[food.lower()]]
        for chunk in _chunks(with_options, PICKS_PER_CALL):
            answer = _run("nutrition_pick", allow_hosted, foods=chunk,
                          options=[_option_text(options[food.lower()]) for food in chunk])
            for food, entry in zip(chunk, answer):
                rows = options[food.lower()]
                # None: unanswered (tested before the comparison).
                if entry is not None and 1 <= entry <= len(rows):
                    matches[food.lower()] = (rows[entry - 1], "ai_mapped_by_name", "medium")
        # 3. The foods left: an estimate per 100 g, then a close OFF exact row.
        to_estimate = [food for food in todo if food.lower() not in matches]
        estimates: dict[str, Mapping[str, float]] = {}
        for chunk in _chunks(to_estimate, FOODS_PER_CALL):
            answer = _run("nutrition_estimate", allow_hosted, foods=chunk)
            for food, values in zip(chunk, answer):
                estimates[food.lower()] = values
        for food in to_estimate:
            matches[food.lower()] = _off_match(food, estimates[food.lower()])
    except sqlite3.Error as e:
        log.warning("ai fill: nutrition.db unreadable (%s)", type(e).__name__)
        raise _Failed(ERROR_UNAVAILABLE) from None

    writes: dict[int, dict] = {}
    for (row, _), item in zip(sent, mapped):
        owner_grams = resolve.known_grams(row["quantity"], row["unit"],
                                          row["display_name"])
        if _amount(row["quantity"]) is None:
            grams, estimated = item["grams"], 1
        elif owner_grams is not None:
            grams, estimated = owner_grams, 0
        elif (household := resolve.household_grams(
                row["quantity"], row["unit"], row["display_name"],
                item["food_en"])) is not None:
            # item["food_en"] is a string here: the .lower() above read it.
            grams, estimated = household, 0
        else:
            grams, estimated = item["grams"], 1 if item["grams_estimated"] else 0
        factor = grams / 100.0
        key = item["food_en"].lower()
        match = matches[key]
        out: dict[str, Any] = {"nutrition_grams": grams, "grams_estimated": estimated}
        if match is not None:
            dataset_row, basis, confidence = match
            # The four numbers are usable here (exact: checked above; a
            # pick: food_en_options offers only such rows; OFF: _close); a
            # fiber that is not a number is no fiber.
            per_100 = {k: resolve._finite(dataset_row[_DATASET_COLUMN[k]])
                       for k in VALUES}
            out.update(
                nutrition_key=dataset_row["key"],
                nutrition_source=dataset_row["source"],
                nutrition_basis=basis,
                nutrition_confidence="low" if estimated else confidence,
            )
        else:  # 4. the estimate itself, labelled
            per_100 = estimates[key]
            out.update(nutrition_key=None, nutrition_source="ai",
                       nutrition_basis="ai_estimate", nutrition_confidence="low")
        for k in VALUES:  # as scale_profile scales
            value = per_100[k]
            out[k] = round(float(value) * factor, 1) if value is not None else None
        writes[row["id"]] = out
    return writes


# ------------------------------------------------------------------ pass


def record_failed_attempt(rid: int, code: str, marker: Any, *,
                          now: str | None = None) -> None:
    """A pass over recipe `rid` ended without writing: attempted_at = now,
    attempts + 1, error = `code`, in its own short transaction, only when
    the pending marker still holds `marker` (the value the pass started
    with: a newer marker is a new request, whose counters mark_pending
    reset). Used by fill_recipe and by the worker (nutrition/ai_worker.py)
    for a pass that raised."""
    with db.tx() as c:
        c.execute(
            "UPDATE recipes SET nutrition_ai_attempted_at = ?, "
            "nutrition_ai_attempts = nutrition_ai_attempts + 1, "
            "nutrition_ai_error = ? "
            "WHERE id = ? AND nutrition_ai_pending_at IS ?",
            (now or _now(), code, rid, marker),
        )


_WRITTEN = ("kcal", "protein_g", "carbs_g", "fat_g", "fiber_g", "nutrition_source",
            "nutrition_confidence", "nutrition_basis", "nutrition_key",
            "nutrition_grams", "grams_estimated")


def fill_recipe(rid: int, *, allow_hosted: bool, force: bool = False) -> str:
    """One pass over recipe `rid` (module docstring). Never raises for AI
    errors; returns "done", "nothing_to_do", "pending" or "stale"."""
    with db.tx() as c:
        recipe, lines = _read(c, rid)
        if recipe is None:
            return NOTHING_TO_DO
        to_send = [r for r in lines if eligible(r) and (force or not already_done(r))]
        if not any(line_text(r) for r in to_send):
            c.execute(
                "UPDATE recipes SET nutrition_ai_pending_at = NULL, "
                "nutrition_ai_attempts = 0, nutrition_ai_error = NULL WHERE id = ?",
                (rid,),
            )
            return NOTHING_TO_DO
    marker = recipe["nutrition_ai_pending_at"]

    try:
        writes = _plan(to_send, recipe["servings"], allow_hosted)
    except _Failed as failed:
        record_failed_attempt(rid, failed.code, marker)
        return PENDING

    with db.tx() as c:
        now_recipe, now_lines = _read(c, rid)
        if (now_recipe is None or now_lines != lines
                or now_recipe["servings"] != recipe["servings"]):
            if now_recipe is not None and now_recipe["nutrition_ai_pending_at"] is None:
                c.execute(
                    "UPDATE recipes SET nutrition_ai_pending_at = ? WHERE id = ?",
                    (_now(), rid),
                )
            return STALE
        for line_id, values in writes.items():
            c.execute(
                f"UPDATE recipe_ingredients SET "
                f"{', '.join(k + ' = ?' for k in _WRITTEN)} "
                f"WHERE id = ? AND recipe_id = ?",
                (*(values[k] for k in _WRITTEN), line_id, rid),
            )
        all_lines = [dict(r) for r in c.execute(
            "SELECT * FROM recipe_ingredients WHERE recipe_id = ? ORDER BY position, id",
            (rid,),
        )]
        recipes_dao.compute_totals(rid, all_lines, recipe["servings"])
        c.execute(
            "UPDATE recipes SET nutrition_ai_done_at = ?, nutrition_ai_attempts = 0, "
            "nutrition_ai_error = NULL WHERE id = ?",
            (_now(), rid),
        )
        c.execute(
            "UPDATE recipes SET nutrition_ai_pending_at = NULL "
            "WHERE id = ? AND nutrition_ai_pending_at IS ?",
            (rid, marker),
        )
    return DONE


# ------------------------------------------------------ the save's carry-over

# What a kept line takes from its stored line; what any other line gets.
KEPT = (*VALUES, "nutrition_source", "nutrition_confidence", "nutrition_basis",
        "nutrition_key", "nutrition_grams", "grams_estimated", "nutrition_picked")
NEW_LINE = {"nutrition_key": None, "nutrition_grams": None, "grams_estimated": 0,
            "nutrition_picked": 0}


def _identity(row: Mapping[str, Any]) -> tuple:
    """display_name, quantity, unit and ingredient_key as recipes/dao.py
    stores them (canonical_key applied)."""
    return (row.get("display_name"), row.get("quantity"), row.get("unit"),
            canonical_key(row.get("display_name") or "", row.get("ingredient_key")))


def _as_resolver_gives(raw: Any, line: Mapping[str, Any]) -> bool:
    """Way (a): the line's five values, nutrition_source and nutrition_basis
    are what the server's own resolver gives now for its name, amount,
    unit and the ingredient_key the payload proposed (what the edit form
    sends: it resolves its rows again through the preview)."""
    proposed = None
    if isinstance(raw, Mapping) and isinstance(raw.get("ingredient_key"), str):
        proposed = raw["ingredient_key"].strip() or None
    fresh = resolve.resolve_fields(display_name=line.get("display_name"),
                                   quantity=line.get("quantity"), unit=line.get("unit"),
                                   ingredient_key=proposed)
    return all(line.get(k) == fresh.get(k)
               for k in (*VALUES, "nutrition_source", "nutrition_basis"))


def _as_stored(raw: Any, line: Mapping[str, Any], stored: Mapping[str, Any]) -> bool:
    """Way (b): the payload's own five values (a value it did not send is
    None) and its nutrition_source, as it sent it (an AI line arrives as
    'ai', before the save relabels it 'user'), are the stored line's (an API
    client sending back what GET returned)."""
    if not isinstance(raw, Mapping):
        return False
    sent = {k: (None if raw.get(k) in (None, "") else line.get(k)) for k in VALUES}
    return (raw.get("nutrition_source") == stored["nutrition_source"]
            and all(sent[k] == stored[k] for k in VALUES))


def keep_provenance(stored: list[Mapping[str, Any]], payload: list[Any],
                    resolved: list[dict]) -> list[dict]:
    """The save's carry-over (4.2.0 plan, Task 4, corrected 2026-12-23).

    `stored`: the recipe's lines as they are, in position order; `payload`:
    the lines as the request sent them; `resolved`: the same lines after
    the save's own resolution (app._resolve_ingredient_for_save), one per
    payload line. Returns the lines to store, in order (new dicts):

    - a resolved line IS A STORED LINE when a stored line not yet matched
      has the same display_name, quantity, unit and ingredient_key (the
      first such one in position order: each stored line matches at most
      one payload line);
    - it SAYS NOTHING NEW when (a) its five values, nutrition_source and
      nutrition_basis are what the resolver gives now (what the edit form
      sends), or (b) the payload's own five values and nutrition_source are
      the stored line's (what GET returned);
    - such a line whose stored line was filled by an AI pass
      (already_done) or is one the pass may not fill (not eligible: picked
      by the owner, 'user', or 'manual' with any value: the owner's own
      values) keeps the stored five values and nutrition_source,
      nutrition_confidence, nutrition_basis, nutrition_key, nutrition_grams,
      grams_estimated and nutrition_picked; its nutrition_status is
      dropped, so the caller's summary counts it from its values. So the
      edit form, which sends no values and has the preview resolve its rows
      again, keeps owner-typed values on a line the owner did not change;
      an API client that sends other explicit values replaces them
      (neither way holds);
    - a resolved line with nutrition_picked set (the owner picked its
      dataset entry now: the save's resolution sets it only for a payload
      `nutrition_picked: true`, 4.2.0 Task 5) never takes the carry-over:
      it is the resolved line with NEW_LINE and its nutrition_picked kept
      (true: the edit form sends the preview's items back to the PATCH,
      which must see the same new pick; the dao stores 1); it still uses
      up the stored line it matches;
    - a line that matched no stored line by identity, whose payload line
      proposed no ingredient_key (a string, or an object without a
      non-blank one) and that is no new pick, is matched again (4.2.0
      Task 5 fix round: the raw-text view of the edit form sends "100 g
      potatoes", the resolver gives its own key, and the stored line
      carries the dataset key the owner picked): the first stored line
      not yet matched that is PICKED and has the same display_name,
      quantity and unit. When it says nothing new (way (a) or (b)) the
      line keeps the stored KEPT columns and the stored ingredient_key
      (the pick), and uses that stored line up; otherwise it is new and
      the stored line stays free. Every identity match is made first, so
      a line cannot take a picked line that a later line matches by its
      full identity;
    - every other line is the resolved line with NEW_LINE: the next pass
      treats it as new. 'ai' is never taken from a payload: only a kept
      line can be 'ai' (the save's resolution labels any other 'ai' line
      with values 'user').

    The resolver is read (way (a)) only for lines that could be kept.
    """
    free = [dict(row) for row in stored]
    used = [False] * len(free)
    pairs = list(zip(payload, resolved, strict=True))
    picked_now = [line.get("nutrition_picked") is True for _, line in pairs]
    out: list[dict] = [{**line, **NEW_LINE, "nutrition_picked": True if now else 0}
                       for (_, line), now in zip(pairs, picked_now)]
    identity_matched = [False] * len(pairs)
    # 1. Identity matches, every line first.
    for n, (raw, line) in enumerate(pairs):
        wanted = _identity(line)
        match = next((i for i, row in enumerate(free)
                      if not used[i] and _identity(row) == wanted), None)
        if match is None:
            continue
        used[match] = identity_matched[n] = True
        row = free[match]
        if (not picked_now[n] and (already_done(row) or not eligible(row))
                and (_as_stored(raw, line, row) or _as_resolver_gives(raw, line))):
            out[n] = {**line, **{k: row[k] for k in KEPT}}
            out[n].pop("nutrition_status", None)
    # 2. A line with no key of its own: a stored picked line of its name,
    # amount and unit.
    for n, (raw, line) in enumerate(pairs):
        if identity_matched[n] or picked_now[n] or _proposes_key(raw):
            continue
        wanted = _identity(line)[:3]
        for i, row in enumerate(free):
            if (not used[i] and row["nutrition_picked"] and _identity(row)[:3] == wanted
                    and (_as_stored(raw, line, row) or _as_resolver_gives(raw, line))):
                used[i] = True
                out[n] = {**line, **{k: row[k] for k in KEPT},
                          "ingredient_key": row["ingredient_key"]}
                out[n].pop("nutrition_status", None)
                break
    return out


def _proposes_key(raw: Any) -> bool:
    """The payload line proposed an ingredient_key: an object with a
    non-blank one (a string line never does)."""
    return (isinstance(raw, Mapping) and isinstance(raw.get("ingredient_key"), str)
            and bool(raw["ingredient_key"].strip()))
