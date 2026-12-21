"""The local/hosted boundary: the address class of a provider's base URL
(final plan §3.3; Release 2 step 1).

    classify_url(base_url, *, resolver=None, lookup_timeout=LOOKUP_TIMEOUT_S)
        -> Classification   address_class 'hosted' | 'private', the URL's
                            scheme/host/port and every resolved address
        raises Refused      the URL or its addresses are outside the rules
                            (`code` in REFUSED_CODES); saving is refused
        raises Unresolvable the name could not be resolved (`code` in
                            UNRESOLVABLE_CODES); a failed lookup, never a
                            refusal and never drift

The one entry point for "classify this base URL": at save time (R2.4) and
at every attempt (R2.3 pins `addresses` and re-verifies; R2.5 routes).
What the callers make of each outcome (§3.3):
- save: Classification -> store `address_class`; Refused -> refuse the
  save with `exc.sentence`; Unresolvable -> refuse the save with
  UNRESOLVABLE_SENTENCE and store nothing;
- attempt: a Classification whose class differs from the stored one, or
  Refused, is drift (`boundary_violation_at`); Unresolvable is a connect
  failure for the breaker, never drift, and no request is made.

Classes. The allow-list is explicit (ALLOW_LIST), not `ip.is_global`:
127.0.0.0/8, ::1/128, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16,
fc00::/7 and 100.64.0.0/10.
- private: every address in the allow-list;
- hosted: every address hosted (below);
- refused: any address that is neither (link-local, documentation,
  benchmarking, multicast, reserved, unspecified as a literal, ...), or a
  mix of private and hosted addresses.
An address is hosted when `is_global` is true AND it is none of multicast,
reserved, link-local, loopback, private, site-local, nor in
NEVER_HOSTED. The extra conditions are needed: Python's `is_global` is
true for IPv4 multicast (224.0.0.0/4), IPv6 multicast (ff00::/8), the
deprecated site-local fec0::/10, IPv4-compatible ::a.b.c.d and the whole
NAT64 prefix 64:ff9b::/96 (also when it carries a private IPv4).

IPv6 forms that carry an IPv4 address (the dangerous mistakes are a
global address classed private, or an address that really reaches a
private or link-local host classed hosted):
- IPv4-mapped ::ffff:a.b.c.d is unwrapped before every check and reported
  as the IPv4 address (it is that address on a dual-stack socket).
- NAT64 well-known prefix 64:ff9b::/96 (RFC 6052): hosted when the
  embedded IPv4 is hosted, else refused. Never private: the traffic goes
  through a translator, and RFC 6052 forbids the prefix with non-global
  IPv4. Unwrapping it keeps hosted providers working behind DNS64.
- Local-use NAT64 64:ff9b:1::/48, 6to4 2002::/16, Teredo 2001::/32 and
  IPv4-compatible ::/96 (deprecated) are refused whatever they carry:
  where they lead depends on relays and translators outside the
  boundary's view.
- A zone (scope id, `fe80::1%eth0`) is refused: only link-scoped
  addresses carry one.

Name resolution. Every address of the name, both families (AF_UNSPEC,
SOCK_STREAM), through `resolver` (default socket.getaddrinfo, looked up
at call time). getaddrinfo cannot be interrupted, so the lookup runs in a
daemon thread and the caller waits at most `lookup_timeout` seconds
(LOOKUP_TIMEOUT_S by default); a lookup still running then is abandoned
(Unresolvable 'timeout') and its thread ends when the resolver returns.
At most MAX_PENDING_LOOKUPS lookups run at once, abandoned ones
included, so a hung resolver cannot pile up threads: past that a lookup
is Unresolvable 'busy' at once.
- NXDOMAIN / no data: 'not_found'; SERVFAIL and any other resolver error:
  'lookup_failed'; no IPv4/IPv6 address in the answer: 'empty'; an entry
  that is not an address: 'bad_answer'.
- Only unspecified addresses (0.0.0.0, ::, ::ffff:0.0.0.0) is a DNS
  blocker's answer: 'unspecified_only', a failed lookup (§3.3).
- Unspecified addresses next to real ones (e.g. a blocker that answers
  0.0.0.0 for A and passes AAAA): 'partially_blocked', also a failed
  lookup (owner decision, 2026-12-10): at save time the save is refused
  with UNRESOLVABLE_SENTENCE, at attempt time it is a breaker failure,
  never drift. No address of such an answer is used (connecting to
  0.0.0.0 reaches the local host on Linux).
- A refused address anywhere in the answer still wins over both: 0.0.0.0
  next to 169.254.1.1 is Refused 'address_not_allowed'; 0.0.0.0 next to
  10.0.0.1 or 8.8.8.8 is Unresolvable 'partially_blocked'.
A literal IP is classified as it is, with no lookup; an unspecified
literal is Refused 'address_not_allowed' (nothing failed to resolve).

URL rules owned here: scheme http or https; https required for hosted
(plain http only in the private class); no user info; a host; no query
or fragment (transport refuses them too, so such a URL could never be
used); no whitespace or control characters; ASCII host names of letters,
digits, '-' and '_' (Docker names) only; an IPv6 literal in brackets
without a zone; no host that looks numeric without being a dotted-quad
IPv4 address ('10.1', '0x0a.0.0.1', '010.0.0.1': resolvers read those as
IPv4, other parsers do not). The strict host syntax keeps this parser
(urllib.parse) and httpx agreeing on the host.

Codes and sentences are separate: `exc.code` is for logs and callers,
`exc.sentence` (fixed, English) for the owner; str(exc) is the code. Only
the unresolvable sentence is fixed by §3.3; the refused sentences are
this module's.

Local verification (§3.3, enforcement point 2; Release 3).

    verify_local(verdict, *, base_url, address_class, local_confirmed_at,
                 local_confirmed_url, boundary_violation_at) -> LocalEndpoint
        raises NotLocal     (`code` in NOT_LOCAL_CODES); nothing personal
                            may be read or sent for this attempt

The router calls it for a personal task on THIS attempt's verdict (the
Classification classify_url just made for the provider's base URL; no
second lookup) with the provider's stored fields. It re-checks, without
I/O: the verdict and the stored class are private; the owner's
confirmation exists and was given for `base_url`; no boundary violation;
the verdict is for `base_url`'s scheme, host and port; it has addresses
and every one is in the allow-list. Then it returns a LocalEndpoint: the
verdict's values in a type only this module makes (its constructor needs
a token private to this module; dataclasses.replace and copy.replace go
through the constructor and fail; copy.copy, copy.deepcopy and pickle
raise TypeError). ai/transport.py accepts a personal
prompt only for an endpoint whose type is exactly LocalEndpoint. A
LocalEndpoint is a Classification, so the transport pins to its
addresses and checks the peer as for any endpoint. The router keeps it
only for the attempt that made it.

Standard library only; no household imports (tests/test_z_ai_boundary.py
rule a). Name resolution only: this module never opens a connection
(tests/test_z_ai_gemini.py, AdapterPurityTests).
"""
from __future__ import annotations

