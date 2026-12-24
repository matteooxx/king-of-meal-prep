"""Resolve "<qty> <unit> <name>" → macros.

The user types ingredient lines in plain language. We:
  1. Parse the line into qty + unit + name.
  2. Look up the name in nutrition.db (USDA preferred, OFF fallback).
  3. Convert the per-100g macros to per-quantity, accounting for unit
     (g/ml/tbsp/cup/piece). Volume → mass uses density approximations from
     a small table; pieces use a typical-piece-mass table.

If the lookup misses, returns None for macros and the caller (the recipe
save endpoint) falls back to manual entry.

Public surface:
  parse_line("400 g chicken thigh") -> ParsedIngredient
  resolve(ParsedIngredient) -> dict with macros + ingredient_key (or no macros if miss)
  resolve_by_ean(ean) -> dict | None
  known_grams(quantity, unit, name) -> float | None   grams without a guess
  food_en_exact / food_en_candidates / food_en_off_exact / closest_food
      the AI fill pass's dataset matching (nutrition/ai_fill.py)
  food_en_options(name) -> list[Row]   the numbered option list the AI picks from
  household_grams(quantity, unit, name, food_en) -> float | None
      spoon/glass/cup grams with a known density (HOUSEHOLD_ML, food_en_density)
"""
from __future__ import annotations

import logging
import math
import os
import re
import sqlite3
from dataclasses import dataclass, field
from itertools import combinations
from types import MappingProxyType
from typing import Optional

import config

log = logging.getLogger("king-of-meal-prep.nutrition")


# ---- unit normalization ----------------------------------------------------

# Mass conversions to grams
MASS_UNITS = {
    "g": 1, "gram": 1, "grams": 1,
    "mg": 0.001, "milligram": 0.001, "milligrams": 0.001,
    "kg": 1000, "kilo": 1000, "kilos": 1000, "kilogram": 1000, "kilograms": 1000,
    "oz": 28.35, "ounce": 28.35, "ounces": 28.35,
    "lb": 453.6, "lbs": 453.6, "pound": 453.6, "pounds": 453.6,
}

# Volume conversions to ml
VOLUME_UNITS = {
    "ml": 1, "milliliter": 1, "milliliters": 1, "millilitre": 1, "millilitres": 1,
    "l": 1000, "liter": 1000, "liters": 1000, "litre": 1000, "litres": 1000,
    "tsp": 5, "teaspoon": 5, "teaspoons": 5,
    "tbsp": 15, "tablespoon": 15, "tablespoons": 15,
    "cup": 240, "cups": 240,
    "fl oz": 29.57, "floz": 29.57,
    "pint": 473, "pints": 473,
    "quart": 946, "quarts": 946,
    "gallon": 3785,
}

COUNT_UNITS = {
    "piece", "pieces", "pc", "pcs", "item", "items", "each", "x",
}

PROFILE_MACROS = (
    ("kcal_100g", "kcal"),
    ("protein_100g", "protein_g"),
    ("carbs_100g", "carbs_g"),
    ("fat_100g", "fat_g"),
    ("fiber_100g", "fiber_g"),
)

# Approximate density (g/ml) for volume → mass conversion. Default 1.0 (water).
# Only the most common cooking ingredients; unknown lookups fall through to 1.0.
DENSITY_G_PER_ML = {
    "olive oil": 0.92, "vegetable oil": 0.92, "oil": 0.92, "butter": 0.95,
    "honey": 1.42, "milk": 1.03, "cream": 0.99, "yogurt": 1.04,
    "flour": 0.59, "sugar": 0.85, "rice": 0.85, "pasta": 0.40,
    "salt": 1.20, "pepper": 0.50,
}

# Typical mass per "piece" for items often sold/measured by count.
# Extended via the resolver as we encounter new produce.
TYPICAL_PIECE_G = {
    "egg": 50, "eggs": 50,
    "garlic clove": 4, "garlic cloves": 4,
    "clove garlic": 4, "cloves garlic": 4, "clove": 4, "cloves": 4,
    "onion": 150, "onions": 150,
    "tomato": 120, "tomatoes": 120,
    "potato": 175, "potatoes": 175,
    "lemon": 60, "lemons": 60, "lime": 50, "limes": 50,
    "carrot": 60, "carrots": 60,
    "apple": 180, "apples": 180,
    "banana": 120, "bananas": 120,
    "orange": 130, "oranges": 130,
    "bell pepper": 120, "pepper": 120, "peppers": 120,
}

PIECE_NAME_MODIFIERS = {
    "small", "medium", "large", "extra", "red", "green", "yellow", "white",
    "brown", "sweet", "ripe", "peeled",
}


@dataclass
class ParsedIngredient:
    raw: str
    quantity: Optional[float]
    unit: Optional[str]
    name: str
    name_normalized: str = field(default="")


# Regex: optional "1/2" or "1.5" or "1" qty, optional unit, then the name.
# Supports "1 1/2 cups flour" via the alt branch.
_QTY = r"(?P<qty>\d+(?:\s+\d+/\d+)?|\d*\.\d+|\d+/\d+|\d+)"
_UNITS_ALT = "|".join(
    re.escape(u)
    for u in sorted(
        set(MASS_UNITS) | set(VOLUME_UNITS) | COUNT_UNITS,
        key=len,
        reverse=True,
    )
)
_LINE_RE = re.compile(
    rf"^\s*{_QTY}\s*(?P<unit>{_UNITS_ALT})?\s+(?P<name>.+?)\s*$",
    re.IGNORECASE,
)


