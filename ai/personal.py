"""Household context blocks for personal tasks (final plan §3.3, Decision 3;
Release 3 step 2).

A PERSONAL task names the blocks it needs (`Task.needs`, names from
ai.registry.NEEDS). The router builds them through `build()` only for a
personal task, only after boundary.verify_local() made THIS attempt's
LocalEndpoint for a confirmed private provider (pull-only context: with no
confirmed local provider nothing here is ever called), and only the
declared needs; the builder then gets them as
`build(inputs, context)`. The router also builds blocks for the owner's
own view, Router.context_preview (GET /api/ai/context-preview, R3.4),
through the same call, so the preview is what a prompt gets; that path
sends nothing and needs no provider. Router.self_test reads the pantry
block the same way once before its run, to send nothing when it is empty. Only ai/router.py imports this
module (import fence, rule b); with ai/store.py it is the only module of
ai/ that imports `db` (rule a).

Each block reads named columns only (never `SELECT *`), never writes, and
is one SELECT, so it reads one consistent state (db.py offers no read
transaction; db.tx() is a BEGIN IMMEDIATE write lock):

    pantry_snapshot     pantry_items: display_name, quantity, unit,
                        expires_on; active rows (exhausted_at IS NULL)
    expiring_soon       the same, active rows expiring on or before today
                        + EXPIRING_DAYS (already expired included)
    targets             user_profile: goal, weight_kg, rest_kcal_target,
                        rest_protein_g, rest_carbs_g, rest_fat_g,
                        training_kcal_delta, training_protein_delta
                        (never height, age, sex or activity level)
    preferences         preferences: allergies_json, dislikes_json,
                        equipment_json, favorites_json, supermarkets_json;
                        favourites are recipe ids (as the app stores
                        them), written as the names (recipes.name) of
                        the recipes that exist and are not archived, in
                        the stored order: the title is generic, "my
                        favourite" is personal, so it travels only here
    recent_meals(days)  meal_plan (status 'cooked'): date, slot, servings,
                        recipes.name; ad_hoc_meals: date, slot, servings,
                        free_text, recipes.name; the last `days` days to today
    plan_week(start)    meal_plan: date, slot, servings, status,
                        is_training_day, recipes.name; start .. start + 6
    receipt_text(id)    receipt_imports: merchant, purchased_on, raw_text
                        (never the image); not a discarded receipt; long
                        numbers in merchant and raw_text redacted (below)

Format: JSON Lines, one compact object per line, keys in a fixed order.
JSON escapes every value, so a household value holding a line break or a
quote cannot forge another row; a whole line is the unit the size cap
drops, so what is left is always valid; the keys name each field for the
model without a separate header. Characters JSON leaves raw that a
consumer may read as a line break (U+0085, U+2028, U+2029) or that reorder
displayed text (the bidi marks U+200E, U+200F and U+061C, and the
embeddings, overrides and isolates U+202A-U+202E, U+2066-U+2069) are
written as JSON escapes too (backslash, 'u', four
lower-case hex digits; UNSAFE_CHARS), so a line stays one line and reads
in its stored order. Text values are cut to FIELD_MAX_CHARS; floats are
rounded to 2 decimals (non-finite -> null).

Receipt numbers (owner decisions 2026-12-21). Before output, receipt_text
replaces every long number in the merchant and in each raw_text line with
REDACTED_NUMBER ("[number]"), so card, loyalty, phone and similar numbers
do not leave the household. The rule (LONG_NUMBER; widened in R3.3 after
reviews #55 and #56):
- a digit group is a maximal run of digits (regex digits: Unicode decimal
  digits);
- a decimal part is a comma or a dot followed by exactly 1 or 2 digits
  and no third ("1.99", "12,50"). It ends a number: its digits never
  start or join a run, and they are never redacted;
- groups form a run when joined by a separator: one or more spaces, tabs
  or no-break spaces (U+00A0), in any mix; or one '/', '_', '-'
  (hyphen-minus) or en dash (U+2013); or one '.' when the group after it
  has exactly 3 or 4 digits ("1234.5678.9012"; never a decimal part,
  which has 1 or 2); or one ',' between a group of 1-3 digits and one of
  exactly 3 (thousands: "44,689");
- a run with REDACT_MIN_DIGITS (8) digits or more in total becomes
  "[number]" (the separators inside it go with it);
- a run followed by a decimal part may hold an amount. An amount's whole
  part is one group, or a group of 1-3 digits then groups of exactly 3,
  each after one space, one no-break space, one dot or one comma (the same
  one throughout). A run that is an amount is judged like any run: kept
  with fewer than 8 digits ("1 234,56", "1234567.99"), "[number]" from 8
  ("12345678.99" -> "[number].99", "12 345 678,90" -> "[number],90";
  owner decision: an amount is kept whole only under REDACT_MIN_DIGITS
  digits). In a run that is not one, the price is a tail of it, the
  longest that is an amount under 8 digits, and that tail is always kept:
  - after a column gap (two or more spaces, or a tab: "9999999  1 234,56"
    is kept) what is before it is another column, judged on its own
    ("1234567  12  3.99" -> "[number]  3.99", "Tessera 123 456 789 012
    125,00" with the gap -> "Tessera [number]        125,00");
  - after a single separator (one space or no-break space, '-', '/', '_',
    en dash, '.', ',') what is before it belongs to the same number and
    becomes "[number]" when it and the tail have 8 digits or more together
    ("12345678 1.99" -> "[number] 1.99", "1234567 1,234.56" -> "[number]
    1,234.56"). Such a tail is one group or is grouped by another character
    than that separator; a tail grouped like the head is the rest of the
    same number, and only its last group can be the price ("Carta 1234 567
    890 123,00" -> "Carta [number] 123,00", "1234-567-890-123.50" ->
    "[number]-123.50");
  with no such tail the whole run is judged;
- what can stay in clear of a long number followed by a decimal part: the
  last group before the decimal part, when the number is grouped by single
  separators (at most 4 digits for numbers in groups of 3 or 4: "1234 5678
  9012 3456,00" -> "[number] 3456,00"); or, when a column gap splits it,
  whatever is after the last gap and under 8 digits;
- kept: prices and amounts under 8 digits ("2 x 3.98", "1,234.56",
  "1.234,56"), quantities, short codes, times ("12:30"), dates with dots
  ("21.12.2026": "12" is a decimal part), anything under 8 digits;
- redacted as well, accepted (the ambiguity of a receipt line): any
  amount of 8 digits or more; a price grouped in thousands by spaces right
  after another number and ONE space, when together they reach 8 digits:
  it reads as the same number and keeps only its last group ("TV 55 799
  356,80" -> "TV [number],80", "5785950 88 850,17" -> "[number] 850,17");
  the number before a price joined to it by a single separator; dates of 8
  digits written plain, or with '/', '-' or an en dash ("20261221",
  "21/12/2026", "2026-12-21"; the receipt's date is still sent as
  purchased_on), and a date with '/' and a time after it, whose groups
  and the hour add up to 8 digits ("21/12/26 12:30" -> "[number]:30");
  EAN barcodes, phone and VAT numbers, transaction ids; eight single
  digits apart; columns of short numbers that add up to 8 digits
  ("1234567  12" next to each other);
- not redacted, accepted: a decimal with 3 or more digits after the point
  when they are under 8 ("1.2345678" is "1." and a run of 7), and groups
  split by characters not listed above (a comma before a group that is
  not 3 digits long or after one of 4 or more, ':', other dashes or
  spaces, a letter, " - ");
- the redaction runs on the whole line before the line is cut to
  FIELD_MAX_CHARS, so a cut never leaves part of a long number.

Caps (CAPS, per block): at most `rows` rows are read (SQL LIMIT) and the
text is at most `chars` characters. Over either, the trailing lines are
dropped and the last line is TRUNCATED; rows come in a fixed total order
(the most useful first: soonest expiry, latest meal; ties by content,
then by id), so the text and its cut are deterministic. An empty result,
or a receipt that does not exist or was discarded, is ""
(never an error). "Today" is the household's date, computed as clock.py
does (the fence keeps clock and settings out of ai/).

item_count(text) is the number of rows in a block's text (its lines, the
TRUNCATED line not counted): what a model reading the block should count,
the expected answer of the router's household self-test (R3.4).

Parameters (registry.NEEDS) arrive as the task's "text" inputs and are
checked by `check_params` (InputError naming the field, no value). The
block functions check their own typed parameter again (ValueError with a
fixed sentence). No value read here is logged or put in an exception.
"""
from __future__ import annotations