import ipaddress
import re
import socket
import threading
from dataclasses import dataclass, fields
from typing import Any, Callable, Union
from urllib.parse import urlsplit

__all__ = [
    "ALLOW_LIST", "Classification", "HOSTED", "LOOKUP_TIMEOUT_S", "LocalEndpoint",
    "MAX_PENDING_LOOKUPS", "NEVER_HOSTED", "NOT_LOCAL_CODES", "NotLocal",
    "PRIVATE", "REFUSED_CODES", "REFUSED_SENTENCES", "Refused",
    "UNRESOLVABLE_CODES", "UNRESOLVABLE_SENTENCE", "Unresolvable",
    "canonical_address", "classify_url", "verify_local",
]

IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]
Resolver = Callable[..., Any]

HOSTED = "hosted"
PRIVATE = "private"
_REFUSED = "refused"          # internal per-address verdicts
_UNSPECIFIED = "unspecified"

ALLOW_LIST = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16",
    "100.64.0.0/10", "::1/128", "fc00::/7"))

NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")
NEVER_HOSTED = tuple(ipaddress.ip_network(n) for n in (
    "64:ff9b:1::/48",   # local-use NAT64 (RFC 8215)
    "2002::/16",        # 6to4 (RFC 3056; deprecated by RFC 7526)
    "2001::/32",        # Teredo (RFC 4380)
    "::/96",            # IPv4-compatible (deprecated); ::1 and :: come first
    "fec0::/10",        # site-local (deprecated); is_global says True
))

# Seconds a caller waits for a name lookup (see the module docstring).
LOOKUP_TIMEOUT_S = 5.0
MAX_PENDING_LOOKUPS = 8
_LOOKUP_SLOTS = threading.BoundedSemaphore(MAX_PENDING_LOOKUPS)
_NOT_FOUND = frozenset({socket.EAI_NONAME, socket.EAI_NODATA})

