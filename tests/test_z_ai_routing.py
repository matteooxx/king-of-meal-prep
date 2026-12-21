"""R2.5: multi-provider routing (final plan §3.2, §3.4; Release 2 step 5
and its Check; owner decision 2026-12-15 "Controllo nell'app").

The Check of R2 step 5, each item in its own test (names start with
test_check_):
- a private openai_compat provider first that refuses connections and
  Gemini second: a generic task is answered by Gemini, with two ai_calls
  rows under one run_id, localities 'private' and 'hosted';
- with Gemini disabled: local_ai_offline after at most one connect
  timeout, zero hosted requests, and the next call inside the breaker
  window makes no network attempt (no connect, no lookup).

Also: the structured-output ladder (step down, memory per provider and
fingerprint, the last rung counted as bad_request); context_truncated is
not retried on the same provider; the size check before sending skips a
provider whose context cannot hold the prompt (a `refused` row, no
lookup, no connect) and uses the next, and with none big enough the run
ends `too_long` (422 on the routes); the key is sent only when one is
set; the openai_compat Test is one GET /models; "Sent to:" names the
provider a run would really try first (caps and breaker included). A
personal task's prompt reaches a confirmed local provider through the real
transport on the LocalEndpoint of the attempt (R3.2b); a generic task
keeps its plain Classification.

Sockets are mocked under the real transport (tests/test_z_ai_pinning.py's
FakeNet); names resolve through tests/_fake_dns.py; a fake clock. No
network. Generic example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)
from _fake_dns import FakeDns, nxdomain  # noqa: E402

_DATA = data_dir()  # every test module fences the test database first
import os  # noqa: E402
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import dataclasses
import json
import unittest
from unittest import mock

import config

if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import db
import ai
from ai import boundary as B
from ai import registry
from ai import router as R
from ai import store
from ai.adapters import ProviderError
from ai.adapters import openai_compat as O

from test_z_ai_pinning import (  # noqa: E402  (shared fixtures)
    NAME,
    PRIVATE_V4,
    FakeNet,
    SendSpy,
    chat,
    header,
    http_reply,
)
from test_z_ai_router import (  # noqa: E402
    FakeClock,
    add_provider,
    answer,
    fake_task,
    gem,
    gemini_id,
    gemini_key,
    make_registry,
    reset_database,
    rows,
)

PRIVATE_URL = f"http://{NAME}:8080/v1"   # resolves to PRIVATE_V4 here
GEMINI_IP = "8.8.8.8"                    # FakeDns: Gemini's host is global
HOSTED_URL = "https://llm-gw.example/v1"  # FakeDns: *.example is global
COMPAT_KEY = "sk-routing-key-0123456789"  # fake fixture  gitleaks:allow
PAGE = "Chickpea stew. " * 533 + "Serve"  # 8,000 characters: the task's PAGE_MAX
# A context figure too small for PAGE even with the minimum answer: the
# prompt alone is about 3,156 tokens, the page import's minimum 768.
SMALL = 3500
RECIPE = json.dumps({"name": "Chickpea stew", "servings": 2, "total_time_min": 30,
                     "active_time_min": 10, "cuisine": None, "notes": None,
                     "ingredients": ["400 g chickpeas"], "steps": ["Simmer."]})
G_HOST = "generativelanguage.googleapis.com"


def bodies(net: FakeNet, address: str) -> list[dict]:
    """The JSON bodies of the requests written to `address`."""
    out = []
    for stream in net.streams:
        if stream.dialled == address and b"\r\n\r\n" in stream.written:
            raw = stream.written.split(b"\r\n\r\n", 1)[1]
            out.append(json.loads(raw) if raw else None)
    return out


def bad_format() -> bytes:
    """A 400 that error_code reads as a rejection of the rung."""
    return http_reply(400, {"error": {"message": "unsupported", "type": "invalid_request_error",
                                      "param": "response_format"}}, reason="Bad Request")


class RoutingCase(unittest.TestCase):
    """The real adapters (default ones: gemini and openai_compat) and the
    real transport over FakeNet; Gemini keyed; a private openai_compat
    provider by name at priority 0 (before Gemini)."""

    def setUp(self):
        reset_database()
        db.mark_setup_completed()  # the routes answer 409 before setup
        self.addCleanup(db.close_thread_conn)
        self.clock = FakeClock()
        self.dns = FakeDns({NAME: [PRIVATE_V4]})
        self.net = FakeNet()
        self.spy = SendSpy(self.net)

    def router(self, *tasks, **kw) -> R.Router:
        kw.setdefault("keys", gemini_key)
        return R.Router(send=self.spy, clock=self.clock, resolver=self.dns,
                        registry=make_registry(*tasks) if tasks else None, **kw)

    def private(self, **kw) -> int:
        kw.setdefault("priority", 0)
        return add_provider("Home", base_url=PRIVATE_URL, address_class="private", **kw)

    def disable_gemini(self) -> None:
        db._conn().execute("UPDATE ai_providers SET enabled = 0 WHERE kind = 'gemini'")

    def assertUnavailable(self, reason, router, task="fake_generic", inputs=None):
        with self.assertRaises(R.AIUnavailable) as cm:
            router.run(task, inputs or {"text": "x"})
        self.assertEqual((cm.exception.reason, cm.exception.message),
                         (reason, R.REASONS[reason]))
        return cm.exception

    def connects(self, address: str) -> int:
        return sum(1 for host, _ in self.net.connects if host == address)

    def call_rows(self, run_id=None) -> list[tuple]:
        where, params = ("run_id = ?", (run_id,)) if run_id else ("1", ())
        return [(r["provider_id"], r["locality"], r["status"], r["error_code"])
                for r in rows(where, params)]


# ----------------------------------------------------------------- Check


class CheckTests(RoutingCase):

    def test_check_a_refusing_private_provider_falls_back_to_gemini(self):
        pid = self.private()
        self.net.serve(PRIVATE_V4, "refuse")
        self.net.serve(GEMINI_IP, http_reply(200, gem(answer("from gemini"))))
        r = self.router(fake_task())
        result = r.run("fake_generic", {"text": "x"})
        self.assertEqual((result.data, result.provider_kind, result.locality),
                         ({"answer": "from gemini"}, "gemini", "hosted"))
        self.assertEqual(self.net.connects, [(PRIVATE_V4, 8080), (GEMINI_IP, 443)])
        # Two rows under one run_id: the private attempt and the hosted one.
        self.assertEqual(self.call_rows(result.run_id), [
            (pid, "private", "error", "connect_failed"),
            (gemini_id(), "hosted", "ok", None)])
        self.assertEqual({r["run_id"] for r in rows()}, {result.run_id})

    def test_check_gemini_disabled_is_local_ai_offline_after_one_connect_timeout(self):
        pid = self.private()
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, "timeout")
        r = self.router(fake_task())
        self.assertUnavailable("local_ai_offline", r)
        self.assertEqual(self.net.connects, [(PRIVATE_V4, 8080)])  # one, no hosted
        self.assertEqual(self.dns.calls, [NAME])
        self.assertEqual(self.call_rows(), [(pid, "private", "timeout", "connect_timeout")])
        # The connect timeout of a private address is 2 s (§3.2).
        [(_, kw)] = self.spy.calls
        self.assertEqual(kw["timeouts"].connect, R.CONNECT_TIMEOUT_S["private"])
        # Inside the breaker window: no network attempt at all.
        self.clock.advance(R.CONNECT_OPEN_S - 1)
        self.assertUnavailable("local_ai_offline", r)
        self.assertEqual(self.net.connects, [(PRIVATE_V4, 8080)])
        self.assertEqual(self.dns.calls, [NAME])
        self.assertEqual(len(self.spy.calls), 1)
        self.assertEqual(r.available("fake_generic"),
                         R.Availability("offline", "local_ai_offline"))
        # After it, the next call is the probe (the window was the cause).
        self.clock.advance(2)
        self.assertUnavailable("local_ai_offline", r)
        self.assertEqual(self.connects(PRIVATE_V4), 2)
        self.assertEqual(self.connects(GEMINI_IP), 0)

    def test_an_unresolvable_private_name_costs_one_lookup(self):
        # R2.5 brief: Unresolvable on private-only candidates ends
        # local_ai_offline after at most one lookup; the next call inside
        # the breaker window makes no lookup.
        self.private()
        self.disable_gemini()
        self.dns.table[NAME] = nxdomain()
        r = self.router(fake_task())
        self.assertUnavailable("local_ai_offline", r)
        self.assertEqual(self.dns.calls, [NAME])
        self.clock.advance(R.CONNECT_OPEN_S - 1)
        self.assertUnavailable("local_ai_offline", r)
        self.assertEqual(self.dns.calls, [NAME])
        self.assertEqual(self.net.connects, [])
        self.assertEqual(rows(), [])  # nothing reserved, nothing sent


class PersonalTests(RoutingCase):

    def test_a_personal_task_reaches_no_unconfirmed_provider(self):
        # §3.3, point 1: neither Gemini nor an unconfirmed private provider
        # is in a personal task's chain; nothing is looked up or sent.
        self.private()
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer())))
        r = self.router(fake_task("fake_personal", privacy=registry.PERSONAL,
                                  origin=registry.HOUSEHOLD))
        self.assertUnavailable("local_ai_required", r, "fake_personal")
        self.assertEqual((self.dns.calls, self.net.connects, self.spy.calls), ([], [], []))

    def test_a_personal_prompt_reaches_the_confirmed_local_provider(self):
        # R3.2b (§3.3, point 2): the router sends a personal task's prompt
        # to the LocalEndpoint verify_local() made of THIS attempt's
        # verdict, through the real transport, pinned to the verified
        # address. One lookup for the attempt: verify_local resolves nothing.
        pid = self.private(confirmed=True)
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer("local"))))
        r = self.router(fake_task("fake_personal", privacy=registry.PERSONAL,
                                  origin=registry.HOUSEHOLD))
        result = r.run("fake_personal", {"text": "SENTINEL-household"})
        self.assertEqual((result.data, result.locality), ({"answer": "local"}, "local"))
        self.assertEqual(self.dns.calls, [NAME])
        self.assertEqual(self.net.connects, [(PRIVATE_V4, 8080)])
        [sent] = bodies(self.net, PRIVATE_V4)
        self.assertIn("SENTINEL-household", json.dumps(sent))
        [(_, kw)] = self.spy.calls
        self.assertIs(type(kw["endpoint"]), B.LocalEndpoint)
        self.assertEqual(self.call_rows(), [(pid, "local", "ok", None)])

    def test_a_generic_task_on_a_confirmed_provider_keeps_its_classification(self):
        # Generic tasks are unchanged: no verify_local, the plain verdict.
        self.private(confirmed=True)
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer())))
        with mock.patch.object(B, "verify_local",
                               side_effect=AssertionError("verify_local called")):
            self.router(fake_task()).run("fake_generic", {"text": "x"})
        [(_, kw)] = self.spy.calls
        self.assertIs(type(kw["endpoint"]), B.Classification)


# ------------------------------------------------------- keys and probe


class KeyAndProbeTests(RoutingCase):

    def test_the_bearer_is_sent_only_when_a_key_is_set(self):
        pid = self.private()
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer())))
        keys = {}
        r = self.router(fake_task(), keys=lambda p: keys.get(p.id))
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data, {"answer": "ok"})
        self.assertEqual(header(self.net.streams[-1], "Authorization"), [])
        keys[pid] = "  " + COMPAT_KEY + "\n"  # stripped, as Gemini's
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data, {"answer": "ok"})
        self.assertEqual(header(self.net.streams[-1], "Authorization"),
                         [f"Bearer {COMPAT_KEY}"])
        keys[pid] = "   "  # blank: no key, still eligible (none needed)
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data, {"answer": "ok"})
        self.assertEqual(header(self.net.streams[-1], "Authorization"), [])
        self.assertEqual(r.provider_state(store.provider(pid)), "closed")

    def test_the_key_is_part_of_the_fingerprint(self):
        pid = self.private()
        keys = {pid: "sk-one-0123456789"}  # fake fixture  gitleaks:allow
        r = self.router(fake_task(), keys=lambda p: keys.get(p.id))
        task = make_registry(fake_task()).get("fake_generic")
        [before] = [c for c in r._candidates(task) if c.id == pid]
        keys[pid] = "sk-two-0123456789"  # fake fixture  gitleaks:allow
        [after] = [c for c in r._candidates(task) if c.id == pid]
        self.assertNotEqual(before.fingerprint, after.fingerprint)
        self.assertEqual(after.key, "sk-two-0123456789")  # fake fixture  gitleaks:allow

    def test_the_test_is_one_get_of_the_model_list(self):
        pid = self.private(models=("m-fast", "m-quality", "m-fast"))
        self.net.serve(PRIVATE_V4, http_reply(200, {"object": "list", "data": [
            {"id": "m-fast"}, {"id": "m-quality"}]}))
        r = self.router()
        self.assertTrue(r.test_provider(pid).ok)
        [stream] = self.net.streams
        self.assertTrue(stream.written.startswith(b"GET /v1/models HTTP/1.1\r\n"))
        self.assertEqual(header(stream, "Authorization"), [])
        # A model missing from the list.
        self.net.serve(PRIVATE_V4, http_reply(200, {"object": "list", "data": [
            {"id": "m-fast"}]}))
        self.assertEqual(r.test_provider(pid), R.TestOutcome("model_not_found", 200))
        self.assertEqual(len(self.net.streams), 2)  # still one request per Test


# ---------------------------------------------------------------- ladder


class LadderTests(RoutingCase):

    def test_format_unsupported_steps_down_and_is_remembered(self):
        pid = self.private()
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, bad_format(), http_reply(200, chat(answer("lower"))))
        r = self.router(fake_task())
        result = r.run("fake_generic", {"text": "x"})
        self.assertEqual(result.data, {"answer": "lower"})
        first, second = bodies(self.net, PRIVATE_V4)
        self.assertEqual(first["response_format"]["type"], "json_schema")
        self.assertEqual(second["response_format"], {"type": "json_object"})
        self.assertEqual(self.call_rows(result.run_id), [
            (pid, "private", "error", "format_unsupported"),
            (pid, "private", "ok", None)])
        self.assertEqual(r.rung(store.provider(pid)), "json_object")
        self.assertEqual(r.provider_state(store.provider(pid)), "closed")
        # The next run starts on the remembered rung: one request.
        r.run("fake_generic", {"text": "x"})
        self.assertEqual(len(bodies(self.net, PRIVATE_V4)), 3)
        self.assertEqual(bodies(self.net, PRIVATE_V4)[-1]["response_format"],
                         {"type": "json_object"})
        # A settings change (new fingerprint) starts at the top again.
        store.update_provider(pid, {"label": "Home 2"})
        self.assertEqual(r.rung(store.provider(pid)), "json_schema")
        r.run("fake_generic", {"text": "x"})
        self.assertEqual(bodies(self.net, PRIVATE_V4)[-1]["response_format"]["type"],
                         "json_schema")

    def test_a_step_down_is_not_a_breaker_failure(self):
        self.private()
        self.disable_gemini()
        server_error = http_reply(500, {"error": "x"}, reason="Server Error")
        # Two failures in a row (one short of the threshold), then a run
        # whose first reply refuses the rung and whose second fails again.
        self.net.serve(PRIVATE_V4, server_error, server_error, bad_format(), server_error)
        r = self.router(fake_task())
        for _ in range(2):
            self.assertUnavailable("local_ai_offline", r)
        self.assertUnavailable("local_ai_offline", r)
        # Had the refusal counted, the breaker would have opened on it and
        # the lower rung would never have been sent.
        self.assertEqual(len(bodies(self.net, PRIVATE_V4)), 4)
        self.assertEqual(bodies(self.net, PRIVATE_V4)[-1]["response_format"],
                         {"type": "json_object"})

    def test_format_unsupported_on_the_last_rung_counts_as_bad_request(self):
        # A server that echoes every request in its errors names
        # response_format even on the prompt rung: the breaker must still
        # trip (three runs), with no endless stepping.
        pid = self.private()
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, bad_format())
        r = self.router(fake_task())
        self.assertUnavailable("local_ai_offline", r)
        sent = bodies(self.net, PRIVATE_V4)
        self.assertEqual([b.get("response_format", {}).get("type") for b in sent],
                         ["json_schema", "json_object", None])
        self.assertEqual([x[3] for x in self.call_rows()],
                         ["format_unsupported", "format_unsupported", "bad_request"])
        self.assertEqual(r.rung(store.provider(pid)), "prompt")
        for _ in range(2):
            self.assertUnavailable("local_ai_offline", r)
        self.assertEqual(len(bodies(self.net, PRIVATE_V4)), 5)  # one per later run
        self.assertEqual(r.provider_state(store.provider(pid)), "open")
        self.assertUnavailable("local_ai_offline", r)
        self.assertEqual(len(bodies(self.net, PRIVATE_V4)), 5)  # held open

    def test_the_ladder_ends_even_if_its_memory_is_replaced(self):
        # Another run (e.g. with a newer fingerprint) may replace the shared
        # memory between a step down and the next attempt: the run still
        # goes only down, so it ends within the number of rungs.
        self.private()
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, bad_format())
        calls = []

        def guarded(request, **kw):  # a bug must fail the test, not hang it
            calls.append(request)
            if len(calls) > 10:
                raise AssertionError("the ladder did not end")
            return self.spy(request, **kw)
        r = R.Router(send=guarded, clock=self.clock, resolver=self.dns, keys=gemini_key,
                     registry=make_registry(fake_task()))
        with mock.patch.object(r, "_rung", lambda *a: "json_schema"):
            self.assertUnavailable("local_ai_offline", r)
        self.assertEqual(len(calls), 3)
        self.assertEqual([x[3] for x in self.call_rows()],
                         ["format_unsupported", "format_unsupported", "bad_request"])

    def test_a_wrapped_root_is_unwrapped_on_the_rung_used(self):
        # translate_terms' root array: wrapped on json_schema/json_object,
        # bare on prompt; the closure carries the rung.
        pid = self.private()
        self.disable_gemini()
        terms = ["chickpea stew", "baby spinach"]
        self.net.serve(PRIVATE_V4, bad_format(), bad_format(),
                       http_reply(200, chat(json.dumps(["stufato", "spinaci"]))))
        r = self.router()
        result = r.run("translate_terms", {"terms": terms})
        self.assertEqual(list(result.data), ["stufato", "spinaci"])
        self.assertEqual(r.rung(store.provider(pid)), "prompt")
        self.net.serve(PRIVATE_V4, http_reply(200, chat(json.dumps(["a", "b"]))))
        self.assertEqual(list(r.run("translate_terms", {"terms": terms}).data), ["a", "b"])


# ------------------------------------------------- context and the size check


def cut_chat(text: str) -> dict:
    """A reply cut at max_tokens (finish "length")."""
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "length"}],
            "usage": {"prompt_tokens": 2400, "completion_tokens": 900}}


def truncated_chat(text: str) -> dict:
    """A reply whose usage shows the prompt filled the 4096 window."""
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4096, "completion_tokens": 10}}


class ContextTests(RoutingCase):

    def test_context_truncated_is_not_retried_on_the_same_provider(self):
        pid = self.private()
        self.net.serve(PRIVATE_V4, http_reply(200, truncated_chat(answer())))
        self.net.serve(GEMINI_IP, http_reply(200, gem(answer("hosted"))))
        r = self.router(fake_task())
        result = r.run("fake_generic", {"text": "x"})
        self.assertEqual(result.data, {"answer": "hosted"})
        self.assertEqual(self.connects(PRIVATE_V4), 1)  # no Decision-16 retry
        self.assertEqual(self.call_rows(result.run_id), [
            (pid, "private", "invalid_output", "context_truncated"),
            (gemini_id(), "hosted", "ok", None)])

    def test_context_truncated_everywhere_is_too_long_not_try_again(self):
        self.private()
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, http_reply(200, truncated_chat(answer())))
        r = self.router(fake_task())
        e = self.assertUnavailable("too_long", r)
        self.assertNotIn("Try again", e.message)
        self.assertEqual(self.connects(PRIVATE_V4), 1)

    def test_a_hosted_context_refusal_is_not_retried_either(self):
        add_provider("Internet", base_url=HOSTED_URL, priority=0)
        self.disable_gemini()
        self.net.serve(GEMINI_IP, http_reply(400, {"error": {
            "code": "context_length_exceeded", "message": "too long"}}, reason="Bad Request"))
        r = self.router(fake_task())
        self.assertUnavailable("too_long", r)
        self.assertEqual(self.connects(GEMINI_IP), 1)

    def test_estimate_tokens_against_the_step_0_measurement(self):
        # Step 0: the page-import prompt, 9,368 characters, was 2,316 tokens
        # (4.04 characters per token). The estimate is above it by a margin.
        self.assertEqual(R.PROMPT_BYTES_PER_TOKEN, 3)
        estimate = R.estimate_tokens(9368, 0)
        self.assertEqual(estimate, 3123 + R.PROMPT_OVERHEAD_TOKENS)
        self.assertGreater(estimate, 2316 * 1.3)
        self.assertEqual(R.estimate_tokens(1, 10), 1 + R.PROMPT_OVERHEAD_TOKENS + 10)
        self.assertEqual(R.estimate_tokens(0, 0), R.PROMPT_OVERHEAD_TOKENS)
        for bad in (-1, 1.5, None, True):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                R.estimate_tokens(bad, 1)

    def test_prompt_bytes_counts_the_message_text_only(self):
        task = registry.get("recipe_import_page")
        inputs = task.check_inputs({"page_text": "Zuppa di ceci è pronta"})
        request = O.build_task_request(task, inputs, base_url="http://10.0.0.1/v1",
                                       model="m", key=None)
        prompt = task.prompt(inputs)
        expected = len(prompt.system.encode()) + len(prompt.user.encode())
        self.assertEqual(O.prompt_bytes(request), expected)
        self.assertLess(O.prompt_bytes(request), len(request.body))  # schema not counted
        self.assertGreater(O.prompt_bytes(request), len(prompt.system) + len(prompt.user))
        lower = O.build_task_request(task, inputs, base_url="http://10.0.0.1/v1",
                                     model="m", key=None, rung="json_object")
        self.assertGreater(O.prompt_bytes(lower), expected)  # the schema in the text

    def test_check_the_size_check_skips_a_too_small_provider_for_the_next(self):
        # An 8,000-character page against a private provider whose window
        # cannot hold even the task's minimum answer (SMALL): skipped before
        # any lookup or connect, recorded, and answered by Gemini.
        pid = self.private()
        store.update_provider(pid, {"context_tokens": SMALL})
        self.net.serve(GEMINI_IP, http_reply(200, gem(RECIPE)))
        r = self.router()
        result = r.run("recipe_import_page", {"page_text": PAGE})
        self.assertEqual((result.provider_kind, result.locality), ("gemini", "hosted"))
        self.assertEqual(self.dns.calls, [G_HOST])  # the private name never looked up
        self.assertEqual(self.connects(PRIVATE_V4), 0)
        rows_ = rows("run_id = ?", (result.run_id,))
        self.assertEqual([(x["provider_id"], x["provider_kind"], x["locality"], x["status"],
                           x["error_code"], x["model"], x["attempt"]) for x in rows_], [
            (pid, "openai_compat", "none", "refused", "context_truncated", "m-fast", 1),
            (gemini_id(), "gemini", "hosted", "ok", None, "gemini-2.5-flash", 2)])
        self.assertEqual(r.provider_state(store.provider(pid)), "closed")  # no count
        # Gemini (no context figure) is sent the task's whole limit.
        [gemini_body] = bodies(self.net, GEMINI_IP)
        self.assertEqual(gemini_body["generationConfig"]["maxOutputTokens"], 2048)
        # AI activity shows the owner why, with the provider's label.
        [skip] = [g for g in store.activity()["today"] if g["status"] == "refused"]
        self.assertEqual((skip["provider"], skip["reason"], skip["locality"]),
                         ("Home", "context_truncated", "none"))
        # The owner sets a larger context figure: the provider is used.
        store.update_provider(pid, {"context_tokens": 8192})
        self.net.serve(PRIVATE_V4, http_reply(200, chat(RECIPE)))
        result = r.run("recipe_import_page", {"page_text": PAGE})
        self.assertEqual((result.provider_kind, result.locality), ("openai_compat", "private"))
        self.assertEqual(bodies(self.net, PRIVATE_V4)[-1]["max_tokens"], 2048)  # room enough

    def test_check_an_8000_character_page_fits_a_4096_window_with_less_output(self):
        # Owner decision "Riduci la riserva": the request asks for the room
        # left after the (pessimistic) prompt estimate, at least the task's
        # minimum (768 for a page import), instead of skipping.
        pid = self.private()
        self.assertEqual(store.provider(pid).context_tokens, 4096)
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, http_reply(200, chat(RECIPE)))
        r = self.router()
        result = r.run("recipe_import_page", {"page_text": PAGE})
        self.assertEqual((result.provider_kind, result.locality), ("openai_compat", "private"))
        [body] = bodies(self.net, PRIVATE_V4)
        prompt = O.prompt_bytes(O.build_task_request(
            registry.get("recipe_import_page"),
            registry.get("recipe_import_page").check_inputs({"page_text": PAGE}),
            base_url=PRIVATE_URL, model="m-fast", key=None))
        expected = 4096 - R.estimate_tokens(prompt, 0)
        self.assertEqual(body["max_tokens"], expected)
        self.assertEqual(expected, 940)  # 9,370 bytes: 3,124 + 32 tokens of prompt
        self.assertGreaterEqual(expected, registry.get("recipe_import_page").min_output_tokens)
        # A short page is sent the task's whole limit.
        r.run("recipe_import_page", {"page_text": "Chickpea stew"})
        self.assertEqual(bodies(self.net, PRIVATE_V4)[-1]["max_tokens"], 2048)

    def test_the_output_floor_boundary(self):
        # room == floor: sent with max_tokens == floor; one token less: skipped.
        task = dataclasses.replace(fake_task(), max_output_tokens=2048, min_output_tokens=500)
        pid = self.private()
        self.disable_gemini()
        inputs = task.check_inputs({"text": "x"})
        prompt = O.prompt_bytes(O.build_task_request(task, inputs, base_url=PRIVATE_URL,
                                                     model="m-fast", key=None))
        exact = R.estimate_tokens(prompt, 0) + 500
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer())))
        store.update_provider(pid, {"context_tokens": exact})
        r = self.router(task)
        r.run("fake_generic", {"text": "x"})
        self.assertEqual(bodies(self.net, PRIVATE_V4)[-1]["max_tokens"], 500)
        store.update_provider(pid, {"context_tokens": exact - 1})
        self.assertUnavailable("too_long", r)
        self.assertEqual(self.connects(PRIVATE_V4), 1)

    def test_an_adapter_that_cannot_reduce_needs_room_for_the_whole_limit(self):
        # Gemini with a context figure set by the owner: no reduced budget
        # (its adapter sends the task's limit), so the whole limit must fit.
        db._conn().execute(
            "INSERT INTO settings_kv (key, value_json, updated_at, is_default) VALUES "
            "(?, '2100', '2026-12-15T00:00:00+00:00', 0)",
            (store.context_kv_key(gemini_id()),))
        r = self.router(dataclasses.replace(fake_task(), max_output_tokens=2048,
                                            min_output_tokens=100))
        self.assertUnavailable("too_long", r)  # ~45 + 2048 > 2100
        self.assertEqual(self.net.connects, [])
        db._conn().execute("UPDATE settings_kv SET value_json = '4096' WHERE key = ?",
                           (store.context_kv_key(gemini_id()),))
        self.net.serve(GEMINI_IP, http_reply(200, gem(answer())))
        r.run("fake_generic", {"text": "x"})
        self.assertEqual(bodies(self.net, GEMINI_IP)[-1]["generationConfig"]["maxOutputTokens"],
                         2048)

    def test_a_reply_cut_at_a_reduced_limit_is_not_retried(self):
        # finish "length" on a reduced request: the same request would be
        # cut again, so no Decision-16 retry; the next provider answers.
        pid = self.private()
        self.net.serve(PRIVATE_V4, http_reply(200, cut_chat(RECIPE)))
        self.net.serve(GEMINI_IP, http_reply(200, gem(RECIPE)))
        r = self.router()
        result = r.run("recipe_import_page", {"page_text": PAGE})
        self.assertEqual(result.provider_kind, "gemini")
        self.assertEqual(self.connects(PRIVATE_V4), 1)
        self.assertEqual(self.call_rows(result.run_id), [
            (pid, "private", "invalid_output", "max_tokens"),
            (gemini_id(), "hosted", "ok", None)])
        # Alone, the run ends too_long (a length failure), not "try again".
        self.disable_gemini()
        self.assertUnavailable("too_long", r, "recipe_import_page", {"page_text": PAGE})
        self.assertEqual(self.connects(PRIVATE_V4), 2)

    def test_a_cut_at_the_full_limit_still_gets_its_retry(self):
        # Not reduced (a short page): Decision 16 as before.
        self.private()
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, http_reply(200, cut_chat(RECIPE)))
        r = self.router()
        self.assertUnavailable("invalid_output", r, "recipe_import_page",
                               {"page_text": "Chickpea stew"})
        self.assertEqual(self.connects(PRIVATE_V4), 2)
        self.assertTrue(all(b["max_tokens"] == 2048 for b in bodies(self.net, PRIVATE_V4)))

    def test_the_context_rule_still_holds_on_a_reduced_request(self):
        # Prompt + completion above the figure still means the window
        # overflowed (the estimate was beaten): context_truncated.
        self.private()
        self.disable_gemini()
        over = {"choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": RECIPE}}],
                "usage": {"prompt_tokens": 3500, "completion_tokens": 700}}
        self.net.serve(PRIVATE_V4, http_reply(200, over))
        r = self.router()
        self.assertUnavailable("too_long", r, "recipe_import_page", {"page_text": PAGE})
        self.assertEqual([x[3] for x in self.call_rows()], ["context_truncated"])
        self.assertEqual(bodies(self.net, PRIVATE_V4)[0]["max_tokens"], 940)

    def test_check_no_provider_big_enough_is_too_long(self):
        pid = self.private()
        other = add_provider("LAN", base_url="http://10.0.0.9:8080/v1",
                             address_class="private", priority=0)
        for p in (pid, other):
            store.update_provider(p, {"context_tokens": SMALL})
        self.disable_gemini()
        r = self.router()
        e = self.assertUnavailable("too_long", r, "recipe_import_page", {"page_text": PAGE})
        self.assertNotIn("Try again", e.message)
        self.assertEqual((self.dns.calls, self.net.connects), ([], []))
        self.assertEqual(self.call_rows(), [
            (pid, "none", "refused", "context_truncated"),
            (other, "none", "refused", "context_truncated")])
        # A short page fits the same providers (the check is about size).
        self.net.serve(PRIVATE_V4, http_reply(200, chat(json.dumps({
            "name": None, "servings": None, "total_time_min": None,
            "active_time_min": None, "cuisine": None, "notes": None,
            "ingredients": [], "steps": []}))))
        r.run("recipe_import_page", {"page_text": "Chickpea stew"})
        self.assertEqual(self.connects(PRIVATE_V4), 1)

    def test_a_hosted_provider_has_no_size_check(self):
        add_provider("Internet", base_url=HOSTED_URL, priority=0)
        self.disable_gemini()
        self.assertIsNone(store.provider(gemini_id()).context_tokens)
        self.net.serve(GEMINI_IP, http_reply(200, chat(json.dumps({
            "name": None, "servings": None, "total_time_min": None,
            "active_time_min": None, "cuisine": None, "notes": None,
            "ingredients": [], "steps": []}))))
        r = self.router()
        result = r.run("recipe_import_page", {"page_text": PAGE})
        self.assertEqual(result.locality, "hosted")
        self.assertEqual(bodies(self.net, GEMINI_IP)[-1]["max_tokens"], 2048)

    def test_too_long_mixed_with_an_offline_provider_is_the_offline_reason(self):
        pid = self.private()
        store.update_provider(pid, {"context_tokens": SMALL})
        big = add_provider("LAN", base_url="http://10.0.0.9:8080/v1",
                           address_class="private", priority=0)
        store.update_provider(big, {"context_tokens": 100000})
        self.disable_gemini()
        r = self.router()  # LAN is big enough but refuses connections
        self.assertUnavailable("local_ai_offline", r, "recipe_import_page",
                               {"page_text": PAGE})

    # -- review #37

    def big_and_small(self):
        """Big (100000, refuses connections) then Home (SMALL), both before
        Gemini."""
        big = add_provider("Big", base_url="http://10.0.0.9:8080/v1",
                           address_class="private", priority=0)
        store.update_provider(big, {"context_tokens": 100000})
        small = self.private()  # same priority: id order puts Big first
        store.update_provider(small, {"context_tokens": SMALL})
        self.net.serve("10.0.0.9", "refuse")
        self.assertEqual([c.provider.id for c in self.router()._candidates(
            registry.get("recipe_import_page"))][:2], [big, small])
        return big, small

    def test_a_skip_row_does_not_settle_the_pending_failed_row(self):
        # §3.7: the run keeps a counting row while it falls back; the skip
        # write must leave the previous failed attempt `started`.
        big, small = self.big_and_small()
        self.net.serve(GEMINI_IP, http_reply(200, gem(RECIPE)))
        seen = []
        real = store.record_skip

        def spy(**kw):
            seen.append([(x["provider_id"], x["status"]) for x in rows()])
            return real(**kw)
        with mock.patch.object(store, "record_skip", spy):
            result = self.router().run("recipe_import_page", {"page_text": PAGE})
        self.assertEqual(seen, [[(big, "started")]])
        self.assertEqual(self.call_rows(result.run_id), [
            (big, "private", "error", "connect_failed"),
            (small, "none", "refused", "context_truncated"),
            (gemini_id(), "hosted", "ok", None)])

    def test_too_small_next_to_a_held_provider_is_offline_not_too_long(self):
        big, small = self.big_and_small()
        self.disable_gemini()
        r = self.router()
        self.assertUnavailable("local_ai_offline", r, "recipe_import_page", {"page_text": PAGE})
        # Second run: Big held open by its breaker, Home too small.
        self.assertUnavailable("local_ai_offline", r, "recipe_import_page", {"page_text": PAGE})
        self.assertEqual(self.connects("10.0.0.9"), 1)

    def test_size_skips_are_never_counted_by_the_breaker(self):
        pid = self.private()
        store.update_provider(pid, {"context_tokens": SMALL})
        self.disable_gemini()
        r = self.router()
        for _ in range(R.FAILURE_THRESHOLD + 2):
            self.assertUnavailable("too_long", r, "recipe_import_page", {"page_text": PAGE})
        self.assertEqual(r.provider_state(store.provider(pid)), "closed")
        self.assertEqual(r.breaker.peek(pid, r._candidates(
            registry.get("recipe_import_page"))[0].fingerprint), "closed")

    # -- translation (review #37, b)

    def test_a_translation_chunk_whose_answer_cannot_fit_is_skipped(self):
        # translate_terms' minimum output grows with its terms: a chunk of
        # long terms whose answer cannot fit the window is skipped (too
        # long), never sent with a budget that would cut the array.
        pid = self.private()
        self.disable_gemini()
        task = registry.get("translate_terms")
        long_terms = [f"{'slow roasted heirloom vegetable medley ' * 4}{i}"[:150]
                      for i in range(60)]
        self.assertGreater(task.output_floor(task.check_inputs({"terms": long_terms})), 2048 - 1)
        r = self.router()
        self.assertUnavailable("too_long", r, "translate_terms", {"terms": long_terms})
        self.assertEqual(self.net.connects, [])
        # Ordinary terms: the whole limit, nothing reduced.
        terms = ["chickpea stew", "baby spinach"] * 50
        floor = task.output_floor(task.check_inputs({"terms": terms}))
        self.assertLess(floor, 2048)
        self.net.serve(PRIVATE_V4, http_reply(200, chat(json.dumps(
            {"result": ["voce"] * 100}))))
        self.assertEqual(len(r.run("translate_terms", {"terms": terms}).data), 100)
        self.assertEqual(bodies(self.net, PRIVATE_V4)[-1]["max_tokens"], 2048)
        self.assertEqual(r.provider_state(store.provider(pid)), "closed")

    def test_the_translation_floor_grows_with_the_terms(self):
        task = registry.get("translate_terms")
        floor = lambda terms: task.output_floor(task.check_inputs({"terms": terms}))
        self.assertEqual(floor(["ab"]), 3 + 16)              # ceil(6 / 2) + 16
        self.assertEqual(floor(["ab", "cdef"]), 7 + 16)      # ceil(14 / 2) + 16
        self.assertLess(floor(["x"] * 10), floor(["x"] * 20))
        self.assertEqual(floor(["y" * 200] * 100), 2048)     # clamped to the limit

    def test_min_output_tokens_is_checked_at_registration(self):
        for bad in (0, -1, 2049, 1.5, "768", True):
            with self.subTest(bad=bad), self.assertRaises(registry.RegistrationError):
                make_registry(dataclasses.replace(fake_task(), max_output_tokens=2048,
                                                  min_output_tokens=bad))
        for good in (1, 2048, lambda inputs: 10, None):
            make_registry(dataclasses.replace(fake_task(), max_output_tokens=2048,
                                              min_output_tokens=good))
        self.assertEqual(registry.get("recipe_import_page").min_output_tokens, 768)
        self.assertEqual(registry.get("recipe_generate").min_output_tokens, 1024)


# -------------------------------------------------------------- "Sent to:"


class SentToTests(RoutingCase):

    def test_sent_to_skips_a_provider_over_its_cap(self):
        pid = add_provider("Internet", base_url=HOSTED_URL, priority=0, caps=(1, 1, None))
        self.net.serve(GEMINI_IP, http_reply(200, chat(answer("internet"))))
        r = self.router(fake_task())
        self.assertEqual(r.available("fake_generic"), R.Availability("ready", None, "Internet"))
        self.assertEqual(r.run("fake_generic", {"text": "x"}).provider_label, "Internet")
        # Its cap for the role is used up: a run would go to Gemini.
        self.assertEqual(r.available("fake_generic"), R.Availability("ready", None, "Gemini"))
        self.net.serve(GEMINI_IP, http_reply(200, gem(answer("gemini"))))
        self.assertEqual(r.run("fake_generic", {"text": "x"}).provider_label, "Gemini")
        # Every candidate over its cap: offline, cap_reached.
        db._conn().execute("UPDATE ai_providers SET daily_cap_fast = 1 WHERE kind = 'gemini'")
        self.assertEqual(r.available("fake_generic"), R.Availability("offline", "cap_reached"))
        self.assertUnavailable("cap_reached", r)
        self.assertEqual(store.provider(pid).daily_cap("fast"), 1)

    def test_sent_to_follows_the_breaker_and_the_task_cap(self):
        self.private()
        self.net.serve(PRIVATE_V4, "refuse")
        self.net.serve(GEMINI_IP, http_reply(200, gem(answer())))
        r = self.router(fake_task(daily_cap=2))
        self.assertEqual(r.available("fake_generic"), R.Availability("ready", None, "Home"))
        r.run("fake_generic", {"text": "x"})  # Home refused: breaker open
        self.assertEqual(r.available("fake_generic"), R.Availability("ready", None, "Gemini"))
        r.run("fake_generic", {"text": "x"})
        # The task's daily_cap (2 runs) is reached: offline, cap_reached.
        self.assertEqual(r.available("fake_generic"), R.Availability("offline", "cap_reached"))
        self.assertUnavailable("cap_reached", r)

    def test_sent_to_with_one_held_and_one_capped_is_offline(self):
        self.private()
        add_provider("Internet", base_url=HOSTED_URL, priority=1, caps=(0, 0, None))
        self.disable_gemini()
        self.net.serve(PRIVATE_V4, "refuse")
        r = self.router(fake_task())
        self.assertUnavailable("all_failed", r)
        self.assertEqual(r.available("fake_generic"), R.Availability("offline", "all_failed"))

    def test_the_status_route_names_the_cap_aware_provider(self):
        import app as app_module  # noqa: F401  (the routes)
        from app import app as flask_app
        add_provider("Internet", base_url=HOSTED_URL, priority=0, caps=(5, 0, None))
        r = self.router(keys=gemini_key)
        with mock.patch.object(R, "_default", r):
            tasks = flask_app.test_client().get("/api/ai/status").get_json()["tasks"]
        # Generation (quality role): Internet's quality cap is 0 -> Gemini.
        self.assertEqual((tasks["recipe_generate"]["state"], tasks["recipe_generate"]["provider"]),
                         ("ready", "Gemini"))
        self.assertEqual(tasks["translate_terms"]["provider"], "Internet")


# --------------------------------------------------------------- routes


class RouteMappingTests(RoutingCase):

    def setUp(self):
        super().setUp()
        from app import app as flask_app
        from extensions import limiter
        limiter.reset()
        self.addCleanup(limiter.reset)
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token}

    def test_too_long_is_422_with_its_sentence_on_every_task_route(self):
        from recipes import ai_import
        with mock.patch.object(ai, "run", side_effect=ai.AIUnavailable("too_long")):
            generated = self.client.post("/api/recipes/generate", json={"prompt": "soup"},
                                         headers=self.headers)
            with mock.patch("app.recipes_scrape.scrape", return_value=None), \
                    mock.patch.object(ai_import, "_fetch_main", return_value="A page"):
                imported = self.client.post("/api/recipes/from-url",
                                            json={"url": "https://recipes.example/x"},
                                            headers=self.headers)
        for response in (generated, imported):
            self.assertEqual(response.status_code, 422)
        self.assertEqual(generated.get_json(), {"error": R.REASONS["too_long"]})
        # R2.6: a page cannot be "a shorter text": the URL import's own sentence.
        import app as app_module
        self.assertEqual(imported.get_json(), {"error": app_module.URL_IMPORT_TOO_LONG})

    def test_the_other_reasons_keep_their_status(self):
        from extensions import limiter
        for reason, status in (("cap_reached", 429), ("busy", 503), ("not_configured", 503),
                               ("all_failed", 503), ("local_ai_offline", 503),
                               ("invalid_output", 503)):
            limiter.reset()
            with self.subTest(reason=reason), \
                    mock.patch.object(ai, "run", side_effect=ai.AIUnavailable(reason)):
                response = self.client.post("/api/recipes/generate", json={"prompt": "soup"},
                                            headers=self.headers)
                self.assertEqual((response.status_code, response.get_json()),
                                 (status, {"error": R.REASONS[reason]}))

    def test_translations_go_on_after_a_chunk_too_long(self):
        from i18n import translate
        calls = []

        def run(task, **inputs):
            calls.append(inputs["terms"])
            if len(calls) == 1:
                raise ai.AIUnavailable("too_long")
            return mock.Mock(data=["voce"] * len(inputs["terms"]))
        terms = [f"term number {i}" for i in range(150)]  # two chunks of <= 100
        with mock.patch.object(ai, "run", side_effect=run):
            out = translate.translate_many(terms)
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(out), 50)  # the second chunk was translated


if __name__ == "__main__":
    unittest.main()
