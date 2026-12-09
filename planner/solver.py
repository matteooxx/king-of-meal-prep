"""Greedy weekly meal planner.

Reads from settings_kv (rotation_window_days, cook_time_budget_min,
slot_kcal_split, favorites_bypass_mode, default_servings)
and the user_profile + preferences tables. Walks the requested week
slot-by-slot, scoring candidate recipes and picking the best fit.

Pure Python, deterministic, no LLM. Time-bounded — should complete a
7-day plan in <500ms with a few hundred recipes.

Public (used by app.py):
    create_proposal(start_iso) -> dict   (plan_week result, stored as a proposal)
    commit_proposal(proposal_id, expected_version) -> dict
                                         (writes the week; PlanConflictError
                                         or ProposalError on refusal)
    plan_version(start_iso) -> int
    list_week(start_iso) -> dict         (the saved week)
    week_totals(start_iso) -> dict       (day and week totals with targets)
    swap_alternatives(day_iso, slot) -> dict   (SwapError on refusal)
    term_matches() -> dict               (recipes each allergy/dislike excludes)
    preference_terms(prefs), exception_recipe_id(key)   (settings validation)
    plan_week(start_iso) -> dict         (proposed plan + diagnostics; called
                                         by create_proposal, writes nothing)
"""
from __future__ import annotations

import json
import logging
import math
import re
import secrets
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Collection, Optional

import clock
import db
import prepared
import settings as app_settings
from errors import UserMessage
from planner import stock as stock_mod
from planner import targets as targets_mod

log = logging.getLogger("king-of-meal-prep.planner")


class PlanConflictError(UserMessage, RuntimeError):
    """The week changed under a proposal; the caller should generate a new one."""


class ProposalError(UserMessage, ValueError):
    """The proposal being committed is expired or does not match."""

SLOTS = ("breakfast", "lunch", "dinner", "snack")
DAY_OF_WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


# --- allergy and dislike matching -------------------------------------------
#
# One matcher, used by the planner (_eligible) and by the Settings view of
# what each term excludes (term_matches), so the two can never disagree.
#
# Each ingredient line is matched through three strings: its
# ingredient_key, display_name and display_name_it. An `off:<digits>` key
# says nothing about the food, so for those lines the names are the only
# trace of an allergen.
#
# Before matching, terms and ingredient strings are folded: lowercased,
# accents and invisible format characters (soft hyphen, zero-width space)
# removed ("caffè" ~ "caffe"), and every run of characters that is not a
# letter or digit turned into one space. A key's namespace prefix (name:,
# off:, usda:, fdc:, custom:) is dropped first ("name:peanut-butter" ~
# "peanut butter").
#
# * Allergy terms match as SUBSTRINGS: "egg" matches "eggs" and "egg
#   noodles" (and also "eggplant": over-blocking is accepted and shown in
#   Settings, where a per-recipe exception can lift it).
# * Dislike terms match as WHOLE WORDS with simple English plurals: two
#   words are the same when they are equal, or one is the other plus "s" or
#   "es", or the other with a final "y" replaced by "ies" ("egg" ~ "eggs",
#   "tomato" ~ "tomatoes", "berry" ~ "berries"; "pea" ~ "peas" but not
#   "pear"). Irregular plurals ("leaf"/"leaves") and Italian plurals are not
#   handled. A term of several words matches those words in sequence.
#
# This is a planning filter, not a medical safeguard: no literal matcher
# catches synonyms or other languages ("milk" vs "latte").

ALLERGY = "allergy"
DISLIKE = "dislike"


def fold_text(value: Optional[str]) -> str:
    """Lowercase, strip accents, collapse non-alphanumerics to single spaces.

    Invisible format characters (soft hyphen, zero-width space, word joiner,
    BOM: Unicode category Cf) are removed first, so "Ki\u00adwi" folds to
    "kiwi" rather than "ki wi".
    """
    decomposed = unicodedata.normalize("NFKD", value or "")
    bare = "".join(
        ch for ch in decomposed
        if not unicodedata.combining(ch) and unicodedata.category(ch) != "Cf"
    )
    return " ".join(re.sub(r"[\W_]+", " ", bare.casefold()).split())


# Namespaces an ingredient_key can start with (pantry/units.canonical_key,
# barcodes, the nutrition resolver). The prefix is not part of the food's
# name, so it is not matched: allergy "off" or dislike "name" must not hit
# every line.
_KEY_NAMESPACES = frozenset({"name", "off", "usda", "fdc", "custom"})


def _key_without_namespace(key: str) -> str:
    prefix, sep, rest = (key or "").partition(":")
    if sep and prefix.strip().lower() in _KEY_NAMESPACES:
        return rest
    return key or ""


def _same_word(a: str, b: str) -> bool:
    """Equal, or one is the other + "s" / + "es" / with final "y" -> "ies"."""
    if a == b:
        return True
    if len(a) > len(b):
        a, b = b, a
    extra = len(b) - len(a)
    if extra == 1:
        return b == a + "s"
    if extra == 2:
        return b == a + "es" or (
            len(a) > 1 and a[-1] == "y" and b == a[:-1] + "ies"
        )
    return False


def _has_words(words: tuple[str, ...], term_words: tuple[str, ...]) -> bool:
    n = len(term_words)
    if not n:
        return False
    return any(
        all(_same_word(words[i + j], term_words[j]) for j in range(n))
        for i in range(len(words) - n + 1)
    )


@dataclass
class IngredientNames:
    """The three strings of one recipe ingredient line that terms match."""
    key: str
    name: str
    name_it: Optional[str]

    def __post_init__(self) -> None:
        # (original text, folded text, folded words). Preference order for
        # reporting: the human name first. The key is folded without its
        # namespace prefix but reported as stored.
        texts = []
        for text, matchable in (
            (self.name, self.name),
            (self.name_it, self.name_it),
            (self.key, _key_without_namespace(self.key)),
        ):
            if text:
                folded = fold_text(matchable)
                texts.append((text, folded, tuple(folded.split())))
        self._texts = tuple(texts)

    def match_folded(self, kind: str, folded_term: str,
                     term_words: tuple[str, ...]) -> Optional[str]:
        """Like match(), for a term already folded (and split into words)."""
        if not folded_term:
            return None
        if kind == ALLERGY:
            for text, folded, _words in self._texts:
                if folded_term in folded:
                    return text
            return None
        for text, _folded, words in self._texts:
            if _has_words(words, term_words):
                return text
        return None

    def match(self, kind: str, term: str) -> Optional[str]:
        """The original string this term matches in, or None."""
        folded_term = fold_text(term)
        return self.match_folded(kind, folded_term, tuple(folded_term.split()))


@dataclass(frozen=True)
class TermHit:
    kind: str        # ALLERGY or DISLIKE
    term: str        # the preference term, lowercased as stored
    matched: str     # the ingredient string it matched in

    @property
    def reason(self) -> str:
        return f"{self.kind}: {self.term}"


def preference_terms(prefs: dict) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """(allergies, dislikes) lowercased and stripped, deduplicated, in order."""
    def clean(values) -> tuple[str, ...]:
        out = []
        for value in values or []:
            term = str(value).strip().lower()
            if term and term not in out:
                out.append(term)
        return tuple(out)
    return clean(prefs.get("allergies")), clean(prefs.get("dislikes"))


def term_hits(ingredients: list[IngredientNames], *,
              allergies, dislikes) -> list[TermHit]:
    """Every (term, ingredient line) match, allergies first.

    Terms are visited in sorted order and lines in recipe order, so the
    first hit (the one `_eligible` reports) is deterministic.
    """
    hits = []
    for kind, terms in ((ALLERGY, allergies), (DISLIKE, dislikes)):
        for term in sorted(set(terms or ())):
            folded_term = fold_text(term)
            if not folded_term:
                continue
            term_words = tuple(folded_term.split())
            for ingredient in ingredients:
                matched = ingredient.match_folded(kind, folded_term, term_words)
                if matched is not None:
                    hits.append(TermHit(kind, term, matched))
    return hits


@dataclass
class Candidate:
    id: int
    name: str
    meal_slot: str
    cuisine: Optional[str]
    total_time_min: Optional[int]
    difficulty: Optional[int]
    equipment: list[str]
    ingredient_keys: list[str]
    yield_servings: float
    # Per serving. None means unknown (recipes.kcal / protein_g IS NULL):
    # never read as 0. See _macro_error and nutrition_note.
    kcal: Optional[float]
    protein_g: Optional[float]
    last_cooked_at: Optional[str]
    cook_count: int
    rating: Optional[int]
    preference: str
    ingredients: list[IngredientNames] = field(default_factory=list)
    # Ingredient lines, and how many of them have a kcal value
    # (recipe_ingredients.kcal IS NOT NULL). Optional lines count too,
    # because recipes.kcal sums them as well (recipes/dao.compute_totals).
    ingredient_lines: int = 0
    kcal_lines: int = 0
    # Non-optional lines as pantry_dao.batch_needs reads them
    # (ingredient_key, display_name, quantity, unit), for pantry coverage.
    stock_lines: list[dict] = field(default_factory=list)
    _hits_cache: dict = field(
        default_factory=dict, repr=False, compare=False
    )

    def term_hits(self, *, allergies, dislikes) -> list[TermHit]:
        """term_hits() for this recipe, cached per set of terms."""
        cache_key = (frozenset(allergies or ()), frozenset(dislikes or ()))
        if cache_key not in self._hits_cache:
            self._hits_cache[cache_key] = term_hits(
                self.ingredients, allergies=allergies, dislikes=dislikes
            )
        return self._hits_cache[cache_key]


def _load_ingredient_lines() -> tuple[dict[int, list[IngredientNames]],
                                       dict[int, list[dict]]]:
    """Per saved recipe: the names terms match (every line), and the
    non-optional lines pantry coverage reads, both in recipe order."""
    by_recipe: dict[int, list[IngredientNames]] = {}
    stock_lines: dict[int, list[dict]] = {}
    for row in db._conn().execute(
        "SELECT ri.recipe_id, ri.ingredient_key, ri.display_name, "
        "       ri.display_name_it, ri.quantity, ri.unit, ri.optional "
        "FROM recipe_ingredients ri "
        "JOIN recipes r ON r.id = ri.recipe_id "
        "WHERE r.archived_at IS NULL "
        "ORDER BY ri.recipe_id, ri.position, ri.id"
    ).fetchall():
        by_recipe.setdefault(row["recipe_id"], []).append(IngredientNames(
            key=row["ingredient_key"] or "",
            name=row["display_name"] or "",
            name_it=row["display_name_it"],
        ))
        if not row["optional"]:
            stock_lines.setdefault(row["recipe_id"], []).append({
                "ingredient_key": row["ingredient_key"],
                "display_name": row["display_name"],
                "quantity": row["quantity"],
                "unit": row["unit"],
            })
    return by_recipe, stock_lines


