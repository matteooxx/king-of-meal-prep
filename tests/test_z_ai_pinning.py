"""R2.3: the pinned transport and drift (final plan §3.3; Release 2 step 3).

The Check of R2 step 3, each item in its own test (names start with
test_check_):
- the request goes to the pinned IP with the original Host and SNI; the
  connected peer equals the pinned address, and a different peer is
  refused with nothing written beyond the connect (no TLS, no request);
- a 307 is an error and nothing is sent again;
- https is required for hosted;
- a saved private provider whose name re-resolves to a global address
  gets boundary_violation_at, makes no request, and is still ineligible
  after a simulated restart (a new Router and connection; another process);
- a passing Test that computes 'private' again clears it;
- a mocked NXDOMAIN, a lookup timeout and an answer of 0.0.0.0 each open
  the breaker and leave boundary_violation_at NULL;
- saving a provider whose name does not resolve is refused with the fixed
  sentence and stores nothing (store.set_base_url / classify_base_url:
  the HTTP 400 route arrives in R2.4);
- Gemini's host resolving to a private address (a DNS blocker in IP or
  localhost mode) is drift, like any provider's: the key and the prompt
  never go to the blocker's address; 0.0.0.0 from a blocker is a failed
  lookup (breaker), not drift.

Also (R3.2b, §3.3 point 2): a personal prompt goes only to the
boundary.LocalEndpoint verify_local() made, pinned and peer-checked as any
endpoint; a private Classification, a lookalike class or a subclass of
LocalEndpoint is refused before any connection.

Sockets are mocked under the real transport (a fake httpcore network
backend: what was dialled, the peer it reports, every byte written, the
TLS server name asked for); names are resolved by tests/_fake_dns.py. One
class uses real sockets on 127.0.0.1 to show SNI and the certificate check
against the name in a real TLS handshake. No network. Generic example
data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)
from _fake_dns import GEMINI_HOST, FakeDns, nxdomain  # noqa: E402

_DATA = data_dir()  # every test module fences the test database first
import os  # noqa: E402
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import datetime
import json
import socket
import sqlite3
import ssl
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

import httpcore
import httpx

import db
from ai import boundary as B
from ai import router as R
from ai import store
from ai import transport as T
from ai.adapters import HTTPRequest, ProviderError
from ai.adapters import gemini as G
from ai.adapters import openai_compat as O
from ai.registry import GENERIC, PERSONAL
from ai.transport import Timeouts

from test_z_ai_router import (  # noqa: E402  (shared fixtures)
    KEY,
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

REPO = Path(__file__).resolve().parents[1]
NAME = "llm-gw.internal"
PRIVATE_NAME_URL = f"http://{NAME}:8080/v1"
PRIVATE_V4, PRIVATE_V6 = "172.18.0.5", "fd00::5"
TIMEOUTS = Timeouts(connect=2, read=5, total=5)


# ------------------------------------------------------------ fake sockets


def http_reply(status: int = 200, payload=None, *, reason: str = "OK",
               headers: dict | None = None) -> bytes:
    body = b"" if payload is None else json.dumps(payload).encode()
    head = [f"HTTP/1.1 {status} {reason}".encode()]
    for k, v in {"Content-Type": "application/json", **(headers or {}),
                 "Content-Length": str(len(body))}.items():
        head.append(f"{k}: {v}".encode())
    return b"\r\n".join(head) + b"\r\n\r\n" + body


class FakeStream(httpcore.NetworkStream):
    """One mocked TCP connection: the peer it reports, the bytes written to
    it, whether TLS was started (and for which server name), and a scripted
    reply."""

    def __init__(self, dialled: str, port: int, peer: str | None, reply: bytes):
        self.dialled = dialled
        address = peer if peer is not None else dialled
        self.peer = (address, port, 0, 0) if ":" in address else (address, port)
        self.reply = reply
        self.written = b""
        self.tls: tuple | None = None
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        chunk, self.reply = self.reply[:max_bytes], self.reply[max_bytes:]
        return chunk

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.written += bytes(buffer)

    def close(self) -> None:
        self.closed = True

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.tls = (ssl_context, server_hostname)
        return self  # a simulated handshake

    def get_extra_info(self, info: str):
        return self.peer if info == "server_addr" else None


class FakeNet(httpcore.NetworkBackend):
    """The socket layer under the pinning. `serve(address, reply, peer=)`
    scripts the connections to `address` (in order; the last repeats);
    "refuse" / "timeout" fail the connect. Records every connect."""

    def __init__(self) -> None:
        self.script: dict[str, list] = {}
        self.connects: list[tuple[str, int]] = []
        self.streams: list[FakeStream] = []

    def serve(self, address: str, *actions) -> "FakeNet":
        self.script[address] = list(actions)
        return self

    def connect_tcp(self, host, port, timeout=None, local_address=None,
                    socket_options=None):
        self.connects.append((host, port))
        actions = self.script.get(host) or ["refuse"]
        action = actions.pop(0) if len(actions) > 1 else actions[0]
        if action == "refuse":
            raise httpcore.ConnectError("refused")
        if action == "timeout":
            raise httpcore.ConnectTimeout("timeout")
        reply, peer = action if isinstance(action, tuple) else (action, None)
        stream = FakeStream(host, port, peer, reply)
        self.streams.append(stream)
        return stream

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("no unix socket")

    def sleep(self, seconds):
        pass


def endpoint(url: str, dns: FakeDns | None = None) -> B.Classification:
    return B.classify_url(url, resolver=dns or FakeDns())


def chat(text: str) -> dict:
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3}}


def models_list(*ids: str) -> dict:
    return {"object": "list", "data": [{"id": i, "object": "model"} for i in ids]}


def head_of(stream: FakeStream) -> list[str]:
    """The request line and header lines written to a stream."""
    return stream.written.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")


def header(stream: FakeStream, name: str) -> list[str]:
    out = []
    for line in head_of(stream)[1:]:
        k, _, v = line.partition(":")
        if k.strip().lower() == name.lower():
            out.append(v.strip())
    return out


def no_system_resolver():
    """The pinned transport never resolves a name itself."""
    return mock.patch("socket.getaddrinfo",
                      side_effect=AssertionError("the system resolver was used"))


# ------------------------------------------------- the pinned transport


class PinnedTransportTests(unittest.TestCase):

    def send(self, request, ep, net, **kw):
        kw.setdefault("privacy", GENERIC)
        kw.setdefault("timeouts", TIMEOUTS)
        with no_system_resolver():
            return T.send(request, endpoint=ep, network_backend=net, **kw)

    def post(self, url, body=b'{"q": 1}'):
        return HTTPRequest(url=url, headers={"Content-Type": "application/json"},
                           body=body)

    def test_check_the_request_goes_to_the_pinned_ip_with_host_and_sni(self):
        dns = FakeDns({NAME: [PRIVATE_V4, PRIVATE_V6]})
        for url, port, host_header, sni in (
                (f"https://{NAME}:8443/v1", 8443, f"{NAME}:8443", NAME),
                # a trailing dot stays in Host (the URL's own spelling) and
                # leaves SNI (RFC 6066: no trailing dot)
                (f"https://{NAME}.:8443/v1", 8443, f"{NAME}.:8443", NAME),
                (f"https://{NAME}/v1", 443, NAME, NAME)):
            with self.subTest(url):
                ep = endpoint(url, dns)
                net = FakeNet().serve(PRIVATE_V4, http_reply(200, {"ok": 1}))
                data = self.send(self.post(url + "/chat/completions"), ep, net)
                self.assertEqual(data, {"ok": 1})
                self.assertEqual(net.connects, [(PRIVATE_V4, port)])
                [stream] = net.streams
                self.assertEqual(head_of(stream)[0], "POST /v1/chat/completions HTTP/1.1")
                self.assertEqual(header(stream, "Host"), [host_header])
                context, server_name = stream.tls
                self.assertEqual(server_name, sni)
                # The certificate is checked against that name.
                self.assertTrue(context.check_hostname)
                self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_plain_http_to_a_name_is_pinned_too(self):
        ep = endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]}))
        net = FakeNet().serve(PRIVATE_V4, http_reply(200, {"ok": 1}))
        self.send(self.post(PRIVATE_NAME_URL + "/chat/completions"), ep, net)
        [stream] = net.streams
        self.assertEqual(net.connects, [(PRIVATE_V4, 8080)])
        self.assertIsNone(stream.tls)
        self.assertEqual(header(stream, "Host"), [f"{NAME}:8080"])

    def test_ip_literals_have_no_sni_and_ipv6_hosts_are_bracketed(self):
        for url, dialled, host_header in (
                ("https://[fd00::5]:8443/v1", PRIVATE_V6, "[fd00::5]:8443"),
                ("https://10.0.0.1/v1", "10.0.0.1", "10.0.0.1"),
                ("https://[2606:4700::1111]/v1", "2606:4700::1111", "[2606:4700::1111]")):
            with self.subTest(url):
                ep = endpoint(url)
                net = FakeNet().serve(dialled, http_reply(200, {"ok": 1}))
                self.send(self.post(url + "/x"), ep, net)
                [stream] = net.streams
                self.assertEqual(header(stream, "Host"), [host_header])
                # No sni_hostname: httpcore hands ssl the address itself,
                # for which Python sends no SNI and checks the IP SAN.
                self.assertEqual(stream.tls[1], dialled)

    def test_check_a_different_peer_is_refused_with_nothing_written(self):
        ep = endpoint(f"https://{NAME}/v1", FakeDns({NAME: [PRIVATE_V4, PRIVATE_V6]}))
        for peer in ("10.0.0.1", "8.8.8.8", "::ffff:10.0.0.9", "fd00::6"):
            with self.subTest(peer):
                net = FakeNet().serve(PRIVATE_V4, (http_reply(200, {"ok": 1}), peer))
                with self.assertRaises(ProviderError) as cm:
                    self.send(self.post(f"https://{NAME}/v1/x"), ep, net)
                self.assertEqual((cm.exception.code, cm.exception.status),
                                 ("peer_mismatch", "refused"))
                [stream] = net.streams
                self.assertEqual(stream.written, b"")  # not a byte of the request
                self.assertIsNone(stream.tls)          # no TLS either
                self.assertTrue(stream.closed)
                # A boundary refusal: the next address is not tried.
                self.assertEqual(net.connects, [(PRIVATE_V4, 443)])

    def test_the_peer_in_another_spelling_is_the_same_peer(self):
        ep = endpoint("http://[fd00::5]:8080/v1")
        net = FakeNet().serve(PRIVATE_V6, (http_reply(200, {"ok": 1}),
                                           "fd00:0:0:0:0:0:0:5"))
        self.assertEqual(self.send(self.post("http://[fd00::5]:8080/v1/x"), ep, net),
                         {"ok": 1})
        ep = endpoint("http://10.0.0.1:8080/v1")
        net = FakeNet().serve("10.0.0.1", (http_reply(200, {"ok": 1}), "::ffff:10.0.0.1"))
        self.assertEqual(self.send(self.post("http://10.0.0.1:8080/v1/x"), ep, net),
                         {"ok": 1})

    def test_an_unreadable_peer_is_a_mismatch(self):
        ep = endpoint("http://10.0.0.1:8080/v1")
        net = FakeNet().serve("10.0.0.1", http_reply(200, {"ok": 1}))
        with mock.patch.object(FakeStream, "get_extra_info", return_value=None), \
                self.assertRaises(ProviderError) as cm:
            self.send(self.post("http://10.0.0.1:8080/v1/x"), ep, net)
        self.assertEqual(cm.exception.code, "peer_mismatch")
        self.assertEqual(net.streams[0].written, b"")

    def test_the_next_pinned_address_after_a_failed_connect(self):
        ep = endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4, PRIVATE_V6]}))
        net = FakeNet().serve(PRIVATE_V4, "refuse").serve(
            PRIVATE_V6, http_reply(200, {"ok": 2}))
        self.assertEqual(self.send(self.post(PRIVATE_NAME_URL + "/x"), ep, net), {"ok": 2})
        self.assertEqual(net.connects, [(PRIVATE_V4, 8080), (PRIVATE_V6, 8080)])
        net = FakeNet()  # every address refuses
        with self.assertRaises(ProviderError) as cm:
            self.send(self.post(PRIVATE_NAME_URL + "/x"), ep, net)
        self.assertEqual(cm.exception.code, "connect_failed")
        self.assertEqual(net.connects, [(PRIVATE_V4, 8080), (PRIVATE_V6, 8080)])
        net = FakeNet().serve(PRIVATE_V4, "timeout").serve(PRIVATE_V6, "timeout")
        with self.assertRaises(ProviderError) as cm:
            self.send(self.post(PRIVATE_NAME_URL + "/x"), ep, net)
        self.assertEqual(cm.exception.code, "connect_timeout")

    def test_only_the_pinned_addresses_are_dialled(self):
        # Whatever httpx would resolve the name to, only the attempt's
        # addresses are connected to.
        ep = endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]}))
        net = FakeNet().serve(PRIVATE_V4, http_reply(200, {}))
        self.send(self.post(PRIVATE_NAME_URL + "/x"), ep, net)
        self.assertEqual({h for h, _ in net.connects}, {PRIVATE_V4})

    def test_check_a_307_is_an_error_and_nothing_is_sent_again(self):
        ep = endpoint(f"https://{NAME}/v1", FakeDns({NAME: [PRIVATE_V4]}))
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status):
                net = FakeNet().serve(PRIVATE_V4, http_reply(
                    status, None, reason="Redirect",
                    headers={"Location": "https://example.com/v1/x"}))
                with self.assertRaises(ProviderError) as cm:
                    self.send(self.post(f"https://{NAME}/v1/x", body=b'{"p": "SENTINEL"}'),
                              ep, net)
                self.assertEqual((cm.exception.code, cm.exception.http_status),
                                 ("redirect", status))
                self.assertEqual(net.connects, [(PRIVATE_V4, 443)])
                [stream] = net.streams
                self.assertEqual(stream.written.count(b"SENTINEL"), 1)
                self.assertEqual(stream.written.count(b"HTTP/1.1\r\n"), 1)

    def test_check_https_is_required_for_hosted(self):
        dns = FakeDns()  # *.example: 8.8.8.8
        # At classification: a hosted name or address over http is refused.
        for url in ("http://llm-gw.example/v1", "http://8.8.8.8/v1",
                    "http://[2606:4700::1111]/v1"):
            with self.subTest(url), self.assertRaises(B.Refused) as cm:
                endpoint(url, dns)
            self.assertEqual(cm.exception.code, "https_required")
        # In the transport too: a hosted endpoint that is not https is
        # refused before anything is connected.
        ep = B.Classification(address_class=B.HOSTED, scheme="http", host="llm-gw.example",
                              port=80, addresses=("8.8.8.8",), host_is_literal=False)
        net = FakeNet().serve("8.8.8.8", http_reply(200, {}))
        with self.assertRaises(ProviderError) as cm:
            self.send(self.post("http://llm-gw.example/v1/x"), ep, net)
        self.assertEqual((cm.exception.code, cm.exception.status), ("refused", "refused"))
        self.assertEqual(net.connects, [])
        # https to the same name goes.
        ep = endpoint("https://llm-gw.example/v1", dns)
        net = FakeNet().serve("8.8.8.8", http_reply(200, {"ok": 1}))
        self.assertEqual(self.send(self.post("https://llm-gw.example/v1/x"), ep, net),
                         {"ok": 1})

    def test_a_request_for_another_origin_is_refused_unsent(self):
        ep = endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]}))
        for url in (f"http://other.internal:8080/v1/x", f"http://{NAME}:8081/v1/x",
                    f"https://{NAME}:8080/v1/x", "http://172.18.0.5:8080/v1/x"):
            with self.subTest(url):
                net = FakeNet().serve(PRIVATE_V4, http_reply(200, {}))
                with self.assertRaises(ValueError):
                    self.send(self.post(url), ep, net)
                self.assertEqual(net.connects, [])

    def test_the_backend_refuses_an_origin_it_was_not_made_for(self):
        # Belt and braces under the URL check: the pinned backend itself
        # dials nothing for another host or port.
        ep = endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]}))
        net = FakeNet().serve(PRIVATE_V4, http_reply(200, {}))
        backend = T._PinnedBackend(ep, net)
        for host, port in (("other.internal", 8080), (NAME, 8081), (PRIVATE_V4, 8080)):
            with self.subTest(host=host, port=port), self.assertRaises(T._PinRefused):
                backend.connect_tcp(host, port, timeout=1)
        self.assertEqual(net.connects, [])
        self.assertIsNotNone(backend.connect_tcp(NAME.upper(), 8080, timeout=1))

    def test_endpoint_is_required_and_must_be_a_classification(self):
        net = FakeNet()
        req = self.post(PRIVATE_NAME_URL + "/x")
        with self.assertRaises(TypeError):
            T.send(req, privacy=GENERIC, timeouts=TIMEOUTS, network_backend=net)
        with self.assertRaises(TypeError):
            T.send(req, privacy=GENERIC, timeouts=TIMEOUTS, network_backend=net,
                   endpoint={"host": NAME, "addresses": [PRIVATE_V4]})
        empty = B.Classification(address_class=B.PRIVATE, scheme="http", host=NAME,
                                 port=8080, addresses=(), host_is_literal=False)
        with self.assertRaises(ProviderError) as cm:
            self.send(req, empty, net)
        self.assertEqual(cm.exception.code, "refused")
        self.assertEqual(net.connects, [])

    def local(self, ep: B.Classification, url: str = PRIVATE_NAME_URL) -> B.LocalEndpoint:
        """verify_local() on `ep` for a provider confirmed for `url`."""
        return B.verify_local(ep, base_url=url, address_class=B.PRIVATE,
                              local_confirmed_at="2026-12-21T10:00:00+00:00",
                              local_confirmed_url=url, boundary_violation_at=None)

    def test_a_personal_prompt_reaches_a_verified_local_endpoint_pinned(self):
        # §3.3, point 2 (R3.2b): the endpoint verify_local() made for the
        # attempt receives the personal prompt, at its pinned address.
        ep = self.local(endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]})))
        net = FakeNet().serve(PRIVATE_V4, http_reply(200, {"ok": 1}))
        body = b'{"q": "SENTINEL-household"}'
        self.assertEqual(self.send(self.post(PRIVATE_NAME_URL + "/x", body), ep, net,
                                   privacy=PERSONAL), {"ok": 1})
        self.assertEqual(net.connects, [(PRIVATE_V4, 8080)])
        [stream] = net.streams
        self.assertEqual(stream.written.split(b"\r\n\r\n", 1)[1], body)
        self.assertEqual(header(stream, "Host"), [f"{NAME}:8080"])
        self.assertEqual(T._LOCAL_ENDPOINTS, (B.LocalEndpoint,))

    def test_a_verified_local_endpoint_keeps_the_peer_check(self):
        ep = self.local(endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]})))
        net = FakeNet().serve(PRIVATE_V4, (http_reply(200, {"ok": 1}), "10.0.0.1"))
        with self.assertRaises(ProviderError) as cm:
            self.send(self.post(PRIVATE_NAME_URL + "/x"), ep, net, privacy=PERSONAL)
        self.assertEqual(cm.exception.code, "peer_mismatch")
        self.assertEqual(net.streams[0].written, b"")

    def test_a_personal_prompt_is_refused_for_any_other_endpoint(self):
        # A Classification, even 'private', is not a confirmation; nor is a
        # lookalike of the type verify_local() makes.
        private = endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]}))
        hosted = endpoint("https://llm-other.example/v1", FakeDns())

        class LocalEndpoint(B.Classification):  # same name, another class
            pass

        class Sub(B.LocalEndpoint):  # a subclass of the real one
            pass

        lookalike = LocalEndpoint(*(getattr(private, f) for f in (
            "address_class", "scheme", "host", "port", "addresses", "host_is_literal")))
        sub = object.__new__(Sub)
        sub.__dict__.update(vars(private))
        for label, ep, url in (("private", private, PRIVATE_NAME_URL + "/x"),
                               ("hosted", hosted, "https://llm-other.example/v1/x"),
                               ("lookalike", lookalike, PRIVATE_NAME_URL + "/x"),
                               ("subclass", sub, PRIVATE_NAME_URL + "/x")):
            with self.subTest(label):
                net = FakeNet().serve(PRIVATE_V4, http_reply(200, {}))
                with self.assertRaises(ProviderError) as cm:
                    self.send(self.post(url), ep, net, privacy=PERSONAL)
                self.assertEqual((cm.exception.code, cm.exception.status),
                                 ("refused", "refused"))
                self.assertEqual(net.connects, [])
        # The same endpoints still carry a generic prompt.
        net = FakeNet().serve(PRIVATE_V4, http_reply(200, {"ok": 1}))
        self.assertEqual(self.send(self.post(PRIVATE_NAME_URL + "/x"), lookalike, net),
                         {"ok": 1})

    def test_a_get_probe_through_the_pinned_connection(self):
        ep = endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]}))
        net = FakeNet().serve(PRIVATE_V4, http_reply(200, models_list("m-fast")))
        probe = O.build_probe_request(base_url=PRIVATE_NAME_URL, key=None)
        data = self.send(probe, ep, net)
        O.parse_probe(data, ["m-fast"])
        [stream] = net.streams
        self.assertEqual(head_of(stream)[0], "GET /v1/models HTTP/1.1")
        self.assertEqual(stream.written.split(b"\r\n\r\n", 1)[1], b"")
        self.assertEqual(header(stream, "Content-Type"), [])
        self.assertEqual(header(stream, "Content-Length"), [])

    def test_an_httpx_without_the_pool_to_pin_refuses_loudly(self):
        # Review #33: if httpx stops keeping an httpcore.ConnectionPool in
        # `_pool`, the pinned transport refuses to exist (nothing is sent).
        ep = endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]}))
        net = FakeNet().serve(PRIVATE_V4, http_reply(200, {}))
        for pool in (None, object()):
            def init(self, *a, pool=pool, **kw):
                if pool is not None:
                    self._pool = pool
            with self.subTest(pool=pool), \
                    mock.patch.object(httpx.HTTPTransport, "__init__", init):
                with self.assertRaises(RuntimeError):
                    T._PinnedTransport(ep, net)
                with self.assertRaises(RuntimeError):
                    self.send(HTTPRequest(url=PRIVATE_NAME_URL + "/x", headers={},
                                          body=b"{}"), ep, net)
        self.assertEqual(net.connects, [])

    def test_the_client_still_ignores_the_environment(self):
        made = []
        real = T._client

        def spy(transport, timeout):
            c = real(transport, timeout)
            made.append((c, transport))
            return c
        env = {"HTTPS_PROXY": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9",
               "SSL_CERT_FILE": "/nonexistent.pem"}
        ep = endpoint(PRIVATE_NAME_URL, FakeDns({NAME: [PRIVATE_V4]}))
        net = FakeNet().serve(PRIVATE_V4, http_reply(200, {}))
        with mock.patch.dict(os.environ, env), mock.patch.object(T, "_client", spy):
            self.send(self.post(PRIVATE_NAME_URL + "/x"), ep, net)
        [(client, transport)] = made
        self.assertIs(client.trust_env, False)
        self.assertIs(client.follow_redirects, False)
        self.assertIsInstance(transport, T._PinnedTransport)
        self.assertEqual(client._mounts, {})
        self.assertEqual(net.connects, [(PRIVATE_V4, 8080)])


# -------------------------------------------- real TLS on 127.0.0.1


def certificate_for(dns_name: str):
    """(server context, client context) for a self-signed certificate of
    `dns_name` (a DNS SAN only)."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, dns_name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder()
            .subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(dns_name)]),
                           critical=False)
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


