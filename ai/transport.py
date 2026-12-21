"""The only module that opens a socket to an AI provider (final plan §3.1).

    send(request, *, privacy, timeouts, endpoint, refine=None,
         transport=None, network_backend=None) -> JSON

Sends an adapter's HTTPRequest (POST, or GET for a probe) and returns the
parsed JSON body of a 200 reply; every failure is a ProviderError with a
fixed code (the table is `ai.adapters.CODES`).

Pinning (§3.3; Release 2 step 3). `endpoint` is the boundary.Classification
the router made for THIS attempt (ai.boundary.classify_url of the
provider's base URL; Gemini's fixed API base too). The request is sent
only to it:
- the request URL must have the endpoint's scheme, host and port (the
  adapter built it from the URL that was classified), else ValueError
  before anything is sent; a hosted endpoint must be https, else
  `refused`;
- the connection is pinned: httpx's own name resolution is never used.
  The client's httpcore pool gets a network backend (_PinnedBackend) whose
  connect_tcp refuses any origin but the endpoint's (`refused`), connects
  only to the endpoint's `addresses` (resolver order, the next one after a
  refused or failed connect, all within the one connect timeout), and
  checks the connected peer (getpeername, boundary.canonical_address)
  against the address it dialled BEFORE returning the stream: a mismatch
  closes the socket and is `peer_mismatch` (status `refused`), before TLS
  and before any byte of the request is written;
- the URL keeps the host name, so the Host header is the original one
  (httpx writes it from the URL: an IPv6 literal in brackets, a port that
  is not the default); for a name, TLS gets SNI (`sni_hostname`, without
  a trailing dot, RFC 6066) and the certificate is verified against the
  name (ssl's check_hostname); an IP literal sends no SNI and its
  certificate is verified against the address;
- certificates are verified with certifi's CAs (trust_env=False: no
  SSL_CERT_FILE / SSL_CERT_DIR from the environment);
- `transport` (an httpx.BaseTransport, tests only: httpx.MockTransport)
  replaces the pinned connection entirely; production passes None.
  `network_backend` (tests only) replaces the socket layer under the
  pinning (an httpcore.NetworkBackend; default httpcore.SyncBackend).

Rules (§3.3, §3.4):
- one fresh httpx.Client per call with `trust_env=False` (no proxy, netrc
  or CA settings from the environment can redirect the key or the prompt)
  and `follow_redirects=False`. Any 3xx is the error `redirect` and is
  never followed; its body is not read and nothing is sent again;
- POST (an adapter's task request) or GET (a probe, e.g. GET {base}/models:
  an empty body and no Content-Type, else ValueError); nothing else;
- timeouts come from the caller (Timeouts: connect, read, total; the
  router passes the task's attempt budget). connect and read bound each
  socket operation; `total` bounds the whole attempt once the TCP
  connection exists: a watchdog timer shuts the connection's socket down
  (shutdown(SHUT_RDWR) on a duplicate of its descriptor, taken through
  httpcore's `trace` extension at `connection.connect_tcp.complete`) when
  the total runs out, whatever phase the call is in (TLS handshake,
  request, header bytes trickling in, endless `100 Continue`, body), and
  the attempt ends as `timeout`. So send() returns within `total` plus
  scheduling slack. There is no name lookup here any more (the router
  resolved the name when it classified the endpoint, inside its budget);
  a connect that completes after the deadline is shut at once. The total
  is also checked between body chunks;
- the reply body is capped at `max_bytes` (MAX_RESPONSE_BYTES) as it
  arrives, before decompression is trusted: only gzip (bounded) and
  identity are accepted;
- a URL with user info, a query or a fragment is refused before sending,
  so a key can never ride in a URL;
- privacy: a GENERIC prompt goes to any endpoint. A PERSONAL prompt needs
  the endpoint of THIS attempt to be one boundary.verify_local() made
  (§3.3, enforcement point 2): its type must be exactly one of
  _LOCAL_ENDPOINTS (boundary.LocalEndpoint; a subclass or a lookalike is
  not), read from the endpoint object the router passes for the attempt,
  never from a stored value. Any other endpoint, a Classification
  included, even a private one, is refused (`refused`) before any
  connection is made. A LocalEndpoint is pinned and its peer checked as
  any endpoint is;
- the key and the prompt are never logged or put in an error, and no
  upstream text (body, reason phrase, exception message) reaches a
  ProviderError or a log line: errors carry only a code and the HTTP
  status number, logs only the code, the status and the host.

No household imports.
"""
from __future__ import annotations