def _parse_qty(s: str) -> Optional[float]:
    s = s.strip()
    if " " in s:
        whole, frac = s.split()
        if "/" in frac:
            n, d = frac.split("/")
            return float(whole) + float(n) / float(d)
    if "/" in s:
        n, d = s.split("/")
        return float(n) / float(d)
    try:
        return float(s)
    except ValueError:
        return None


def parse_line(line: str) -> ParsedIngredient:
    """Best-effort parse of a single ingredient line. Always returns a result;
    falls back to {qty: None, unit: None, name: <full line>} on no match."""
    m = _LINE_RE.match(line)
    if not m:
        name = line.strip()
        return ParsedIngredient(raw=line, quantity=None, unit=None,
                                name=name, name_normalized=_normalize_name(name))
    qty = _parse_qty(m.group("qty")) if m.group("qty") else None
    unit = (m.group("unit") or "").lower() or None
    name = m.group("name").strip()
    return ParsedIngredient(
        raw=line, quantity=qty, unit=unit, name=name,
        name_normalized=_normalize_name(name),
    )


def _normalize_name(name: str) -> str:
    """Lowercase + strip leading articles / parentheticals so 'Chicken Thigh
    (boneless)' and 'chicken thigh' both lookup the same."""
    s = name.lower()
    s = re.sub(r"\([^()]*\)", " ", s)
    s = re.sub(r"\b(of|the|a|an|some|fresh|chopped|diced|sliced|minced|ground|whole|raw)\b", " ", s)
    s = re.sub(r"[,]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


# ---- DB lookup -------------------------------------------------------------

_local = None

def _conn() -> sqlite3.Connection:
    """Per-thread connection to the nutrition.db file. Reuse across calls so
    a recipe-save with N ingredients doesn't open N connections."""
    global _local
    import threading
    if _local is None:
        _local = threading.local()
    c = getattr(_local, "conn", None)
    try:
        stat = os.stat(config.NUTRITION_DB)
        signature = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
    except OSError as exc:
        raise sqlite3.OperationalError(str(exc)) from exc
    if c is not None and getattr(_local, "signature", None) != signature:
        c.close()
        c = None
    if c is None:
        uri = f"file:{config.NUTRITION_DB}?mode=ro&immutable=1"
        c = sqlite3.connect(
            uri, uri=True, timeout=5.0, check_same_thread=False
        )
        c.row_factory = sqlite3.Row
        _local.conn = c
        _local.signature = signature
    return c


def close_thread_conn() -> None:
    global _local
    if _local is None:
        return
    c = getattr(_local, "conn", None)
    if c is not None:
        c.close()
    _local.conn = None
    _local.signature = None


def _like_pattern(value: str) -> str:
    """Escape user-controlled text for a LIKE expression with ESCAPE '\\'."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _lookup_name(name: str) -> Optional[tuple[sqlite3.Row, str]]:
    """Best-match by name, USDA preferred over OFF, exact > prefix > all-words.

    USDA ingredient names are 'Chicken, broilers or fryers, dark meat, thigh,
    meat only, raw'. Searching for 'chicken thigh' must match those rows even
    though the words aren't adjacent. So the all-words branch ANDs LIKE clauses
    per token, then orders by name length (shortest = most generic = best
    match for a casual query like 'chicken thigh').
    """
    if not name:
        return None
    try:
        c = _conn()
    except sqlite3.OperationalError:
        log.warning("nutrition.db unavailable at %s", config.NUTRITION_DB)
        return None
    # Every query here must be able to use an index: the dataset holds about
    # 800k rows, and a full scan costs about 0.5 s on the NAS (Save waited a
    # minute on 4.1.0). Callers pass `name` already lowercased (by
    # _normalize_name or str.lower()). Without ICU, SQLite's LOWER(), NOCASE
    # and LIKE all fold ASCII letters only, so `name = ? COLLATE NOCASE` and
    # `name LIKE ?` match exactly the rows `LOWER(name) = ?` and
    # `LOWER(name) LIKE ?` matched, but they can search
    # idx_ingredients_source_name (and idx_ingredients_name) where LOWER()
    # forced a scan. Each query is one source at a time, USDA first, which
    # is what the old `ORDER BY (source = 'usda') DESC` did. Ties end on
    # rowid: the old scans read rows in rowid order and kept the first of
    # equal rows, an index reads them in name order.
    try:
        # Exact match (case-insensitive), USDA first
        for src in ("usda", "off"):
            r = c.execute(
                "SELECT * FROM ingredients "
                "WHERE name = ? COLLATE NOCASE AND source = ? "
                "ORDER BY rowid LIMIT 1",
                (name, src),
            ).fetchone()
            if r:
                return r, "exact_name"
        # Prefix match (USDA only — OFF prefixes are too noisy). SQLite turns
        # the LIKE prefix into an index range (the LIKE optimization).
        r = c.execute(
            "SELECT * FROM ingredients "
            "WHERE name LIKE ? ESCAPE '\\' AND source='usda' "
            "ORDER BY LENGTH(name), rowid LIMIT 1",
            (_like_pattern(name) + "%",),
        ).fetchone()
        if r:
            return r, "name_prefix"
        # All-words match (each token must appear, in any order). USDA first;
        # tokens like 'raw' / 'cooked' / 'meat only' are the differentiator
        # but we don't require them — order by shortest name.
        tokens = [t for t in name.split() if len(t) > 2]
        if tokens:
            where = " AND ".join(
                "name LIKE ? ESCAPE '\\'" for _ in tokens
            )
            params = [f"%{_like_pattern(t.lower())}%" for t in tokens]
            # Match the user's casual intent ("400 g chicken thigh" means raw
            # meat, not e.g. skin or feet). Order by:
            #   1. USDA before OFF
            #   2. Penalize cuts the user almost certainly didn't mean (skin,
            #      fat, feet, neck, gizzard, liver, heart) — these can be at
            #      the right name length but very different macros.
            #   3. Prefer 'raw' since macros change a lot when cooked.
            #   4. Shortest name (most generic match).
            # SQLite has no REGEXP by default; chain LIKEs into one CASE expr.
            noise_words = ["skin", "fat", "feet", "neck", "gizzard", "liver",
                           "heart", "gravy", "broth", "spread"]
            noise_clause = " OR ".join(
                f"LOWER(name) LIKE '%{w}%'" for w in noise_words
            )
            # USDA reads only the USDA rows of the source index.
            sql = (
                f"SELECT * FROM ingredients WHERE {where} AND source = ? "
                f"ORDER BY "
                f"  CASE WHEN ({noise_clause}) THEN 1 ELSE 0 END, "
                f"  CASE WHEN LOWER(name) LIKE '%raw%' THEN 0 ELSE 1 END, "
                f"  LENGTH(name), rowid "
                f"LIMIT 1"
            )
            for src in ("usda", "off"):
                r = c.execute(sql, [*params, src]).fetchone()
                if r:
                    return r, "all_words"
            # Each token is a substring of `name`, so a row containing `name`
            # contains every token: the substring query below cannot find
            # what this one did not. Skip its two scans.
            return None
        # Final substring fallback (names with no token over 2 characters)
        for src in ("usda", "off"):
            r = c.execute(
                "SELECT * FROM ingredients "
                "WHERE name LIKE ? ESCAPE '\\' AND source = ? "
                "ORDER BY LENGTH(name), rowid LIMIT 1",
                ("%" + _like_pattern(name) + "%", src),
            ).fetchone()
            if r:
                return r, "name_substring"
        return None
    finally:
        # Do NOT close — connection is thread-local + reused across calls.
        pass


# ---- AI fill pass: dataset matching for English base-food names ----------
#
# nutrition/ai_fill.py maps each ingredient line to an English base-food
# name (food_en) and asks these functions for the dataset row whose numbers
# to store. A read-only trial on the production dataset (2026-12-23) showed
# that "shortest name holding the words" stores wrong foods under a USDA
# label ("water" -> "Watermelon, raw", "almonds" -> "Oil, almond"), so:
#   1. food_en_exact: a USDA row with the exact name is taken as it is;
#   2. otherwise the fill pass asks the AI for an estimate per 100 g, and
#      closest_food picks, among food_en_candidates (USDA rows holding every
#      query word as a whole word, in a fixed heuristic order), the one
#      closest to that estimate, when it is close enough;
#   3. otherwise food_en_off_exact (an OFF row with the exact name), only
#      when it is close enough to the estimate too.
# A row counts only with kcal, protein, carbs and fat per 100 g (fiber may
# be missing): many OFF rows hold a name and no numbers; a row whose numbers
# are not finite and >= 0 (text kept by REAL affinity, a negative value) is
# never close (usable_numbers in _close), and the fill pass takes an exact
# USDA row only with usable numbers. These functions let sqlite3.Error
# through (a missing, empty or broken nutrition.db): the fill pass must not
# take "no match" for "could not read".
# Known limit: the estimate drives the choice. Among rows numerically equal
# to it the label can be a related product (real case: "pear" -> a canned
# fruit cocktail with the same numbers), and a wrong estimate can pick a
# related row or fall back to the labelled estimate. Irregular plurals
# (leaf/leaves, half/halves) and fry/fries, dry/dries do not match: such a
# food ends as the labelled estimate.
# food_en_options builds the list the pick task shows the model: the entries
# of the largest word subset that finds any, then up to FOOD_EN_EXTRA_MAX
# entries named after the food from smaller subsets (in the state the name
# says), usable numbers only; the caller cuts it to 15. It lets sqlite3.Error
# through like food_en_candidates.

_HAS_NUMBERS = ("kcal_100g IS NOT NULL AND protein_100g IS NOT NULL "
                "AND carbs_100g IS NOT NULL AND fat_100g IS NOT NULL")
# Word tokens: runs of letters or digits ("chicken breast, raw" -> chicken,
# breast, raw), so no punctuation reaches a LIKE pattern.
_WORD_RE = re.compile(r"[^\W_]+")
# Query words shorter than this are not required in a candidate's name.
FOOD_EN_TOKEN_MIN = 3
# Name words that mark a different food than the query asked for, unless
# the query names them: the noise words of _lookup_name plus these.
FOOD_EN_NOISE = frozenset({
    "skin", "fat", "feet", "neck", "gizzard", "liver", "heart", "gravy",
    "broth", "spread",
    "substitute", "imitation", "oil", "nonfat", "lowfat", "skim", "reduced",
})
# closest_food: a candidate is close enough to the estimate when
#   |kcal diff| <= min(max(KCAL_TOLERANCE_MIN, KCAL_TOLERANCE_SHARE * kcal),
#                      max(KCAL_TOLERANCE_LOW, kcal))
#   (for a low estimate the tolerance is capped by the estimate itself:
#   0 -> 10, 16 -> 16, 20 -> 20, 40 -> 30, 200 -> 50; a 0-kcal "ice" must
#   not take a 21-kcal ice pop) and, for protein, carbs and fat each,
#   |diff| <= max(MACRO_TOLERANCE_MIN_G, MACRO_TOLERANCE_SHARE * value);
# its score is |kcal diff| / SCORE_KCAL_PER_GRAM + the three |diff|s,
# rounded to SCORE_DECIMALS.
KCAL_TOLERANCE_MIN = 30.0
KCAL_TOLERANCE_SHARE = 0.25
KCAL_TOLERANCE_LOW = 10.0
MACRO_TOLERANCE_MIN_G = 6.0
MACRO_TOLERANCE_SHARE = 0.35
SCORE_KCAL_PER_GRAM = 9.0
SCORE_DECIMALS = 1
_CLOSE_MACROS = (("protein_100g", "protein_g"), ("carbs_100g", "carbs_g"),
                 ("fat_100g", "fat_g"))


def _food_text(name) -> str:
    return " ".join(name.lower().split()) if isinstance(name, str) else ""


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text.lower())


def _plural_of(singular: str, plural: str) -> bool:
    """`plural` is `singular` + "s" or "es", or `singular` in "y" with
    "ies" instead (cherry/cherries, anchovy/anchovies)."""
    return (plural in (singular + "s", singular + "es")
            or (singular.endswith("y") and plural == singular[:-1] + "ies"))


def _word_matches(token: str, word: str) -> bool:
    """Whole word, or a plural of it either way (onion/onions,
    tomato/tomatoes, cherry/cherries), and only when the LIKE prefilter
    (_stem) can find the word: so the prefilter is always a superset. That
    leaves out a plural whose base keeps fewer than FOOD_EN_TOKEN_MIN
    letters ("fry"/"fries", "gas"/"ga"): such a word matches itself only."""
    return ((word == token or _plural_of(token, word) or _plural_of(word, token))
            and _stem(token) in word)


def _stem(token: str) -> str:
    """The LIKE prefilter's text: a trailing "ies", "es", "s" or "y" (the
    first that fits) dropped when at least FOOD_EN_TOKEN_MIN letters remain
    (cherries -> cherr, cherry -> cherr, tomatoes -> tomato; "soy", "dry"
    and "gas" stay whole)."""
    for suffix in ("ies", "es", "s", "y"):
        if token.endswith(suffix) and len(token) - len(suffix) >= FOOD_EN_TOKEN_MIN:
            return token[:-len(suffix)]
    return token


def _finite(value) -> Optional[float]:
    """A dataset number as a float when it is a finite number >= 0, else
    None (REAL affinity keeps text such as 'abc'; a negative value)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