class TlsServer:
    """One TLS connection on 127.0.0.1: records the SNI name and the
    request head, answers 200 {"ok": 1}."""

    def __init__(self, context: ssl.SSLContext):
        self.sni: list = []
        self.heads: list[bytes] = []
        context.sni_callback = lambda sslobj, name, ctx: self.sni.append(name)
        self.context = context
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(1)
        self.sock.settimeout(10)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def run(self):
        try:
            raw, _ = self.sock.accept()
        except OSError:
            return
        try:
            raw.settimeout(10)
            c = self.context.wrap_socket(raw, server_side=True)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = c.recv(65536)
                if not chunk:
                    return
                data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            self.heads.append(head)
            length = 0
            for line in head.split(b"\r\n")[1:]:
                k, _, v = line.partition(b":")
                if k.strip().lower() == b"content-length":
                    length = int(v)
            while len(body) < length:  # the whole request, so no reset
                chunk = c.recv(65536)
                if not chunk:
                    return
                body += chunk
            c.sendall(http_reply(200, {"ok": 1}))
            while c.recv(65536):  # the client reads, then closes first
                pass
        except OSError:  # the client refused the certificate
            pass
        finally:
            raw.close()

    def close(self):
        self.sock.close()
        self.thread.join(11)


class RealTlsTests(unittest.TestCase):
    """The production socket layer (httpcore.SyncBackend) under the pinning,
    on 127.0.0.1 (an allow-listed address): the name resolves there, the
    connection is pinned to it, the TLS handshake carries the name and the
    certificate is checked against it."""

    def run_server(self, cert_name: str, url_host: str):
        server_ctx, client_ctx = certificate_for(cert_name)
        server = TlsServer(server_ctx)
        self.addCleanup(server.close)
        dns = FakeDns({NAME: ["127.0.0.1"]})
        url = f"https://{url_host}:{server.port}/v1"
        ep = endpoint(url, dns)
        self.assertEqual((ep.address_class, ep.addresses), (B.PRIVATE, ("127.0.0.1",)))
        req = HTTPRequest(url=url + "/chat/completions",
                          headers={"Content-Type": "application/json"}, body=b"{}")
        with mock.patch.object(T, "_ssl_context", lambda: client_ctx):
            try:
                return server, T.send(req, privacy=GENERIC, endpoint=ep,
                                      timeouts=Timeouts(connect=5, read=5, total=8)), None
            except ProviderError as e:
                return server, None, e

    def test_sni_host_and_certificate_name(self):
        for url_host in (NAME, NAME + "."):
            with self.subTest(url_host):
                server, data, error = self.run_server(NAME, url_host)
                self.assertIsNone(error)
                self.assertEqual(data, {"ok": 1})
                self.assertEqual(server.sni, [NAME])
                [head] = server.heads
                self.assertIn(f"\r\nHost: {url_host}:{server.port}".encode(), head)

    def test_a_certificate_for_another_name_is_refused(self):
        server, data, error = self.run_server("other.internal", NAME)
        self.assertIsNone(data)
        self.assertEqual(error.code, "connect_failed")
        self.assertEqual(server.heads, [])  # the request was never sent


