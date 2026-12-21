"""A fake name resolver for the AI tests (R2.3): every attempt and every
manual Test classifies the provider's endpoint (ai.boundary.classify_url),
so a Router built for a test gets `resolver=FakeDns(...)` and no test ever
asks the system resolver (no network).

FakeDns(table) answers like socket.getaddrinfo: `table` maps a host name
(lower case, as the URL names it) to a list of addresses, or to an
exception to raise (socket.gaierror for NXDOMAIN, ...). A name not in the
table: the defaults below, else NXDOMAIN. The table can be changed between
calls (a name that "re-resolves"); `calls` records every name asked.

Defaults: Gemini's API host and every `*.example` name answer 8.8.8.8, a
global address (hosted). Generic addresses only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import socket
import threading

GLOBAL = "8.8.8.8"
GEMINI_HOST = "generativelanguage.googleapis.com"


def addrinfo(*addresses: str, port: int = 443) -> list[tuple]:
    """getaddrinfo's answer for `addresses`."""
    return [
        (socket.AF_INET6 if ":" in a else socket.AF_INET, socket.SOCK_STREAM,
         socket.IPPROTO_TCP, "", (a, port, 0, 0) if ":" in a else (a, port))
        for a in addresses
    ]


def nxdomain() -> socket.gaierror:
    return socket.gaierror(socket.EAI_NONAME, "Name or service not known")


class FakeDns:
    def __init__(self, table: dict | None = None) -> None:
        self.table: dict = dict(table or {})
        self.calls: list[str] = []
        self._lock = threading.Lock()

    def answer(self, host: str):
        if host.endswith("."):  # a fully qualified name is the same name
            host = host[:-1]
        if host in self.table:
            return self.table[host]
        if host == GEMINI_HOST or host.endswith(".example"):
            return [GLOBAL]
        return nxdomain()

    def __call__(self, host, port, *args, **kwargs):
        with self._lock:
            self.calls.append(host)
            answer = self.answer(host)
        if callable(answer) and not isinstance(answer, BaseException):
            answer = answer()
        if isinstance(answer, BaseException):
            raise answer
        return addrinfo(*answer, port=port)


DEFAULT = FakeDns()