def usable_numbers(row) -> bool:
    """Whether kcal, protein, carbs and fat per 100 g of `row` are all
    finite numbers >= 0."""
    return all(_finite(row[c]) is not None
               for c in ("kcal_100g", "protein_100g", "carbs_100g", "fat_100g"))


def _exact(name, source: str) -> Optional[sqlite3.Row]:
    text = _food_text(name)
    if not _WORD_RE.search(text):
        return None
    return _conn().execute(
        "SELECT * FROM ingredients "
        f"WHERE name = ? COLLATE NOCASE AND source = ? AND {_HAS_NUMBERS} "
        "ORDER BY rowid LIMIT 1",
        (text, source),
    ).fetchone()


def food_en_exact(name: str) -> Optional[sqlite3.Row]:
    """The USDA row with numbers whose name is the lowercased,
    whitespace-collapsed `name` (NOCASE), first by rowid; else None."""
    return _exact(name, "usda")


def food_en_off_exact(name: str) -> Optional[sqlite3.Row]:
    """The same for an OFF row (OFF counts on an exact name only)."""
    return _exact(name, "off")


def _candidate_key(row, query_words: list[str], tokens: list[str]):
    name = row["name"] or ""
    words = _words(name)

    def known(word: str) -> bool:
        return any(_word_matches(q, word) for q in query_words)

    head = _words(name.split(",", 1)[0])
    head_unmatched = sum(1 for w in head if not known(w))
    noise = 1 if any(w in FOOD_EN_NOISE and not known(w) for w in words) else 0
    raw = 0 if "raw" in words else 1
    pos = sum(next(i for i, w in enumerate(words) if _word_matches(t, w))
              for t in tokens)
    extra = sum(1 for w in words if not known(w))
    return (head_unmatched, noise, raw, pos, extra, len(name), row["rowid"])


