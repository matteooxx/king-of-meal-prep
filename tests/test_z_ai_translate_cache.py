"""Translation cache under schema 9, through the AI layer (R1.7).

i18n/translate.py:translate_many sends its cache misses to the task
translate_terms (`ai.run`), in chunks of at most TERMS_MAX, skips terms
over TERM_MAX, has no per-item fallback, and stores every AI translation
with source 'ai', so the next lookup is served from the cache.

The Check of R1 step 7 here: a second `translate_many` of the same terms
makes zero provider calls (test_check_second_translate_many_makes_zero_provider_calls).
Also: owner decision B (a bad entry drops only its term), and the stop
rule (an unusable chunk moves on; all_failed, busy and cap_reached stop
the rest, review #16 F2).

A fake Gemini behind httpx.MockTransport under the real router and
transport; no network. Generic example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)
from _fake_dns import FakeDns  # noqa: E402  (tests/_fake_dns.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory

import httpx

import ai
import config
import db
from ai import router as R
from ai.tasks.translate_terms import TERM_MAX, TERMS_MAX
from i18n import translate

KEY = "AIzaTEST-translate-key-0123456789"


def reset_database() -> None:
    db.close_thread_conn()
    database = Path(config.DB_PATH)
    for path in database.parent.glob(database.name + "*"):
        path.unlink()
    backup_dir = Path(os.environ["DB_BACKUP_DIR"])
    if backup_dir.exists():
        for path in backup_dir.iterdir():
            path.unlink()
    db.init()


# Terms that are in neither the cache nor the static dictionary.
TERM = "zzqx root"
OTHER = "qqvz leaf"


class _Body(httpx.SyncByteStream):
    """An unread body, as from a real connection (ai/transport.py streams)."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def __iter__(self):
        yield self.data


def streamed(status: int, body) -> httpx.Response:
    return httpx.Response(status, headers={"Content-Type": "application/json"},
                          stream=_Body(json.dumps(body).encode()))


def italian(term: str) -> str:
    return "it " + term


