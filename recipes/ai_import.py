"""AI fallback for URL recipe parsing (the task `recipe_import_page`).

Used when recipes/scrape.py (recipe-scrapers library) returns nothing useful.
We fetch the page HTML through safe_fetch, strip it to the main content and
hand the text to `ai.run("recipe_import_page", page_text=...)`; the prompt,
its untrusted-page fence, the output schema and the post-processing live in
ai/tasks/recipe_import_page.py. The result has the same shape as
ScrapedRecipe so the calling endpoint doesn't care which path produced it.

NO PERSONAL DATA: the only input is public page text (a generic task).
Until 3.2.0 this was recipes/llm.py.
"""
from __future__ import annotations

import logging
from typing import Optional

import ai
from recipes.scrape import ScrapedRecipe

log = logging.getLogger("king-of-meal-prep.recipes.ai_import")

# The task's input limit (ai/tasks/recipe_import_page.py PAGE_MAX): less
# surface for prompt injection from a malicious page.
PAGE_MAX = 8_000
# AIUnavailable reasons parse_url passes on: "try later" or "too long for
# the AI that is set up", not "not a recipe".
PASS_THROUGH = frozenset({"busy", "cap_reached", "too_long"})


def _fetch_main(url: str) -> Optional[str]:
    """Fetch via the SSRF-hardened safe_fetch layer + reduce to the most-
    likely <main>/<article> block. Strips tags so the prompt stays compact."""
    from recipes.safe_fetch import fetch as safe_fetch, SafeFetchError
    try:
        html, _ = safe_fetch(url)
    except SafeFetchError as e:
        log.info("ai import fetch %s rejected: %s", url, e)
        return None
    try:
        from bs4 import BeautifulSoup
    except ImportError:
        log.error("beautifulsoup4 not installed")
        return None
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "nav", "header", "footer", "aside",
                     "form", "iframe", "noscript", "svg"]):
        tag.decompose()
    container = soup.find("main") or soup.find("article") or soup.body or soup
    text = container.get_text(separator="\n", strip=True)
    return text[:PAGE_MAX]


def parse_url(url: str) -> Optional[ScrapedRecipe]:
    """Fetch URL and ask the AI layer to extract a recipe. Returns None on:
        - fetch failure or an empty page
        - a "not a recipe" answer
        - AI unavailable (ai.AIUnavailable: not configured, provider
          failure, unusable reply); the caller answers its usual "could
          not parse this URL"
    Raises ai.AIUnavailable when the reason is `busy`, `cap_reached` or
    `too_long` (PASS_THROUGH): the page may well be a recipe, so the caller
    answers that reason's fixed sentence instead (503 / 429 / 422, as
    generation does).
    """
    page = _fetch_main(url)
    if not page or not page.strip():
        return None

    try:
        result = ai.run("recipe_import_page", page_text=page)
    except ai.AIUnavailable as e:
        log.info("ai import unavailable for %s: %s", url, e.reason)
        if e.reason in PASS_THROUGH:
            raise
        return None

    d = result.data  # validated, projected and checked by the task
    if not d["name"]:
        return None  # the task's "not a recipe" answer
    out: ScrapedRecipe = {
        "source_url": url,
        "name": d["name"],
        "servings": d["servings"],
        "total_time_min": d["total_time_min"],
        "active_time_min": d["active_time_min"],
        "ingredients": list(d["ingredients"]),
        "steps": list(d["steps"]),
        "cuisine": d["cuisine"],
        "notes": d["notes"],
        "image": None,
    }
    return out