import json
import logging
import math
import socket
import threading
import time
import zlib
from dataclasses import dataclass
from typing import Any, Callable

import httpcore
import httpx

from ai import boundary as _boundary
from ai.adapters import CODES, HTTPRequest, ProviderError
from ai.registry import GENERIC

__all__ = ["MAX_ERROR_BYTES", "MAX_RESPONSE_BYTES", "METHODS", "Timeouts", "send"]

log = logging.getLogger("king-of-meal-prep.ai.transport")

# A 2,048-token reply is a few KB of JSON; the largest output limit a task
# may declare (65,536 tokens) stays well under this.
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# An error body is read only to refine its code (e.g. Gemini's bad key).
MAX_ERROR_BYTES = 64 * 1024
# POST: a task request; GET: a probe (empty body, no Content-Type).
METHODS = frozenset({"POST", "GET"})
# The endpoint types boundary.verify_local() makes (§3.3, point 2): the only
# ones a personal prompt is sent to (exact type, module docstring).
_LOCAL_ENDPOINTS: tuple[type, ...] = (_boundary.LocalEndpoint,)


@dataclass(frozen=True)
class Timeouts:
    """Seconds for one attempt: connect, each read, and the whole attempt.
    connect and read may not exceed total."""

    connect: float
    read: float
    total: float

    def __post_init__(self) -> None:
        for name in ("connect", "read", "total"):
            v = getattr(self, name)
            if type(v) not in (int, float) or not math.isfinite(v) or v <= 0:
                raise ValueError(f"Timeouts.{name} must be a positive number")
        if self.connect > self.total or self.read > self.total:
            raise ValueError("Timeouts.connect and .read may not exceed .total")

    @classmethod
    def for_attempt(cls, attempt_s: float, *, connect_s: float) -> "Timeouts":
        """The task's attempt budget as the total and the read timeout,
        with the provider's connect timeout (§3.2: 2 s private, 5 s
        otherwise), never more than the budget."""
        return cls(connect=min(connect_s, attempt_s), read=attempt_s, total=attempt_s)


def _client(transport: httpx.BaseTransport | None, timeout: httpx.Timeout) -> httpx.Client:
    """The client every request goes through (tests inspect it)."""
    return httpx.Client(
        transport=transport,
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
    )


# ------------------------------------------------------------------ pinning


class _PinRefused(Exception):
    """httpcore asked for a connection to an origin that is not the
    attempt's endpoint (or for a Unix socket). Nothing was connected."""


class _PeerMismatch(Exception):
    """The connected peer is not the pinned address. The socket was closed
    before TLS and before any byte of the request was written."""


def _ssl_context():
    """Certificate verification for the pinned connection: certifi's CAs,
    nothing from the environment (trust_env=False), hostname checking on.
    A function so the loopback TLS tests can give their own CA."""
    return httpx.create_ssl_context(trust_env=False)


def _check_peer(stream: Any, address: str) -> None:
    """The stream's peer must be `address` (both in canonical form). An
    unreadable peer counts as a mismatch. Closes the stream on mismatch."""
    try:
        peer = stream.get_extra_info("server_addr")
        same = (isinstance(peer, tuple) and len(peer) >= 2
                and isinstance(peer[0], str)
                and _boundary.canonical_address(peer[0])
                == _boundary.canonical_address(address))
    except (OSError, ValueError, TypeError):
        same = False
    if not same:
        try:
            stream.close()
        finally:
            raise _PeerMismatch