def _load_candidates() -> list[Candidate]:
    rows = db._conn().execute(
        "SELECT r.*, rf.rating, "
        "       COALESCE(rf.preference, 'neutral') AS preference, "
        "       (SELECT COUNT(*) FROM recipe_ingredients ri "
        "         WHERE ri.recipe_id = r.id) AS ingredient_lines, "
        "       (SELECT COUNT(ri.kcal) FROM recipe_ingredients ri "
        "         WHERE ri.recipe_id = r.id) AS kcal_lines "
        "FROM recipes r "
        "LEFT JOIN recipe_feedback rf ON rf.recipe_id = r.id "
        "WHERE r.archived_at IS NULL"
    ).fetchall()
    names, stock_lines = _load_ingredient_lines()
    out = []
    for r in rows:
        ingredients = names.get(r["id"], [])
        out.append(Candidate(
            id=r["id"], name=r["name"],
            meal_slot=r["meal_slot"] or "",
            cuisine=r["cuisine"],
            total_time_min=r["total_time_min"],
            difficulty=r["difficulty"],
            equipment=json.loads(r["equipment_json"] or "[]"),
            ingredient_keys=[i.key for i in ingredients],
            ingredients=ingredients,
            yield_servings=max(float(r["servings"] or 1), 0.1),
            kcal=r["kcal"],
            protein_g=r["protein_g"],
            last_cooked_at=r["last_cooked_at"],
            cook_count=r["cook_count"] or 0,
            rating=r["rating"],
            preference=r["preference"] or "neutral",
            ingredient_lines=int(r["ingredient_lines"] or 0),
            kcal_lines=int(r["kcal_lines"] or 0),
            stock_lines=stock_lines.get(r["id"], []),
        ))
    return out


NUTRITION_UNKNOWN = "nutrition unknown"


def nutrition_note(c: Optional[Candidate]) -> Optional[str]:
    """The note a plan item carries about its nutrition, or None.

    "nutrition unknown" when the recipe's kcal or protein is NULL (or there
    is no saved recipe); "nutrition incomplete (n of m ingredients)" when the
    recipe has a kcal total but some of its ingredient lines have no kcal, so
    the total is a known subtotal. n and m count every line, optional ones
    included, as recipes.kcal does.
    """
    if c is None or c.kcal is None or c.protein_g is None:
        return NUTRITION_UNKNOWN
    if c.ingredient_lines and c.kcal_lines < c.ingredient_lines:
        return (
            f"nutrition incomplete ({c.kcal_lines} of "
            f"{c.ingredient_lines} ingredients)"
        )
    return None


def _item_nutrition(c: Optional[Candidate], servings: float) -> dict:
    """kcal / protein_g for a plan item (None when unknown) and its note."""
    def amount(value: Optional[float]) -> Optional[int]:
        return None if value is None else int(value * servings)
    return {
        "kcal": amount(c.kcal) if c else None,
        "protein_g": amount(c.protein_g) if c else None,
        "nutrition_note": nutrition_note(c),
    }


def _eligible(c: Candidate, *, slot: str, dow: str, time_budget_min: int,
              user_equipment: set[str], dislikes: Collection[str],
              allergies: Collection[str],
              cooked_recently: set[int], favorites: set[int],
              planned_this_week: set[int],
              favorites_bypass: str,
              using_prepared: bool = False,
              allergy_exceptions: Collection[str] = frozenset(),
              ) -> tuple[bool, str]:
    """(eligible, reason) for one saved recipe in one slot.

    allergy_exceptions: the allergy terms lifted for THIS recipe (from
    load_allergy_exceptions()[c.id]). Only allergy terms are lifted, never
    dislikes. When a lifted term matched, the reason of an eligible recipe
    is "allowed by exception: <term>[, <term>...]".
    """
    if c.preference == "avoid":
        return False, "avoided"
    if c.meal_slot and slot not in c.meal_slot and not using_prepared:
        return False, "wrong slot"
    if (
        not using_prepared
        and c.equipment
        and not set(c.equipment).issubset(user_equipment)
    ):
        return False, "needs equipment"
    if (
        not using_prepared
        and c.total_time_min is not None
        and c.total_time_min > time_budget_min
    ):
        return False, "too slow"
    # Every matching term, allergies first. `hits` is cached on the
    # candidate: filter into a new list, never mutate it.
    hits = c.term_hits(allergies=allergies, dislikes=dislikes)
    blocking = [
        hit for hit in hits
        if not (hit.kind == ALLERGY and hit.term in allergy_exceptions)
    ]
    if blocking:
        return False, blocking[0].reason
    # Whatever matched (if anything) was an allergy lifted for this recipe.
    lifted = sorted({hit.term for hit in hits})
    if not using_prepared and c.id in cooked_recently:
        if c.id not in favorites or favorites_bypass == "off":
            return False, "rotation"
    if not using_prepared and c.id in planned_this_week:
        if c.id not in favorites or favorites_bypass != "always":
            return False, "rotation"
    if lifted:
        return True, EXCEPTION_REASON_PREFIX + ", ".join(lifted)
    return True, "ok"


ALLERGY_EXCEPTIONS_KEY = "allergy_exceptions"
EXCEPTION_REASON_PREFIX = "allowed by exception: "


def exception_recipe_id(key) -> Optional[int]:
    """The recipe id an allergy_exceptions key names, or None.

    One rule for the writer (app._validated_allergy_exceptions) and the
    reader (load_allergy_exceptions): ASCII digits, no leading zero. str.isdigit
    would accept "²" (int() then raises) and "012".
    """
    if isinstance(key, str) and re.fullmatch(r"[1-9][0-9]{0,15}", key):
        return int(key)
    return None


def load_allergy_exceptions(allergies: Collection[str]) -> dict[int, frozenset[str]]:
    """Saved recipe id -> allergy terms lifted for that recipe.

    Read from settings_kv `allergy_exceptions` ({"<recipe_id>": [terms]}).
    Terms are compared in lowercase and only terms that are current allergy
    terms count, so a stale entry lifts nothing. A malformed value lifts
    nothing. Keys are saved recipe ids: a recipe that is not saved (an AI
    proposal, an import being reviewed) has no id and can never match.
    """
    raw = db.kv_get(ALLERGY_EXCEPTIONS_KEY)
    current = frozenset(allergies or ())
    out: dict[int, frozenset[str]] = {}
    if not isinstance(raw, dict):
        return out
    for key, terms in raw.items():
        recipe_id = exception_recipe_id(key)
        if recipe_id is None or not isinstance(terms, list):
            continue
        lifted = frozenset(
            term.strip().lower() for term in terms if isinstance(term, str)
        ) & current
        if lifted:
            out[recipe_id] = lifted
    return out


def _exceptions_in_force(exceptions: dict[int, frozenset[str]]) -> list[dict]:
    if not exceptions:
        return []
    ids = sorted(exceptions)
    rows = {
        row["id"]: row for row in db._conn().execute(
            "SELECT id, name, archived_at FROM recipes WHERE id IN (%s)"
            % ",".join("?" * len(ids)),
            ids,
        ).fetchall()
    }
    return [
        {
            "id": recipe_id,
            "name": rows[recipe_id]["name"] if recipe_id in rows else None,
            "archived": bool(rows[recipe_id]["archived_at"])
            if recipe_id in rows else False,
            "terms": sorted(exceptions[recipe_id]),
        }
        for recipe_id in ids
    ]


TERM_MATCHES_NOTICE = "This is a planning filter, not a medical safeguard."


def term_matches() -> dict:
    """Per allergy and dislike term, the recipes the planner excludes for it.

    Uses the planner's own candidates (non-archived recipes) and matcher.
    A term that matches nothing has an empty `recipes` list.
    """
    allergies, dislikes = preference_terms(db.get_preferences())
    exceptions = load_allergy_exceptions(allergies)
    candidates = sorted(
        _load_candidates(), key=lambda c: ((c.name or "").casefold(), c.id)
    )
    found: dict[tuple[str, str], dict[int, dict]] = {}
    for c in candidates:
        lifted = exceptions.get(c.id, frozenset())
        for hit in c.term_hits(allergies=allergies, dislikes=dislikes):
            recipes = found.setdefault((hit.kind, hit.term), {})
            entry = recipes.setdefault(c.id, {
                "id": c.id, "name": c.name, "matched": [],
                # Same rule as _eligible: only allergy terms are lifted.
                "allowed": hit.kind == ALLERGY and hit.term in lifted,
            })
            if hit.matched not in entry["matched"]:
                entry["matched"].append(hit.matched)

    def listing(kind: str, terms: tuple[str, ...]) -> list[dict]:
        return [
            {
                "term": term,
                "recipes": list(found.get((kind, term), {}).values()),
            }
            for term in terms
        ]

    return {
        "allergies": listing(ALLERGY, allergies),
        "dislikes": listing(DISLIKE, dislikes),
        # The exceptions in force, for the UI to edit (all saved recipes,
        # archived ones included).
        "allergy_exceptions": {
            str(recipe_id): sorted(terms)
            for recipe_id, terms in sorted(exceptions.items())
        },
        # Every exception in force, whether or not its recipe still matches
        # the term, so none can hide (e.g. after an ingredient edit).
        "exceptions_in_force": _exceptions_in_force(exceptions),
        "notice": TERM_MATCHES_NOTICE,
    }


UNKNOWN_MACRO_ERROR = 1.0


def _macro_error(per_serving: Optional[float], serving_count: float,
                 target: int) -> float:
    """Relative error of one macro against its slot target.

    Known: |amount * servings - target| / max(1, target), as before.
    Unknown (None): 1.0, the error the old `or 0` substitution gave for any
    positive target, so an unknown recipe ranks as it did, and is never
    treated as a perfect fit for a zero target. Never arithmetic on None.
    """
    if per_serving is None:
        return UNKNOWN_MACRO_ERROR
    return abs(per_serving * serving_count - target) / max(1, target)


PANTRY_OVERLAP_WEIGHT = 0.3
# The expiry bonus (B1 step 9) weighs as much as full pantry coverage: a
# batch that would use all of a row expiring this week gains as much as one
# whose every line is in stock.
EXPIRY_BONUS_WEIGHT = 0.3