def food_en_candidates(name: str) -> list[sqlite3.Row]:
    """Every USDA row with numbers whose name holds every query word of
    FOOD_EN_TOKEN_MIN+ letters as a whole word (_word_matches), in the
    fixed order below (no cap: closest_food scores them all, and the order
    only breaks equal scores; 868 candidates for "beef" cost 0.02 s on the
    real rows). No such word: [].

    One query reads the USDA rows of the (source, name) index with a LIKE
    per word stem (a superset); the whole-word test runs here. Order key,
    ascending: (words before the name's first comma that match no query
    word; 1 when a FOOD_EN_NOISE word of the name matches no query word;
    0 when "raw" is a name word, else 1; the sum over the query words of
    the index of the first name word each matches; name words that match
    no query word; name length; rowid). "Query word" in the key means every
    word of the query, short ones included.
    """
    query_words = _words(_food_text(name))
    tokens = [t for t in query_words if len(t) >= FOOD_EN_TOKEN_MIN]
    if not tokens:
        return []
    # _WORD_RE already keeps %, _ and \\ out of every token: _like_pattern
    # is belt and braces.
    where = " AND ".join("name LIKE ? ESCAPE '\\'" for _ in tokens)
    rows = _conn().execute(
        f"SELECT rowid, * FROM ingredients WHERE {where} AND source = ? "
        f"AND {_HAS_NUMBERS}",
        [*(f"%{_like_pattern(_stem(t))}%" for t in tokens), "usda"],
    ).fetchall()
    found = []
    for row in rows:
        words = _words(row["name"] or "")
        if all(any(_word_matches(t, w) for w in words) for t in tokens):
            found.append(row)
    found.sort(key=lambda r: _candidate_key(r, query_words, tokens))
    return found


