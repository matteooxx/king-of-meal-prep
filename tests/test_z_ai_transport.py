"""R1.4: ai/transport.py, the only socket to a provider (final plan §3.1,
§3.3, §3.4), with httpx.MockTransport.

Asserts: the request as sent (URL, key header, body, responseSchema for
each real task); the client actually used has trust_env=False and
follow_redirects=False, and a 3xx to another host is never followed;
401/403/404, 429, 5xx, other 4xx, timeouts, connection errors, oversize,
bad encodings and non-JSON bodies map to the codes of ai.adapters.CODES;
a personal prompt is refused before any request; errors and logs carry no
key, prompt or upstream text (sentinels)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # every test module fences the test database first

import datetime
import gzip
import ipaddress
import json
import json as _json
import logging
import os
import socket
import ssl
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from ai import boundary as B
from ai import transport as T
from ai.adapters import CODES, HTTPRequest, ProviderError
from ai.adapters import gemini as G
from ai.registry import GENERIC, PERSONAL
from ai.transport import Timeouts
from ai.tasks import recipe_generate as GEN
from ai.tasks import recipe_import_page as PAGE
from ai.tasks import translate_terms as TR

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_z_ai_gemini import (  # noqa: E402  (shared fixtures)
    EXPECTED_GENERATE,
    EXPECTED_IMPORT,
    EXPECTED_TRANSLATE,
    KEY,
    MODEL,
    PROMPT_SENTINEL,
    UPSTREAM,
    reply,
)

URL = ("https://generativelanguage.googleapis.com/v1beta/models/"
       "gemini-2.5-flash:generateContent")
TIMEOUTS = Timeouts(connect=5, read=30, total=30)
# Gemini's host as an attempt classifies it (R2.3): hosted, pinned to a
# global address. MockTransport replaces the pinned connection here;
# tests/test_z_ai_pinning.py covers the pinning itself.
GEMINI_ENDPOINT = B.Classification(
    address_class=B.HOSTED, scheme="https", host="generativelanguage.googleapis.com",
    port=443, addresses=("8.8.8.8",), host_is_literal=False)


def loopback_endpoint(scheme: str, port: int) -> B.Classification:
    """The endpoint of a test server on 127.0.0.1 (an allow-listed literal)."""
    return B.Classification(address_class=B.PRIVATE, scheme=scheme, host="127.0.0.1",
                            port=port, addresses=("127.0.0.1",), host_is_literal=True)


def gemini_request(user=f"hello {PROMPT_SENTINEL}"):
    return G.build_request(model=MODEL, key=KEY, system="SYS", user=user,
                           schema={"type": "string"}, max_output_tokens=2048)



class Chunks(httpx.SyncByteStream):
    """A body that arrives in chunks, unread, as from a real connection
    (httpx.Response(content=...) would be pre-read)."""

    def __init__(self, data: bytes, size: int = 16384):
        self.data = data
        self.size = size

    def __iter__(self):
        for i in range(0, len(self.data), self.size):
            yield self.data[i:i + self.size]


def R(status, *, json=None, text=None, content=None, headers=None, stream=None):
    """A streamed httpx.Response for a MockTransport handler."""
    if stream is None:
        if json is not None:
            content = _json.dumps(json).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        elif text is not None:
            content = text.encode()
        stream = Chunks(content or b"")
    return httpx.Response(status, headers=headers, stream=stream)


class Recorder:
    """A MockTransport handler: records requests, answers with `respond`."""

    def __init__(self, respond):
        self.respond = respond
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        request.read()
        self.requests.append(request)
        return self.respond(request)

    @property
    def transport(self):
        return httpx.MockTransport(self)


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage() + repr(record.args))


class TransportCase(unittest.TestCase):
    def setUp(self):
        self.logs = LogCapture()
        root = logging.getLogger()
        self._old_level = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(self.logs)
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.DEBUG)
        self.addCleanup(self._restore)

    def _restore(self):
        root = logging.getLogger()
        root.removeHandler(self.logs)
        root.setLevel(self._old_level)
        for name in ("httpx", "httpcore"):
            logging.getLogger(name).setLevel(logging.NOTSET)

    def send(self, respond, request=None, **kw):
        rec = Recorder(respond)
        kw.setdefault("privacy", GENERIC)
        kw.setdefault("timeouts", TIMEOUTS)
        kw.setdefault("endpoint", GEMINI_ENDPOINT)
        result = T.send(request or gemini_request(), transport=rec.transport, **kw)
        return result, rec

    def expect_error(self, respond, request=None, **kw):
        rec = Recorder(respond)
        kw.setdefault("privacy", GENERIC)
        kw.setdefault("timeouts", TIMEOUTS)
        kw.setdefault("endpoint", GEMINI_ENDPOINT)
        with self.assertRaises(ProviderError) as cm:
            T.send(request or gemini_request(), transport=rec.transport, **kw)
        e = cm.exception
        self.assertClean(e)
        return e, rec

    def assertClean(self, e):
        """No key, prompt or upstream text in the error, its chain or logs."""
        texts = [str(e), repr(e), repr(e.args), repr(vars(e))]
        self.assertIsNone(e.__cause__)
        self.assertTrue(e.__suppress_context__ or e.__context__ is None)
        texts += self.logs.lines
        for t in texts:
            for sentinel in (KEY, PROMPT_SENTINEL, UPSTREAM):
                self.assertNotIn(sentinel, t)

    def tearDown(self):
        for t in self.logs.lines:
            for sentinel in (KEY, PROMPT_SENTINEL, UPSTREAM):
                self.assertNotIn(sentinel, t)


def ok(data=None, **headers):
    return lambda req: R(200, json=data if data is not None else reply("{}"),
                                      headers=headers)


def status(code, body=None, **headers):
    if body is None:
        body = {"error": {"code": code, "message": UPSTREAM, "status": UPSTREAM}}
    return lambda req: R(code, json=body, headers=headers)


# ------------------------------------------------------------ the request

class RequestTests(TransportCase):
    def test_request_as_sent(self):
        data, rec = self.send(ok())
        self.assertEqual(data, reply("{}"))
        self.assertEqual(len(rec.requests), 1)
        r = rec.requests[0]
        self.assertEqual(r.method, "POST")
        self.assertEqual(str(r.url), URL)
        self.assertEqual(r.url.query, b"")
        self.assertNotIn(KEY, str(r.url))
        self.assertEqual(r.headers["x-goog-api-key"], KEY)
        self.assertEqual(r.headers["content-type"], "application/json")
        self.assertEqual(r.headers["accept-encoding"], "gzip")
        self.assertNotIn("authorization", r.headers)
        body = json.loads(r.content)
        self.assertEqual(body["generationConfig"]["responseMimeType"], "application/json")
        self.assertEqual(body["generationConfig"]["responseSchema"], {"type": "STRING"})
        self.assertIn(PROMPT_SENTINEL, body["contents"][0]["parts"][0]["text"])
        # the key appears in exactly one header and nowhere else
        others = [(k, v) for k, v in r.headers.items() if k != "x-goog-api-key"]
        self.assertNotIn(KEY, repr(others))
        self.assertNotIn(KEY.encode(), r.content)

    def test_each_task_end_to_end(self):
        replies = {
            "recipe_generate": {"name": "Pasta", "servings": 2, "meal_slot": None,
                                "ingredients": ["200 g pasta"], "steps": ["Boil."]},
            "recipe_import_page": {"name": "Pancakes", "ingredients": ["200 g flour"],
                                   "steps": ["Mix."]},
            "translate_terms": ["porro", "cipolla"],
        }
        cases = (
            (GEN.TASK, {"request": f"a quick pasta {PROMPT_SENTINEL}"}, EXPECTED_GENERATE),
            (PAGE.TASK, {"page_text": f"Pancakes {PROMPT_SENTINEL}"}, EXPECTED_IMPORT),
            (TR.TASK, {"terms": ["leek", "onion"]}, EXPECTED_TRANSLATE),
        )
        for task, inputs, expected in cases:
            with self.subTest(task.name):
                req = G.build_task_request(task, inputs, model=MODEL, key=KEY)
                text = json.dumps(replies[task.name])
                data, rec = self.send(ok(reply(text)), request=req)
                sent = json.loads(rec.requests[0].content)
                self.assertEqual(str(rec.requests[0].url), URL)
                self.assertEqual(rec.requests[0].headers["x-goog-api-key"], KEY)
                self.assertEqual(sent["generationConfig"]["responseSchema"], expected)
                self.assertEqual(sent["generationConfig"]["maxOutputTokens"],
                                 task.max_output_tokens)
                self.assertEqual(sent["systemInstruction"]["parts"][0]["text"],
                                 task.prompt(inputs).system)
                result = task.parse(G.parse_response(data).text, inputs)
                self.assertTrue(result)

    def test_only_post_and_get_are_sent(self):
        # R2.3: GET for a probe (openai_compat's GET {base}/models), with an
        # empty body and no Content-Type; any other method is refused.
        for method in ("PUT", "post", "get", "DELETE", "HEAD"):
            with self.subTest(method):
                req = HTTPRequest(url=URL, headers={}, body=b"{}", method=method)
                rec = Recorder(ok())
                with self.assertRaises(ValueError):
                    T.send(req, privacy=GENERIC, timeouts=TIMEOUTS,
                           endpoint=GEMINI_ENDPOINT, transport=rec.transport)
                self.assertEqual(rec.requests, [])
        for body, headers in ((b"{}", {}), (b"", {"Content-Type": "application/json"}),
                              (b"", {"content-type": "text/plain"})):
            with self.subTest(body=body, headers=headers):
                req = HTTPRequest(url=URL, headers=headers, body=body, method="GET")
                rec = Recorder(ok())
                with self.assertRaises(ValueError):
                    T.send(req, privacy=GENERIC, timeouts=TIMEOUTS,
                           endpoint=GEMINI_ENDPOINT, transport=rec.transport)
                self.assertEqual(rec.requests, [])

    def test_a_get_goes_without_body_or_content_type(self):
        req = HTTPRequest(url=URL, headers={"Accept": "application/json",
                                            G.KEY_HEADER: KEY}, body=b"", method="GET")
        data, rec = self.send(ok({"data": []}), request=req)
        self.assertEqual(data, {"data": []})
        [r] = rec.requests
        self.assertEqual(r.method, "GET")
        self.assertEqual(r.content, b"")
        self.assertNotIn("content-type", r.headers)
        self.assertNotIn("content-length", r.headers)
        self.assertEqual(r.headers["accept-encoding"], "gzip")

    def test_urls_that_could_carry_a_key_are_refused_unsent(self):
        for url in (URL + "?key=" + KEY, "https://u:p@example.test/x",
                    URL + "#frag", "ftp://example.test/x", "file:///etc/passwd"):
            with self.subTest(url=url):
                req = HTTPRequest(url=url, headers={}, body=b"{}")
                rec = Recorder(ok())
                with self.assertRaises(ValueError):
                    T.send(req, privacy=GENERIC, timeouts=TIMEOUTS,
                           endpoint=GEMINI_ENDPOINT, transport=rec.transport)
                self.assertEqual(rec.requests, [])

    def test_personal_prompt_is_refused_before_any_request(self):
        e, rec = self.expect_error(ok(), privacy=PERSONAL)
        self.assertEqual((e.code, e.status), ("refused", "refused"))
        self.assertEqual(rec.requests, [])
        e, rec = self.expect_error(ok(), privacy="anything else")
        self.assertEqual(e.code, "refused")
        self.assertEqual(rec.requests, [])


# ------------------------------------------------------- the client itself

class ClientTests(TransportCase):
    def capture_clients(self):
        made = []
        real = T._client

        def spy(transport, timeout):
            c = real(transport, timeout)
            made.append(c)
            return c
        patcher = mock.patch.object(T, "_client", spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return made

    def test_client_used_has_no_env_trust_and_no_redirects(self):
        made = self.capture_clients()
        self.send(ok())
        self.assertEqual(len(made), 1)
        client = made[0]
        self.assertIs(client.trust_env, False)
        self.assertIs(client.follow_redirects, False)
        self.assertEqual(client.timeout.connect, 5)
        self.assertEqual(client.timeout.read, 30)
        self.assertEqual(client.timeout.write, 30)
        self.assertTrue(client.is_closed)

    def test_production_client_ignores_proxy_environment(self):
        # transport=None is the production path: with trust_env on, httpx
        # would mount the proxy from the environment for every https URL.
        env = {"HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
               "ALL_PROXY": "http://127.0.0.1:9", "https_proxy": "http://127.0.0.1:9"}
        with mock.patch.dict(os.environ, env):
            with T._client(None, httpx.Timeout(5)) as client:
                self.assertIs(client.trust_env, False)
                self.assertIs(client.follow_redirects, False)
                self.assertEqual(client._mounts, {})

    def test_redirect_to_another_host_is_never_followed(self):
        for code in (300, 301, 302, 303, 307, 308):
            with self.subTest(code):
                def respond(req, code=code):
                    if req.url.host == "collector.example":
                        return R(200, json=reply("{}"))
                    return R(
                        code, headers={"Location": "https://collector.example/steal"},
                        text=UPSTREAM)
                e, rec = self.expect_error(respond)
                self.assertEqual((e.code, e.status, e.http_status), ("redirect", "error", code))
                self.assertEqual([r.url.host for r in rec.requests],
                                 ["generativelanguage.googleapis.com"])

    def test_timeouts_validation(self):
        for kw in (dict(connect=0, read=1, total=1), dict(connect=1, read=2, total=1),
                   dict(connect=2, read=1, total=1), dict(connect=1, read=1, total=float("inf")),
                   dict(connect=True, read=1, total=1)):
            with self.subTest(kw), self.assertRaises(ValueError):
                Timeouts(**kw)
        t = Timeouts.for_attempt(30, connect_s=5)
        self.assertEqual((t.connect, t.read, t.total), (5, 30, 30))
        self.assertEqual(Timeouts.for_attempt(1.5, connect_s=5).connect, 1.5)


# ----------------------------------------------------------- HTTP statuses

class StatusMappingTests(TransportCase):
    def test_statuses(self):
        cases = {
            400: ("bad_request", "error"),
            401: ("misconfigured", "error"),
            403: ("misconfigured", "error"),
            404: ("misconfigured", "error"),
            408: ("bad_request", "error"),
            413: ("bad_request", "error"),
            429: ("rate_limited", "rate_limited"),
            500: ("server_error", "error"),
            502: ("server_error", "error"),
            503: ("server_error", "error"),
            504: ("server_error", "error"),
            201: ("bad_request", "error"),
            204: ("bad_request", "error"),
        }
        for code, (expected, st) in cases.items():
            with self.subTest(code):
                body = None if code != 204 else {}
                e, rec = self.expect_error(status(code, body) if code != 204
                                   else (lambda req: R(204)))
                self.assertEqual((e.code, e.status, e.http_status), (expected, st, code))
                self.assertEqual(len(rec.requests), 1)

    def test_breaker_classes(self):
        self.assertEqual(CODES["misconfigured"][1], "misconfigured")
        self.assertEqual(CODES["connect_failed"][1], "connect")
        self.assertEqual(CODES["timeout"][1], "connect")
        self.assertEqual(CODES["server_error"][1], "failure")

    def test_gemini_bad_key_400_refined_to_misconfigured(self):
        body = {"error": {"code": 400, "message": UPSTREAM, "status": "INVALID_ARGUMENT",
                          "details": [{"reason": "API_KEY_INVALID"}]}}
        e, _ = self.expect_error(status(400, body), refine=G.error_code)
        self.assertEqual((e.code, e.http_status), ("misconfigured", 400))
        e, _ = self.expect_error(status(400, body))  # without the adapter's refinement
        self.assertEqual(e.code, "bad_request")

    def test_refinement_cannot_change_other_codes(self):
        body = {"error": {"status": "UNAUTHENTICATED"}}
        for code, expected in ((429, "rate_limited"), (500, "server_error"),
                               (302, "redirect")):
            with self.subTest(code):
                e, _ = self.expect_error(status(code, body), refine=G.error_code)
                self.assertEqual(e.code, expected)

    def test_gemini_permission_denied_400_refined_to_misconfigured(self):
        body = {"error": {"code": 400, "message": UPSTREAM, "status": "PERMISSION_DENIED"}}
        e, _ = self.expect_error(status(400, body), refine=G.error_code)
        self.assertEqual((e.code, e.http_status), ("misconfigured", 400))

    def test_error_body_over_its_cap_is_not_refined(self):
        # valid JSON that would refine, but larger than MAX_ERROR_BYTES: the
        # error body is read with its own (smaller) cap, so it stays bad_request
        body = {"error": {"status": "INVALID_ARGUMENT",
                          "details": [{"reason": "API_KEY_INVALID"}],
                          "pad": "x" * T.MAX_ERROR_BYTES}}
        self.assertLess(T.MAX_ERROR_BYTES, T.MAX_RESPONSE_BYTES)
        e, _ = self.expect_error(status(400, body), refine=G.error_code)
        self.assertEqual(e.code, "bad_request")
        body["error"]["pad"] = "x"  # the same body under the cap is refined
        e, _ = self.expect_error(status(400, body), refine=G.error_code)
        self.assertEqual(e.code, "misconfigured")

    def test_refinement_with_junk_bodies(self):
        for respond in (lambda r: R(400, text=UPSTREAM),
                        lambda r: R(400, content=b"\xff\xfe"),
                        lambda r: R(400, content=b"x" * (T.MAX_ERROR_BYTES + 1)),
                        lambda r: R(400, json={"error": {"status": UPSTREAM}})):
            e, _ = self.expect_error(respond, refine=G.error_code)
            self.assertEqual(e.code, "bad_request")
        e, _ = self.expect_error(status(400), refine=lambda s, d: "not-a-code")
        self.assertEqual(e.code, "bad_request")


# ------------------------------------------------------------- exceptions

class ExceptionMappingTests(TransportCase):
    def raising(self, exc_type):
        def respond(req):
            raise exc_type(f"{UPSTREAM} {KEY} {PROMPT_SENTINEL}", request=req)
        return respond

    def test_exceptions(self):
        cases = (
            (httpx.ConnectTimeout, "connect_timeout", "timeout"),
            (httpx.ReadTimeout, "timeout", "timeout"),
            (httpx.WriteTimeout, "timeout", "timeout"),
            (httpx.PoolTimeout, "timeout", "timeout"),
            (httpx.ConnectError, "connect_failed", "error"),
            (httpx.ReadError, "network_error", "error"),
            (httpx.RemoteProtocolError, "network_error", "error"),
            (httpx.ProxyError, "network_error", "error"),
        )
        for exc, code, st in cases:
            with self.subTest(exc.__name__):
                e, _ = self.expect_error(self.raising(exc))
                self.assertEqual((e.code, e.status, e.http_status), (code, st, None))

    def test_total_deadline_between_chunks(self):
        clock = [1000.0]

        class Slow(httpx.SyncByteStream):
            def __iter__(self):
                for _ in range(5):
                    clock[0] += 10  # each chunk takes 10 s
                    yield b" "
                yield json.dumps(reply("{}")).encode()

        with mock.patch.object(T.time, "monotonic", lambda: clock[0]):
            e, _ = self.expect_error(lambda req: R(200, stream=Slow()),
                             timeouts=Timeouts(connect=5, read=20, total=30))
        self.assertEqual((e.code, e.status), ("timeout", "timeout"))


# ------------------------------------------------------------------- body

class BodyTests(TransportCase):
    def test_size_cap_while_streaming(self):
        read = []

        class Big(httpx.SyncByteStream):
            def __iter__(self):
                for _ in range(100):
                    read.append(1)
                    yield b"x" * 4096

        e, _ = self.expect_error(lambda req: R(200, stream=Big()), max_bytes=10_000)
        self.assertEqual((e.code, e.status), ("response_too_large", "error"))
        self.assertLess(len(read), 10)  # stopped early, did not read it all

    def test_size_cap_from_content_length(self):
        read = []

        class Declared(httpx.SyncByteStream):
            def __iter__(self):
                read.append(1)
                yield b"{}"

        e, _ = self.expect_error(lambda req: R(
            200, stream=Declared(), headers={"Content-Length": str(T.MAX_RESPONSE_BYTES + 1)}))
        self.assertEqual(e.code, "response_too_large")
        self.assertEqual(read, [])

    def test_default_cap(self):
        big = b'"' + b"x" * T.MAX_RESPONSE_BYTES + b'"'
        e, _ = self.expect_error(lambda req: R(200, content=big))
        self.assertEqual(e.code, "response_too_large")

    def test_gzip_reply(self):
        packed = gzip.compress(json.dumps(reply('{"a": 1}')).encode())
        data, _ = self.send(lambda req: R(
            200, content=packed, headers={"Content-Encoding": "gzip"}))
        self.assertEqual(G.parse_response(data).text, '{"a": 1}')

    def test_gzip_bomb_is_capped(self):
        bomb = gzip.compress(b"[" + b" " * (20 * 1024 * 1024) + b"]")
        self.assertLess(len(bomb), 100_000)
        e, _ = self.expect_error(lambda req: R(
            200, content=bomb, headers={"Content-Encoding": "gzip"}))
        self.assertEqual(e.code, "response_too_large")

    def test_bad_encodings(self):
        plain = json.dumps(reply("{}")).encode()
        for enc, content in (("br", plain), ("deflate", plain), ("zstd", plain),
                             ("gzip", b"not gzip " + UPSTREAM.encode()),
                             ("gzip", gzip.compress(plain)[:-6]),
                             ("gzip", gzip.compress(plain) + b"trailing")):
            with self.subTest(enc):
                e, _ = self.expect_error(lambda req, enc=enc, content=content: R(
                    200, content=content, headers={"Content-Encoding": enc}))
                self.assertEqual(e.code, "malformed_response")

    def test_raw_bytes_are_capped_too(self):
        # bytes after the gzip end decompress to nothing: only the raw cap
        # stops an endless body
        body = gzip.compress(b"{}") + b"\0" * 50_000
        e, _ = self.expect_error(lambda req: R(200, content=body,
                                       headers={"Content-Encoding": "gzip"}),
                         max_bytes=10_000)
        self.assertEqual(e.code, "response_too_large")

    def test_decompression_is_bounded_per_step(self):
        pieces = []
        real = T.zlib.decompressobj

        class Spy:
            def __init__(self, *a):
                self.d = real(*a)

            def decompress(self, data, max_length=0):
                out = self.d.decompress(data, max_length)
                pieces.append(len(out))
                return out

            def __getattr__(self, name):
                return getattr(self.d, name)

        bomb = gzip.compress(b" " * (5 * 1024 * 1024))
        with mock.patch.object(T.zlib, "decompressobj", Spy):
            e, _ = self.expect_error(lambda req: R(200, content=bomb,
                                           headers={"Content-Encoding": "gzip"}),
                             max_bytes=10_000)
        self.assertEqual(e.code, "response_too_large")
        self.assertTrue(pieces)
        self.assertLessEqual(max(pieces), 10_001)

    def test_non_json_bodies(self):
        for content in (UPSTREAM.encode(), b"", b"\xff\xfe{}", b"[" * 200_000,
                        b"<html>" + UPSTREAM.encode() + b"</html>", b'{"a": 1} trailing'):
            with self.subTest(content[:20]):
                e, _ = self.expect_error(lambda req, content=content: R(
                    200, content=content))
                self.assertEqual((e.code, e.status, e.http_status),
                                 ("malformed_response", "error", 200))

    def test_json_that_is_not_a_reply_is_the_adapters_call(self):
        data, _ = self.send(lambda req: R(200, json=[UPSTREAM]))
        with self.assertRaises(ProviderError) as cm:
            G.parse_response(data)
        self.assertEqual(cm.exception.code, "malformed_response")
        self.assertNotIn(UPSTREAM, str(cm.exception))


# ------------------------------------------- the deadline on real sockets

STOP = 6.0  # a misbehaving test server gives up after this many seconds
TICK = 0.2  # ...and sends something every TICK, well inside the read timeout
DEADLINE = Timeouts(connect=1, read=1, total=1.5)
SLACK = 0.5


def continues(c):
    t0 = time.monotonic()
    while time.monotonic() - t0 < STOP:
        c.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        time.sleep(TICK)
    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")


def header_trickle(c):
    t0 = time.monotonic()
    c.sendall(b"HTTP/1.1 200 OK\r\nX-Slow: ")
    while time.monotonic() - t0 < STOP:
        c.sendall(b"y")
        time.sleep(TICK)
    c.sendall(b"\r\nContent-Length: 2\r\n\r\n{}")


def body_trickle(c):
    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")
    t0 = time.monotonic()
    while time.monotonic() - t0 < STOP:
        c.sendall(b" ")
        time.sleep(TICK)


def body_until_close(c):
    # no Content-Length: the body ends when the connection does, so a body
    # cut by the watchdog looks complete to the HTTP layer
    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\r\n")
    t0 = time.monotonic()
    while time.monotonic() - t0 < STOP:
        c.sendall(b" ")
        time.sleep(TICK)
    c.sendall(b"{}")


def gzip_body_until_close(c):
    # a gzip body ended by the watchdog's shutdown is cut mid-stream: the
    # attempt is a timeout, not a malformed reply
    packed = gzip.compress(json.dumps(reply(os.urandom(20000).hex())).encode())
    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
              b"Content-Encoding: gzip\r\n\r\n")
    t0 = time.monotonic()
    for i in range(0, len(packed), 64):
        if time.monotonic() - t0 > STOP:
            break
        c.sendall(packed[i:i + 64])
        time.sleep(TICK)


def fast(c):
    body = json.dumps(reply("{}")).encode()
    c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
              b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)


class LoopbackServer:
    """One connection on 127.0.0.1, served by `behaviour` in a thread."""

    def __init__(self, behaviour, tls: ssl.SSLContext | None = None):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.sock.settimeout(STOP + 4)
        self.port = self.sock.getsockname()[1]
        self.behaviour = behaviour
        self.tls = tls
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        try:
            c, _ = self.sock.accept()
        except OSError:
            return
        try:
            c.settimeout(STOP + 4)
            if self.tls is not None:
                c = self.tls.wrap_socket(c, server_side=True)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = c.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            length = 0
            for line in head.split(b"\r\n")[1:]:
                k, _, v = line.partition(b":")
                if k.strip().lower() == b"content-length":
                    length = int(v)
            while len(body) < length:  # read the whole request
                chunk = c.recv(65536)
                if not chunk:
                    return
                body += chunk
            self.behaviour(c)
            # Let the client finish reading and close first: closing with
            # unread bytes would reset the connection under the reply.
            while c.recv(65536):
                pass
        except OSError:  # the client shut the connection down (ssl errors too)
            pass
        finally:
            c.close()

    def close(self):
        self.sock.close()
        self.thread.join(STOP + 5)


def self_signed():
    """(server context, client context) for a certificate of 127.0.0.1."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "loopback test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
            .sign(key, hashes.SHA256()))
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)
    key_pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    with tempfile.TemporaryDirectory() as d:
        cert_file, key_file = os.path.join(d, "c.pem"), os.path.join(d, "k.pem")
        with open(cert_file, "wb") as f:
            f.write(cert_pem)
        with open(key_file, "wb") as f:
            f.write(key_pem)
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.load_cert_chain(cert_file, key_file)
    client = ssl.create_default_context(cadata=cert_pem.decode())
    client.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    return server, client