# ---------------------------------------------- the router: drift & co


def compat_build(task, inputs, model, key, base_url):
    return O.build_task_request(task, inputs, base_url=base_url, model=model, key=key)


# The real openai_compat builders in a test-only Adapter (routing registers
# the kind in R2.5).
COMPAT = R.Adapter(
    kind="openai_compat", needs_key=False, build=compat_build,
    parse=O.parse_response,
    probe=lambda model, key, base_url: O.build_probe_request(base_url=base_url, key=key),
    parse_probe=lambda body: O.parse_probe(body, ["m-fast", "m-quality"]))


class SendSpy:
    """The real ai.transport.send over FakeNet; records each call's kwargs."""

    def __init__(self, net: FakeNet):
        self.net = net
        self.calls: list[tuple[HTTPRequest, dict]] = []

    def __call__(self, request, **kw):
        self.calls.append((request, kw))
        with no_system_resolver():
            return T.send(request, network_backend=self.net, **kw)


class DriftCase(unittest.TestCase):

    def setUp(self):
        reset_database()
        self.addCleanup(db.close_thread_conn)
        self.clock = FakeClock()
        self.dns = FakeDns({NAME: [PRIVATE_V4, PRIVATE_V6]})
        self.net = FakeNet()
        self.spy = SendSpy(self.net)

    def router(self, **kw) -> R.Router:
        kw.setdefault("keys", gemini_key)
        return R.Router(send=self.spy, clock=self.clock, resolver=self.dns,
                        adapters={"gemini": R.GEMINI, "openai_compat": COMPAT},
                        registry=make_registry(), **kw)

    def private_only(self, url=PRIVATE_NAME_URL, **kw) -> int:
        db._conn().execute("UPDATE ai_providers SET enabled = 0 WHERE kind = 'gemini'")
        return add_provider("Home", base_url=url, address_class="private", **kw)

    def violation(self, provider_id: int):
        return store.provider(provider_id).boundary_violation_at

    def assertUnavailable(self, reason, router):
        with self.assertRaises(R.AIUnavailable) as cm:
            router.run("fake_generic", {"text": "x"})
        self.assertEqual(cm.exception.reason, reason)

    def fingerprint(self, router, provider_id):
        [c] = [c for c in router._candidates(make_registry().get("fake_generic"))
               if c.id == provider_id]
        return c.fingerprint