def _score_details(
    c: Candidate,
    *,
    slot_target_kcal: int,
    slot_target_protein: int,
    days_since_cook: int,
    is_weekday: bool,
    serving_count: float = 1.0,
    using_prepared: bool = False,
    pantry_fit: stock_mod.PantryFit = stock_mod.NO_FIT,
) -> dict:
    """The score of one candidate (lower is better) and its parts.

    pantry_fit: how one batch meets the virtual pantry on the planned day
    (PlanContext.pantry_fit). Its overlap is the share of non-optional
    lines whose batch quantity is in stock no earlier claim took; its
    expiry share (0..1) rewards using stock that expires this week.
    """
    # Macro fit: lower RMS error is better. Each macro on its own.
    fit_kcal = _macro_error(c.kcal, serving_count, slot_target_kcal)
    fit_prot = _macro_error(c.protein_g, serving_count, slot_target_protein)
    macro_fit = math.sqrt(fit_kcal**2 + fit_prot**2)

    # Pantry overlap: quantity-aware since B1 step 9 (planner/stock.py).
    pantry_overlap = pantry_fit.overlap
    expiry_bonus = pantry_fit.expiry_share

    # Rotation freshness: +1 the longer it's been since we cooked
    rotation_bonus = min(days_since_cook / 30.0, 1.0)

    # Difficulty: easier = better on weekdays, no preference on weekends
    diff_pen = 0.0
    if is_weekday and c.difficulty:
        diff_pen = (c.difficulty - 1) * 0.08

    # Lower is better
    prepared_bonus = 1.25 if using_prepared else 0.0
    rating_adjustment = (
        (3 - int(c.rating)) * 0.12
        if c.rating is not None else 0.0
    )
    preference_bonus = 0.28 if c.preference == "make_again" else 0.0
    total = (
        macro_fit
        - PANTRY_OVERLAP_WEIGHT * pantry_overlap
        - 0.2 * rotation_bonus
        - prepared_bonus
        - preference_bonus
        + rating_adjustment
        + diff_pen
        - EXPIRY_BONUS_WEIGHT * expiry_bonus
    )
    return {
        "total": total,
        "macro_fit": macro_fit,
        "pantry_overlap": pantry_overlap,
        "rotation_bonus": rotation_bonus,
        "expiry_bonus": expiry_bonus,
        "expiry_reason": pantry_fit.expiry_reason,
    }


def _score(c: Candidate, *, slot_target_kcal: int, slot_target_protein: int,
           days_since_cook: int, is_weekday: bool,
           serving_count: float = 1.0, using_prepared: bool = False,
           pantry_fit: stock_mod.PantryFit = stock_mod.NO_FIT) -> float:
    return float(_score_details(
        c,
        slot_target_kcal=slot_target_kcal,
        slot_target_protein=slot_target_protein,
        days_since_cook=days_since_cook,
        is_weekday=is_weekday,
        serving_count=serving_count,
        using_prepared=using_prepared,
        pantry_fit=pantry_fit,
    )["total"])


def _selection_reasons(
    candidate: Candidate,
    details: dict,
    *,
    using_prepared: bool,
    favorite: bool,
    days_since_cook: int,
    repeat: bool = False,
) -> list[str]:
    """Why a pick was made, at most four lines.

    A repeat (B1 step 8) gets no rotation line ("New to your rotation",
    "Due for rotation"): it is planned again this week, and the caller puts
    REPEAT_REASON in front.
    """
    reasons = []
    if using_prepared:
        reasons.append("Prepared portion ready")
    if details.get("expiry_reason"):
        # "uses <name> before <weekday>" (B1 step 9), early so the 4-line
        # cap keeps it. Never with a prepared portion, which draws nothing.
        reasons.append(details["expiry_reason"])
    if candidate.preference == "make_again":
        reasons.append("Marked make again")
    if candidate.rating is not None and candidate.rating >= 4:
        reasons.append(f"Rated {candidate.rating}/5")
    if favorite:
        reasons.append("Favorite")
    if details["pantry_overlap"] >= 0.34:
        reasons.append("Uses pantry stock")
    if details["macro_fit"] <= 0.35:
        reasons.append("Close to nutrition target")
    if candidate.total_time_min is not None and candidate.total_time_min <= 30:
        reasons.append(f"{candidate.total_time_min} min")
    if repeat:
        pass
    elif candidate.cook_count == 0:
        reasons.append("New to your rotation")
    elif days_since_cook >= 21:
        reasons.append("Due for rotation")
    return (reasons or ["Best available fit"])[:4]


# --- which slots to plan, and their targets ---------------------------------
#
# The planner never plans the past (days before the household's today) and
# only fills the slots the `planner_slots` setting lists for that weekday.
# A slot it does not plan is never emitted as None (commit_proposal would
# read None as "clear this slot"): an existing row there is emitted as
# preserved, with the reason "past" or "not planned", and an empty slot is
# left out of proposal["plan"][day] altogether.

PLANNER_SLOTS_KEY = "planner_slots"
PAST_REASON = "past"
NOT_PLANNED_REASON = "not planned"
NO_ELIGIBLE_REASON = "no eligible recipe"


def load_planner_slots() -> dict[str, frozenset[str]]:
    """Weekday ("mon".."sun") -> the slots the planner fills that day.

    Read from settings_kv `planner_slots` ({"mon": ["lunch", ...], ...}).
    The writer (app._validated_planner_slots) requires all seven weekdays,
    known slot names and no duplicates. The reader is lenient with a value
    that did not come through it: a missing or malformed weekday means all
    four slots (the default, and the planner's behaviour before the
    setting existed), and unknown slot names are ignored. An empty list
    means nothing is planned that day.
    """
    raw = db.kv_get(PLANNER_SLOTS_KEY)
    out: dict[str, frozenset[str]] = {}
    for dow in DAY_OF_WEEK:
        listed = raw.get(dow) if isinstance(raw, dict) else None
        if isinstance(listed, list):
            out[dow] = frozenset(s for s in listed if s in SLOTS)
        else:
            out[dow] = frozenset(SLOTS)
    return out


def _spread(amount: int, weights: dict[str, float]) -> dict[str, int]:
    """Split a whole number over keys in proportion to weights, exactly.

    Largest remainder: each key gets the floor of its share and the units
    left over go to the largest fractional parts (ties in key order), so
    the parts always sum to `amount`. Works for negative amounts. With no
    positive weight, the keys share equally.
    """
    if not weights:
        return {}
    total = sum(weights.values())
    if total <= 0:
        weights = {key: 1.0 for key in weights}
        total = float(len(weights))
    raw = {key: amount * weight / total for key, weight in weights.items()}
    out = {key: math.floor(value) for key, value in raw.items()}
    rest = amount - sum(out.values())
    order = list(weights)
    for key in sorted(
        order, key=lambda k: (-(raw[k] - out[k]), order.index(k))
    )[:rest]:
        out[key] += 1
    return out


def day_slot_targets(
    *,
    day_kcal: float,
    day_protein: float,
    shares: dict[str, float],
    planned: Collection[str],
    kept: dict[str, tuple[Optional[int], Optional[int]]],
    slot_deltas: Optional[dict[str, tuple[int, int]]] = None,
    picked: Optional[dict[str, tuple[Optional[int], Optional[int]]]] = None,
) -> dict:
    """One day's targets: the day's totals and, per slot, base and balanced.

    shares: slot -> fixed share of the day (`slot_kcal_split`), used for
    both kcal and protein. planned: the slots the planner fills that day.
    kept: slot -> (kcal, protein_g) of each row the planner keeps that day
    (preserved for any reason, in any slot), None for an unknown macro.
    slot_deltas: slot -> (kcal, protein_g) added on a training day
    (`training_delta_per_slot`).

    Base target [owner O8]: a switched-off slot's base is 0; the day's
    total is spread over the planned slots in proportion to their shares,
    so each planned slot gets its own share plus the switched-off slots'
    shares in proportion:  base(s) = day * share(s) / sum(planned shares)
    (when the shares sum to 1), rounded so the planned bases sum exactly to
    the day's total. A switched-off slot's training delta is spread the same
    way. With every slot planned this is each slot's fixed share, as before.

    Balanced target (the kept-row part of B1 step 10): every kept row with a
    known macro counts, whatever its slot (a switched-off one included) and
    its place in the day. Its error, base(its slot) - its amount, is spread
    over the planned slots that hold no kept row, in proportion to their
    shares, so those targets sum to the day's total minus what the kept
    rows bring.

    Running balance (B1 step 10): picked holds the day's fresh picks made
    so far, slot -> (kcal, protein_g) as their plan items carry them (None
    for an unknown macro); prepared portions and flagged repeats are picks
    like any other. Walking the planned slots that hold no kept row in meal
    order, each picked slot's error, its running target - its amount, is
    spread over the LATER such slots in proportion to their shares (exact
    rounding, as for kept rows). An unknown macro spreads nothing for that
    macro; the error of the day's last such slot has nowhere to go. The
    running targets are carried unfloored, so while nothing is clipped the
    open slots' targets always sum to the day's total minus every known
    kept and picked amount. Only the target shown and scored stops at 0.

    Returns {"kcal", "protein_g", "slots": {slot: {"planned", "base_kcal",
    "base_protein_g", "balanced_kcal", "balanced_protein_g", "kcal",
    "protein_g"}}}. "balanced_*" is the target with the kept rows counted
    and no pick yet; "kcal"/"protein_g" is the target the slot's pick is (or
    was) scored against: the running target once every earlier pick is
    counted, which later picks never change. Both None when the planner
    does not pick there (switched off or kept).
    """
    picked = picked or {}
    slot_deltas = slot_deltas or {}
    weights = {slot: float(shares.get(slot, 0.25)) for slot in SLOTS}
    on = [slot for slot in SLOTS if slot in planned]
    off = [slot for slot in SLOTS if slot not in planned]
    day_total = {
        "kcal": round(day_kcal * sum(weights.values())),
        "protein_g": round(day_protein * sum(weights.values())),
    }
    slots: dict[str, dict] = {
        slot: {"planned": slot in planned} for slot in SLOTS
    }
    for index, macro in enumerate(("kcal", "protein_g")):
        base = {slot: 0 for slot in SLOTS}
        base.update(_spread(day_total[macro], {s: weights[s] for s in on}))
        deltas = {s: int(slot_deltas.get(s, (0, 0))[index]) for s in SLOTS}
        for slot, extra in _spread(
            sum(deltas[s] for s in off), {s: weights[s] for s in on}
        ).items():
            base[slot] += deltas[slot] + extra
        error = sum(
            base[slot] - amounts[index]
            for slot, amounts in kept.items()
            if amounts[index] is not None
        )
        unfilled = [slot for slot in on if slot not in kept]
        balance = _spread(error, {s: weights[s] for s in unfilled})
        running = {slot: base[slot] + balance[slot] for slot in unfilled}
        for n, slot in enumerate(unfilled):
            amounts = picked.get(slot)
            if amounts is None or amounts[index] is None:
                continue
            later = unfilled[n + 1:]
            for s, part in _spread(
                running[slot] - amounts[index], {t: weights[t] for t in later}
            ).items():
                running[s] += part
        for slot in SLOTS:
            slots[slot][f"base_{macro}"] = base[slot]
            slots[slot][f"balanced_{macro}"] = (
                max(0, base[slot] + balance[slot])
                if slot in balance else None
            )
            slots[slot][macro] = (
                max(0, running[slot]) if slot in running else None
            )
        day_total[macro] += sum(deltas.values())
    return {**day_total, "slots": slots}