# Option list (the pick task). The rules below were fixed by measurement on a
# prototype (evaluation round 6): changing one needs a new measurement.
FOOD_EN_PROCESSED = frozenset({
    "cooked", "boiled", "roasted", "baked", "fried", "grilled", "steamed", "stewed",
    "braised", "broiled", "microwaved", "toasted", "prepared", "heated", "simmered",
    "canned", "drained", "mashed", "smoked", "pickled", "frozen", "dehydrated",
    "sauteed", "rotisserie", "poached", "scrambled", "breaded", "juice", "powder",
    "infant", "babyfood", "restaurant", "fast", "mix"})
FOOD_EN_RAWISH = frozenset({"raw", "dry", "uncooked", "fresh", "unprepared", "dried"})
FOOD_EN_SPECIAL = frozenset({
    "diet", "low", "reduced", "light", "lite", "free", "imitation", "substitute",
    "fortified", "flavored", "flavoured", "sweetened", "meatless", "nonfat", "lowfat",
    "skim", "cholesterol"})
# Words that say nothing about which food it is: never searched for.
FOOD_EN_STOP = frozenset({"with", "without", "and", "the", "for", "from", "not", "type",
                          "style", "added"})
FOOD_EN_WORDS_MAX = 6
FOOD_EN_EXTRA_MAX = 5


def _food_en_subsets(words: list[str], primary: set):
    """(size, [subset, ...]) for the subsets that hold a primary word, larger first."""
    n = len(words)
    for size in range(n, 0, -1):
        found = [[words[i] for i in keep] for keep in combinations(range(n), size)]
        found = [s for s in found if set(s) & primary]
        if found:
            yield size, found


def _named_after(row, primary: set, qwords: list[str]) -> bool:
    """The entry is named after the food: every word of its first comma segment is a
    word of the name, or every word of its second is, one of them a primary word
    ("Nuts, almonds", "Spices, pepper, black": USDA puts a category first)."""
    parts = (row["name"] or "").split(",")
    for part in parts[:2]:
        words = _words(part)
        if (words and all(any(_word_matches(q, w) for q in qwords) for w in words)
                and any(any(_word_matches(q, w) for q in primary) for w in words)):
            return True
    return False


def food_en_options(name: str) -> list[sqlite3.Row]:
    """Entries for `name` in the order the model is shown them (the caller cuts the
    list to the first 15). Search words: the words of `name` of FOOD_EN_TOKEN_MIN+
    letters, raw-ish and stop words aside, at most FOOD_EN_WORDS_MAX. Primary words:
    those before the name's first comma. Main list: the entries holding every word of
    some subset of the largest size that finds any, among subsets with a primary word.
    Extra: up to FOOD_EN_EXTRA_MAX entries named after the food from smaller subsets,
    in the state the name says. Without a processing word in `name`, processed entries
    are left out of the main list when others remain. Order: entries named after the
    food, the extra ones, the others; an entry with a diet/special word the name lacks
    goes last. Rows without usable numbers are never offered."""
    text = _food_text(name)
    qwords = _words(text)

    def searchable(words):
        return [w for w in words if w not in FOOD_EN_RAWISH and w not in FOOD_EN_STOP
                and len(w) >= FOOD_EN_TOKEN_MIN]

    core = list(dict.fromkeys(searchable(qwords)))[:FOOD_EN_WORDS_MAX]
    primary = set(searchable(_words(text.split(",", 1)[0]))) & set(core)
    said = set(qwords) & FOOD_EN_PROCESSED
    keep_processed = bool(said)

    def state(rows):
        if keep_processed:
            return rows
        kept = [r for r in rows
                if not (set(_words(r["name"] or "")) & FOOD_EN_PROCESSED)]
        return kept or rows

    def same_state(r):
        """For the extra entries, which come from fewer words: the same state as the
        name says, or none said on either side."""
        words = set(_words(r["name"] or ""))
        return bool(words & said) if said else not (words & FOOD_EN_PROCESSED)

    def special(r):
        return 1 if (set(_words(r["name"] or "")) & FOOD_EN_SPECIAL) - set(qwords) else 0

    def key(r):
        return _candidate_key(r, core + ["raw"], [])

    def strong(r):
        return _named_after(r, primary, qwords)

    main, extra, seen = [], [], set()
    for _size, subsets in _food_en_subsets(core, primary):
        found = []
        for subset in subsets:
            for r in food_en_candidates(" ".join(subset)):
                if not usable_numbers(r):
                    continue
                if r["rowid"] not in seen:
                    seen.add(r["rowid"])
                    found.append(r)
        if not found:
            continue
        found = sorted(state(found), key=key)
        if not main:
            main = found
            continue
        for r in found:
            if len(extra) >= FOOD_EN_EXTRA_MAX:
                break
            if strong(r) and not special(r) and same_state(r):
                extra.append(r)
        if len(extra) >= FOOD_EN_EXTRA_MAX:
            break
    plain = [r for r in main if not special(r)]
    return ([r for r in plain if strong(r)] + extra + [r for r in plain if not strong(r)]
            + [r for r in main if special(r)])