class RouterPinningTests(DriftCase):

    def test_a_run_goes_to_the_pinned_address_of_its_own_attempt(self):
        pid = self.private_only()
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer("one"))))
        self.net.serve("10.0.0.1", http_reply(200, chat(answer("two"))))
        r = self.router()
        result = r.run("fake_generic", {"text": "x"})
        self.assertEqual((result.data, result.locality), ({"answer": "one"}, "private"))
        [stream] = self.net.streams
        self.assertEqual(header(stream, "Host"), [f"{NAME}:8080"])
        # The name now answers another private address: still private (no
        # drift), and the next attempt is pinned to the new answer.
        self.dns.table[NAME] = ["10.0.0.1"]
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data, {"answer": "two"})
        self.assertEqual([h for h, _ in self.net.connects], [PRIVATE_V4, "10.0.0.1"])
        first, second = (kw["endpoint"] for _, kw in self.spy.calls)
        self.assertEqual((first.addresses, second.addresses),
                         ((PRIVATE_V4, PRIVATE_V6), ("10.0.0.1",)))
        self.assertIsNone(self.violation(pid))

    def test_every_attempt_classifies_again(self):
        self.private_only()
        self.net.serve(PRIVATE_V4, http_reply(200, chat("not json")),
                       http_reply(200, chat(answer())))
        r = self.router()
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data, {"answer": "ok"})
        self.assertEqual(self.dns.calls, [NAME, NAME])  # the retry looked up again
        endpoints = [kw["endpoint"] for _, kw in self.spy.calls]
        self.assertEqual(len(endpoints), 2)
        self.assertIsNot(endpoints[0], endpoints[1])

    def test_gemini_is_pinned_and_classified_too(self):
        self.net.serve("8.8.8.8", http_reply(200, gem(answer("g"))))
        r = self.router()
        result = r.run("fake_generic", {"text": "x"})
        self.assertEqual((result.data, result.locality), ({"answer": "g"}, "hosted"))
        self.assertEqual(self.dns.calls, [GEMINI_HOST])
        self.assertEqual(self.net.connects, [("8.8.8.8", 443)])
        [stream] = self.net.streams
        self.assertEqual(stream.tls[1], GEMINI_HOST)
        self.assertEqual(header(stream, "Host"), [GEMINI_HOST])
        self.assertEqual(header(stream, G.KEY_HEADER), [KEY])
        [(_, kw)] = self.spy.calls
        self.assertEqual(kw["timeouts"].connect, R.CONNECT_TIMEOUT_S["hosted"])

    def test_the_locality_claim_and_endpoint_come_from_the_attempt(self):
        confirmed = self.private_only(confirmed=True)
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer())))
        r = self.router()
        with mock.patch.object(R.store, "reserve", wraps=store.reserve) as reserve:
            result = r.run("fake_generic", {"text": "x"})
        self.assertEqual(reserve.call_args.kwargs["locality"], "local")
        self.assertEqual(result.locality, "local")
        [(_, kw)] = self.spy.calls
        self.assertIsInstance(kw["endpoint"], B.Classification)
        self.assertEqual(kw["endpoint"].address_class, "private")
        self.assertEqual(kw["timeouts"].connect, R.CONNECT_TIMEOUT_S["private"])
        self.assertEqual(rows()[0]["locality"], "local")
        self.assertIsNone(self.violation(confirmed))

    def test_the_reservation_claims_the_verdict_not_the_row(self):
        # Review #14 (R2): the locality claim is this attempt's verdict.
        # Read from the row, store.reserve would compare the row with
        # itself. A verdict that disagrees with the row (here forced past
        # the class comparison) is refused by the store: nothing is sent.
        pid = self.private_only(f"https://{NAME}/v1")
        hosted = B.Classification(address_class=B.HOSTED, scheme="https", host=NAME,
                                  port=443, addresses=("8.8.8.8",), host_is_literal=False)
        self.net.serve("8.8.8.8", http_reply(200, chat(answer())))
        with mock.patch.object(R.Router, "_verify", return_value=(hosted, False)), \
                self.assertLogs("king-of-meal-prep.ai", "WARNING") as logs:
            self.assertUnavailable("local_ai_offline", self.router())
        self.assertIn("locality changed", " ".join(logs.output))
        self.assertEqual((self.spy.calls, self.net.connects, rows()), ([], [], []))
        self.assertIsNone(self.violation(pid))

    def test_the_lookup_is_bounded_and_counts_in_the_budget(self):
        self.private_only()
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer())))
        r = self.router()
        with mock.patch.object(R._boundary, "classify_url",
                               wraps=B.classify_url) as classify:
            r.run("fake_generic", {"text": "x"})
        self.assertEqual(classify.call_args.kwargs["lookup_timeout"], R.ATTEMPT_LOOKUP_S)
        self.assertLess(R.ATTEMPT_LOOKUP_S, R.RESERVE_WAIT_S + R.MIN_ATTEMPT_S)
        # The lookup starts with 6 s left (Gemini, first, lost 84 s on a
        # failed lookup of its own); one that leaves less than a reservation
        # plus an attempt second reserves and sends nothing.
        for spent, sent in ((0.0, True), (0.5, False)):
            with self.subTest(spent=spent):
                reset_database()
                self.private_only()
                db._conn().execute("UPDATE ai_providers SET enabled = 1, priority = 1 "
                                   "WHERE kind = 'gemini'")
                self.spy.calls.clear()

                def gemini_lookup():
                    self.clock.advance(84)
                    return ["0.0.0.0"]

                def home_lookup(spent=spent):
                    self.clock.advance(spent)
                    return [PRIVATE_V4]
                self.dns.table[GEMINI_HOST] = gemini_lookup
                self.dns.table[NAME] = home_lookup
                r = self.router()
                started = self.clock()
                if sent:
                    r.run("fake_generic", {"text": "x"})
                    [(_, kw)] = self.spy.calls
                    self.assertEqual(kw["timeouts"].total, 6)
                else:
                    self.assertUnavailable("all_failed", r)
                    self.assertEqual((self.spy.calls, rows()), ([], []))
                self.assertEqual(self.dns.calls[-2:], [GEMINI_HOST, NAME])
                self.assertLessEqual(self.clock() - started, 90)

    def test_a_peer_mismatch_through_the_router_sends_nothing(self):
        pid = self.private_only()
        self.net.serve(PRIVATE_V4, (http_reply(200, chat(answer())), "10.0.0.9"))
        r = self.router()
        self.assertUnavailable("local_ai_offline", r)
        [stream] = self.net.streams
        self.assertEqual(stream.written, b"")
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("refused", "peer_mismatch")])
        self.assertIsNone(self.violation(pid))  # a refusal, not drift