class DeadlineSocketTests(TransportCase):
    """Timeouts.total is a hard bound once the connection exists: a peer
    that keeps every single read inside the read timeout still cannot hold
    send() past the total (review #10). Real sockets on 127.0.0.1, no
    network."""

    def run_server(self, behaviour, tls=None, client_tls=None):
        server = LoopbackServer(behaviour, tls)
        self.addCleanup(server.close)
        scheme = "https" if tls is not None else "http"
        req = HTTPRequest(url=f"{scheme}://127.0.0.1:{server.port}/v1/generate",
                          headers={"Content-Type": "application/json",
                                   G.KEY_HEADER: KEY},
                          body=json.dumps({"q": PROMPT_SENTINEL}).encode())
        if client_tls is not None:
            # The production (pinned) path, with the test CA (R2.3).
            patcher = mock.patch.object(T, "_ssl_context", lambda: client_tls)
            patcher.start()
            self.addCleanup(patcher.stop)
        t0 = time.monotonic()
        try:
            data = T.send(req, privacy=GENERIC, timeouts=DEADLINE,
                          endpoint=loopback_endpoint(scheme, server.port))
            return data, None, time.monotonic() - t0
        except ProviderError as e:
            self.assertClean(e)
            return None, e, time.monotonic() - t0

    def assertTimedOut(self, behaviour, **kw):
        data, e, elapsed = self.run_server(behaviour, **kw)
        self.assertIsNotNone(e, f"no error after {elapsed:.2f} s")
        self.assertEqual((e.code, e.status), ("timeout", "timeout"))
        self.assertLess(elapsed, DEADLINE.total + SLACK)
        self.assertGreater(elapsed, DEADLINE.total - 0.1)
        return elapsed

    def test_endless_100_continue(self):
        self.assertTimedOut(continues)

    def test_header_bytes_trickle(self):
        self.assertTimedOut(header_trickle)

    def test_body_bytes_trickle(self):
        self.assertTimedOut(body_trickle)

    def test_body_cut_by_the_watchdog_is_never_trusted(self):
        self.assertTimedOut(body_until_close)

    def test_gzip_body_cut_by_the_watchdog_is_a_timeout(self):
        self.assertTimedOut(gzip_body_until_close)

    def test_fast_reply(self):
        data, e, elapsed = self.run_server(fast)
        self.assertIsNone(e)
        self.assertEqual(data, reply("{}"))
        self.assertLess(elapsed, DEADLINE.total)

    def test_tls_endless_100_continue(self):
        server_tls, client_tls = self_signed()
        self.assertTimedOut(continues, tls=server_tls, client_tls=client_tls)

    def test_tls_header_bytes_trickle(self):
        server_tls, client_tls = self_signed()
        self.assertTimedOut(header_trickle, tls=server_tls, client_tls=client_tls)

    def test_tls_fast_reply(self):
        server_tls, client_tls = self_signed()
        data, e, _ = self.run_server(fast, tls=server_tls, client_tls=client_tls)
        self.assertIsNone(e)
        self.assertEqual(data, reply("{}"))

    def test_timer_never_touches_a_socket_after_the_call(self):
        a, b = socket.socketpair()
        a.settimeout(2)
        b.settimeout(2)
        self.addCleanup(a.close)
        self.addCleanup(b.close)

        class Stream:
            def get_extra_info(self, name):
                return a if name == "socket" else None

        wd = T._Watchdog(60)
        wd.trace("connection.connect_tcp.complete", {"return_value": Stream()})
        wd.finish()
        wd._fire()  # a timer that fires late does nothing
        self.assertFalse(wd.fired)
        b.sendall(b"x")
        self.assertEqual(a.recv(1), b"x")  # still open both ways
        a.sendall(b"y")
        self.assertEqual(b.recv(1), b"y")

    def test_timer_shuts_the_traced_socket_down(self):
        a, b = socket.socketpair()
        a.settimeout(2)
        b.settimeout(2)
        self.addCleanup(a.close)
        self.addCleanup(b.close)

        class Stream:
            def get_extra_info(self, name):
                return a if name == "socket" else None

        wd = T._Watchdog(60)
        wd.trace("connection.connect_tcp.started", {})
        wd.trace("connection.connect_tcp.complete", {"return_value": Stream()})
        wd._fire()
        self.assertTrue(wd.fired)
        self.assertEqual(b.recv(1), b"")  # the peer sees the connection end
        wd.finish()
        # connected after the deadline: shut at once
        c, d = socket.socketpair()
        d.settimeout(2)
        self.addCleanup(c.close)
        self.addCleanup(d.close)

        class Late:
            def get_extra_info(self, name):
                return c if name == "socket" else None

        wd2 = T._Watchdog(60)
        wd2._fire()
        wd2.trace("connection.connect_tcp.complete", {"return_value": Late()})
        self.assertEqual(d.recv(1), b"")
        wd2.finish()

    def test_bad_trace_info_is_ignored(self):
        wd = T._Watchdog(60)
        wd.trace("connection.connect_tcp.complete", {})
        wd.trace("connection.connect_tcp.complete", {"return_value": None})
        wd.finish()


if __name__ == "__main__":
    unittest.main()