def _close(row, estimate: dict) -> Optional[float]:
    """The score of `row` against `estimate` when it is close enough,
    else None (also for a row whose numbers are not usable)."""
    if not usable_numbers(row):
        return None
    kcal = float(estimate["kcal"])
    kcal_diff = abs(_finite(row["kcal_100g"]) - kcal)
    tolerance = min(max(KCAL_TOLERANCE_MIN, KCAL_TOLERANCE_SHARE * kcal),
                    max(KCAL_TOLERANCE_LOW, kcal))
    if kcal_diff > tolerance:
        return None
    score = kcal_diff / SCORE_KCAL_PER_GRAM
    for column, key in _CLOSE_MACROS:
        diff = abs(_finite(row[column]) - float(estimate[key]))
        if diff > max(MACRO_TOLERANCE_MIN_G, MACRO_TOLERANCE_SHARE * float(estimate[key])):
            return None
        score += diff
    return round(score, SCORE_DECIMALS)


def closest_food(candidates, estimate: dict):
    """The candidate closest to `estimate` (nutrition_estimate's per-100 g
    dict: kcal, protein_g, carbs_g, fat_g) among those close enough, the
    first in candidate order on equal scores; None when none is close
    enough."""
    best, best_score = None, None
    for row in candidates:
        score = _close(row, estimate)
        if score is not None and (best_score is None or score < best_score):
            best, best_score = row, score
    return best


def dataset_ready() -> bool:
    """Whether nutrition.db can be read now: a query that touches the
    ingredients table and every column the fill pass reads. False on any
    sqlite3.Error (missing, empty or not a database, no such table)."""
    try:
        _conn().execute(
            "SELECT key, name, source, kcal_100g, protein_100g, carbs_100g, "
            "fat_100g, fiber_100g FROM ingredients LIMIT 1"
        ).fetchall()
    except sqlite3.Error:
        return False
    return True


def _typical_piece_grams(name_norm: str) -> Optional[float]:
    """Return a count estimate only when the name describes the whole food."""
    name_tokens = name_norm.split()
    for name, grams in sorted(
        TYPICAL_PIECE_G.items(),
        key=lambda item: len(item[0].split()),
        reverse=True,
    ):
        food_tokens = name.split()
        for start in range(len(name_tokens) - len(food_tokens) + 1):
            if name_tokens[start:start + len(food_tokens)] != food_tokens:
                continue
            extras = (
                name_tokens[:start]
                + name_tokens[start + len(food_tokens):]
            )
            if all(token in PIECE_NAME_MODIFIERS for token in extras):
                return float(grams)
    return None


def _to_grams(qty: float, unit: Optional[str], name_norm: str) -> Optional[float]:
    """Convert (qty, unit) pair to grams. Returns None if the unit is
    something we don't know how to convert (e.g. 'pinch', 'splash')."""
    if not unit:
        # Bare number = piece count for known per-piece foods
        piece_grams = _typical_piece_grams(name_norm)
        return qty * piece_grams if piece_grams is not None else None
    u = unit.lower()
    if u in MASS_UNITS:
        return qty * MASS_UNITS[u]
    if u in VOLUME_UNITS:
        ml = qty * VOLUME_UNITS[u]
        density = 1.0
        for k, d in DENSITY_G_PER_ML.items():
            if k in name_norm:
                density = d
                break
        return ml * density
    if u in COUNT_UNITS:
        piece_grams = _typical_piece_grams(name_norm)
        return qty * piece_grams if piece_grams is not None else None
    return None


def _known_density(name_norm: str) -> Optional[float]:
    """The DENSITY_G_PER_ML entry for the name (the first key found in it,
    as _to_grams looks), or None: never the default 1.0."""
    for k, d in DENSITY_G_PER_ML.items():
        if k in name_norm:
            return d
    return None


def known_grams(quantity, unit: Optional[str], display_name: Optional[str]) -> Optional[float]:
    """The grams of an owner's amount when they follow without a guess, or
    None (the AI fill pass then uses the model's grams):
    - a mass unit;
    - a volume unit when the name has a DENSITY_G_PER_ML entry (not the
      default density 1.0 that _to_grams falls back to);
    - a count (no unit, or a count unit) with a typical piece weight.
    None for a missing, non-finite or non-positive quantity and any other
    unit. _to_grams, resolve and scale_profile are unchanged."""
    if quantity is None or isinstance(quantity, bool):
        return None
    try:
        qty = float(quantity)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(qty) or qty <= 0:
        return None
    name_norm = _normalize_name(display_name or "")
    u = (unit or "").strip().lower()
    if not u or u in COUNT_UNITS:
        piece = _typical_piece_grams(name_norm)
        return qty * piece if piece is not None else None
    if u in MASS_UNITS:
        return qty * MASS_UNITS[u]
    if u in VOLUME_UNITS:
        density = _known_density(name_norm)
        return qty * VOLUME_UNITS[u] * density if density is not None else None
    return None


# Household measures in millilitres (Italian and English), used by the AI
# fill pass for a spoon, glass or cup written as the unit or as the first
# word of the name when the food has a density.
HOUSEHOLD_ML = MappingProxyType({
    "cucchiaio": 15, "cucchiai": 15, "cucchiaino": 5, "cucchiaini": 5,
    "bicchiere": 200, "bicchieri": 200, "tazza": 240, "tazze": 240,
    "glass": 200, "glasses": 200, "tsp": 5, "teaspoon": 5, "teaspoons": 5,
    "tbsp": 15, "tablespoon": 15, "tablespoons": 15, "cup": 240, "cups": 240,
})


def food_en_density(food_en: Optional[str]) -> Optional[float]:
    """A DENSITY_G_PER_ML entry for the English food name, or None. The key
    is the whole first comma segment of the name or its last word(s)
    ("olive oil, extra virgin", "oil, sunflower", "vegetable oil", "sugar,
    white"); multi-word keys first, then the table's order. Not
    _known_density, which matches substrings: "potatoes, boiled" contains
    "oil". Ported from the measured prototype (evaluation round 6)."""
    words = _words(_food_text((food_en or "").split(",")[0]))
    for key, d in sorted(DENSITY_G_PER_ML.items(), key=lambda kv: -len(kv[0].split())):
        k = key.split()
        if len(k) <= len(words) and words[len(words) - len(k):] == k:
            return d
    return None