def _keep_reason(current: Optional[dict], *, past: bool, planned: bool,
                 preserve_manual: bool) -> Optional[str]:
    """Why the planner keeps an existing row as it is, or None to replace it.

    A past day or a switched-off slot keeps every row in it, whatever made
    it ("past" before "not planned"); otherwise cooked, locked and (when
    preserve_manual) manual rows with a recipe are kept, as before.
    """
    if not current:
        return None
    if past:
        return PAST_REASON
    if not planned:
        return NOT_PLANNED_REASON
    if current["status"] == "cooked":
        return "cooked"
    if current["locked"]:
        return "locked"
    if (
        preserve_manual
        and current["origin"] == "manual"
        and current["recipe_id"] is not None
    ):
        return "manual"
    return None


# --- one slot: ranked candidates, exclusions, flagged repeats ----------------
#
# rank_slot is the one place a slot's candidates are judged: plan_week picks
# its top candidate, and Swap (and later Use soon) list its candidates, so
# every caller applies exactly the same _eligible checks (allergies and their
# per-recipe exceptions, dislikes, equipment, time, rotation).

ROTATION_REASON = "rotation"
SAME_DAY_REASON = "same day"
# A favourite under a once-a-week bypass (favorites_bypass_mode
# "max_once_per_week") that is already planned this week: never a repeat.
FAVOURITE_LIMIT_REASON = "favourite limit"
REPEAT_REASON = "repeat — nothing else fits this slot"

# Kinds of exclusion, in the order a tie for the largest is broken.
EXCLUSION_KINDS = (
    ALLERGY, DISLIKE, "too slow", "needs equipment", "wrong slot",
    ROTATION_REASON, FAVOURITE_LIMIT_REASON, SAME_DAY_REASON, "avoided",
)

# The one-line hint for an empty slot, by its largest exclusion kind.
# {n} is "1 recipe" / "3 recipes"; {slot} and {minutes} are filled in.
_HINTS = {
    ALLERGY: "{n} blocked by an allergy — check matches and exceptions in Settings",
    DISLIKE: "{n} with a disliked ingredient — check matches in Settings",
    "too slow": "{n} over the {minutes} min cooking time — raise it in Settings or add quicker recipes",
    "needs equipment": "{n} needing equipment you have not listed — add it in Settings",
    "wrong slot": "{n} not meant for {slot} — add {slot} recipes",
    ROTATION_REASON: "{n} skipped for rotation — shorten the rotation window or add recipes",
    FAVOURITE_LIMIT_REASON: "{n} already used this week (once-a-week limit) — add recipes or change the favourites setting",
    SAME_DAY_REASON: "{n} already planned this day — add recipes",
    "avoided": "{n} marked avoid — add recipes",
}
# What {n} counts, when not "recipe"/"recipes".
_HINT_NOUNS = {FAVOURITE_LIMIT_REASON: ("favourite", "favourites")}
NO_RECIPES_HINT = "No recipes to choose from — add recipes"


def exclusion_kind(reason: str) -> str:
    """The kind of an _eligible reason: "allergy: nut" -> "allergy"."""
    return reason.partition(":")[0].strip()


@dataclass
class PlanContext:
    """What rank_slot needs that does not change from slot to slot.

    Built once per plan_week (and once per Swap request) by
    build_plan_context(). portion_lots and pantry are the mutable parts:
    plan_week draws from portion_lots and adds the surplus of each fresh
    pick as it goes, and claims each batch from the virtual pantry.

    pantry (B1 step 9): the virtual pantry rank_slot scores against. A
    caller depletes it before ranking, in this order: first take_row()
    for every kept future row of the week (today and later, status
    planned, in date and slot order), then claim() for each fresh pick as
    it is made. Swap (B1 step 12) does the first part for the committed
    week's rows other than the slot being swapped, then calls rank_slot.

    take_row() also draws real prepared portions: a kept row the real lots
    cover on its day eats them (all or nothing, consume()'s order, as
    get_shopping and prepared.batches_to_cook allocate them) and claims no
    pantry; otherwise it is a fresh cook and claims its batch. So the
    portions a kept row will eat are never offered to another slot. A kept
    row adds no virtual leftover lot.
    """
    household_today: date
    candidates: list[Candidate]
    allergies: tuple[str, ...]
    dislikes: tuple[str, ...]
    allergy_exceptions: dict[int, frozenset[str]]
    user_equipment: set[str]
    favorites: set[int]
    favorites_bypass: str
    cook_budget: dict
    rotation_days: int
    weekday_set: set[str]
    default_servings: float
    leftover_behavior: str
    pantry: stock_mod.VirtualPantry
    last_cooked_date: dict[int, date]   # household date, once per recipe
    portion_lots: dict
    shelf_life: int
    # The first day after the planned week: the expiry bonus counts stock
    # expiring before it. None: the Monday-to-Sunday week of the day ranked.
    week_end: Optional[date] = None
    _recent: dict = field(default_factory=dict, repr=False)
    _by_id: dict = field(default_factory=dict, repr=False)

    def time_budget(self, day: date) -> int:
        return int(self.cook_budget.get(DAY_OF_WEEK[day.weekday()]) or 30)

    def cooked_recently(self, day: date) -> frozenset[int]:
        """Recipes cooked within the rotation window of `day` (PL8).

        A recipe is recent on day d when its household cook date is after
        d - rotation_days, i.e. days_since < rotation_days (a later cook
        date counts as recent too).
        """
        if day not in self._recent:
            rotation_start = day - timedelta(days=self.rotation_days)
            self._recent[day] = frozenset(
                rid for rid, last_d in self.last_cooked_date.items()
                if last_d > rotation_start
            )
        return self._recent[day]

    def days_since(self, c: Candidate, day: date) -> int:
        if not c.last_cooked_at:
            return 9999
        last_d = self.last_cooked_date.get(c.id)
        if last_d is None:
            return self.rotation_days * 2
        return max(0, (day - last_d).days)

    # --- the virtual pantry (B1 step 9) -----------------------------------

    @staticmethod
    def batch_scale(c: Candidate, servings: float) -> float:
        """What cooking `servings` portions fresh draws, as a share of the
        recipe's ingredient quantities: a fresh cook makes at least one
        whole batch (meal_service: batch = max(yield, servings)), and
        consume_for_recipe scales by batch / yield."""
        return max(c.yield_servings, float(servings)) / c.yield_servings

    def recipe_needs(self, c: Candidate, servings: float) -> stock_mod.RecipeNeeds:
        return self.pantry.needs_for(
            c.id, c.stock_lines, self.batch_scale(c, servings)
        )

    def bonus_until(self, day: date) -> date:
        if self.week_end is not None:
            return self.week_end
        return day - timedelta(days=day.weekday()) + timedelta(days=7)

    def pantry_fit(self, c: Candidate, day: date, *,
                   using_prepared: bool) -> stock_mod.PantryFit:
        """One fresh batch of c on `day` against what is left. A pick
        served from prepared portions draws nothing, so it gets no expiry
        bonus (its overlap is still scored, as before)."""
        return self.pantry.assess(
            self.recipe_needs(c, self.default_servings), day,
            bonus_until=None if using_prepared else self.bonus_until(day),
        )

    def claim(self, c: Candidate, day: date, servings: float) -> None:
        """Take a fresh cook of c on `day` out of the virtual pantry."""
        self.pantry.claim(self.recipe_needs(c, servings), day)

    def claim_row(self, day: date, recipe_id: Optional[int],
                  servings: float) -> None:
        """Take a kept row's fresh cook out of the virtual pantry. A row
        whose recipe is not a candidate (archived) claims nothing."""
        if not self._by_id:
            self._by_id = {c.id: c for c in self.candidates}
        c = self._by_id.get(recipe_id)
        if c is not None:
            self.claim(c, day, servings)

    def take_row(self, day: date, recipe_id: Optional[int],
                 servings: float) -> bool:
        """A kept (or committed) future planned row's meal, before any pick
        is ranked: prepared portions when the real lots cover it on `day`
        (drawn from portion_lots, all or nothing), else a fresh cook claimed
        from the virtual pantry (claim_row). True when it drew portions."""
        lots = (
            self.portion_lots.get(recipe_id) if recipe_id is not None
            else None
        )
        if lots is not None and lots.covers(day, servings):
            lots.draw(day, servings)
            return True
        self.claim_row(day, recipe_id, servings)
        return False

    def using_prepared(self, c: Candidate, day: date, slot: str) -> bool:
        return (
            c.id in self.portion_lots
            and self.portion_lots[c.id].covers(day, self.default_servings)
            and (
                not c.meal_slot
                or slot in c.meal_slot
                or (
                    self.leftover_behavior == "next_day_lunch"
                    and slot == "lunch"
                )
                or self.leftover_behavior == "same_day"
            )
        )