import json
import math
import re
from datetime import date, datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import db  # §3.3 import fence: only ai/personal.py and ai/store.py import db

from ai.registry import NEEDS, InputError

__all__ = ["BLOCKS", "CAPS", "EXPIRING_DAYS", "FIELD_MAX_CHARS", "LONG_NUMBER",
           "RECENT_DAYS_MAX", "REDACTED_NUMBER", "REDACT_MIN_DIGITS", "TRUNCATED",
           "UNSAFE_CHARS", "build", "check_params", "expiring_soon", "item_count",
           "pantry_snapshot", "plan_week", "preferences", "receipt_text",
           "recent_meals", "redact_numbers", "targets"]

# A text value (a name, a receipt line) is cut to this many characters.
FIELD_MAX_CHARS = 120
# expiring_soon: today + this many days (the Pantry page's "This week").
EXPIRING_DAYS = 7
# recent_meals(days): 1..RECENT_DAYS_MAX.
RECENT_DAYS_MAX = 14
# Per block: (rows read at most, characters of text at most).
CAPS: Mapping[str, tuple[int, int]] = MappingProxyType({
    "pantry_snapshot": (100, 4000),
    "expiring_soon": (40, 2000),
    "targets": (1, 400),
    "preferences": (100, 2000),
    "recent_meals": (60, 3000),
    "plan_week": (28, 2000),
    "receipt_text": (80, 4000),
})
# The last line of a block that was cut.
TRUNCATED = '{"truncated":true}'