class DriftTests(DriftCase):

    def test_check_a_private_name_resolving_global_is_drift_and_survives_restart(self):
        for url, why in ((PRIVATE_NAME_URL, "https_required: http and now hosted"),
                         (f"https://{NAME}/v1", "the class is now hosted")):
            with self.subTest(why):
                reset_database()
                self.net = FakeNet().serve("8.8.8.8", http_reply(200, chat(answer())))
                self.spy = SendSpy(self.net)
                self.dns.table[NAME] = ["8.8.8.8"]
                pid = self.private_only(url)
                r = self.router()
                with self.assertLogs("king-of-meal-prep.ai", "WARNING") as logs:
                    self.assertUnavailable("local_ai_offline", r)
                self.assertTrue(any("boundary violation" in line for line in logs.output))
                self.assertIsNotNone(self.violation(pid))
                self.assertEqual((self.spy.calls, self.net.connects, rows()), ([], [], []))
                # Never silently re-classified: the row is still private.
                self.assertEqual(store.provider(pid).address_class, "private")
                self.assertEqual(r.provider_state(store.provider(pid)), "boundary_violation")

                # Simulated restart: a new connection and a new Router (a fresh
                # breaker), and the name answers a private address again.
                db.close_thread_conn()
                self.dns.table[NAME] = [PRIVATE_V4]
                self.dns.calls.clear()
                r2 = self.router()
                self.assertUnavailable("not_configured", r2)
                self.assertEqual(r2.available("fake_generic"),
                                 R.Availability("off", "not_configured"))
                self.assertEqual(r2.provider_state(store.provider(pid)),
                                 "boundary_violation")
                self.assertEqual((self.spy.calls, self.dns.calls, rows()), ([], [], []))
                # The store refuses it too (another worker's stale list).
                with self.assertRaises(store.ProviderMismatch) as cm:
                    store.reserve(run_id="r1", attempt=1, task="fake_generic",
                                  role="fast", privacy="generic", provider_id=pid,
                                  provider_kind="openai_compat", base_url=url,
                                  locality="private", model="m-fast",
                                  task_cap=fake_task().daily_cap)
                self.assertEqual(cm.exception.field, "boundary_violation")

    def test_the_mark_is_seen_by_another_process(self):
        self.dns.table[NAME] = ["8.8.8.8"]
        pid = self.private_only()
        self.assertUnavailable("local_ai_offline", self.router())
        code = ("import sys; sys.path.insert(0, '.')\n"
                "from ai import store\n"
                f"p = store.provider({pid})\n"
                "print(p.boundary_violation_at is not None, p.address_class)\n")
        out = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=dict(os.environ),
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertEqual(out.stdout.strip(), "True private")

    def test_a_refused_answer_is_drift(self):
        for answer_ in (["169.254.1.1"], [PRIVATE_V4, "8.8.8.8"], ["0.0.0.0", "169.254.1.1"]):
            with self.subTest(answer_):
                reset_database()
                self.dns.table[NAME] = answer_
                pid = self.private_only()
                self.assertUnavailable("local_ai_offline", self.router())
                self.assertIsNotNone(self.violation(pid))
                self.assertEqual(self.spy.calls, [])

    def test_a_hosted_provider_resolving_private_is_drift(self):
        db._conn().execute("UPDATE ai_providers SET enabled = 0 WHERE kind = 'gemini'")
        pid = add_provider("Cloud", base_url="https://llm-gw.example/v1")
        self.dns.table["llm-gw.example"] = [PRIVATE_V4]
        self.assertUnavailable("all_failed", self.router())
        self.assertIsNotNone(self.violation(pid))
        self.assertEqual(self.spy.calls, [])

    def test_drift_moves_on_to_the_next_provider(self):
        pid = self.private_only()
        db._conn().execute("UPDATE ai_providers SET enabled = 1, priority = 50 "
                           "WHERE kind = 'gemini'")
        self.dns.table[NAME] = ["8.8.8.8"]
        self.net.serve("8.8.8.8", http_reply(200, gem(answer("g"))))
        result = self.router().run("fake_generic", {"text": "x"})
        self.assertEqual((result.data, result.provider_kind), ({"answer": "g"}, "gemini"))
        self.assertIsNotNone(self.violation(pid))
        self.assertEqual([x["provider_kind"] for x in rows()], ["gemini"])

    def test_a_drift_mark_that_cannot_be_written_still_sends_nothing(self):
        pid = self.private_only()
        self.dns.table[NAME] = ["8.8.8.8"]
        with mock.patch.object(R.store, "mark_boundary_violation",
                               side_effect=sqlite3.OperationalError(
                                   "database is locked")), \
                self.assertLogs("king-of-meal-prep.ai", "ERROR"):
            self.assertUnavailable("local_ai_offline", self.router())
        self.assertEqual(self.spy.calls, [])
        self.assertIsNone(self.violation(pid))