UNRESOLVABLE_SENTENCE = ("The address could not be resolved; save again when "
                         "the server is reachable.")
UNRESOLVABLE_CODES = frozenset({"not_found", "lookup_failed", "timeout", "busy",
                                "empty", "unspecified_only", "partially_blocked",
                                "bad_answer"})

REFUSED_SENTENCES = {
    "bad_url": "The address is not a valid URL.",
    "scheme": "The address must start with http:// or https://.",
    "userinfo": "The address may not contain a user name or password.",
    "no_host": "The address has no server name.",
    "query_or_fragment": "The address may not contain a query (?) or a fragment (#).",
    "https_required": "A hosted provider must use https://.",
    "address_not_allowed": ("The address is neither public nor in a private range "
                            "King accepts (link-local, documentation, multicast and "
                            "reserved addresses are refused)."),
    "mixed_classes": ("The name resolves to both public and private addresses; "
                      "use a name whose addresses are all one or the other."),
}
REFUSED_CODES = frozenset(REFUSED_SENTENCES)


class Refused(Exception):
    """The base URL or its addresses are outside the boundary's rules."""

    def __init__(self, code: str, address: str | None = None) -> None:
        if code not in REFUSED_CODES:
            raise ValueError(f"unknown refusal code {code!r}")
        super().__init__(code)
        self.code = code
        self.sentence = REFUSED_SENTENCES[code]
        self.address = address  # the offending address, if one (diagnostics)


class Unresolvable(Exception):
    """The host name could not be resolved: a failed lookup (§3.3), not a
    refusal and not drift."""

    sentence = UNRESOLVABLE_SENTENCE

    def __init__(self, code: str) -> None:
        if code not in UNRESOLVABLE_CODES:
            raise ValueError(f"unknown lookup failure code {code!r}")
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Classification:
    """The verdict on a base URL. `host` is as the URL names it (lower
    case, no brackets: the Host header and SNI); `addresses` are the
    canonical addresses (canonical_address) in resolver order, without
    duplicates: the ones a pinned connection may use."""

    address_class: str           # HOSTED | PRIVATE
    scheme: str                  # 'http' | 'https'
    host: str
    port: int
    addresses: tuple[str, ...]
    host_is_literal: bool


NOT_LOCAL_CODES = frozenset({"not_private", "not_confirmed", "url_mismatch",
                             "boundary_violation", "address_not_allowed"})


class NotLocal(Exception):
    """The attempt's verdict does not make the provider local (verify_local);
    `code` in NOT_LOCAL_CODES, for logs. Nothing personal may be read or
    sent for the attempt."""

    def __init__(self, code: str) -> None:
        if code not in NOT_LOCAL_CODES:
            raise ValueError(f"unknown not-local code {code!r}")
        super().__init__(code)
        self.code = code


_MINT = object()  # held by verify_local only (module docstring)


class LocalEndpoint(Classification):
    """An attempt's Classification that verify_local() found local: the
    only endpoint type ai/transport.py sends a personal prompt to. Only
    verify_local() makes one; any other construction raises TypeError."""

    def __init__(self, verdict: Classification, mint: object = None) -> None:
        if mint is not _MINT or type(verdict) is not Classification:
            raise TypeError("only boundary.verify_local() makes a LocalEndpoint")
        for f in fields(Classification):
            object.__setattr__(self, f.name, getattr(verdict, f.name))

    # Not copied or pickled (R3.3): a copy or an unpickled object would be a
    # LocalEndpoint verify_local() never made for the attempt at hand, so its
    # freshness would rest on discipline alone. copy.copy, copy.deepcopy and
    # pickle (any protocol) raise TypeError.
    def __copy__(self):
        raise TypeError("a LocalEndpoint cannot be copied")

    def __deepcopy__(self, memo):
        raise TypeError("a LocalEndpoint cannot be copied")

    def __reduce_ex__(self, protocol):
        raise TypeError("a LocalEndpoint cannot be pickled")

    def __reduce__(self):
        raise TypeError("a LocalEndpoint cannot be pickled")