def build_plan_context(household_today: Optional[date] = None, *,
                       week_start: Optional[date] = None) -> PlanContext:
    """Read settings, preferences, candidates, pantry and prepared lots once.

    household_today defaults to clock.today(). week_start: the first day of
    the planned week (its 7 days bound the expiry bonus). Swap (B1 step 12)
    builds one for a single day and slot, lets the committed week's other
    rows take their prepared portions or pantry stock (ctx.take_row), and
    passes the committed week's recipes to rank_slot as planned_this_week /
    used_today.
    """
    cook_budget = app_settings.kv_get("cook_time_budget_min") or {
        d: 30 for d in DAY_OF_WEEK
    }
    rotation_days = int(app_settings.kv_get("rotation_window_days") or 14)
    fav_bypass = app_settings.kv_get("favorites_bypass_mode") or "always"
    weekday_set = set(app_settings.kv_get("weekday_set") or
                      ["mon", "tue", "wed", "thu", "fri"])
    default_servings = float(app_settings.kv_get("default_servings") or 1)
    leftover_behavior = (
        app_settings.kv_get("leftover_behavior") or "next_day_lunch"
    )

    prefs = db.get_preferences()
    allergies, dislikes = preference_terms(prefs)

    # last_cooked_at is stored UTC ISO; household dates avoid a +-1 day error.
    if household_today is None:
        household_today = clock.today()
    household_zone = clock.zone()   # read once; date_of runs per candidate

    candidates = _load_candidates()
    last_cooked_date: dict[int, date] = {}
    for c in candidates:
        if c.last_cooked_at:
            try:
                last_cooked_date[c.id] = clock.date_of(
                    c.last_cooked_at, household_zone
                )
            except ValueError:
                pass
    return PlanContext(
        household_today=household_today,
        candidates=candidates,
        allergies=allergies,
        dislikes=dislikes,
        allergy_exceptions=load_allergy_exceptions(allergies),
        user_equipment=set(prefs.get("equipment") or []),
        favorites=set(prefs.get("favorites") or []),
        favorites_bypass=fav_bypass,
        cook_budget=cook_budget,
        rotation_days=rotation_days,
        weekday_set=weekday_set,
        default_servings=default_servings,
        leftover_behavior=leftover_behavior,
        # Every active pantry row, by quantity (B1 step 9), so the solver
        # prefers what we already have without counting it twice.
        pantry=stock_mod.VirtualPantry.from_pantry(),
        week_end=(
            week_start + timedelta(days=7) if week_start is not None else None
        ),
        last_cooked_date=last_cooked_date,
        # Prepared portions as dated lots (prepared.Lots): real batches
        # now; plan_week adds the surplus of each fresh pick. Never one
        # undated total, so an expired portion is never planned.
        portion_lots=prepared.real_lots(),
        shelf_life=prepared.shelf_life_days(),
    )


@dataclass
class RankedCandidate:
    candidate: Candidate
    score: float
    details: dict
    reason: str               # _eligible's reason ("ok", "allowed by exception: ...")
    using_prepared: bool
    days_since: int
    repeat: bool = False      # picked although it fails on rotation alone

    def reasons(self, *, favorite: bool) -> list[str]:
        """The proposal reasons: the repeat flag and an exception first, so
        the 4-reason cap can never hide them."""
        forced = []
        if self.repeat:
            forced.append(REPEAT_REASON)
        if self.reason.startswith(EXCEPTION_REASON_PREFIX):
            forced.append(self.reason)
        return (forced + _selection_reasons(
            self.candidate,
            self.details,
            using_prepared=self.using_prepared,
            favorite=favorite,
            days_since_cook=self.days_since,
            repeat=self.repeat,
        ))[:4]