class ClearingTests(DriftCase):

    def drifted(self) -> tuple[int, R.Router]:
        self.dns.table[NAME] = ["8.8.8.8"]
        pid = self.private_only()
        r = self.router()
        self.assertUnavailable("local_ai_offline", r)
        self.assertIsNotNone(self.violation(pid))
        return pid, r

    def test_check_a_passing_test_that_computes_private_again_clears_it(self):
        pid, r = self.drifted()
        # Still global: the Test refuses without probing; the mark stays.
        self.assertEqual(r.test_provider(pid), R.TestOutcome("boundary_violation"))
        self.assertEqual(self.net.connects, [])
        self.assertIsNotNone(self.violation(pid))
        # Does not resolve: the mark stays.
        self.dns.table[NAME] = nxdomain()
        self.assertEqual(r.test_provider(pid), R.TestOutcome("unresolvable"))
        self.assertIsNotNone(self.violation(pid))
        # Private again, but the server fails the probe: the mark stays.
        self.dns.table[NAME] = [PRIVATE_V4]
        self.net.serve(PRIVATE_V4, http_reply(500, {"error": "x"}))
        self.assertEqual(r.test_provider(pid).code, "server_error")
        self.assertIsNotNone(self.violation(pid))
        # Private again and the probe passes: cleared, and pinned there.
        self.net.connects.clear()
        self.net.streams.clear()
        self.net.serve(PRIVATE_V4, http_reply(200, models_list("m-fast", "m-quality")))
        self.assertEqual(r.test_provider(pid), R.TestOutcome("ok"))
        self.assertIsNone(self.violation(pid))
        self.assertEqual({h for h, _ in self.net.connects}, {PRIVATE_V4})
        self.assertTrue(all(head_of(s)[0] == "GET /v1/models HTTP/1.1"
                            for s in self.net.streams))
        # Eligible again.
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer("back"))))
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data, {"answer": "back"})

    def test_a_test_that_finds_another_class_marks_drift(self):
        pid = self.private_only()
        self.dns.table[NAME] = ["8.8.8.8"]
        r = self.router()
        self.assertEqual(r.test_provider(pid), R.TestOutcome("boundary_violation"))
        self.assertIsNotNone(self.violation(pid))
        self.assertEqual(self.net.connects, [])

    def test_a_test_finding_a_private_https_name_now_hosted_marks_drift(self):
        # Review #33: https, so the boundary computes a class ('hosted')
        # instead of refusing (the http cases go through Refused).
        pid = self.private_only(f"https://{NAME}/v1")
        self.dns.table[NAME] = ["8.8.8.8"]
        self.net.serve("8.8.8.8", http_reply(200, models_list("m-fast", "m-quality")))
        self.assertIsNone(self.violation(pid))
        self.assertEqual(self.router().test_provider(pid),
                         R.TestOutcome("boundary_violation"))
        self.assertEqual(self.net.connects, [])
        self.assertIsNotNone(self.violation(pid))
        self.assertEqual(store.provider(pid).address_class, "private")

    def test_a_test_finding_gemini_private_marks_drift(self):
        for blocked in (["10.0.0.1"], ["::1"]):
            with self.subTest(blocked):
                reset_database()
                self.net = FakeNet().serve(blocked[0], http_reply(200, {"totalTokens": 1}))
                self.spy = SendSpy(self.net)
                self.dns.table[GEMINI_HOST] = blocked
                self.assertIsNone(self.violation(gemini_id()))
                self.assertEqual(self.router().test_provider(gemini_id()),
                                 R.TestOutcome("boundary_violation"))
                self.assertEqual((self.net.connects, self.spy.calls), ([], []))
                self.assertIsNotNone(self.violation(gemini_id()))
                self.assertEqual(store.provider(gemini_id()).address_class, "hosted")

    def test_a_passing_test_resets_the_breaker(self):
        pid = self.private_only()
        self.dns.table[NAME] = nxdomain()
        r = self.router()
        self.assertUnavailable("local_ai_offline", r)
        self.assertEqual(r.breaker.peek(pid, self.fingerprint(r, pid)), "open")
        self.dns.table[NAME] = [PRIVATE_V4]
        self.net.serve(PRIVATE_V4, http_reply(200, models_list("m-fast", "m-quality")))
        self.assertTrue(r.test_provider(pid).ok)
        self.assertEqual(r.breaker.peek(pid, self.fingerprint(r, pid)), "closed")

    def test_editing_the_url_clears_the_mark_and_the_confirmation(self):
        pid, r = self.drifted()
        db._conn().execute("UPDATE ai_providers SET local_confirmed_at = 'x', "
                           "local_confirmed_url = base_url WHERE id = ?", (pid,))
        before = store.provider(pid)
        new_url = "http://10.0.0.1:8080/v1"
        after = store.set_base_url(pid, new_url, resolver=self.dns)
        self.assertEqual((after.base_url, after.address_class), (new_url, "private"))
        self.assertIsNone(after.boundary_violation_at)
        self.assertIsNone(after.local_confirmed_at)
        self.assertIsNone(after.local_confirmed_url)
        self.assertGreater(after.updated_at, before.updated_at)
        self.net.serve("10.0.0.1", http_reply(200, chat(answer("edited"))))
        self.assertEqual(r.run("fake_generic", {"text": "x"}).data, {"answer": "edited"})

    def test_mark_and_clear_only_touch_the_url_and_class_they_were_given(self):
        pid = self.private_only()
        self.assertFalse(store.mark_boundary_violation(
            pid, base_url="http://10.0.0.1:8080/v1", address_class="private"))
        self.assertFalse(store.mark_boundary_violation(
            pid, base_url=PRIVATE_NAME_URL, address_class="hosted"))
        self.assertIsNone(self.violation(pid))
        self.assertTrue(store.mark_boundary_violation(
            pid, base_url=PRIVATE_NAME_URL, address_class="private"))
        first = self.violation(pid)
        self.assertFalse(store.mark_boundary_violation(  # the first mark stands
            pid, base_url=PRIVATE_NAME_URL, address_class="private"))
        self.assertEqual(self.violation(pid), first)
        self.assertFalse(store.clear_boundary_violation(
            pid, base_url="http://10.0.0.1:8080/v1", address_class="private"))
        self.assertFalse(store.clear_boundary_violation(
            pid, base_url=PRIVATE_NAME_URL, address_class="hosted"))
        self.assertIsNotNone(self.violation(pid))
        self.assertTrue(store.clear_boundary_violation(
            pid, base_url=PRIVATE_NAME_URL, address_class="private"))
        self.assertIsNone(self.violation(pid))
        # Gemini's row has no base URL: matched as NULL.
        self.assertTrue(store.mark_boundary_violation(
            gemini_id(), base_url=None, address_class="hosted"))
        self.assertTrue(store.clear_boundary_violation(
            gemini_id(), base_url=None, address_class="hosted"))