class FakeGemini:
    """generateContent stand-in: answers each request with `reply(terms)`
    (default: one Italian entry per term) and records the terms sent."""

    def __init__(self, reply=None) -> None:
        self.calls: list[list[str]] = []
        self.reply = reply or (lambda terms: [italian(t) for t in terms])
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        user = body["contents"][0]["parts"][0]["text"]
        terms = json.loads(user.split("Input (JSON):\n", 1)[1])
        self.calls.append(terms)
        if self.status != 200:
            return streamed(self.status, {"error": {"message": "unavailable"}})
        text = json.dumps(self.reply(terms), ensure_ascii=False)
        return streamed(200, {
            "candidates": [{"content": {"parts": [{"text": text}]},
                            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
        })


class TranslateCacheTests(unittest.TestCase):
    def setUp(self):
        reset_database()
        self.assertIsNone(translate.static_lookup(TERM))
        self.assertIsNone(translate.static_lookup(OTHER))
        self.gemini = FakeGemini()
        self.use_router(lambda provider: KEY)

    def use_router(self, keys) -> None:
        router = R.Router(resolver=FakeDns(), keys=keys,
                          http_transport=httpx.MockTransport(self.gemini))
        patcher = mock.patch.object(R, "_default", router)
        patcher.start()
        self.addCleanup(patcher.stop)

    def stored(self):
        return [
            tuple(row) for row in db._conn().execute(
                "SELECT english, italian, source FROM translations "
                "ORDER BY english"
            )
        ]

    def test_check_second_translate_many_makes_zero_provider_calls(self):
        expected = {OTHER: italian(OTHER), TERM: italian(TERM)}
        self.assertEqual(translate.translate_many([OTHER, TERM]), expected)
        self.assertEqual(self.gemini.calls, [[OTHER, TERM]])
        self.assertEqual(translate.translate_many([OTHER, TERM]), expected)
        self.assertEqual(len(self.gemini.calls), 1)  # zero provider calls
        self.assertEqual(
            self.stored(),
            [(OTHER, italian(OTHER), "ai"), (TERM, italian(TERM), "ai")],
        )

    def test_cache_and_static_hits_are_not_sent_and_duplicates_once(self):
        translate.translate_many([TERM])
        self.assertTrue(translate.static_lookup("garlic"))
        out = translate.translate_many(["garlic", TERM, OTHER, OTHER, " ", ""])
        self.assertEqual(set(out), {"garlic", TERM, OTHER})
        self.assertEqual(self.gemini.calls, [[TERM], [OTHER]])

    def test_misses_are_sent_in_chunks_of_terms_max(self):
        self.assertEqual(TERMS_MAX, 100)
        # A recipe's title and its 200 ingredients (app.py
        # _translate_recipe_in_background sends up to 201 names).
        names = [f"zzqx item {i}" for i in range(201)]
        out = translate.translate_many(names)
        self.assertEqual([len(c) for c in self.gemini.calls], [100, 100, 1])
        self.assertEqual(sum(self.gemini.calls, []), names)
        self.assertEqual(out, {n: italian(n) for n in names})

    def test_terms_over_term_max_are_skipped_not_truncated(self):
        self.assertEqual(TERM_MAX, 200)
        longest = "zzqx " + "a" * (TERM_MAX - 5)
        too_long = "zzqx " + "b" * (TERM_MAX - 4)
        self.assertEqual((len(longest), len(too_long)), (TERM_MAX, TERM_MAX + 1))
        self.gemini.reply = lambda terms: [f"it {i}" for i in range(len(terms))]
        out = translate.translate_many([too_long, TERM, longest])
        self.assertEqual(self.gemini.calls, [[TERM, longest]])
        self.assertEqual(out, {TERM: "it 0", longest: "it 1"})
        self.assertNotIn(too_long.lower(), [row[0] for row in self.stored()])
        # Only too-long terms: nothing is sent at all.
        self.assertEqual(translate.translate_many([too_long]), {})
        self.assertEqual(len(self.gemini.calls), 1)

    def test_a_reply_of_the_wrong_length_has_no_per_item_fallback(self):
        self.gemini.reply = lambda terms: [italian(terms[0])]
        self.assertEqual(translate.translate_many([OTHER, TERM]), {})
        # One retry on the same provider (Decision 16), then nothing: no
        # single-term calls, nothing cached.
        self.assertEqual(self.gemini.calls, [[OTHER, TERM], [OTHER, TERM]])
        self.assertEqual(self.stored(), [])

    def test_an_unusable_chunk_does_not_stop_the_next_one(self):
        names = [f"zzqx item {i}" for i in range(150)]
        # Chunk 1's reply is one entry short (invalid output, retried once).
        self.gemini.reply = lambda terms: (
            [italian(t) for t in terms][:-1] if len(terms) == 100
            else [italian(t) for t in terms])
        out = translate.translate_many(names)
        self.assertEqual([len(c) for c in self.gemini.calls], [100, 100, 50])
        self.assertEqual(out, {n: italian(n) for n in names[100:]})

    def test_a_bad_entry_drops_only_its_term(self):
        # Owner decision B: one entry with markup in a chunk of five.
        names = [f"zzqx herb {i}" for i in range(5)]
        self.gemini.reply = lambda terms: [
            "<b>erba</b>" if i == 2 else italian(t) for i, t in enumerate(terms)]
        out = translate.translate_many(names)
        good = [n for i, n in enumerate(names) if i != 2]
        self.assertEqual(out, {n: italian(n) for n in good})
        self.assertEqual(len(self.gemini.calls), 1)  # no extra calls
        self.assertEqual(sorted(row[0] for row in self.stored()), sorted(good))
        self.assertNotIn("<b>erba</b>", [row[1] for row in self.stored()])
        # The dropped term is asked again next time, alone.
        self.gemini.reply = lambda terms: [italian(t) for t in terms]
        self.assertEqual(translate.translate_many(names)[names[2]], italian(names[2]))
        self.assertEqual(self.gemini.calls[1], [names[2]])

    def test_an_over_long_entry_drops_only_its_term(self):
        # Review #16b: a 190-character name can get a 215-character Italian
        # reply. Only that term stays untranslated; the chunk is saved.
        long_name = "zzqx " + "l" * 185
        names = [f"zzqx herb {i}" for i in range(4)] + [long_name]
        self.assertEqual(len(long_name), 190)
        self.gemini.reply = lambda terms: [
            "it " + "l" * 212 if t == long_name else italian(t) for t in terms]
        out = translate.translate_many(names)
        good = names[:4]
        self.assertEqual(out, {n: italian(n) for n in good})
        self.assertEqual(len(self.gemini.calls), 1)  # no retry, no extra calls
        self.assertEqual(sorted(row[0] for row in self.stored()), sorted(good))
        # Next time only that term is asked again, and it stays untranslated.
        self.assertEqual(translate.translate_many(names), {n: italian(n) for n in good})
        self.assertEqual(self.gemini.calls[1], [long_name])

    def test_every_kind_of_bad_entry_is_dropped_alone(self):
        bad_entries = ["<i>x</i>", "riga\nnuova", "nul\x00", "tab\tx", "", "   ", '""',
                       "x" * 201]
        names = [f"zzqx item {i}" for i in range(len(bad_entries) + 1)]
        self.gemini.reply = lambda terms: bad_entries + [italian(terms[-1])]
        out = translate.translate_many(names)
        self.assertEqual(out, {names[-1]: italian(names[-1])})
        self.assertEqual(len(self.gemini.calls), 1)
        self.assertEqual([row[0] for row in self.stored()], [names[-1]])

    def count_runs(self):
        patcher = mock.patch.object(ai, "run", wraps=ai.run)
        run = patcher.start()
        self.addCleanup(patcher.stop)
        return run

    def refused_rows(self):
        return db._conn().execute(
            "SELECT COUNT(*) FROM ai_calls WHERE status = 'refused'").fetchone()[0]

    NAMES = [f"zzqx item {i}" for i in range(150)]

    def test_all_failed_stops_the_remaining_chunks(self):
        self.gemini.status = 500
        run = self.count_runs()
        self.assertEqual(translate.translate_many(self.NAMES), {})
        self.assertEqual(run.call_count, 1)
        self.assertEqual(len(self.gemini.calls), 1)
        self.assertEqual(self.refused_rows(), 0)

    def test_cap_reached_stops_the_remaining_chunks(self):
        db._conn().execute(
            "UPDATE ai_providers SET daily_cap_fast = 0 WHERE kind = 'gemini'")
        run = self.count_runs()
        self.assertEqual(translate.translate_many(self.NAMES), {})
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.gemini.calls, [])
        self.assertEqual(self.refused_rows(), 1)  # no second refusal row

    def test_busy_stops_the_remaining_chunks(self):
        with mock.patch.object(ai, "run", side_effect=ai.AIUnavailable("busy")) as run:
            self.assertEqual(translate.translate_many(self.NAMES), {})
        self.assertEqual(run.call_count, 1)
        self.assertEqual(self.refused_rows(), 0)

    def test_no_ai_leaves_terms_untranslated_without_error(self):
        self.use_router(lambda provider: None)  # no key: not_configured
        out = translate.translate_many(["garlic", TERM, OTHER])
        self.assertEqual(set(out), {"garlic"})
        self.assertEqual(self.gemini.calls, [])
        self.assertEqual([row[2] for row in self.stored()], ["static"])

    def test_the_single_term_path_is_gone(self):
        # translate() made one model call per term; R1.7 removed it.
        self.assertFalse(hasattr(translate, "translate"))
        self.assertFalse(hasattr(translate, "call"))


if __name__ == "__main__":
    unittest.main()