# Written as JSON escapes in a line (module docstring, Format).
UNSAFE_CHARS = re.compile("[\u0085\u2028\u2029\u061c\u200e\u200f\u202a-\u202e"
                          "\u2066-\u2069]")
# Receipt numbers (module docstring). A run: a digit group that is not a
# decimal part (the 1-2 digits after a digit and ',' or '.'), then more
# groups, each after a separator, or after a dot when it has 3-4 digits.
_SPACES = "[ \t\u00a0]+"
_SEP = "(?:" + _SPACES + "|[/_\\-\u2013])"
_START = r"(?<!\d)(?!(?<=\d[.,])\d{1,2}(?!\d))"
LONG_NUMBER = re.compile(_START + r"\d+(?:" + _SEP + r"\d+|\.\d{3,4}(?!\d)"
                         r"|(?<!\d{4}),\d{3}(?!\d))*")
# A decimal part, right after a run.
_DECIMAL = re.compile(r"[.,]\d{1,2}(?!\d)")
# An amount's whole part (module docstring): one group, or 1-3 digits then
# groups of 3, each after one space, one no-break space, one dot or one
# comma (the same one throughout).
_AMOUNT = re.compile(r"\d+|\d{1,3}(?:[ \u00a0]\d{3})+|\d{1,3}(?:\.\d{3})+"
                     r"|\d{1,3}(?:,\d{3})+")
# A separator inside a run, before a group: where an amount's tail may start.
_SPLIT = re.compile("(?:" + _SPACES + "|[/_\\-\u2013.,])(?=\\d)")
_DIGIT = re.compile(r"\d")
# Between two columns of a receipt line: two or more spaces, or a tab.
_COLUMN_GAP = re.compile(r"[ \u00a0]*\t[ \t\u00a0]*|[ \u00a0]{2,}")
REDACT_MIN_DIGITS = 8
REDACTED_NUMBER = "[number]"

FALLBACK_TIMEZONE = "Europe/Dublin"  # as clock.FALLBACK_TIMEZONE
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}\Z")
_DIGITS = re.compile(r"[0-9]{1,19}\Z")
_MAX_ID = 2 ** 63 - 1
_SLOT_ORDER = ("CASE slot WHEN 'breakfast' THEN 0 WHEN 'lunch' THEN 1 "
               "WHEN 'dinner' THEN 2 WHEN 'snack' THEN 3 ELSE 4 END")


# ------------------------------------------------------------------ rendering


def _value(v: Any) -> Any:
    if v is None or type(v) is int:
        return v
    if type(v) is float:
        if not math.isfinite(v):
            return None
        v = round(v, 2)
        return int(v) if v.is_integer() else v
    if isinstance(v, str):
        return v[:FIELD_MAX_CHARS]
    return None  # a BLOB or anything else never reaches a prompt