def verify_local(verdict: Classification, *, base_url: str | None,
                 address_class: str | None, local_confirmed_at: str | None,
                 local_confirmed_url: str | None,
                 boundary_violation_at: str | None) -> LocalEndpoint:
    """The LocalEndpoint for this attempt's `verdict` on a provider with
    these stored fields, or NotLocal (module docstring, Local
    verification). TypeError if `verdict` is not a Classification."""
    if type(verdict) is not Classification:
        raise TypeError("verify_local() takes the attempt's Classification")
    if verdict.address_class != PRIVATE or address_class != PRIVATE:
        raise NotLocal("not_private")
    if boundary_violation_at is not None:
        raise NotLocal("boundary_violation")
    if local_confirmed_at is None or local_confirmed_url is None or base_url is None:
        raise NotLocal("not_confirmed")
    if local_confirmed_url != base_url:
        raise NotLocal("url_mismatch")
    try:
        scheme, host, port, _ = _parse(base_url)
    except Refused:
        raise NotLocal("url_mismatch") from None
    if (scheme, host, port) != (verdict.scheme, verdict.host, verdict.port):
        raise NotLocal("url_mismatch")
    if not verdict.addresses:
        raise NotLocal("address_not_allowed")
    for address in verdict.addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            raise NotLocal("address_not_allowed") from None
        if _address_class(ip) != PRIVATE:
            raise NotLocal("address_not_allowed")
    return LocalEndpoint(verdict, _MINT)


def canonical_address(address: str) -> str:
    """An address as this module reports it: IPv4-mapped IPv6 unwrapped to
    IPv4, IPv6 compressed and lower case. For comparing a connected peer
    with a pinned address. ValueError if `address` is not an IP address."""
    return str(_unwrap(ipaddress.ip_address(address)))


def classify_url(base_url: str, *, resolver: Resolver | None = None,
                 lookup_timeout: float = LOOKUP_TIMEOUT_S) -> Classification:
    """Classify a provider base URL (see the module docstring). `resolver`
    has getaddrinfo's signature; None means socket.getaddrinfo."""
    scheme, host, port, literal = _parse(base_url)
    if literal is not None:
        ips = [literal]
    else:
        ips = _lookup(host, port, resolver or socket.getaddrinfo, lookup_timeout)
    address_class = _verdict(ips, is_literal=literal is not None)
    if address_class == HOSTED and scheme != "https":
        raise Refused("https_required")
    addresses: list[str] = []
    for ip in ips:
        text = str(_unwrap(ip))
        if text not in addresses:
            addresses.append(text)
    return Classification(address_class=address_class, scheme=scheme, host=host,
                          port=port, addresses=tuple(addresses),
                          host_is_literal=literal is not None)


# ------------------------------------------------------------------ URL rules

_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?\Z")
_NUMERIC_LABEL = re.compile(r"(?:0x[0-9a-f]*|[0-9]+)\Z")


def _parse(base_url: str) -> tuple[str, str, int, IPAddress | None]:
    """(scheme, host, port, the literal IP or None) of an acceptable URL."""
    if not isinstance(base_url, str) or not base_url:
        raise Refused("bad_url")
    if any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in base_url):
        raise Refused("bad_url")
    try:
        parts = urlsplit(base_url)
        port = parts.port
    except ValueError:
        raise Refused("bad_url") from None
    if parts.scheme not in ("http", "https"):
        raise Refused("scheme")
    if "@" in parts.netloc:
        raise Refused("userinfo")
    if "?" in base_url or "#" in base_url:
        raise Refused("query_or_fragment")
    host = parts.hostname
    if not host:
        raise Refused("no_host")
    if port == 0:
        raise Refused("bad_url")
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.scheme, host, port, _host_literal(parts.netloc, host)


def _host_literal(netloc: str, host: str) -> IPAddress | None:
    """The IP literal the host is, or None for a valid host name."""
    if not host.isascii() or "%" in host:
        raise Refused("bad_url")
    if netloc.startswith("["):
        try:
            return ipaddress.IPv6Address(host)
        except ValueError:
            raise Refused("bad_url") from None
    try:
        return ipaddress.IPv4Address(host)
    except ValueError:
        pass
    name = host[:-1] if host.endswith(".") else host
    labels = name.split(".")
    if (len(name) > 253 or not all(_LABEL.match(label) for label in labels)
            or _NUMERIC_LABEL.match(labels[-1])):
        raise Refused("bad_url")
    return None


# ------------------------------------------------------------ name resolution