@dataclass
class SlotRanking:
    """rank_slot's answer for one day and slot.

    ranked: candidates best first (lowest score; ties keep candidate order).
    Normally the eligible ones; when none is eligible, the ones that fail on
    rotation alone, each with repeat=True (empty when there are none).
    excluded: _eligible reason -> how many candidates it excluded ("same
    day" for a recipe already in this day). Every candidate considered is
    either eligible or counted once here, so
    sum(excluded) + (len(ranked) unless repeat) == considered.
    """
    slot: str
    time_budget: int
    considered: int
    ranked: list[RankedCandidate]
    excluded: dict[str, int]
    repeat: bool = False

    @property
    def best(self) -> Optional[RankedCandidate]:
        return self.ranked[0] if self.ranked else None

    def excluded_by_kind(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for reason, count in self.excluded.items():
            kind = exclusion_kind(reason)
            out[kind] = out.get(kind, 0) + count
        return out

    def largest_kind(self) -> Optional[str]:
        by_kind = self.excluded_by_kind()
        if not by_kind:
            return None
        order = {kind: i for i, kind in enumerate(EXCLUSION_KINDS)}
        return min(
            by_kind,
            key=lambda k: (-by_kind[k], order.get(k, len(order)), k),
        )

    def hint(self) -> str:
        """One line on why the slot is empty: its largest exclusion."""
        kind = self.largest_kind()
        if kind is None:
            return NO_RECIPES_HINT
        count = self.excluded_by_kind()[kind]
        one, many = _HINT_NOUNS.get(kind, ("recipe", "recipes"))
        n = f"{count} {one}" if count == 1 else f"{count} {many}"
        template = _HINTS.get(kind, "{n} skipped: " + kind)
        return template.format(n=n, slot=self.slot, minutes=self.time_budget)


def rank_slot(
    ctx: PlanContext,
    day: date,
    slot: str,
    *,
    target_kcal: int,
    target_protein: int,
    planned_this_week: Collection[int] = frozenset(),
    used_today: Collection[int] = frozenset(),
    allow_repeat: bool = True,
) -> SlotRanking:
    """Judge every candidate for one day and slot, best first.

    planned_this_week: recipes already in the week: kept rows (preserved,
    manual, locked, cooked, past) and fresh picks that were not served from
    prepared portions; together with the rotation window of `day` they are
    what rotation excludes.
    used_today: recipes already in this day, never offered again that day.
    target_kcal / target_protein: the slot's target (day_slot_targets).
    Pantry overlap and the expiry bonus are scored against ctx.pantry as
    the caller has depleted it so far (PlanContext); rank_slot never
    changes it.

    Eligibility is _eligible's, for every candidate, with the same
    allergies, per-recipe allergy exceptions, dislikes, equipment, time
    budget and rotation as plan_week. When nothing is eligible and
    allow_repeat is set, the candidates that would be eligible with rotation
    (both the cooked-recently window and the in-week rule) ignored are
    ranked instead, flagged repeat: _eligible is called again for them with
    empty rotation sets, so allergies, exceptions, dislikes, equipment and
    time still hold.

    The owner's weekly limit wins over a repeat: a favourite whose bypass
    is once a week (any favorites_bypass_mode but "always" and "off", as
    _eligible reads it) and that is already in planned_this_week is never
    a repeat; it is counted as FAVOURITE_LIMIT_REASON, not "rotation". With
    "off" a favourite has no bypass and is treated as any other recipe, so
    it can be repeated (the general O10 rule); with "always" it never fails
    on rotation.
    """
    dow = DAY_OF_WEEK[day.weekday()]
    time_budget = ctx.time_budget(day)
    is_weekday = dow in ctx.weekday_set
    planned_this_week = frozenset(planned_this_week)
    used_today = frozenset(used_today)
    # The rotation rule applies inside the planning run too (#4).
    cooked_recently = ctx.cooked_recently(day) | planned_this_week

    def capped(c: Candidate) -> bool:
        """A once-a-week favourite that has had its week's pick."""
        return (
            c.id in ctx.favorites
            and ctx.favorites_bypass not in ("always", "off")
            and c.id in planned_this_week
        )

    def check(c: Candidate, using_prepared: bool, *,
              rotation: bool = True) -> tuple[bool, str]:
        return _eligible(
            c, slot=slot, dow=dow, time_budget_min=time_budget,
            user_equipment=ctx.user_equipment, dislikes=ctx.dislikes,
            allergies=ctx.allergies,
            cooked_recently=cooked_recently if rotation else frozenset(),
            favorites=ctx.favorites, favorites_bypass=ctx.favorites_bypass,
            planned_this_week=planned_this_week if rotation else frozenset(),
            using_prepared=using_prepared,
            allergy_exceptions=ctx.allergy_exceptions.get(c.id, frozenset()),
        )

    eligible: list[tuple[Candidate, bool, str]] = []
    rejected: list[tuple[Candidate, bool]] = []
    excluded: dict[str, int] = {}
    for c in ctx.candidates:
        if c.id in used_today:
            excluded[SAME_DAY_REASON] = excluded.get(SAME_DAY_REASON, 0) + 1
            continue
        using_prepared = ctx.using_prepared(c, day, slot)
        ok, reason = check(c, using_prepared)
        if ok:
            eligible.append((c, using_prepared, reason))
        else:
            if reason == ROTATION_REASON and capped(c):
                reason = FAVOURITE_LIMIT_REASON
            excluded[reason] = excluded.get(reason, 0) + 1
            rejected.append((c, using_prepared))

    repeat = False
    pool = eligible
    if not eligible and allow_repeat:
        pool = []
        for c, using_prepared in rejected:
            if capped(c):
                continue   # the weekly limit wins
            ok, reason = check(c, using_prepared, rotation=False)
            if ok:
                pool.append((c, using_prepared, reason))
        repeat = bool(pool)

    ranked = []
    for c, using_prepared, reason in pool:
        days_since = ctx.days_since(c, day)
        details = _score_details(
            c,
            slot_target_kcal=target_kcal, slot_target_protein=target_protein,
            days_since_cook=days_since, is_weekday=is_weekday,
            serving_count=ctx.default_servings,
            using_prepared=using_prepared,
            pantry_fit=ctx.pantry_fit(c, day, using_prepared=using_prepared),
        )
        ranked.append(RankedCandidate(
            candidate=c, score=float(details["total"]), details=details,
            reason=reason, using_prepared=using_prepared,
            days_since=days_since, repeat=repeat,
        ))
    # Stable: equal scores keep candidate order, so the top is the first
    # minimum, as the old `s < best_score` scan picked.
    ranked.sort(key=lambda r: r.score)
    return SlotRanking(
        slot=slot, time_budget=time_budget,
        considered=len(ctx.candidates), ranked=ranked,
        excluded=excluded, repeat=repeat,
    )


def _target_settings() -> dict:
    """The profile and settings every day's targets start from."""
    profile = db.get_user_profile()
    if not profile.get("rest_kcal_target"):
        # Profile incomplete; can't plan macros — use a default
        rest_targets = {"rest_kcal": 2000, "rest_protein_g": 130,
                        "rest_carbs_g": 250, "rest_fat_g": 70}
    else:
        rest_targets = {
            "rest_kcal":      profile["rest_kcal_target"],
            "rest_protein_g": profile["rest_protein_g"],
            "rest_carbs_g":   profile["rest_carbs_g"],
            "rest_fat_g":     profile["rest_fat_g"],
        }
    slot_split = app_settings.kv_get("slot_kcal_split") or {
        "breakfast": 0.20, "lunch": 0.30, "dinner": 0.35, "snack": 0.15
    }
    return {
        "profile": profile,
        "rest_targets": rest_targets,
        "slot_split": slot_split,
        "training_slot_delta": app_settings.kv_get("training_delta_per_slot"),
    }


def _day_target_inputs(settings: dict, training: bool
                       ) -> tuple[int, int, dict[str, tuple[int, int]]]:
    """(day_kcal, day_protein, slot_deltas) for a rest or training day."""
    profile = settings["profile"]
    day_kcal = settings["rest_targets"]["rest_kcal"]
    day_protein = settings["rest_targets"]["rest_protein_g"]
    slot_deltas: dict[str, tuple[int, int]] = {}
    if training:
        day_kcal += int(profile.get("training_kcal_delta") or 0)
        day_protein += int(profile.get("training_protein_delta") or 0)
        per_slot = settings["training_slot_delta"]
        if isinstance(per_slot, dict):
            for slot in SLOTS:
                delta = per_slot.get(slot) or {}
                if isinstance(delta, dict):
                    slot_deltas[slot] = (
                        int(delta.get("kcal") or 0),
                        int(delta.get("protein_g") or 0),
                    )
    return day_kcal, day_protein, slot_deltas


def full_day_targets(settings: dict, training: bool) -> tuple[int, int]:
    """A day's total (kcal, protein_g) target with every slot planned."""
    day_kcal, day_protein, slot_deltas = _day_target_inputs(settings, training)
    totals = day_slot_targets(
        day_kcal=day_kcal, day_protein=day_protein,
        shares=settings["slot_split"], planned=SLOTS, kept={},
        slot_deltas=slot_deltas,
    )
    return totals["kcal"], totals["protein_g"]


def nutrition_totals(items) -> dict:
    """Sum the known kcal / protein_g of a day's (or week's) plan items.

    Only known values are added: an unknown (None) is never read as 0, and
    each macro counts its own known items (kcal_known, protein_known).
    count is the items that hold a meal: a recipe or free text, not an
    empty slot and not a skipped row. (meal_plan has no free text today; an
    item with free_text and unknown nutrition would count there and in
    neither known.) kcal / protein_g are None
    when no item has that value, never 0.
    """
    kcal = protein = None
    kcal_known = protein_known = count = 0
    for item in items:
        if not item or item.get("empty") or item.get("status") == "skipped":
            continue
        if item.get("recipe_id") is None and not item.get("free_text"):
            continue
        count += 1
        if item.get("kcal") is not None:
            kcal = item["kcal"] if kcal is None else kcal + item["kcal"]
            kcal_known += 1
        if item.get("protein_g") is not None:
            protein = (
                item["protein_g"] if protein is None
                else protein + item["protein_g"]
            )
            protein_known += 1
    return {"kcal": kcal, "protein_g": protein, "kcal_known": kcal_known,
            "protein_known": protein_known, "count": count}


def plan_totals(plan: dict, day_targets: dict) -> dict:
    """{"days": {day: totals + target_kcal/target_protein_g}, "week": ...}.

    day_targets: day -> (kcal, protein_g) or None. The week's target is the
    sum of the days' targets (None when no day has one).
    """
    days: dict = {}
    for day, slots in plan.items():
        target = day_targets.get(day)
        days[day] = {
            **nutrition_totals((slots or {}).values()),
            "target_kcal": target[0] if target else None,
            "target_protein_g": target[1] if target else None,
        }
    week = nutrition_totals(
        item for slots in plan.values() for item in (slots or {}).values()
    )
    for key in ("target_kcal", "target_protein_g"):
        known = [d[key] for d in days.values() if d[key] is not None]
        week[key] = sum(known) if known else None
    return {"days": days, "week": week}


def plan_week(start_iso: str, *, preserve_manual: bool = True,
              allow_repeats: bool = True) -> dict:
    """Generate proposals for the week's slots starting at start_iso (Monday).

    Days before the household's today and slots switched off in
    `planner_slots` get no pick: an existing row there is emitted as
    preserved (reason "past" / "not planned"), an empty one is omitted. No
    slot is ever emitted as None; a planned slot with nothing eligible is an
    explicit {"empty": True, "recipe_id": None, ...} item that also carries
    "excluded" (exclusion kind -> count), "considered" and a one-line
    "hint" for the largest kind.

    Each planned slot's pick is the top candidate of rank_slot(). When
    nothing is eligible but some candidates fail on rotation alone, the
    best of them is a real pick flagged "repeat": True, its first reason
    REPEAT_REASON. allow_repeats=False leaves such a slot empty, as before
    B1 step 8 (tests that pin eligibility and ranking alone use it).

    Returns:
      {"plan": {"YYYY-MM-DD": {"breakfast": {"recipe_id": ..., "name": ..., "kcal": ...}, ...}, ...},
       "targets": {"YYYY-MM-DD": day_slot_targets(..., picked=the day's
                   picks)} for today and later: each slot's kcal/protein_g
                   is the target its pick was scored against,
       "skipped": [{"date": ..., "slot": ..., "reason": ...}, ...],
       "candidates_total": N}
    """
    start = date.fromisoformat(start_iso)

    # Read all the settings up front
    target_settings = _target_settings()
    profile = target_settings["profile"]
    rest_targets = target_settings["rest_targets"]
    slot_split = target_settings["slot_split"]
    training_slot_delta = target_settings["training_slot_delta"]

    # Settings, preferences, candidates, the virtual pantry and prepared
    # lots, read once. Rotation is measured from each day being planned,
    # not from today (PlanContext.cooked_recently).
    ctx = build_plan_context(week_start=start)
    household_today = ctx.household_today
    default_servings = ctx.default_servings
    favorites = ctx.favorites
    fav_bypass = ctx.favorites_bypass
    # Real batches now, plus the surplus of each fresh pick made below,
    # usable from the next day until its shelf life ends.
    portion_lots = ctx.portion_lots
    shelf_life = ctx.shelf_life

    planner_slots = load_planner_slots()
    candidates = ctx.candidates
    candidates_by_id = {c.id: c for c in candidates}
    end_iso = (start + timedelta(days=7)).isoformat()
    existing_rows = db._conn().execute(
        "SELECT * FROM meal_plan WHERE date >= ? AND date < ?",
        (start_iso, end_iso),
    ).fetchall()
    existing = {(r["date"], r["slot"]): dict(r) for r in existing_rows}
    training_dates = {
        r["date"] for r in existing_rows if r["is_training_day"]
    }
    plan: dict = {}
    day_targets: dict = {}
    skipped: list[dict] = []
    conflicts: list[dict] = []
    used_today: dict[str, set[int]] = {}   # avoid same recipe twice in one day
    # `planned_so_far` GROWS as we plan: once recipe X is planned for
    # Monday it is in `planned_so_far`, so it won't be picked again
    # Tuesday/Wednesday/etc. (rank_slot adds the rotation window of each
    # day). This is the missing-feature side of the rotation rule. (#4)
    planned_so_far: set[int] = set()

    # B1 step 9: the virtual pantry is first depleted by the week's kept
    # future rows (preserved, manual, locked; today and later; still
    # planned, so not cooked, skipped or substituted), in date and slot
    # order, before any fresh pick is ranked. A kept row that real prepared
    # lots cover on its day eats those portions instead (B1 step 12 fix):
    # they are drawn here, so no pick is offered portions a kept row will
    # eat. Past rows draw nothing: a cooked one already left the real
    # pantry.
    for day_offset in range(7):
        d = start + timedelta(days=day_offset)
        if d < household_today:
            continue
        for slot in SLOTS:
            current = existing.get((d.isoformat(), slot))
            if (
                _keep_reason(
                    current, past=False,
                    planned=slot in planner_slots[DAY_OF_WEEK[d.weekday()]],
                    preserve_manual=preserve_manual,
                )
                and current["status"] == "planned"
                and current["recipe_id"] is not None
            ):
                ctx.take_row(
                    d, current["recipe_id"], float(current["servings"] or 1)
                )

    for day_offset in range(7):
        d = start + timedelta(days=day_offset)
        diso = d.isoformat()
        dow = DAY_OF_WEEK[d.weekday()]
        used_today[diso] = set()
        plan[diso] = {}
        past = d < household_today
        planned_slots = frozenset() if past else planner_slots[dow]

        # What each slot keeps before any pick is made. No side effects
        # here: the rotation sets still grow in slot order below, as before.
        kept_items: dict[str, dict] = {}
        for slot in SLOTS:
            current = existing.get((diso, slot))
            preserve_reason = _keep_reason(
                current, past=past, planned=slot in planned_slots,
                preserve_manual=preserve_manual,
            )
            if not preserve_reason:
                continue
            recipe = candidates_by_id.get(current["recipe_id"])
            kept_items[slot] = {
                "recipe_id": current["recipe_id"],
                "name": recipe.name if recipe else None,
                # None (JSON null) when unknown, never 0.
                **_item_nutrition(recipe, float(current["servings"] or 1)),
                "servings": float(current["servings"] or 1),
                "is_training_day": diso in training_dates,
                "preserved": True,
                "preserve_reason": preserve_reason,
                "status": current["status"],
            }

        # Per-slot kcal/protein targets: switched-off slots' shares spread
        # over the planned ones [owner O8], kept rows balanced out, and each
        # fresh pick's error carried to the day's later slots (step 10).
        targets = None
        target_args: dict = {}
        picked_today: dict[str, tuple[Optional[int], Optional[int]]] = {}
        if not past:
            day_kcal, day_protein, slot_deltas = _day_target_inputs(
                target_settings, diso in training_dates
            )
            target_args = dict(
                day_kcal=day_kcal, day_protein=day_protein,
                shares=slot_split, planned=planned_slots,
                # A skipped row was not eaten: it keeps its slot (no pick
                # there) but brings 0, so the day's other meals make up
                # its share. Its recipe's nutrition is not a kept amount.
                kept={
                    slot: (
                        (0, 0) if item["status"] == "skipped"
                        else (item["kcal"], item["protein_g"])
                    )
                    for slot, item in kept_items.items()
                },
                slot_deltas=slot_deltas,
            )
            targets = day_slot_targets(**target_args)
            day_targets[diso] = targets

        for slot in SLOTS:
            if slot in kept_items:
                plan[diso][slot] = kept_items[slot]
                current = existing[(diso, slot)]
                preserve_reason = kept_items[slot]["preserve_reason"]
                conflicts.append({
                    "date": diso,
                    "slot": slot,
                    "reason": preserve_reason,
                })
                if current["recipe_id"]:
                    used_today[diso].add(current["recipe_id"])
                    planned_so_far.add(current["recipe_id"])
                continue
            if slot not in planned_slots or targets is None:
                # A past day or a switched-off slot with no row: omitted,
                # never None (commit would clear the slot).
                continue
            ranking = rank_slot(
                ctx, d, slot,
                target_kcal=targets["slots"][slot]["kcal"],
                target_protein=targets["slots"][slot]["protein_g"],
                planned_this_week=planned_so_far,
                used_today=used_today[diso],
                allow_repeat=allow_repeats,
            )
            pick = ranking.best

            if pick is None:
                # An explicit empty item, never None: commit clears the slot
                # only on this marker (a replaceable row there is removed,
                # as before). It says why: the count of candidates per
                # exclusion kind and a hint for the largest.
                plan[diso][slot] = {
                    "recipe_id": None,
                    "name": None,
                    "kcal": None,
                    "protein_g": None,
                    "empty": True,
                    "reason": NO_ELIGIBLE_REASON,
                    "excluded": ranking.excluded_by_kind(),
                    "considered": ranking.considered,
                    "hint": ranking.hint(),
                    "is_training_day": diso in training_dates,
                    "preserved": False,
                }
                skipped.append(
                    {"date": diso, "slot": slot, "reason": NO_ELIGIBLE_REASON}
                )
            else:
                best = pick.candidate
                uses_prepared = pick.using_prepared
                plan[diso][slot] = {
                    "recipe_id": best.id, "name": best.name,
                    # None (JSON null) when unknown, never 0.
                    **_item_nutrition(best, default_servings),
                    "servings": default_servings,
                    "uses_prepared": uses_prepared,
                    # The repeat flag and an exception reason go first so
                    # the 4-reason cap can never hide them.
                    "reasons": pick.reasons(favorite=best.id in favorites),
                    "is_training_day": diso in training_dates,
                    "preserved": False,
                    "score": round(pick.score, 3),
                }
                if pick.repeat:
                    plan[diso][slot]["repeat"] = True
                # Day balance (B1 step 10): this pick's error, against its
                # slot's running target (the one it was just scored on,
                # before the 0 floor), moves the day's later targets. A
                # prepared portion or a repeat counts like any pick; an
                # unknown macro moves nothing; an empty slot holds no meal
                # and moves nothing. Earlier slots' targets are unchanged,
                # so the day's final targets are the ones each pick was
                # scored against.
                picked_today[slot] = (
                    plan[diso][slot]["kcal"], plan[diso][slot]["protein_g"]
                )
                targets = day_slot_targets(**target_args, picked=picked_today)
                day_targets[diso] = targets
                used_today[diso].add(best.id)
                if uses_prepared:
                    portion_lots[best.id].draw(d, default_servings)
                else:
                    # Then each fresh pick, repeats included, claims its
                    # batch from the virtual pantry as it is made.
                    ctx.claim(best, d, default_servings)
                    # The surplus of this fresh cook: usable from d + 1,
                    # expiring on d + prepared_shelf_life_days. Picks are
                    # only made from today on, so no virtual lot starts in
                    # the past; kept rows (a past one included) add none.
                    portion_lots.setdefault(best.id, prepared.Lots()).add_fresh(
                        d,
                        max(0.0, best.yield_servings - default_servings),
                        shelf_life=shelf_life,
                    )
                # Lock this recipe out of further days within the rotation
                # window unless it's a favorite and bypass mode allows it.
                if (
                    not plan[diso][slot]["uses_prepared"]
                    and not (best.id in favorites and fav_bypass == "always")
                ):
                    planned_so_far.add(best.id)

    return {
        "plan": plan,
        "targets": day_targets,
        # Day and week kcal / protein_g of the plan's items (known values
        # only) against the targets: today and later from "targets", a
        # past day from the day's full target.
        "totals": plan_totals(plan, {
            day: (
                (day_targets[day]["kcal"], day_targets[day]["protein_g"])
                if day in day_targets
                else full_day_targets(target_settings, day in training_dates)
            )
            for day in plan
        }),
        # The household date the plan was made on: which days were past
        # and which picks lent prepared portions depend on it, so commit
        # refuses the proposal once the date has changed.
        "planned_on": household_today.isoformat(),
        "skipped": skipped,
        "conflicts": conflicts,
        "candidates_total": len(candidates),
        "preserve_manual": preserve_manual,
        "training_dates": sorted(training_dates),
    }


def plan_version(start_iso: str) -> int:
    row = db._conn().execute(
        "SELECT version FROM plan_weeks WHERE start_date = ?", (start_iso,)
    ).fetchone()
    return int(row["version"]) if row else 0


def create_proposal(start_iso: str, *, preserve_manual: bool | None = None) -> dict:
    if preserve_manual is None:
        preserve_manual = bool(app_settings.kv_get("planner_preserve_manual"))
    version_before = plan_version(start_iso)
    proposal = plan_week(start_iso, preserve_manual=preserve_manual)
    version_after = plan_version(start_iso)
    if version_after != version_before:
        raise PlanConflictError("week changed while the proposal was being generated")
    proposal_id = secrets.token_urlsafe(24)
    expected_version = version_after
    now = datetime.now(timezone.utc)
    with db.tx() as c:
        version_row = c.execute(
            "SELECT version FROM plan_weeks WHERE start_date = ?", (start_iso,)
        ).fetchone()
        locked_version = int(version_row["version"]) if version_row else 0
        if locked_version != expected_version:
            raise PlanConflictError(
                "week changed while the proposal was being generated"
            )
        c.execute(
            "DELETE FROM plan_proposals WHERE expires_at < ?", (now.isoformat(),)
        )
        c.execute(
            "INSERT INTO plan_proposals "
            "(id, start_date, expected_version, payload_json, created_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                proposal_id,
                start_iso,
                expected_version,
                json.dumps(proposal),
                now.isoformat(),
                (now + timedelta(minutes=15)).isoformat(),
            ),
        )
    return {
        **proposal,
        "proposal_id": proposal_id,
        "expected_version": expected_version,
        "start": start_iso,
    }