def household_grams(quantity, unit: Optional[str], display_name: Optional[str],
                    food_en: Optional[str]) -> Optional[float]:
    """Grams of a household measure (quantity x millilitres x density), or
    None. The measure is the first word of the unit, or, when there is no
    unit, the first word of the name; a unit that is not in HOUSEHOLD_ML
    never falls back to the name. None without a density for the food and
    for a missing, boolean, non-finite or non-positive quantity (the checks
    of known_grams). The product is not rounded."""
    if quantity is None or isinstance(quantity, bool):
        return None
    try:
        qty = float(quantity)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(qty) or qty <= 0:
        return None
    first = ((unit or "").lower().split() or (display_name or "").lower().split() or [""])[0]
    ml = HOUSEHOLD_ML.get(first)
    density = food_en_density(food_en)
    if ml is None or density is None:
        return None
    return qty * ml * density


def _nutrition_metadata(
    row: sqlite3.Row,
    basis: str,
    *,
    amount_known: bool,
) -> dict[str, str]:
    source = row["source"] if row["source"] in {"usda", "off"} else "unknown"
    macro_count = sum(
        row[key] is not None
        for key in (
            "kcal_100g",
            "protein_100g",
            "carbs_100g",
            "fat_100g",
            "fiber_100g",
        )
    )
    if not macro_count or not amount_known:
        confidence = "unknown"
    elif source == "usda" and basis in {
        "exact_name", "barcode_exact", "user_selected",
    }:
        confidence = "high" if macro_count >= 4 else "medium"
    elif source == "usda" and basis in {"name_prefix", "all_words"}:
        confidence = "medium"
    elif source == "off" and basis in {
        "exact_name", "barcode_exact", "user_selected",
    }:
        confidence = "medium" if macro_count >= 4 else "low"
    else:
        confidence = "low"
    return {
        "nutrition_source": source,
        "nutrition_confidence": confidence,
        "nutrition_basis": basis if amount_known else "amount_not_convertible",
    }


def resolve(line_or_parsed) -> dict:
    """Resolve to a dict with as much info as we have:
        {
          ingredient_key: str,
          display_name: str,
          quantity: float|None, unit: str|None,
          grams: float|None,
          kcal: float|None, protein_g: float|None,
          carbs_g: float|None, fat_g: float|None, fiber_g: float|None,
          source: 'usda'|'off'|'manual',
          resolved: bool   # True iff macros were filled from the DB
        }
    """
    p = line_or_parsed if isinstance(line_or_parsed, ParsedIngredient) else parse_line(line_or_parsed)
    out = {
        "ingredient_key": _slugify(p.name),
        "display_name": p.name,
        "quantity": p.quantity,
        "unit": p.unit,
        "grams": None,
        "kcal": None, "protein_g": None, "carbs_g": None, "fat_g": None, "fiber_g": None,
        "source": "manual",
        "resolved": False,
        "nutrition_source": "manual",
        "nutrition_confidence": "unknown",
        "nutrition_basis": "no_dataset_match",
        "nutrition_status": (
            "missing_amount"
            if p.quantity is None
            else "unknown_unit"
            if _to_grams(p.quantity, p.unit, p.name_normalized) is None
            else "no_match"
        ),
    }
    match = _lookup_name(p.name_normalized)
    if not match and p.name.lower() != p.name_normalized:
        # The same name again would rerun the same queries for the same miss.
        match = _lookup_name(p.name.lower())
    if not match:
        return out
    row, basis = match
    profile = {
        "ingredient_key": row["key"],
        "source": row["source"],
        **{key: row[key] for key, _ in PROFILE_MACROS},
        **_nutrition_metadata(row, basis, amount_known=True),
    }
    return scale_profile(
        profile,
        quantity=p.quantity,
        unit=p.unit,
        display_name=p.name,
        basis=basis,
    )


def scale_profile(
    profile: dict,
    *,
    quantity: float | None,
    unit: str | None,
    display_name: str,
    basis: str | None = None,
) -> dict:
    """Scale a per-100 g profile to an entered amount.

    This is shared by recipe review, pantry logging, and explicit dataset
    selections so each path uses the same conversion and completeness rules.
    """
    normalized_name = _normalize_name(display_name)
    grams = (
        _to_grams(float(quantity), unit, normalized_name)
        if quantity is not None
        else None
    )
    has_profile = any(profile.get(key) is not None for key, _ in PROFILE_MACROS)
    if quantity is None:
        status = "missing_amount"
    elif grams is None:
        status = "unknown_unit"
    elif not has_profile:
        status = "no_nutrition"
    else:
        status = "counted"

    source = (
        profile.get("nutrition_source")
        or profile.get("source")
        or "unknown"
    )
    confidence = profile.get("nutrition_confidence") or "unknown"
    match_basis = basis or profile.get("nutrition_basis") or "user_selected"
    if status == "missing_amount":
        confidence = "unknown"
        nutrition_basis = "amount_missing"
    elif status == "unknown_unit":
        confidence = "unknown"
        nutrition_basis = "unit_not_convertible"
    else:
        nutrition_basis = match_basis

    output = {
        "ingredient_key": (
            profile.get("ingredient_key")
            or profile.get("key")
            or _slugify(display_name)
        ),
        "display_name": display_name,
        "quantity": quantity,
        "unit": unit,
        "grams": grams,
        "kcal": None,
        "protein_g": None,
        "carbs_g": None,
        "fat_g": None,
        "fiber_g": None,
        "source": source,
        "resolved": status == "counted",
        "nutrition_source": source,
        "nutrition_confidence": confidence,
        "nutrition_basis": nutrition_basis,
        "nutrition_status": status,
    }
    factor = grams / 100.0 if grams is not None else None
    for profile_key, output_key in PROFILE_MACROS:
        value = profile.get(profile_key)
        if value is not None and factor is not None:
            output[output_key] = round(float(value) * factor, 1)
    return output