class _PinnedBackend(httpcore.NetworkBackend):
    """httpcore's socket layer for one attempt: connects only to the
    endpoint's addresses (module docstring, Pinning). `inner` opens the
    sockets (httpcore.SyncBackend; a fake in tests)."""

    def __init__(self, endpoint: _boundary.Classification,
                 inner: httpcore.NetworkBackend) -> None:
        self._endpoint = endpoint
        self._inner = inner

    def connect_tcp(self, host: str, port: int, timeout: float | None = None,
                    local_address: str | None = None,
                    socket_options: Any = None) -> httpcore.NetworkStream:
        e = self._endpoint
        if host.lower() != e.host.lower() or port != e.port:
            raise _PinRefused
        deadline = None if timeout is None else time.monotonic() + timeout
        last: Exception | None = None
        for address in e.addresses:
            left = None
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise httpcore.ConnectTimeout("connect timeout")
            try:
                stream = self._inner.connect_tcp(
                    address, port, timeout=left, local_address=local_address,
                    socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc  # the next address, within the same timeout
                continue
            _check_peer(stream, address)
            return stream
        if isinstance(last, httpcore.ConnectTimeout):
            raise httpcore.ConnectTimeout("connect timeout")
        raise httpcore.ConnectError("connect failed")

    def connect_unix_socket(self, path: str, timeout: float | None = None,
                            socket_options: Any = None) -> httpcore.NetworkStream:
        raise _PinRefused

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class _PinnedTransport(httpx.HTTPTransport):
    """httpx's transport with its connection pool on _PinnedBackend. httpx
    0.29's HTTPTransport takes no network backend, so the pool it built
    (never used, nothing opened) is replaced. If httpx no longer keeps an
    httpcore.ConnectionPool in `_pool`, construction raises RuntimeError
    (nothing is sent); tests/test_z_ai_pinning.py also fails if httpx stops
    sending through `_pool`."""

    def __init__(self, endpoint: _boundary.Classification,
                 inner: httpcore.NetworkBackend | None) -> None:
        ssl_context = _ssl_context()
        super().__init__(verify=ssl_context, trust_env=False)
        if type(getattr(self, "_pool", None)) is not httpcore.ConnectionPool:
            # httpx no longer keeps its pool where this replaces it: refuse,
            # rather than send through a pool that resolves names itself.
            raise RuntimeError("httpx.HTTPTransport has no httpcore pool to pin")
        self._pool = httpcore.ConnectionPool(
            ssl_context=ssl_context,
            max_connections=1,
            max_keepalive_connections=0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=_PinnedBackend(
                endpoint, httpcore.SyncBackend() if inner is None else inner),
        )


def _same_origin(url: httpx.URL, endpoint: _boundary.Classification) -> bool:
    """The request URL names the endpoint that was classified."""
    port = url.port or (443 if url.scheme == "https" else 80)
    return (url.scheme == endpoint.scheme and url.host.lower() == endpoint.host.lower()
            and port == endpoint.port)


def _sni(endpoint: _boundary.Classification) -> str | None:
    """The TLS server name for a name (no trailing dot); None for an IP
    literal (no SNI; the certificate is checked against the address)."""
    if endpoint.host_is_literal:
        return None
    return endpoint.host[:-1] if endpoint.host.endswith(".") else endpoint.host


class _Watchdog:
    """Shuts down the attempt's sockets when the total budget runs out.

    `trace` is given to httpcore as the `trace` request extension; at
    `connection.connect_tcp.complete` it keeps a duplicate of the new
    socket's descriptor (a duplicate, because ssl.wrap_socket detaches the
    original socket object; shutdown acts on the connection, so through
    the duplicate it reaches the TLS socket too). `finish()` cancels the
    timer and closes the duplicates under the lock, so the timer can never
    touch a socket once the call is over."""

    EVENT = "connection.connect_tcp.complete"

    def __init__(self, seconds: float) -> None:
        self._lock = threading.Lock()
        self._socks: list[socket.socket] = []
        self._done = False
        self.fired = False
        self._timer = threading.Timer(seconds, self._fire)
        self._timer.daemon = True

    def start(self) -> None:
        self._timer.start()

    def trace(self, name: str, info: dict) -> None:
        if name != self.EVENT:
            return
        try:
            sock = info["return_value"].get_extra_info("socket")
            dup = sock.dup()
        except Exception:  # never break the request from here
            return
        with self._lock:
            if not self._done and not self.fired:
                self._socks.append(dup)
                return
            if self.fired:  # connected after the deadline
                _shutdown(dup)
        dup.close()

    def _fire(self) -> None:
        with self._lock:
            if self._done:
                return
            self.fired = True
            for s in self._socks:
                _shutdown(s)

    def finish(self) -> None:
        self._timer.cancel()
        with self._lock:
            self._done = True
            socks, self._socks = self._socks, []
        for s in socks:
            s.close()


def _shutdown(s: socket.socket) -> None:
    try:
        s.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _check_url(url: str) -> httpx.URL:
    u = httpx.URL(url)
    if u.scheme not in ("http", "https") or not u.host:
        raise ValueError("provider URL must be http(s) with a host")
    if u.userinfo or u.query or u.fragment:
        raise ValueError("provider URL may not carry user info, a query or a fragment")
    return u


def _fail(code: str, host: str, http_status: int | None = None) -> ProviderError:
    log.warning("ai transport: %s%s host=%s", code,
                f" (HTTP {http_status})" if http_status is not None else "", host)
    return ProviderError(code, http_status=http_status)


def _status_code(status: int) -> str:
    if 300 <= status < 400:
        return "redirect"
    if status in (401, 403, 404):
        return "misconfigured"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "server_error"
    return "bad_request"


class _TooLarge(Exception):
    pass


class _BadEncoding(Exception):
    pass


class _Deadline(Exception):
    pass


def _read_body(r: httpx.Response, limit: int, deadline: float) -> bytes:
    """The body as sent (raw), decompressed when gzip, at most `limit`
    bytes either way; raises _TooLarge, _BadEncoding or _Deadline."""
    encoding = r.headers.get("content-encoding", "").strip().lower()
    if encoding not in ("", "identity", "gzip"):
        raise _BadEncoding
    declared = r.headers.get("content-length")
    if declared is not None and declared.strip().isdigit() and int(declared) > limit:
        raise _TooLarge
    gz = zlib.decompressobj(16 + zlib.MAX_WBITS) if encoding == "gzip" else None
    out = bytearray()
    raw_total = 0
    for chunk in r.iter_raw():
        if time.monotonic() > deadline:
            raise _Deadline
        raw_total += len(chunk)
        if raw_total > limit:
            raise _TooLarge
        if gz is None:
            out += chunk
        else:
            data = chunk
            while data:
                try:
                    piece = gz.decompress(data, limit - len(out) + 1)
                except zlib.error:
                    raise _BadEncoding from None
                out += piece
                if len(out) > limit:
                    raise _TooLarge
                data = gz.unconsumed_tail
        if len(out) > limit:
            raise _TooLarge
    if gz is not None:
        try:
            out += gz.flush()
        except zlib.error:
            raise _BadEncoding from None
        if not gz.eof or gz.unused_data:  # cut short, or bytes after the end
            raise _BadEncoding
        if len(out) > limit:
            raise _TooLarge
    return bytes(out)


def _parse_json(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ProviderError("malformed_response") from None


def _exchange(method, url, headers, content, timeout, transport, watchdog, refine,
              max_bytes, deadline, sni) -> bytes:
    """One request; the raw 200 body, or ProviderError / httpx.HTTPError /
    _PinRefused / _PeerMismatch."""
    extensions: dict[str, Any] = {"trace": watchdog.trace}
    if sni is not None:
        extensions["sni_hostname"] = sni
    with _client(transport, timeout) as client:
        with client.stream(method, url, headers=headers, content=content,
                           extensions=extensions) as r:
            status = r.status_code
            host = url.host
            if status != 200:
                code = _status_code(status)
                if code == "bad_request" and refine is not None:
                    try:
                        data = _parse_json(_read_body(r, MAX_ERROR_BYTES, deadline))
                        better = refine(status, data)
                    except (ProviderError, _TooLarge, _BadEncoding, _Deadline):
                        better = None
                    if isinstance(better, str) and better in CODES:
                        code = better
                raise _fail(code, host, status)
            try:
                return _read_body(r, max_bytes, deadline)
            except _TooLarge:
                raise _fail("response_too_large", host, status) from None
            except _BadEncoding:
                raise _fail("malformed_response", host, status) from None
            except _Deadline:
                raise _fail("timeout", host, status) from None


def send(
    request: HTTPRequest,
    *,
    privacy: str,
    timeouts: Timeouts,
    endpoint: _boundary.Classification,
    refine: Callable[[int, Any], str | None] | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
    transport: httpx.BaseTransport | None = None,
    network_backend: httpcore.NetworkBackend | None = None,
) -> Any:
    """Send `request` to `endpoint` (pinned, module docstring); return the
    parsed JSON body of a 200 reply.

    `refine(http_status, parsed_error_body)` (an adapter's `error_code`)
    may turn a `bad_request` into another code of CODES; it sees the error
    body, never returns its text. Raises ProviderError; ValueError /
    TypeError for a malformed request, endpoint or Timeouts (programming
    errors), before anything is sent."""
    if not isinstance(request, HTTPRequest):
        raise TypeError("send() takes an HTTPRequest")
    if not isinstance(timeouts, Timeouts):
        raise TypeError("timeouts must be a Timeouts")
    if not isinstance(endpoint, _boundary.Classification):
        raise TypeError("endpoint must be the attempt's boundary.Classification")
    if request.method not in METHODS:
        raise ValueError("provider requests are POSTs or GETs")
    if request.method == "GET" and (request.body or any(
            k.lower() == "content-type" for k in request.headers)):
        raise ValueError("a GET carries no body and no Content-Type")
    url = _check_url(request.url)
    if not _same_origin(url, endpoint):
        raise ValueError("the request URL is not the endpoint that was classified")
    host = endpoint.host
    if endpoint.address_class not in (_boundary.HOSTED, _boundary.PRIVATE) \
            or not endpoint.addresses:
        raise _fail("refused", host)
    if endpoint.address_class == _boundary.HOSTED and endpoint.scheme != "https":
        raise _fail("refused", host)  # §3.3: https only for hosted
    if privacy != GENERIC and type(endpoint) not in _LOCAL_ENDPOINTS:
        # §3.3, point 2: only an endpoint verify_local() made for this
        # attempt may receive a personal prompt.
        raise _fail("refused", host)

    start = time.monotonic()
    deadline = start + timeouts.total
    timeout = httpx.Timeout(
        connect=timeouts.connect,
        read=timeouts.read,
        write=timeouts.read,
        pool=timeouts.connect,
    )
    headers = httpx.Headers(request.headers)
    headers["Accept-Encoding"] = "gzip"  # the only coding _read_body decodes

    if transport is None:
        transport = _PinnedTransport(endpoint, network_backend)
    content = request.body if request.method == "POST" else None

    watchdog = _Watchdog(timeouts.total)
    watchdog.start()
    try:
        body = _exchange(request.method, url, headers, content, timeout, transport,
                         watchdog, refine, max_bytes, deadline, _sni(endpoint))
    except _PeerMismatch:
        raise _fail("peer_mismatch", host) from None
    except _PinRefused:
        raise _fail("refused", host) from None
    except ProviderError:
        if watchdog.fired:  # e.g. a gzip body cut short by our shutdown
            raise _fail("timeout", host) from None
        raise
    except httpx.HTTPError as e:
        if watchdog.fired:  # our shutdown at the deadline caused it
            raise _fail("timeout", host) from None
        if isinstance(e, httpx.ConnectTimeout):
            raise _fail("connect_timeout", host) from None
        if isinstance(e, httpx.TimeoutException):
            raise _fail("timeout", host) from None
        if isinstance(e, httpx.ConnectError):
            raise _fail("connect_failed", host) from None
        raise _fail("network_error", host) from None
    finally:
        watchdog.finish()
    if watchdog.fired:
        # The deadline passed while the reply was being read: a body cut by
        # the shutdown may look complete, so it is never trusted.
        raise _fail("timeout", host)

    try:
        return _parse_json(body)
    except ProviderError:
        raise _fail("malformed_response", host, 200) from None
