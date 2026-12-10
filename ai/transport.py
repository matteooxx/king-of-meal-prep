"""The only module that opens a socket to an AI provider (final plan §3.1).

    send(request, *, privacy, timeouts, refine=None, transport=None) -> JSON

POSTs an adapter's HTTPRequest and returns the parsed JSON body of a 200
reply; every failure is a ProviderError with a fixed code (the table is
`ai.adapters.CODES`).

Rules (§3.3, §3.4):
- one fresh httpx.Client per call with `trust_env=False` (no proxy, netrc
  or CA settings from the environment can redirect the key or the prompt)
  and `follow_redirects=False`. Any 3xx is the error `redirect` and is
  never followed; its body is not read;
- timeouts come from the caller (Timeouts: connect, read, total; the
  router passes the task's attempt budget). connect and read bound each
  socket operation; `total` bounds the whole attempt once the TCP
  connection exists: a watchdog timer shuts the connection's socket down
  (shutdown(SHUT_RDWR) on a duplicate of its descriptor, taken through
  httpcore's `trace` extension at `connection.connect_tcp.complete`) when
  the total runs out, whatever phase the call is in (TLS handshake,
  request, header bytes trickling in, endless `100 Continue`, body), and
  the attempt ends as `timeout`. So send() returns within `total` plus
  scheduling slack. Not covered: the name lookup before the socket exists
  (getaddrinfo cannot be interrupted); a lookup that takes L seconds can
  stretch the attempt to at most L + connect when the connection then
  completes after the deadline (the socket is shut at once). The total is
  also checked between body chunks;
- the reply body is capped at `max_bytes` (MAX_RESPONSE_BYTES) as it
  arrives, before decompression is trusted: only gzip (bounded) and
  identity are accepted;
- a URL with user info, a query or a fragment is refused before sending,
  so a key can never ride in a URL;
- privacy: only GENERIC prompts are sent. A PERSONAL prompt needs an
  endpoint verified local for this attempt (§3.3, enforcement point 2);
  that verification arrives in Release 3, so until then it is refused
  (`refused`) before any connection is made;
- the key and the prompt are never logged or put in an error, and no
  upstream text (body, reason phrase, exception message) reaches a
  ProviderError or a log line: errors carry only a code and the HTTP
  status number, logs only the code, the status and the host.

`transport` is an httpx.BaseTransport for tests (httpx.MockTransport);
production passes None and httpx opens the connection.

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

import httpx

from ai.adapters import CODES, HTTPRequest, ProviderError
from ai.registry import GENERIC

__all__ = ["MAX_ERROR_BYTES", "MAX_RESPONSE_BYTES", "Timeouts", "send"]

log = logging.getLogger("king-of-meal-prep.ai.transport")

# A 2,048-token reply is a few KB of JSON; the largest output limit a task
# may declare (65,536 tokens) stays well under this.
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
# An error body is read only to refine its code (e.g. Gemini's bad key).
MAX_ERROR_BYTES = 64 * 1024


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


def _exchange(url, headers, content, timeout, transport, watchdog, refine,
              max_bytes, deadline) -> bytes:
    """One POST; the raw 200 body, or ProviderError / httpx.HTTPError."""
    with _client(transport, timeout) as client:
        with client.stream("POST", url, headers=headers, content=content,
                           extensions={"trace": watchdog.trace}) as r:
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
    refine: Callable[[int, Any], str | None] | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
    transport: httpx.BaseTransport | None = None,
) -> Any:
    """Send `request`; return the parsed JSON body of a 200 reply.

    `refine(http_status, parsed_error_body)` (an adapter's `error_code`)
    may turn a `bad_request` into another code of CODES; it sees the error
    body, never returns its text. Raises ProviderError; ValueError for a
    malformed request or Timeouts (programming errors)."""
    if not isinstance(request, HTTPRequest):
        raise TypeError("send() takes an HTTPRequest")
    if not isinstance(timeouts, Timeouts):
        raise TypeError("timeouts must be a Timeouts")
    if request.method != "POST":
        raise ValueError("provider requests are POSTs")
    url = _check_url(request.url)
    host = url.host
    if privacy != GENERIC:
        # Release 3 adds the verified-local endpoint path (§3.3, point 2).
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

    watchdog = _Watchdog(timeouts.total)
    watchdog.start()
    try:
        body = _exchange(url, headers, request.body, timeout, transport, watchdog,
                         refine, max_bytes, deadline)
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