def resolve_fields(
    *,
    display_name: str,
    quantity: float | None,
    unit: str | None,
    ingredient_key: str | None = None,
) -> dict:
    """Resolve structured form fields without flattening them back to text."""
    selected = by_key(ingredient_key)
    if selected:
        return scale_profile(
            selected,
            quantity=quantity,
            unit=unit,
            display_name=display_name,
            basis="user_selected",
        )
    parsed = ParsedIngredient(
        raw=display_name,
        quantity=quantity,
        unit=unit,
        name=display_name,
        name_normalized=_normalize_name(display_name),
    )
    return resolve(parsed)


def resolve_by_ean(ean: str) -> Optional[dict]:
    if not ean:
        return None
    try:
        c = _conn()
    except sqlite3.OperationalError:
        return None
    try:
        r = c.execute(
            "SELECT i.* FROM barcodes b JOIN ingredients i ON i.key = b.ingredient_key "
            "WHERE b.ean = ?",
            (ean,),
        ).fetchone()
        if not r:
            return None
        return {
            "ingredient_key": r["key"],
            "display_name": r["name"],
            "kcal_100g": r["kcal_100g"],
            "protein_100g": r["protein_100g"],
            "carbs_100g": r["carbs_100g"],
            "fat_100g": r["fat_100g"],
            "fiber_100g": r["fiber_100g"],
            "source": r["source"],
            "nutrition_status": (
                "counted"
                if any(r[key] is not None for key, _ in PROFILE_MACROS)
                else "no_nutrition"
            ),
            **_nutrition_metadata(
                r,
                "barcode_exact",
                amount_known=True,
            ),
        }
    finally:
        # Do NOT close — connection is thread-local + reused across calls.
        pass


def search(query: str, *, limit: int = 6) -> list[dict]:
    """Return bounded review suggestions without claiming an exact match."""
    normalized = _normalize_name(query)[:120]
    if not normalized:
        return []
    limit = max(1, min(int(limit), 12))
    try:
        connection = _conn()
    except sqlite3.OperationalError:
        return []

    rows: list[tuple[sqlite3.Row, str]] = []
    seen: set[str] = set()

    def add(found, basis: str) -> None:
        for row in found:
            if row["key"] in seen:
                continue
            seen.add(row["key"])
            rows.append((row, basis))
            if len(rows) >= limit:
                break

    # LIKE ignores ASCII case by itself; a COLLATE on its ESCAPE operand
    # stopped SQLite turning the prefix into an index range. rowid keeps the
    # old order of equal rows (see _lookup_name).
    add(
        connection.execute(
            "SELECT * FROM ingredients "
            "WHERE name LIKE ? ESCAPE '\\' "
            "ORDER BY (source = 'usda') DESC, LENGTH(name), rowid LIMIT ?",
            (_like_pattern(normalized) + "%", limit),
        ).fetchall(),
        "name_prefix",
    )
    if len(rows) < limit:
        add(
            connection.execute(
                "SELECT * FROM ingredients "
                "WHERE name LIKE ? ESCAPE '\\' COLLATE NOCASE "
                "ORDER BY (source = 'usda') DESC, LENGTH(name) LIMIT ?",
                ("%" + _like_pattern(normalized) + "%", limit * 2),
            ).fetchall(),
            "name_substring",
        )

    output = []
    for row, basis in rows:
        output.append({
            "ingredient_key": row["key"],
            "display_name": row["name"],
            "kcal_100g": row["kcal_100g"],
            "protein_100g": row["protein_100g"],
            "carbs_100g": row["carbs_100g"],
            "fat_100g": row["fat_100g"],
            "fiber_100g": row["fiber_100g"],
            "source": row["source"],
            "nutrition_status": (
                "counted"
                if any(row[key] is not None for key, _ in PROFILE_MACROS)
                else "no_nutrition"
            ),
            **_nutrition_metadata(row, basis, amount_known=True),
        })
    return output


def by_key(ingredient_key: str | None) -> dict | None:
    """Resolve an explicitly selected dataset identity."""
    key = (ingredient_key or "").strip()
    if not key or len(key) > 160:
        return None
    try:
        connection = _conn()
    except sqlite3.OperationalError:
        return None
    row = connection.execute(
        "SELECT * FROM ingredients WHERE key = ? LIMIT 1",
        (key,),
    ).fetchone()
    if not row:
        return None
    return {
        "ingredient_key": row["key"],
        "display_name": row["name"],
        "kcal_100g": row["kcal_100g"],
        "protein_100g": row["protein_100g"],
        "carbs_100g": row["carbs_100g"],
        "fat_100g": row["fat_100g"],
        "fiber_100g": row["fiber_100g"],
        "source": row["source"],
        "nutrition_status": (
            "counted"
            if any(row[key] is not None for key, _ in PROFILE_MACROS)
            else "no_nutrition"
        ),
        **_nutrition_metadata(row, "user_selected", amount_known=True),
    }


def _slugify(name: str) -> str:
    s = re.sub(r"[^\w]+", "_", name.lower()).strip("_")
    return s[:80] or "unknown"