class FailedLookupTests(DriftCase):
    """A failed lookup is not drift (§3.3): the breaker opens for
    CONNECT_OPEN_S, boundary_violation_at stays NULL, nothing is sent."""

    def assertFailedLookup(self, answer_, *, lookup_s=None):
        reset_database()
        self.dns = FakeDns({NAME: answer_})
        self.spy.calls.clear()
        pid = self.private_only()
        r = self.router()
        patch = (mock.patch.object(R, "ATTEMPT_LOOKUP_S", lookup_s) if lookup_s
                 else mock.patch.object(R, "ATTEMPT_LOOKUP_S", R.ATTEMPT_LOOKUP_S))
        with patch:
            self.assertUnavailable("local_ai_offline", r)
            self.assertIsNone(self.violation(pid))
            self.assertEqual((self.spy.calls, rows()), ([], []))
            self.assertEqual(r.breaker.peek(pid, self.fingerprint(r, pid)), "open")
            # Inside the window: no lookup, no attempt.
            self.assertEqual(len(self.dns.calls), 1)
            self.clock.advance(R.CONNECT_OPEN_S - 1)
            self.assertUnavailable("local_ai_offline", r)
            self.assertEqual(len(self.dns.calls), 1)
            # After it: the half-open probe looks the name up again.
            self.clock.advance(1)
            self.assertUnavailable("local_ai_offline", r)
            self.assertEqual(len(self.dns.calls), 2)
            self.assertIsNone(self.violation(pid))

    def test_check_nxdomain_opens_the_breaker(self):
        self.assertFailedLookup(nxdomain())

    def test_check_a_lookup_timeout_opens_the_breaker(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def hang():
            release.wait(30)
            return [PRIVATE_V4]
        self.assertFailedLookup(hang, lookup_s=0.2)

    def test_check_0_0_0_0_opens_the_breaker(self):
        self.assertFailedLookup(["0.0.0.0"])

    def test_other_failed_lookups_open_the_breaker(self):
        for answer_ in (["::"], ["0.0.0.0", PRIVATE_V4],
                        socket.gaierror(socket.EAI_AGAIN, "SERVFAIL"), []):
            with self.subTest(answer_):
                self.assertFailedLookup(answer_)

    def test_busy_lookups_skip_the_provider_without_the_breaker(self):
        pid = self.private_only()
        r = self.router()
        full = threading.BoundedSemaphore(1)
        full.acquire()
        with mock.patch.object(B, "_LOOKUP_SLOTS", full):
            self.assertUnavailable("busy", r)
        self.assertEqual(r.breaker.peek(pid, self.fingerprint(r, pid)), "closed")
        self.assertIsNone(self.violation(pid))
        self.assertEqual(self.spy.calls, [])
        self.assertEqual([(x["status"], x["error_code"]) for x in rows()],
                         [("refused", "busy")])


class GeminiHostTests(DriftCase):
    """Gemini's host is classified on every attempt and must be hosted."""

    def test_check_gemini_resolving_private_is_drift(self):
        # A DNS blocker in IP mode answers its own (private) address, in
        # localhost mode 127.0.0.1: either is drift. The key and prompt are
        # never sent there; Gemini stays off until a Test finds it hosted.
        for blocked in (["10.0.0.1"], ["127.0.0.1"], ["::1"]):
            with self.subTest(blocked):
                reset_database()
                self.net = FakeNet()
                self.spy = SendSpy(self.net)
                self.dns.table[GEMINI_HOST] = blocked
                r = self.router()
                self.assertUnavailable("all_failed", r)
                self.assertIsNotNone(self.violation(gemini_id()))
                self.assertEqual((self.spy.calls, self.net.connects, rows()), ([], [], []))
                self.assertEqual(store.provider(gemini_id()).address_class, "hosted")
                self.assertUnavailable("not_configured", r)
                # The blocker is switched off: a passing Test clears it.
                self.dns.table[GEMINI_HOST] = ["8.8.8.8"]
                self.net.serve("8.8.8.8", http_reply(200, {"totalTokens": 1}))
                self.assertTrue(r.test_provider(gemini_id()).ok)
                self.assertIsNone(self.violation(gemini_id()))
                self.assertEqual({h for h, _ in self.net.connects}, {"8.8.8.8"})

    def test_gemini_answered_0_0_0_0_is_a_failed_lookup(self):
        self.dns.table[GEMINI_HOST] = ["0.0.0.0"]
        r = self.router()
        self.assertUnavailable("all_failed", r)
        self.assertIsNone(self.violation(gemini_id()))
        self.assertEqual(r.breaker.peek(gemini_id(), self.fingerprint(r, gemini_id())),
                         "open")
        self.assertEqual(r.test_provider(gemini_id()), R.TestOutcome("unresolvable"))
        self.assertEqual(self.spy.calls, [])


class SaveTimeTests(DriftCase):
    """Save-time classification (store.classify_base_url / set_base_url;
    the routes that call them arrive in R2.4)."""

    def snapshot(self, pid):
        return dict(db._conn().execute("SELECT * FROM ai_providers WHERE id = ?",
                                       (pid,)).fetchone())

    def test_check_a_name_that_does_not_resolve_is_refused_and_nothing_stored(self):
        pid = self.private_only("http://10.0.0.1:8080/v1", confirmed=True)
        for answer_ in (nxdomain(), ["0.0.0.0"], ["::"], ["0.0.0.0", PRIVATE_V4],
                        socket.gaierror(socket.EAI_AGAIN, "SERVFAIL")):
            with self.subTest(answer_):
                self.dns.table[NAME] = answer_
                with self.assertRaises(store.InvalidChange) as cm:
                    store.classify_base_url(PRIVATE_NAME_URL, resolver=self.dns)
                self.assertEqual((cm.exception.field, cm.exception.message),
                                 ("base_url", B.UNRESOLVABLE_SENTENCE))
                before = self.snapshot(pid)
                with self.assertRaises(store.InvalidChange) as cm:
                    store.set_base_url(pid, PRIVATE_NAME_URL, resolver=self.dns)
                self.assertEqual(cm.exception.message, B.UNRESOLVABLE_SENTENCE)
                self.assertEqual(self.snapshot(pid), before)
        self.assertEqual(B.UNRESOLVABLE_SENTENCE, "The address could not be resolved; "
                         "save again when the server is reachable.")

    def test_a_refused_url_gets_its_sentence(self):
        for url, code in (("http://169.254.1.1/v1", "address_not_allowed"),
                          ("http://llm-gw.example/v1", "https_required"),
                          ("ftp://10.0.0.1/v1", "scheme"),
                          ("http://u:p@10.0.0.1/v1", "userinfo"),
                          (" http://10.0.0.1/v1", "bad_url")):
            with self.subTest(url), self.assertRaises(store.InvalidChange) as cm:
                store.classify_base_url(url, resolver=self.dns)
            self.assertEqual(cm.exception.message, B.REFUSED_SENTENCES[code])
        with self.assertRaises(store.InvalidChange) as cm:
            store.classify_base_url(None, resolver=self.dns)
        self.assertEqual(cm.exception.field, "base_url")

    def test_classify_for_saving(self):
        self.assertEqual(store.classify_base_url(PRIVATE_NAME_URL, resolver=self.dns)
                         .address_class, "private")
        self.assertEqual(store.classify_base_url("https://llm-gw.example/v1",
                                                 resolver=self.dns).address_class,
                         "hosted")

    def test_set_base_url_rules(self):
        pid = self.private_only("http://10.0.0.1:8080/v1", confirmed=True)
        # The same URL is not an edit: nothing changes.
        before = self.snapshot(pid)
        store.set_base_url(pid, "http://10.0.0.1:8080/v1", resolver=self.dns)
        self.assertEqual(self.snapshot(pid), before)
        # Hosted, enabled, models without caps: refused, nothing stored.
        with self.assertRaises(store.InvalidChange) as cm:
            store.set_base_url(pid, "https://llm-gw.example/v1", resolver=self.dns)
        self.assertEqual((cm.exception.field, cm.exception.message),
                         ("daily_caps", store.HOSTED_NEEDS_CAPS))
        self.assertEqual(self.snapshot(pid), before)
        # With a cap for every role it has a model for: hosted.
        store.update_provider(pid, {"daily_caps": {"fast": 50, "quality": 50}})
        after = store.set_base_url(pid, "https://llm-gw.example/v1", resolver=self.dns)
        self.assertEqual((after.address_class, after.local_confirmed_at), ("hosted", None))
        # Gemini's base is fixed; an unknown id is None.
        with self.assertRaises(store.InvalidChange) as cm:
            store.set_base_url(gemini_id(), "https://llm-gw.example/v1", resolver=self.dns)
        self.assertEqual(cm.exception.message, store.BASE_URL_FIXED)
        self.assertIsNone(store.set_base_url(9999, PRIVATE_NAME_URL, resolver=self.dns))

    def test_the_settings_edit_applies_the_same_rules_to_a_base_url(self):
        # R2.4: PATCH /api/ai/providers/<id> edits the base URL through
        # update_provider, with set_base_url's rules (and the form's
        # surrounding spaces stripped).
        self.assertIn("base_url", store.EDITABLE)
        pid = self.private_only("http://10.0.0.1:8080/v1", confirmed=True)
        db._conn().execute("UPDATE ai_providers SET boundary_violation_at = "
                           "'2026-12-15T00:00:00+00:00' WHERE id = ?", (pid,))
        self.dns.table[NAME] = nxdomain()
        before = self.snapshot(pid)
        with self.assertRaises(store.InvalidChange) as cm:
            store.update_provider(pid, {"base_url": PRIVATE_NAME_URL, "priority": 9},
                                  resolver=self.dns)
        self.assertEqual(cm.exception.message, B.UNRESOLVABLE_SENTENCE)
        self.assertEqual(self.snapshot(pid), before)
        # The stored URL again (padded) is not an address edit: no lookup,
        # confirmation and violation stay.
        calls = len(self.dns.calls)
        after = store.update_provider(pid, {"base_url": " http://10.0.0.1:8080/v1 ",
                                            "priority": 9}, resolver=self.dns)
        self.assertEqual(len(self.dns.calls), calls)
        self.assertIsNotNone(after.local_confirmed_at)
        self.assertIsNotNone(after.boundary_violation_at)
        self.dns.table[NAME] = [PRIVATE_V4]
        after = store.update_provider(pid, {"base_url": f" {PRIVATE_NAME_URL}\n"},
                                      resolver=self.dns)
        self.assertEqual((after.base_url, after.address_class), (PRIVATE_NAME_URL, "private"))
        self.assertIsNone(after.local_confirmed_at)
        self.assertIsNone(after.local_confirmed_url)
        self.assertIsNone(after.boundary_violation_at)


class TestSentenceTests(unittest.TestCase):

    def test_the_new_test_outcomes_have_their_own_sentences(self):
        import config
        if not config.SECRET_KEY:  # as tests/test_z_ai_routes.py
            config.SECRET_KEY = "unit-test-secret-key-not-for-production"
        import app
        failed = app._test_sentence(R.TestOutcome("no_such_code"))
        for code in ("unresolvable", "boundary_violation"):
            with self.subTest(code):
                self.assertIn(code, R.TEST_CODES)
                self.assertNotEqual(app._test_sentence(R.TestOutcome(code)), failed)


if __name__ == "__main__":
    unittest.main()
