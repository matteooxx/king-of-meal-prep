"""EN→IT translation cache.

Three-tier lookup:
  1. translations table (DB)        — instant
  2. static dict ~250 cooking terms — instant
  3. the AI task translate_terms    — one call per 100 misses, then cached
                                      forever with source 'ai'

Translations don't go stale, so we never expire entries.

translate_terms is a background task (`interactive=False`): translate_many
is called only from the background thread that app.py starts after a recipe
save (`_translate_recipe_in_background`), never from a request.
"""
from __future__ import annotations

import logging

import ai
import db
from ai.tasks.translate_terms import TERM_MAX, TERMS_MAX
from i18n.static_dict import lookup as static_lookup

log = logging.getLogger("king-of-meal-prep.i18n")


def _cache(en: str, it: str, source: str) -> None:
    try:
        db._conn().execute(
            "INSERT OR REPLACE INTO translations (english, italian, source) "
            "VALUES (?, ?, ?)",
            (en.lower(), it, source),
        )
    except Exception as e:
        log.warning("translate cache write failed for %r: %s", en, e)


def _sendable(en: str) -> bool:
    """Whether the task accepts `en` as a term: at most TERM_MAX characters
    (a longer one is left untranslated, never truncated: a cut name would be
    cached under the whole one) and encodable as UTF-8."""
    if len(en) > TERM_MAX:
        return False
    try:
        en.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def translate_many(items: list[str]) -> dict[str, str]:
    """Translate many at once; returns {english: italian} for the terms it
    could translate.

    Tier-0/1 (DB cache + static dict) hits are checked individually and
    short-circuit. The remaining distinct terms go to the AI task
    translate_terms in chunks of at most TERMS_MAX, so a 15-ingredient
    recipe costs one call. The task's schema fixes the reply's length to the
    chunk's: a reply of another length is unusable as a whole, and there is
    no per-item fallback call. An entry the task refuses (markup, a line
    break, a control character, blank, longer than ENTRY_MAX) comes back as
    None and only that term stays untranslated. When AI is unavailable the terms stay
    untranslated: an unusable chunk, or one too long for every configured
    provider (`too_long`), moves on to the next one; any other reason (not
    configured, cap reached, busy, offline) stops the rest.
    """
    out: dict[str, str] = {}
    misses: list[str] = []
    seen: set[str] = set()
    for en in items:
        en = (en or "").strip()
        if not en or en in out or en in seen:
            continue
        # Cache check
        row = db._conn().execute(
            "SELECT italian FROM translations WHERE english = ?", (en.lower(),)
        ).fetchone()
        if row and row["italian"]:
            out[en] = row["italian"]
            continue
        s = static_lookup(en)
        if s:
            _cache(en, s, source="static")
            out[en] = s
            continue
        seen.add(en)
        if not _sendable(en):
            log.info("translate_many: a term over %d characters left untranslated",
                     TERM_MAX)
            continue
        misses.append(en)

    for start in range(0, len(misses), TERMS_MAX):
        chunk = misses[start:start + TERMS_MAX]
        try:
            result = ai.run("translate_terms", terms=chunk)
        except ai.AIUnavailable as e:
            log.info("translate_many: AI unavailable (%s)", e.reason)
            if e.reason in ("invalid_output", "too_long"):
                continue  # this chunk's reply was unusable or too long; try the next
            break  # not configured, cap, busy, offline: the rest would fail too
        dropped = 0
        for en, it in zip(chunk, result.data):
            if it is None:  # an entry the task refused: left untranslated
                dropped += 1
                continue
            _cache(en, it, source="ai")
            out[en] = it
        if dropped:
            log.info("translate_many: %d unusable entries left untranslated", dropped)
    return out