def _line(obj: Mapping[str, Any]) -> str:
    text = json.dumps({k: _value(v) for k, v in obj.items()}, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False)
    # Only inside strings (keys are fixed ASCII): the escape is still JSON.
    return UNSAFE_CHARS.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def _long(run: str) -> str:
    """`run`, or REDACTED_NUMBER when it has REDACT_MIN_DIGITS digits."""
    return REDACTED_NUMBER if len(_DIGIT.findall(run)) >= REDACT_MIN_DIGITS else run


def _digits(text: str) -> int:
    return len(_DIGIT.findall(text))


def _redact_run(m: re.Match) -> str:
    run = m.group()
    if not _DECIMAL.match(m.string, m.end()):
        return _long(run)
    # A decimal part follows (module docstring). A run written as an amount
    # is judged whole: kept under REDACT_MIN_DIGITS digits, redacted from
    # there (owner decision 2026-12-21). Otherwise the price is a tail of
    # the run, the longest that is an amount under REDACT_MIN_DIGITS digits:
    # - after a column gap (two or more spaces, or a tab) the head is
    #   another column and is judged on its own;
    # - after a single separator the head is part of the same number: it
    #   becomes "[number]" when head and tail have REDACT_MIN_DIGITS digits
    #   together. Such a tail must be one group, or grouped by a character
    #   other than that separator ("1234567 1,234.56"); a tail grouped like
    #   the head ("1234 567 890 123") is the end of the same number, and only
    #   its last group can be the price.
    # With no such tail the run is judged whole.
    if _AMOUNT.fullmatch(run):
        return _long(run)
    for sep in _SPLIT.finditer(run):
        head, gap, tail = run[:sep.start()], sep.group(), run[sep.end():]
        if not _AMOUNT.fullmatch(tail) or _digits(tail) >= REDACT_MIN_DIGITS:
            continue
        if _COLUMN_GAP.fullmatch(gap):
            return _long(head) + gap + tail
        if gap in tail:  # grouped like the head: the same number goes on
            continue
        if _digits(head) + _digits(tail) >= REDACT_MIN_DIGITS:
            return REDACTED_NUMBER + gap + tail
        return run
    return _long(run)


def redact_numbers(text: str) -> str:
    """`text` with every long number replaced (module docstring, Receipt
    numbers)."""
    return LONG_NUMBER.sub(_redact_run, text)


def _render(objs: Sequence[Mapping[str, Any]], block: str) -> str:
    """The block's text: one line per object, within CAPS[block]."""
    max_rows, max_chars = CAPS[block]
    lines = [_line(o) for o in objs[:max_rows]]
    text = "\n".join(lines)
    if len(objs) <= max_rows and len(text) <= max_chars:
        return text
    room = max_chars - len(TRUNCATED) - 1
    kept: list[str] = []
    size = 0
    for line in lines:
        size += len(line) + (1 if kept else 0)
        if size > room:
            break
        kept.append(line)
    return "\n".join(kept + [TRUNCATED])


