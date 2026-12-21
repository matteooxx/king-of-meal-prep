"""translate_terms: English -> Italian cooking terms (final plan §3.5).

Called by `i18n/translate.py:translate_many`, in chunks of at most
TERMS_MAX cache misses, without the old per-item fallback. The prompt is
its pre-3.2.0 batch prompt moved verbatim: the instruction sentence is the
system text, the "Input (JSON):" line with the terms is the user text, so
`Prompt.text()` equals the old prompt byte for byte (checked in R1.3
against the old call site).

Output: a JSON array of strings with exactly one entry per input term
(minItems = maxItems = len(terms), set per call by `fit_schema`). The schema
keeps only a generous ceiling, ENTRY_CEILING characters, against absurd
output; a reply of another length, an entry that is not a string (null
included) or one over the ceiling is invalid output for the whole chunk.
Every entry is cached forever in `translations` and shown on recipe pages,
so `check`, entry by entry (`clean_entry`):
- normalises as the old code did where that is safe: surrounding
  whitespace stripped, then surrounding '"' and "'" stripped (the old
  `.strip().strip('"').strip("'")`), then whitespace again;
- drops (owner decision B, R1.7: the entry becomes None and only that term
  stays untranslated; the rest of the chunk is kept) what the old code let
  through or silently cut. `clean_entry` names the reason with
  CheckFailed; `check` turns it into None:
  - a line break inside the entry (`line_break`): the old code kept the
    first line;
  - any other control character, NUL included, and private-use or
    unassigned code points (`control_character`); format characters
    (Unicode Cf: soft hyphen, zero-width space, bidi overrides) are not
    rejected but deleted first, as planner/solver.py:fold_text does;
  - '<' or '>' (`markup`) unless the English term it translates contains
    the same character (templates escape them anyway: defence in depth);
  - an entry that is empty or whitespace-only once normalised (`blank`;
    the old code skipped the term, or cached an empty string for '""');
  - an entry longer than ENTRY_MAX once normalised (`too_long`): a
    190-character name can well have a 215-character Italian translation,
    and failing the chunk would drop up to 99 good translations and fail
    again on every later save (review #16b).
So the result is a list of the same length as the terms, each item the
translation or None.
"""
from __future__ import annotations

import json
import unicodedata
from typing import Any, Mapping

from ai.registry import (
    GENERIC,
    RECIPE_CONTENT,
    UNLIMITED,
    CheckFailed,
    Prompt,
    Spec,
    Task,
    register,
)

# Terms per call. Recipe save allows 200 ingredients, so the caller sends its
# cache misses in chunks of at most TERMS_MAX. 100 short entries fit in the
# 2,048 output tokens.
TERMS_MAX = 100
# app.py _LIMITS caps a recipe name and a reviewed ingredient's display name
# at 200, but a plain-text ingredient line is accepted up to 500 characters,
# so a longer name can reach translate_many, which leaves such a term
# untranslated (never truncated: a cut name would be cached under the
# whole one).
TERM_MAX = 200
ENTRY_MAX = 200  # display_name_it and name_it are capped at 200 as well
# The schema's ceiling, against absurd output only; check() drops what is
# over ENTRY_MAX (decision B).
ENTRY_CEILING = 1000


def min_output_tokens(inputs: Mapping[str, Any]) -> int:
    """The output this call needs (R2.5, "Riduci la riserva"): the reply is
    one translation per term, so it grows with the input. Estimated as the
    terms' UTF-8 bytes plus 4 per term (quotes, comma, space), times 1.5
    (Italian runs longer than English; margin), at 3 bytes per token, plus
    16 for the array and its wrapper. A provider whose window cannot hold
    that is skipped for this chunk (too long), never sent a cut-short
    budget; the router clamps it to max_output_tokens."""
    size = sum(len(t.encode("utf-8")) + 4 for t in inputs["terms"])
    return -(-size // 2) + 16  # ceil(size * 1.5 / 3) + 16

SYSTEM = (
    "Translate these cooking ingredient names from English to Italian. "
    "Reply with ONLY a JSON array of strings, same length and order as "
    "the input. Each string is the Italian translation, no quotes, no "
    "punctuation other than what's in the word."
)


def build(inputs: Mapping[str, Any]) -> Prompt:
    return Prompt(
        system=SYSTEM,
        user="Input (JSON):\n" + json.dumps(inputs["terms"], ensure_ascii=False),
    )


OUTPUT_SCHEMA = {
    "type": "array",
    # No minLength: an empty entry is `blank`, dropped by check (decision B).
    "items": {"type": "string", "maxLength": ENTRY_CEILING},
    "minItems": 1,
    "maxItems": TERMS_MAX,
}


def fit_schema(schema: dict, inputs: Mapping[str, Any]) -> dict:
    """One entry per term: minItems = maxItems = len(terms)."""
    n = len(inputs["terms"])
    schema["minItems"] = n
    schema["maxItems"] = n
    return schema


# Written as escapes: never put invisible characters in source literally.
_LINE_BREAKS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


def clean_entry(entry: str, term: str = "", path: str = "$") -> str:
    """One translation, normalised, or CheckFailed. `term` is the English
    input the entry translates."""
    # Format characters (Unicode Cf: soft hyphen, zero-width space, bidi
    # overrides, BOM) are deleted, as planner/solver.py:fold_text does.
    s = "".join(ch for ch in entry if unicodedata.category(ch) != "Cf").strip()
    for ch in s:
        if ch in _LINE_BREAKS:
            raise CheckFailed("line_break", path)
    for ch in s:
        cat = unicodedata.category(ch)
        if cat[0] == "C" or cat in ("Zl", "Zp"):  # Cc, Co, Cn (Cf is gone)
            raise CheckFailed("control_character", path)
    for ch in "<>":
        if ch in s and ch not in term:
            raise CheckFailed("markup", path)
    s = s.strip('"').strip("'").strip()
    if not s:
        raise CheckFailed("blank", path)
    if len(s) > ENTRY_MAX:
        raise CheckFailed("too_long", path)
    return s


def _entry_or_none(entry: str, term: str, path: str) -> str | None:
    try:
        return clean_entry(entry, term, path)
    except CheckFailed:
        return None


def check(data: list, inputs: Mapping[str, Any]) -> list[str | None]:
    """One item per term: the cleaned translation, or None for an entry
    clean_entry refuses (decision B: that term only stays untranslated)."""
    terms = inputs["terms"]
    return [_entry_or_none(e, terms[i], f"$[{i}]") for i, e in enumerate(data)]


TASK = register(Task(
    name="translate_terms",
    privacy=GENERIC,
    role="fast",
    inputs={
        "terms": Spec("text_list", max=TERMS_MAX, origin=RECIPE_CONTENT,
                      item_max=TERM_MAX),
    },
    output_schema=OUTPUT_SCHEMA,
    fit_schema=fit_schema,
    build=build,
    check=check,
    max_output_tokens=2048,  # the 3.1 Gemini client's generationConfig
    min_output_tokens=min_output_tokens,  # grows with the terms
    attempt_timeout_s=30,    # the 3.1 Gemini client's timeout
    total_timeout_s=90,
    # Bounded by the provider's fast cap (today 1,200 a day), §3.5.
    daily_cap=UNLIMITED,
    # Runs in the background thread after a recipe save (app.py
    # _translate_recipe_in_background): waits for its budget, never `busy`.
    interactive=False,
))