def commit_proposal(proposal_id: str, expected_version: int) -> dict:
    """Commit one unexpired proposal if the saved week has not changed."""
    now = datetime.now(timezone.utc).isoformat()
    with db.tx() as c:
        row = c.execute(
            "SELECT * FROM plan_proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        if not row or row["expires_at"] < now:
            raise ProposalError("proposal expired; generate a new one")
        if int(row["expected_version"]) != int(expected_version):
            raise ProposalError("proposal version does not match")
        version_row = c.execute(
            "SELECT version FROM plan_weeks WHERE start_date = ?",
            (row["start_date"],),
        ).fetchone()
        current_version = int(version_row["version"]) if version_row else 0
        if current_version != int(expected_version):
            raise PlanConflictError("week changed since this proposal was generated")

        proposal = json.loads(row["payload_json"])
        # Made on another household date (before midnight, or an older
        # payload without the date): "today" may have become past after it
        # already lent prepared portions to later picks. Stale, as expired.
        if proposal.get("planned_on") != clock.today_iso():
            raise ProposalError("proposal expired; generate a new one")
        preserve_manual = bool(proposal.get("preserve_manual"))
        training_dates = set(proposal.get("training_dates") or [])
        written = 0
        cleared = 0
        # The past is never written or cleared, whatever the payload says
        # (plan_week emits no pick there; this guards the write itself).
        # Only an explicit {"empty": True} item clears a slot: a missing or
        # None item (an omitted slot) leaves the row as it is.
        today_iso = clock.today_iso()
        for day, slots in proposal["plan"].items():
            if day < today_iso:
                continue
            for slot, item in slots.items():
                if not item or item.get("preserved"):
                    continue
                if not item.get("empty") and item.get("recipe_id") is None:
                    continue
                existing = c.execute(
                    "SELECT * FROM meal_plan WHERE date = ? AND slot = ?",
                    (day, slot),
                ).fetchone()
                replaceable = (
                    not existing
                    or (
                        existing["status"] != "cooked"
                        and not existing["locked"]
                        and (
                            existing["origin"] == "planner"
                            or not preserve_manual
                            or existing["recipe_id"] is None
                        )
                    )
                )
                if not replaceable:
                    raise PlanConflictError(f"conflict at {day} {slot}")
                if item.get("empty"):
                    if existing:
                        c.execute(
                            "DELETE FROM meal_plan WHERE date = ? AND slot = ?",
                            (day, slot),
                        )
                        cleared += 1
                    continue
                training = 1 if day in training_dates else 0
                c.execute(
                    "INSERT INTO meal_plan "
                    "(date, slot, recipe_id, servings, status, cooked_at, "
                    " is_training_day, origin, locked, version) "
                    "VALUES (?, ?, ?, ?, 'planned', NULL, ?, 'planner', 0, 1) "
                    "ON CONFLICT(date, slot) DO UPDATE SET "
                    "recipe_id = excluded.recipe_id, servings = excluded.servings, "
                    "status = 'planned', cooked_at = NULL, "
                    "is_training_day = excluded.is_training_day, origin = 'planner', "
                    "locked = 0, version = meal_plan.version + 1",
                    (
                        day,
                        slot,
                        item["recipe_id"],
                        item.get("servings") or 1,
                        training,
                    ),
                )
                written += 1

        # A training flag is a property of the date, not whichever slot was
        # edited first. Keep every surviving row in sync and retain one
        # replaceable placeholder only when a training date has no meals.
        for day in proposal["plan"]:
            if day < today_iso:
                continue
            training = 1 if day in training_dates else 0
            c.execute(
                "UPDATE meal_plan SET is_training_day = ? WHERE date = ?",
                (training, day),
            )
            if training and not c.execute(
                "SELECT 1 FROM meal_plan WHERE date = ? LIMIT 1", (day,)
            ).fetchone():
                c.execute(
                    "INSERT INTO meal_plan "
                    "(date, slot, recipe_id, servings, status, is_training_day, "
                    " origin, locked, version) "
                    "VALUES (?, 'snack', NULL, 1, 'planned', 1, 'planner', 0, 1)",
                    (day,),
                )

        new_version = current_version + 1
        c.execute(
            "INSERT INTO plan_weeks (start_date, version, updated_at) "
            "VALUES (?, ?, ?) ON CONFLICT(start_date) DO UPDATE SET "
            "version = excluded.version, updated_at = excluded.updated_at",
            (row["start_date"], new_version, now),
        )
        c.execute("DELETE FROM plan_proposals WHERE id = ?", (proposal_id,))
    return {
        "saved": written,
        "cleared": cleared,
        "version": new_version,
        "start": row["start_date"],
        "skipped": proposal.get("skipped", []),
    }


def list_week(start_iso: str) -> dict:
    """Return the saved plan for the 7 days from start_iso.

    day -> slot -> cell; each cell's kcal / protein_g is the recipe's
    per-serving value times the row's servings, None when unknown.
    week_totals() gives the day and week totals of the same cells.
    """
    start = date.fromisoformat(start_iso)
    end = (start + timedelta(days=7)).isoformat()
    rows = db._conn().execute(
        "SELECT mp.*, r.name AS recipe_name, r.kcal AS recipe_kcal, "
        "r.protein_g AS recipe_protein, r.servings AS recipe_servings "
        "FROM meal_plan mp LEFT JOIN recipes r ON r.id = mp.recipe_id "
        "WHERE mp.date >= ? AND mp.date < ?",
        (start.isoformat(), end),
    ).fetchall()
    plan: dict = {(start + timedelta(days=i)).isoformat(): {} for i in range(7)}
    for r in rows:
        plan[r["date"]][r["slot"]] = {
            "recipe_id": r["recipe_id"], "name": r["recipe_name"],
            # None (JSON null) when the recipe's kcal is unknown or the row
            # has no recipe, never 0.
            "kcal": (
                None if r["recipe_kcal"] is None
                else int(float(r["recipe_kcal"]) * float(r["servings"] or 1))
            ),
            "protein_g": (
                None if r["recipe_protein"] is None
                else int(float(r["recipe_protein"]) * float(r["servings"] or 1))
            ),
            "status": r["status"], "is_training_day": bool(r["is_training_day"]),
            "servings": float(r["servings"] or 1),
            "recipe_servings": float(r["recipe_servings"] or 1),
            "prepared_portions": (
                prepared.available(int(r["recipe_id"]))
                if r["recipe_id"] else 0
            ),
            "locked": bool(r["locked"]),
            "origin": r["origin"],
            "version": int(r["version"]),
        }
    return plan


def week_totals(start_iso: str, plan: Optional[dict] = None) -> dict:
    """The day and week totals for list_week(start_iso), with targets.

    Same shape as plan_week's "totals". A day's target is the profile's
    daily target (plus the training deltas when a row of that day is marked
    a training day). Pass plan to reuse an already listed week.
    """
    plan = list_week(start_iso) if plan is None else plan
    settings = _target_settings()
    return plan_totals(plan, {
        day: full_day_targets(
            settings,
            any(cell["is_training_day"] for cell in slots.values()),
        )
        for day, slots in plan.items()
    })


# --- Swap (B1 step 12) -------------------------------------------------------
#
# GET /api/plan/<date>/<slot>/alternatives lists the best candidates for one
# slot of the COMMITTED week, through rank_slot, so the alternatives obey
# exactly the planner's eligibility (allergies and their per-recipe
# exceptions, dislikes, equipment, time, slot, rotation, the favourite
# cap). Choosing one is the existing PATCH /api/plan/<date>/<slot>
# (meal_service.patch_slot: origin "manual", row and week version bumped).

SWAP_ALTERNATIVES = 5   # how many alternatives Swap lists (a design parameter)
PAST_SWAP_MESSAGE = "past days can't be swapped"
COOKED_SWAP_MESSAGE = "undo the cooked meal before swapping it"
SLOT_OFF_SWAP_MESSAGE = "this slot is not planned on that day"


class SwapError(UserMessage, ValueError):
    """A slot Swap refuses to list alternatives for; field names the part
    of the request at fault ("date" or "slot")."""

    def __init__(self, message: str, *, field: str = "date") -> None:
        super().__init__(message)
        self.field = field


def swap_alternatives(day_iso: str, slot: str, *,
                      limit: int = SWAP_ALTERNATIVES) -> dict:
    """The best `limit` alternatives for one slot of the committed week.

    Context: build_plan_context for the Monday-to-Sunday week holding the
    day, with the household's today read once.

    The committed week is taken as it stands; every row other than the one
    being swapped is a kept row, as plan_week treats a preserved one:
    * prepared portions and the virtual pantry: each other row from today
      on that is still planned and has a recipe, in date and slot order,
      before ranking (ctx.take_row, the PlanContext order), eats real
      prepared portions when the real lots cover it that day (drawn, all
      or nothing, as get_shopping allocates them), else claims its fresh
      cook from the virtual pantry;
    * planned_this_week: the recipes of the week's other rows (rotation);
    * used_today: the recipes of the day's other rows, plus the slot's own
      current recipe, so it is never offered back (it is not counted in
      "excluded" or "considered");
    * target: day_slot_targets for the day with the day's other rows as
      kept rows (a skipped one brings 0, a row without a recipe holds no
      meal) and the swapped slot planned even when `planner_slots` has it
      switched off. This is the balanced target plan_week scores against
      when the day's other rows are preserved; when they are replaceable
      planner picks, plan_week would re-pick them, which a swap never does.

    Repeats follow rank_slot (allow_repeat): the eligible candidates when
    there is at least one, never padded with repeats; when none is
    eligible, those failing on rotation alone, flagged "repeat" with
    REPEAT_REASON first. The favourite once-a-week cap wins over a repeat.
    Prepared portions: real prepared lots (prepared.real_lots) less what
    the committed rows take above; a candidate the rest covers that day is
    listed as using it, as rank_slot does. Committed rows add no virtual
    lots (no leftovers of their fresh cooks), as kept rows in plan_week.

    Each alternative's kcal / protein_g are for the servings the row will
    have once PATCH sets the recipe (the row's own servings, or 1 for a
    new row), None when unknown; scores use default_servings, as plan_week.

    Raises SwapError for a past day, a cooked row, or a switched-off slot
    with no row. ValueError for a malformed date or an unknown slot.
    """
    if slot not in SLOTS:
        raise ValueError("invalid slot")
    day = date.fromisoformat(day_iso)
    today = clock.today()
    if day < today:
        raise SwapError(PAST_SWAP_MESSAGE)
    monday = day - timedelta(days=day.weekday())
    rows = {
        (r["date"], r["slot"]): dict(r)
        for r in db._conn().execute(
            "SELECT * FROM meal_plan WHERE date >= ? AND date < ?",
            (monday.isoformat(), (monday + timedelta(days=7)).isoformat()),
        ).fetchall()
    }
    current = rows.pop((day.isoformat(), slot), None)
    if current and current["status"] == "cooked":
        raise SwapError(COOKED_SWAP_MESSAGE, field="slot")
    dow = DAY_OF_WEEK[day.weekday()]
    planned_slots = load_planner_slots()[dow]
    if current is None and slot not in planned_slots:
        raise SwapError(SLOT_OFF_SWAP_MESSAGE, field="slot")

    ctx = build_plan_context(today, week_start=monday)
    by_id = {c.id: c for c in ctx.candidates}

    # Prepared portions, then the virtual pantry: the week's other future
    # planned rows, in date and slot order (rows holds no swapped row).
    for key in sorted(rows, key=lambda k: (k[0], SLOTS.index(k[1]))):
        row = rows[key]
        if (
            key[0] >= today.isoformat()
            and row["status"] == "planned"
            and row["recipe_id"] is not None
        ):
            ctx.take_row(date.fromisoformat(key[0]), row["recipe_id"],
                         float(row["servings"] or 1))

    planned_this_week = {
        row["recipe_id"] for row in rows.values()
        if row["recipe_id"] is not None
    }
    day_rows = {
        s: row for (d, s), row in rows.items() if d == day.isoformat()
    }
    used_today = {
        row["recipe_id"] for row in day_rows.values()
        if row["recipe_id"] is not None
    }
    current_id = current["recipe_id"] if current else None
    # The slot's own recipe is never an alternative. Through used_today, so
    # rank_slot's repeat rule still sees "nothing else is eligible".
    hide_current = current_id is not None and current_id not in used_today
    if current_id is not None:
        used_today = used_today | {current_id}

    # The slot's target: the day's other rows kept (skipped ones bring 0,
    # as in plan_week), this slot planned.
    settings = _target_settings()
    training = any(
        row["is_training_day"] for row in day_rows.values()
    ) or bool(current and current["is_training_day"])
    day_kcal, day_protein, slot_deltas = _day_target_inputs(settings, training)
    kept = {}
    for s, row in day_rows.items():
        if row["recipe_id"] is None:
            continue
        if row["status"] == "skipped":
            kept[s] = (0, 0)
        else:
            nutrition = _item_nutrition(
                by_id.get(row["recipe_id"]), float(row["servings"] or 1)
            )
            kept[s] = (nutrition["kcal"], nutrition["protein_g"])
    targets = day_slot_targets(
        day_kcal=day_kcal, day_protein=day_protein,
        shares=settings["slot_split"],
        planned=frozenset(planned_slots) | {slot},
        kept=kept, slot_deltas=slot_deltas,
    )
    target_kcal = targets["slots"][slot]["kcal"]
    target_protein = targets["slots"][slot]["protein_g"]

    ranking = rank_slot(
        ctx, day, slot,
        target_kcal=target_kcal, target_protein=target_protein,
        planned_this_week=planned_this_week, used_today=used_today,
        allow_repeat=True,
    )
    excluded = dict(ranking.excluded)
    considered = ranking.considered
    if hide_current and current_id in by_id:
        considered -= 1
        excluded[SAME_DAY_REASON] -= 1
        if not excluded[SAME_DAY_REASON]:
            del excluded[SAME_DAY_REASON]
    shown = SlotRanking(
        slot=slot, time_budget=ranking.time_budget, considered=considered,
        ranked=ranking.ranked, excluded=excluded, repeat=ranking.repeat,
    )

    servings = float(current["servings"] or 1) if current else 1.0
    alternatives = []
    for ranked in ranking.ranked[:max(0, limit)]:
        c = ranked.candidate
        alternatives.append({
            "recipe_id": c.id,
            "name": c.name,
            **_item_nutrition(c, servings),
            "servings": servings,
            "total_time_min": c.total_time_min,
            "uses_prepared": ranked.using_prepared,
            "repeat": ranked.repeat,
            "reasons": ranked.reasons(favorite=c.id in ctx.favorites),
            "score": round(ranked.score, 3),
        })
    return {
        "date": day.isoformat(),
        "slot": slot,
        "current": (
            {
                "recipe_id": current_id,
                "name": by_id[current_id].name if current_id in by_id else None,
                "status": current["status"],
                "version": int(current["version"]),
            }
            if current else None
        ),
        "target": {"kcal": target_kcal, "protein_g": target_protein},
        "alternatives": alternatives,
        "repeat": ranking.repeat,
        "excluded": shown.excluded_by_kind(),
        "considered": considered,
        "hint": None if alternatives else shown.hint(),
    }