def _rows(sql: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    return [dict(r) for r in db._conn().execute(sql, tuple(params)).fetchall()]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _today() -> date:
    """The household's date: clock.today(), which the fence keeps out of
    reach (it imports settings)."""
    name = db.kv_get("timezone")
    zone = None
    if isinstance(name, str) and name.strip():
        try:
            zone = ZoneInfo(name.strip())
        except (ZoneInfoNotFoundError, ValueError, OSError):
            zone = None
    return _utcnow().astimezone(zone or ZoneInfo(FALLBACK_TIMEZONE)).date()


# ------------------------------------------------------------- parameters


def _valid_days(days: Any) -> int:
    if type(days) is not int or not 1 <= days <= RECENT_DAYS_MAX:
        raise ValueError(f"days must be an int 1..{RECENT_DAYS_MAX}")
    return days


def _valid_start(start: Any) -> date:
    if isinstance(start, str) and _ISO_DATE.match(start):
        try:
            return date.fromisoformat(start)
        except ValueError:
            pass  # its message quotes the value
    raise ValueError("start must be an ISO date (YYYY-MM-DD)")


def _valid_receipt_id(receipt_id: Any) -> int:
    if type(receipt_id) is not int or not 1 <= receipt_id <= _MAX_ID:
        raise ValueError("receipt id must be an int >= 1")
    return receipt_id


# ----------------------------------------------------------------- blocks


def pantry_snapshot() -> str:
    max_rows, _ = CAPS["pantry_snapshot"]
    return _render(_rows(
        "SELECT display_name AS name, quantity, unit, expires_on FROM pantry_items "
        "WHERE exhausted_at IS NULL "
        "ORDER BY (expires_on IS NULL), expires_on, display_name COLLATE NOCASE, "
        "display_name, quantity, unit, id "
        "LIMIT ?", (max_rows + 1,)), "pantry_snapshot")


def expiring_soon(*, today: date | None = None) -> str:
    max_rows, _ = CAPS["expiring_soon"]
    until = ((today or _today()) + timedelta(days=EXPIRING_DAYS)).isoformat()
    return _render(_rows(
        "SELECT display_name AS name, quantity, unit, expires_on FROM pantry_items "
        "WHERE exhausted_at IS NULL AND expires_on IS NOT NULL AND expires_on <= ? "
        "ORDER BY expires_on, display_name COLLATE NOCASE, display_name, quantity, "
        "unit, id LIMIT ?",
        (until, max_rows + 1)), "expiring_soon")


def targets() -> str:
    return _render(_rows(
        "SELECT goal, weight_kg, rest_kcal_target AS kcal, rest_protein_g AS protein_g, "
        "rest_carbs_g AS carbs_g, rest_fat_g AS fat_g, training_kcal_delta, "
        "training_protein_delta FROM user_profile WHERE id = 1"), "targets")


# preferences column -> the key of its lines, allergies first (the cap
# drops trailing lines, so allergies are the last to go). "favorites" is
# _FAVORITE_NAMES, not a stored column.
_PREFERENCE_COLUMNS = (("allergies_json", "allergy"), ("dislikes_json", "dislike"),
                       ("equipment_json", "equipment"), ("favorites", "favorite"),
                       ("supermarkets_json", "shop"))
# The favourite recipe ids of favorites_json -> a JSON array of their names,
# in the stored order: integer ids only, recipes that exist and are not
# archived, at most CAPS rows (the LIMIT parameter). A value that is not a
# JSON array reads as none (CASE evaluates json_type only for valid JSON).
_FAVORITE_NAMES = (
    "(SELECT json_group_array(name) FROM (SELECT r.name AS name FROM json_each("
    "COALESCE(CASE WHEN json_valid(p.favorites_json) THEN CASE WHEN "
    "json_type(p.favorites_json) = 'array' THEN p.favorites_json END END, '[]')) AS f "
    "JOIN recipes r ON r.id = f.value WHERE f.type = 'integer' "
    "AND r.archived_at IS NULL ORDER BY f.key LIMIT ?)) AS favorites")


def preferences() -> str:
    max_rows, _ = CAPS["preferences"]
    rows = _rows("SELECT p.allergies_json, p.dislikes_json, p.equipment_json, "
                 + _FAVORITE_NAMES + ", p.supermarkets_json "
                 "FROM preferences p WHERE p.id = 1", (max_rows + 1,))
    objs: list[dict[str, str]] = []
    for row in rows:
        for column, key in _PREFERENCE_COLUMNS:
            try:
                items = json.loads(row[column])
            except (TypeError, ValueError):  # its .doc would hold the text
                items = []
            if not isinstance(items, list):
                continue
            objs += [{key: i} for i in items if isinstance(i, str) and i.strip()]
    return _render(objs[:max_rows + 1], "preferences")


def recent_meals(days: int, *, today: date | None = None) -> str:
    _valid_days(days)
    max_rows, _ = CAPS["recent_meals"]
    end = today or _today()
    span = ((end - timedelta(days=days - 1)).isoformat(), end.isoformat())
    return _render(_rows(
        "SELECT date, slot, meal, servings FROM ("
        " SELECT mp.date AS date, mp.slot AS slot, r.name AS meal,"
        " mp.servings AS servings, 0 AS src, 0 AS ord"
        " FROM meal_plan mp LEFT JOIN recipes r ON r.id = mp.recipe_id"
        " WHERE mp.status = 'cooked' AND mp.date BETWEEN ? AND ?"
        " UNION ALL"
        " SELECT a.date, a.slot, COALESCE(r.name, a.free_text), a.servings, 1, a.id"
        " FROM ad_hoc_meals a LEFT JOIN recipes r ON r.id = a.recipe_id"
        " WHERE a.date BETWEEN ? AND ?"
        f") ORDER BY date DESC, {_SLOT_ORDER}, slot, src, ord LIMIT ?",
        (*span, *span, max_rows + 1)), "recent_meals")


def plan_week(start: str) -> str:
    first = _valid_start(start)
    max_rows, _ = CAPS["plan_week"]
    return _render(_rows(
        "SELECT mp.date AS date, mp.slot AS slot, r.name AS meal, mp.servings AS servings,"
        " mp.status AS status, mp.is_training_day AS training"
        " FROM meal_plan mp LEFT JOIN recipes r ON r.id = mp.recipe_id"
        f" WHERE mp.date BETWEEN ? AND ? ORDER BY mp.date, {_SLOT_ORDER}, mp.slot LIMIT ?",
        (first.isoformat(), (first + timedelta(days=6)).isoformat(), max_rows + 1)),
        "plan_week")


def receipt_text(receipt_id: int) -> str:
    _valid_receipt_id(receipt_id)
    max_rows, _ = CAPS["receipt_text"]
    rows = _rows("SELECT merchant, purchased_on, raw_text FROM receipt_imports "
                 "WHERE id = ? AND status <> 'discarded'", (receipt_id,))
    if not rows:
        return ""  # missing or discarded: the same empty text
    row = rows[0]
    raw = row["raw_text"] if isinstance(row["raw_text"], str) else ""
    merchant = row["merchant"]
    if isinstance(merchant, str):
        merchant = redact_numbers(merchant)
    objs: list[dict[str, Any]] = [{"merchant": merchant,
                                   "purchased_on": row["purchased_on"]}]
    objs += [{"line": redact_numbers(line)} for line in raw.splitlines()
             if line.strip()]
    return _render(objs[:max_rows + 1], "receipt_text")


BLOCKS: Mapping[str, Callable[..., str]] = MappingProxyType({
    "pantry_snapshot": pantry_snapshot,
    "expiring_soon": expiring_soon,
    "targets": targets,
    "preferences": preferences,
    "recent_meals": recent_meals,
    "plan_week": plan_week,
    "receipt_text": receipt_text,
})


def _whole_number(text: str) -> int:
    if not _DIGITS.match(text):
        raise ValueError("not a whole number")
    return int(text)


def _start_text(text: str) -> str:
    _valid_start(text)
    return text


# need -> (text input -> its typed parameter; ValueError), for the blocks
# NEEDS gives a parameter.
_FROM_TEXT: Mapping[str, Callable[[str], Any]] = MappingProxyType({
    "recent_meals": lambda text: _valid_days(_whole_number(text)),
    "plan_week": _start_text,
    "receipt_text": lambda text: _valid_receipt_id(_whole_number(text)),
})
if set(BLOCKS) != set(NEEDS) or set(_FROM_TEXT) != {n for n, p in NEEDS.items() if p}:
    raise ImportError("ai.personal must build exactly the blocks of ai.registry.NEEDS")


# ------------------------------------------------------------- entry points


def check_params(needs: Sequence[str], inputs: Mapping[str, Any]) -> dict[str, tuple]:
    """The parameters of `needs`, from the task's checked `inputs` (need
    -> positional arguments). Reads nothing. InputError(field, "invalid")
    for a missing or malformed parameter (a caller bug)."""
    out: dict[str, tuple] = {}
    for need in needs:
        field = NEEDS[need]
        if field is None:
            out[need] = ()
            continue
        text = inputs.get(field)
        value = None
        if isinstance(text, str):
            try:
                value = _FROM_TEXT[need](text)
            except ValueError:
                pass
        if value is None:  # raised here: no exception context to carry
            raise InputError(field, "invalid")
        out[need] = (value,)
    return out


def item_count(text: str) -> int:
    """The rows in a block's `text` (module docstring): its lines, the
    TRUNCATED line not counted. A line is one JSON object and never holds a
    raw line break (JSON escapes it), so lines and rows are the same."""
    return sum(1 for line in text.split("\n") if line and line != TRUNCATED)


def build(needs: Sequence[str], inputs: Mapping[str, Any]) -> dict[str, str]:
    """The text of each block in `needs` (need -> text), with the
    parameters from `inputs`. For the router only: after the attempt's
    local verification, or for the owner's preview, which sends nothing
    (module docstring)."""
    params = check_params(needs, inputs)
    return {need: BLOCKS[need](*params[need]) for need in needs}
