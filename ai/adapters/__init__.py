"""Provider adapters (final plan §3.1, §3.2): pure request builders and
reply parsers, one module per provider kind. Nothing in this package does
I/O; `ai/transport.py` is the only module that opens a socket.

This module holds what every adapter and the transport share:

    HTTPRequest     what an adapter builds and the transport sends
    Reply           what an adapter extracts from a successful reply
    ProviderError   the only error an adapter or the transport raises
    CODES           error code -> (ai_calls.status, breaker class)

Error codes (`ProviderError.code`, stored in `ai_calls.error_code`) are
short fixed tokens. They never carry provider text: no upstream body,
message, header or exception text ever reaches a ProviderError, so a
code can be logged, stored and shown without leaking a key or a prompt.

`status` is the `ai_calls.status` value for the attempt (schema 9 CHECK:
started, ok, error, timeout, rate_limited, invalid_output, refused).
`breaker` tells the router (R1.6, choice C6 / Decision 6) how the failure
counts:
    "connect"        connect failure or timeout: open for 60 s
    "failure"        another failure: three in a row open for 5 min
    "misconfigured"  401/403, a missing model, a bad key or model id:
                     `misconfigured` until settings change or a Test passes
    None             the provider answered properly; nothing to count
                     (the reply was refused or unusable for this request)

Standard library only; no household imports.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping

__all__ = [
    "BREAKERS",
    "CODES",
    "HTTPRequest",
    "ProviderError",
    "Reply",
    "STATUSES",
]

# ai_calls.status values an attempt can end with here (schema 9).
STATUSES = frozenset({"error", "timeout", "rate_limited", "invalid_output", "refused"})
BREAKERS = frozenset({"connect", "failure", "misconfigured", None})

# code -> (ai_calls.status, breaker class). The whole vocabulary: a
# ProviderError with any other code is a programming error.
CODES: Mapping[str, tuple[str, str | None]] = MappingProxyType({
    # transport: the connection
    "connect_failed":     ("error", "connect"),         # refused, DNS, TLS
    "connect_timeout":    ("timeout", "connect"),
    "timeout":            ("timeout", "connect"),       # read/write/pool or total deadline
    "network_error":      ("error", "failure"),         # dropped connection, protocol error
    # transport: the HTTP status
    "redirect":           ("error", "failure"),         # any 3xx; never followed (§3.3)
    "misconfigured":      ("error", "misconfigured"),   # 401, 403, 404 (missing model), bad key
    "rate_limited":       ("rate_limited", "failure"),  # 429
    "server_error":       ("error", "failure"),         # 5xx
    "bad_request":        ("error", "failure"),         # any other non-200
    # transport: the body
    "response_too_large": ("error", "failure"),         # over the size cap
    "malformed_response": ("error", "failure"),         # not JSON / not the provider's shape
    # adapter: the reply
    "blocked":            ("error", None),              # safety or policy block
    "max_tokens":         ("invalid_output", None),     # cut at maxOutputTokens
    "unexpected_finish":  ("invalid_output", None),     # another non-STOP finish reason
    "empty_reply":        ("invalid_output", None),     # no candidate or no text
    # adapter: the reply or a recognised 4xx body (openai_compat)
    # the prompt did not fit the provider's context window: the reply's
    # token counts show it was cut (context_limit), or the server refused
    # the prompt as too long
    "context_truncated":  ("invalid_output", None),
    # a 4xx recognised as a rejection of the structured-output rung
    # (`response_format`): the router steps down the ladder (§3.2)
    "format_unsupported": ("error", None),
    # transport: the boundary (§3.3, enforcement point 2), nothing sent: a
    # personal prompt without a verified local endpoint, an http hosted
    # endpoint, or a connection asked for an origin that is not the endpoint
    "refused":            ("refused", None),
    # transport: the pinned connection's peer is not the pinned address
    # (§3.3); the socket is closed before TLS and before the request
    "peer_mismatch":      ("refused", "failure"),
})


class ProviderError(Exception):
    """One failed attempt at one provider.

    `code` is a key of CODES; `status` and `breaker` come from it;
    `http_status` is the HTTP status when there was one (an int, else
    None). `input_tokens` / `output_tokens` are the token counts a reply
    reported when the adapter refused a reply that did arrive (blocked,
    max_tokens, unexpected_finish, empty_reply, context_truncated), else
    None. The message is built from the code and status alone."""

    def __init__(self, code: str, *, http_status: int | None = None,
                 input_tokens: int | None = None,
                 output_tokens: int | None = None) -> None:
        if code not in CODES:  # programming error, not a provider failure
            raise ValueError(f"unknown provider error code {code!r}")
        if http_status is not None and type(http_status) is not int:
            raise ValueError("http_status must be an int or None")
        for value in (input_tokens, output_tokens):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("token counts must be integers >= 0 or None")
        self.code = code
        self.status, self.breaker = CODES[code]
        self.http_status = http_status
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        suffix = f" (HTTP {http_status})" if http_status is not None else ""
        super().__init__(f"provider error: {code}{suffix}")


@dataclass(frozen=True)
class HTTPRequest:
    """A request built by an adapter. `headers` carries the key, so it and
    `body` (the prompt) are left out of repr()."""

    url: str
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)
    method: str = "POST"

    def __post_init__(self) -> None:
        object.__setattr__(self, "headers", MappingProxyType(dict(self.headers)))


@dataclass(frozen=True)
class Reply:
    """What an adapter extracts from a successful reply: the model's text
    (not yet parsed or validated: that is ai.schema's job), token counts
    when the provider reported them, and the finish reason when it is one
    the adapter knows (never arbitrary provider text)."""

    text: str = field(repr=False)
    input_tokens: int | None = None
    output_tokens: int | None = None
    finish_reason: str | None = None