def _lookup(host: str, port: int, resolver: Resolver,
            timeout: float) -> list[IPAddress]:
    """Every IPv4/IPv6 address the resolver gives for `host`, in order.
    Raises Unresolvable for every kind of failed lookup. The slot goes
    back to the semaphore it was taken from (bound here, not read again)."""
    slots = _LOOKUP_SLOTS
    if not slots.acquire(blocking=False):
        raise Unresolvable("busy")
    outcome: dict[str, Any] = {}
    done = threading.Event()

    def run() -> None:
        try:
            outcome["infos"] = resolver(host, port, socket.AF_UNSPEC,
                                        socket.SOCK_STREAM, socket.IPPROTO_TCP)
        except Exception as exc:  # handed to the waiting caller
            outcome["error"] = exc
        finally:
            slots.release()
            done.set()

    try:
        threading.Thread(target=run, name="ai-boundary-lookup", daemon=True).start()
    except RuntimeError:  # no thread could be started
        slots.release()
        raise Unresolvable("lookup_failed") from None
    if not done.wait(timeout):
        raise Unresolvable("timeout")
    error = outcome.get("error")
    if error is not None:
        if isinstance(error, socket.gaierror) and error.errno in _NOT_FOUND:
            raise Unresolvable("not_found") from None
        if isinstance(error, (OSError, UnicodeError)):
            raise Unresolvable("lookup_failed") from None
        raise error  # a programming error, not an answer about the name
    if "infos" not in outcome:
        raise Unresolvable("lookup_failed")
    return _addresses(outcome["infos"])


def _addresses(infos: Any) -> list[IPAddress]:
    ips: list[IPAddress] = []
    try:
        entries = list(infos)
    except TypeError:
        raise Unresolvable("bad_answer") from None
    for entry in entries:
        try:
            family, sockaddr = entry[0], entry[4]
            if family not in (socket.AF_INET, socket.AF_INET6):
                continue
            text = sockaddr[0]
            if not isinstance(text, str):
                raise TypeError
            ip = ipaddress.ip_address(text)
            # getaddrinfo reports a zone both ways: "fe80::1%eth0" and a
            # non-zero scope id in the 4-tuple. Either makes it scoped.
            if (family == socket.AF_INET6 and len(sockaddr) >= 4 and sockaddr[3]
                    and ip.version == 6 and not ip.scope_id):
                ip = ipaddress.IPv6Address(f"{text}%{sockaddr[3]}")
        except (TypeError, IndexError, ValueError):
            raise Unresolvable("bad_answer") from None
        ips.append(ip)
    if not ips:
        raise Unresolvable("empty")
    return ips


# ------------------------------------------------------------------- classes

def _unwrap(ip: IPAddress) -> IPAddress:
    if ip.version == 6 and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _in(ip: IPAddress, networks) -> bool:
    return any(ip.version == n.version and ip in n for n in networks)


def _hosted(ip: IPAddress) -> bool:
    if not ip.is_global:
        return False
    if (ip.is_multicast or ip.is_reserved or ip.is_link_local or ip.is_loopback
            or ip.is_private or ip.is_unspecified):
        return False
    if ip.version == 6 and (ip.is_site_local or _in(ip, NEVER_HOSTED)
                            or ip.ipv4_mapped is not None):
        return False
    return True


def _address_class(ip: IPAddress) -> str:
    """HOSTED, PRIVATE, _REFUSED or _UNSPECIFIED for one address."""
    if ip.version == 6 and ip.scope_id:
        return _REFUSED
    ip = _unwrap(ip)
    if ip.is_unspecified:
        return _UNSPECIFIED
    if _in(ip, ALLOW_LIST):
        return PRIVATE
    if ip.version == 6 and ip in NAT64_WELL_KNOWN:
        embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        return HOSTED if _hosted(embedded) else _REFUSED
    return HOSTED if _hosted(ip) else _REFUSED


def _verdict(ips: list[IPAddress], *, is_literal: bool) -> str:
    """The class of the whole answer, or Refused / Unresolvable."""
    verdicts = [(_address_class(ip), ip) for ip in ips]
    for verdict, ip in verdicts:
        if verdict == _REFUSED:
            raise Refused("address_not_allowed", address=str(ip))
    unspecified = sum(1 for verdict, _ in verdicts if verdict == _UNSPECIFIED)
    if unspecified:
        if is_literal:
            raise Refused("address_not_allowed", address=str(ips[0]))
        if unspecified == len(verdicts):
            raise Unresolvable("unspecified_only")
        raise Unresolvable("partially_blocked")
    classes = {verdict for verdict, _ in verdicts}
    if len(classes) != 1:
        raise Refused("mixed_classes")
    return classes.pop()
