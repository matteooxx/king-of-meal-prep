"""R2.1: ai/boundary.py, the address classes of the local/hosted boundary
(final plan §3.3; Release 2 step 1).

Asserts: the class of every address of a table (the addresses of
tests/test_safe_fetch.py plus public, refused and IPv6-encoded IPv4
addresses) as a literal and when a mocked name resolves to it; a name
resolving to private and hosted addresses together is refused; a name
resolving only to allow-listed addresses (both families) is private;
IPv4-mapped addresses are unwrapped; the URL rules (scheme, https for
hosted, user info, host, query, host syntax, agreement with httpx); every
failed lookup (NXDOMAIN, SERVFAIL, timeout, empty answer, unspecified-only
or partially blocked answer, saturated lookups) is Unresolvable and never
Refused, unless a refused address is in the answer too.

All resolution is mocked: no network. Generic example data only
(docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # every test module fences the test database first

import dataclasses
import ipaddress
import socket
import threading
import time
import unittest
from unittest import mock

import httpx

from ai import boundary as B


def addrinfo(*addresses: str):
    """getaddrinfo's answer for `addresses` (as in tests/test_safe_fetch.py)."""
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            (address, 443, 0, 0) if ":" in address else (address, 443),
        )
        for address in addresses
    ]


def resolving_to(*addresses: str):
    """A resolver that answers `addresses` for any name and records calls."""
    calls = []

    def resolver(*args):
        calls.append(args)
        return addrinfo(*addresses)

    resolver.calls = calls
    return resolver


def failing(exc: BaseException):
    def resolver(*args):
        raise exc
    return resolver


def must_not_resolve(*args):
    raise AssertionError("the resolver must not be called")


def literal_url(address: str, scheme: str = "https") -> str:
    host = f"[{address}]" if ":" in address else address
    return f"{scheme}://{host}/v1"


NAME = "llm-gw.internal"
REFUSED = "refused"

# address -> expected class (B.HOSTED, B.PRIVATE or REFUSED).
TABLE = {
    # tests/test_safe_fetch.py:30-38
    "127.0.0.1": B.PRIVATE,
    "10.0.0.1": B.PRIVATE,
    "100.64.0.1": B.PRIVATE,
    "169.254.1.1": REFUSED,
    "192.0.2.1": REFUSED,
    "::1": B.PRIVATE,
    "fc00::1": B.PRIVATE,
    # the rest of the allow-list, at its edges
    "127.255.255.254": B.PRIVATE,
    "10.255.255.255": B.PRIVATE,
    "172.16.0.1": B.PRIVATE,
    "172.18.0.5": B.PRIVATE,
    "172.31.255.254": B.PRIVATE,
    "192.168.0.1": B.PRIVATE,
    "192.168.255.254": B.PRIVATE,
    "100.127.255.254": B.PRIVATE,
    "fd00::5": B.PRIVATE,
    "fdff:ffff:ffff:ffff:ffff:ffff:ffff:ffff": B.PRIVATE,
    # just outside it: public
    "172.15.255.254": B.HOSTED,
    "172.32.0.1": B.HOSTED,
    "100.63.255.254": B.HOSTED,
    "100.128.0.1": B.HOSTED,
    # public
    "8.8.8.8": B.HOSTED,
    "1.1.1.1": B.HOSTED,
    "93.184.216.34": B.HOSTED,
    "2606:4700::1111": B.HOSTED,
    "2001:4860:4860::8888": B.HOSTED,
    # refused: link-local, documentation, benchmarking, multicast, reserved
    "fe80::1": REFUSED,
    "169.254.169.254": REFUSED,
    "2001:db8::1": REFUSED,
    "3fff::1": REFUSED,
    "198.18.0.1": REFUSED,
    "198.19.255.254": REFUSED,
    "198.51.100.1": REFUSED,
    "203.0.113.1": REFUSED,
    "192.0.0.1": REFUSED,
    "224.0.0.1": REFUSED,         # is_global is True: refused anyway
    "239.255.255.250": REFUSED,
    "ff02::1": REFUSED,           # is_global is True: refused anyway
    "ff0e::1": REFUSED,
    "240.0.0.1": REFUSED,
    "255.255.255.255": REFUSED,
    "fec0::1": REFUSED,           # site-local; is_global is True
    "100::1": REFUSED,
    "5f00::1": REFUSED,
    # IPv6 forms that carry an IPv4 address
    "::ffff:10.0.0.1": B.PRIVATE,
    "::ffff:172.18.0.5": B.PRIVATE,
    "::ffff:127.0.0.1": B.PRIVATE,
    "::ffff:8.8.8.8": B.HOSTED,
    "::ffff:169.254.1.1": REFUSED,
    "::ffff:192.0.2.1": REFUSED,
    "64:ff9b::808:808": B.HOSTED,   # NAT64 of 8.8.8.8
    "64:ff9b::a00:1": REFUSED,      # NAT64 of 10.0.0.1: never private
    "64:ff9b::a9fe:101": REFUSED,   # NAT64 of 169.254.1.1
    "64:ff9b:1::808:808": REFUSED,  # local-use NAT64
    "::10.0.0.1": REFUSED,          # IPv4-compatible; is_global is True
    "::8.8.8.8": REFUSED,
    "2002:a00:1::1": REFUSED,       # 6to4 of 10.0.0.1
    "2002:808:808::1": REFUSED,     # 6to4 of 8.8.8.8
    "2001:0:4136:e378:8000:63bf:3fff:fdd2": REFUSED,  # Teredo
}

# The five the plan names (Release 2 step 1 Check).
PLAN_REFUSED = ("169.254.1.1", "192.0.2.1", "fe80::1", "2001:db8::1", "198.18.0.1")


class AddressTableTests(unittest.TestCase):

    def assertClass(self, expected, url, resolver):
        if expected == REFUSED:
            with self.assertRaises(B.Refused) as caught:
                B.classify_url(url, resolver=resolver)
            self.assertEqual(caught.exception.code, "address_not_allowed")
        else:
            got = B.classify_url(url, resolver=resolver)
            self.assertEqual(got.address_class, expected)

    def test_literals(self):
        for address, expected in TABLE.items():
            with self.subTest(address=address):
                self.assertClass(expected, literal_url(address), must_not_resolve)

    def test_names(self):
        for address, expected in TABLE.items():
            with self.subTest(address=address):
                self.assertClass(expected, f"https://{NAME}/v1", resolving_to(address))

    def test_the_plans_refused_addresses(self):
        for address in PLAN_REFUSED:
            self.assertEqual(TABLE[address], REFUSED)
            with self.subTest(address=address, form="literal"):
                with self.assertRaises(B.Refused) as caught:
                    B.classify_url(literal_url(address), resolver=must_not_resolve)
                self.assertEqual(caught.exception.code, "address_not_allowed")
            with self.subTest(address=address, form="name"):
                with self.assertRaises(B.Refused) as caught:
                    B.classify_url(f"http://{NAME}:8080/v1",
                                   resolver=resolving_to(address))
                self.assertEqual(caught.exception.code, "address_not_allowed")
                self.assertEqual(B.canonical_address(caught.exception.address),
                                 B.canonical_address(address))

    def test_explicit_refusals_do_not_rest_on_pythons_table(self):
        """6to4, Teredo, local-use NAT64, IPv4-compatible and site-local stay
        refused on a Python whose special-address table called them global
        (the table changed in 3.12 and 3.13)."""
        with mock.patch.object(ipaddress.IPv6Address, "is_global",
                               new_callable=mock.PropertyMock, return_value=True), \
                mock.patch.object(ipaddress.IPv6Address, "is_private",
                                  new_callable=mock.PropertyMock, return_value=False), \
                mock.patch.object(ipaddress.IPv6Address, "is_reserved",
                                  new_callable=mock.PropertyMock, return_value=False):
            for address in ("2002:a00:1::1", "2002:808:808::1", "64:ff9b:1::808:808",
                            "2001:0:4136:e378:8000:63bf:3fff:fdd2", "::10.0.0.1",
                            "fec0::1"):
                with self.subTest(address=address):
                    with self.assertRaises(B.Refused) as caught:
                        B.classify_url(literal_url(address), resolver=must_not_resolve)
                    self.assertEqual(caught.exception.code, "address_not_allowed")
            # The patch itself does not refuse everything.
            self.assertEqual(B.classify_url(literal_url("2606:4700::1111"),
                                            resolver=must_not_resolve).address_class,
                             B.HOSTED)

    def test_unspecified_literals_are_refused_not_unresolvable(self):
        for address in ("0.0.0.0", "::", "::ffff:0.0.0.0"):
            with self.subTest(address=address):
                with self.assertRaises(B.Refused) as caught:
                    B.classify_url(literal_url(address), resolver=must_not_resolve)
                self.assertEqual(caught.exception.code, "address_not_allowed")

    def test_zoned_addresses_are_refused(self):
        resolver = lambda *a: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "",
                                ("fe80::1%eth0", 443, 0, 2))]
        with self.assertRaises(B.Refused):
            B.classify_url(f"https://{NAME}/", resolver=resolver)
        # A ULA with a scope id in the 4-tuple is no longer an allow-listed
        # address: refused, not private.
        resolver = lambda *a: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "",
                                ("fd00::5", 443, 0, 3))]
        with self.assertRaises(B.Refused) as caught:
            B.classify_url(f"https://{NAME}/", resolver=resolver)
        self.assertEqual(caught.exception.code, "address_not_allowed")


class NameTests(unittest.TestCase):

    def test_a_name_on_a_docker_network_is_private(self):
        resolver = resolving_to("172.18.0.5", "fd00::5")
        got = B.classify_url(f"http://{NAME}:8080/v1", resolver=resolver)
        self.assertEqual(got, B.Classification(
            address_class=B.PRIVATE, scheme="http", host=NAME, port=8080,
            addresses=("172.18.0.5", "fd00::5"), host_is_literal=False))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            got.address_class = B.HOSTED
        # Every address of both families, for this name and port.
        self.assertEqual(resolver.calls, [(NAME, 8080, socket.AF_UNSPEC,
                                           socket.SOCK_STREAM, socket.IPPROTO_TCP)])

    def test_mapped_addresses_are_unwrapped(self):
        got = B.classify_url(f"http://{NAME}/", resolver=resolving_to("::ffff:10.0.0.1"))
        self.assertEqual((got.address_class, got.addresses), (B.PRIVATE, ("10.0.0.1",)))
        got = B.classify_url(f"https://{NAME}/", resolver=resolving_to("::ffff:8.8.8.8"))
        self.assertEqual((got.address_class, got.addresses), (B.HOSTED, ("8.8.8.8",)))
        got = B.classify_url("https://[::ffff:8.8.8.8]/", resolver=must_not_resolve)
        self.assertEqual((got.address_class, got.addresses, got.host_is_literal),
                         (B.HOSTED, ("8.8.8.8",), True))

    def test_private_and_hosted_together_are_refused(self):
        for addresses in (("10.0.0.1", "8.8.8.8"), ("8.8.8.8", "10.0.0.1"),
                          ("fd00::5", "2606:4700::1111"), ("172.18.0.5", "2606:4700::1111"),
                          ("::ffff:10.0.0.1", "::ffff:8.8.8.8")):
            with self.subTest(addresses=addresses):
                with self.assertRaises(B.Refused) as caught:
                    B.classify_url(f"https://{NAME}/", resolver=resolving_to(*addresses))
                self.assertEqual(caught.exception.code, "mixed_classes")

    def test_one_refused_address_refuses_the_name(self):
        for addresses in (("8.8.8.8", "169.254.1.1"), ("10.0.0.1", "fe80::1"),
                          ("fd00::5", "2001:db8::1", "172.18.0.5")):
            with self.subTest(addresses=addresses):
                with self.assertRaises(B.Refused) as caught:
                    B.classify_url(f"https://{NAME}/", resolver=resolving_to(*addresses))
                self.assertEqual(caught.exception.code, "address_not_allowed")

    def test_hosted_name_and_duplicates(self):
        got = B.classify_url("https://example.com/v1beta",
                             resolver=resolving_to("8.8.8.8", "2606:4700::1111",
                                                   "8.8.8.8", "::ffff:8.8.8.8"))
        self.assertEqual(got, B.Classification(
            address_class=B.HOSTED, scheme="https", host="example.com", port=443,
            addresses=("8.8.8.8", "2606:4700::1111"), host_is_literal=False))

    def test_default_resolver_is_getaddrinfo(self):
        with mock.patch("ai.boundary.socket.getaddrinfo",
                        return_value=addrinfo("100.64.0.1")) as gai:
            got = B.classify_url(f"http://{NAME}/")
        self.assertEqual(got.address_class, B.PRIVATE)
        gai.assert_called_once_with(NAME, 80, socket.AF_UNSPEC, socket.SOCK_STREAM,
                                    socket.IPPROTO_TCP)

    def test_canonical_address(self):
        self.assertEqual(B.canonical_address("::ffff:10.0.0.1"), "10.0.0.1")
        self.assertEqual(B.canonical_address("FD00:0:0::5"), "fd00::5")
        self.assertEqual(B.canonical_address("64:ff9b::808:808"), "64:ff9b::808:808")
        with self.assertRaises(ValueError):
            B.canonical_address(NAME)


class UrlRuleTests(unittest.TestCase):

    def assertRefused(self, code, url, resolver=must_not_resolve):
        with self.assertRaises(B.Refused) as caught:
            B.classify_url(url, resolver=resolver)
        self.assertEqual(caught.exception.code, code, url)
        return caught.exception

    def test_hosted_needs_https(self):
        self.assertRefused("https_required", "http://8.8.8.8/v1")
        self.assertRefused("https_required", "http://[2606:4700::1111]/v1")
        self.assertRefused("https_required", "http://example.com/v1",
                           resolving_to("8.8.8.8"))
        self.assertEqual(B.classify_url("https://example.com/v1",
                                        resolver=resolving_to("8.8.8.8")).address_class,
                         B.HOSTED)

    def test_private_may_use_http(self):
        for url, resolver in (("http://10.0.0.1:11434", must_not_resolve),
                              ("http://[fd00::5]:8080/v1", must_not_resolve),
                              (f"http://{NAME}:8080/v1", resolving_to("172.18.0.5", "fd00::5")),
                              ("http://localhost:8080", resolving_to("127.0.0.1", "::1"))):
            with self.subTest(url=url):
                got = B.classify_url(url, resolver=resolver)
                self.assertEqual((got.address_class, got.scheme), (B.PRIVATE, "http"))

    def test_user_info_is_refused(self):
        for url in ("https://user:pass@example.com/", "https://user@example.com/",
                    "http://user@10.0.0.1/", "http://@10.0.0.1/", "http://:x@10.0.0.1/",
                    "http://10.0.0.1\\@8.8.8.8/"):
            with self.subTest(url=url):
                self.assertRefused("userinfo", url)

    def test_scheme_and_host(self):
        for url in ("ftp://10.0.0.1/", "file:///etc/hosts", "javascript:alert(1)",
                    f"{NAME}:8080", "//10.0.0.1/", "ws://10.0.0.1/"):
            with self.subTest(url=url):
                self.assertRefused("scheme", url)
        for url in ("http:///v1", "http://:8080/v1", "https://"):
            with self.subTest(url=url):
                self.assertRefused("no_host", url)
        for url in ("https://example.com/v1?key=x", "https://example.com/v1#x",
                    "http://10.0.0.1/?", "http://10.0.0.1/#"):
            with self.subTest(url=url):
                self.assertRefused("query_or_fragment", url)

    def test_bad_urls(self):
        for url in ("", " http://10.0.0.1/", "http://10.0.0.1/ ", "http://10.0.0.1\n.example.com/",
                    "http://10.0.0.1\t/", "http://a b/", "http://10.0.0.1:99999/",
                    "http://10.0.0.1:0/", "http://10.0.0.1:x/", "http://10.0.0.1:+80/",
                    "http://10.1/", "http://10.0.1/", "http://0x0a.0.0.1/",
                    "http://010.0.0.1/", "http://167772161/", "http://10.0.0.1./",
                    "http://[10.0.0.1]/", "http://[fe80::1%25eth0]/", "http://[llm]/",
                    "http://exämple.com/", "http://xn--/", "http://-a.example/",
                    "http://a..example/", "http://8.8.8.8\\.example.com/",
                    "http://" + "a" * 64 + ".example/",
                    "http://" + ".".join(["a" * 60] * 5) + "/"):
            with self.subTest(url=url):
                self.assertRefused("bad_url", url)
        self.assertRefused("bad_url", None)

    def test_names_accepted(self):
        for host in ("llm-gw.internal", "llm_gw", "LLM-GW.Internal", "llm-gw.internal.",
                     "a1.b2.example", "1a.example"):
            with self.subTest(host=host):
                got = B.classify_url(f"http://{host}:8080/v1",
                                     resolver=resolving_to("10.0.0.1"))
                self.assertEqual(got.host, host.lower())

    def test_host_and_port_agree_with_httpx(self):
        """The transport parses URLs with httpx: for every URL the boundary
        accepts, both read the same host and port."""
        for url in (f"http://{NAME}:8080/v1", f"HTTP://{NAME.upper()}/v1",
                    "https://[fd00::5]:8443/v1", "https://[FD00::5]/", "http://10.0.0.1/",
                    "https://example.com", "https://example.com:443/v1/",
                    "http://10.0.0.1:/v1", "http://llm_gw:8080"):
            with self.subTest(url=url):
                got = B.classify_url(url, resolver=resolving_to("10.0.0.1"))
                ref = httpx.URL(url)
                if got.host_is_literal:  # httpx keeps an IPv6 literal's case
                    self.assertEqual(ipaddress.ip_address(got.host),
                                     ipaddress.ip_address(ref.host))
                else:
                    self.assertEqual(got.host, ref.host)
                self.assertEqual(got.port, ref.port or (443 if ref.scheme == "https" else 80))
                self.assertEqual(got.scheme, ref.scheme)

    def test_codes_and_sentences_are_separate(self):
        exc = self.assertRefused("userinfo", "https://user@example.com/")
        self.assertEqual(str(exc), "userinfo")
        self.assertEqual(exc.sentence, B.REFUSED_SENTENCES["userinfo"])
        for code, sentence in B.REFUSED_SENTENCES.items():
            self.assertTrue(sentence.endswith(".") and sentence != code, code)
        with self.assertRaises(ValueError):
            B.Refused("not_a_code")
        with self.assertRaises(ValueError):
            B.Unresolvable("not_a_code")
        self.assertFalse(issubclass(B.Unresolvable, B.Refused))
        self.assertFalse(issubclass(B.Refused, B.Unresolvable))


class UnresolvableTests(unittest.TestCase):

    URL = f"http://{NAME}:8080/v1"

    def assertUnresolvable(self, code, resolver, **kw):
        try:
            B.classify_url(self.URL, resolver=resolver, **kw)
        except B.Unresolvable as exc:
            self.assertEqual(exc.code, code)
            self.assertEqual(str(exc), code)
            self.assertEqual(exc.sentence, "The address could not be resolved; "
                                           "save again when the server is reachable.")
            return
        except B.Refused as exc:  # the error this class guards against
            self.fail(f"a failed lookup was refused ({exc.code})")
        self.fail("no Unresolvable")

    def test_nxdomain_and_servfail(self):
        self.assertUnresolvable("not_found", failing(socket.gaierror(
            socket.EAI_NONAME, "Name or service not known")))
        self.assertUnresolvable("not_found", failing(socket.gaierror(
            socket.EAI_NODATA, "No address associated with hostname")))
        self.assertUnresolvable("lookup_failed", failing(socket.gaierror(
            socket.EAI_AGAIN, "Temporary failure in name resolution")))
        self.assertUnresolvable("lookup_failed", failing(socket.gaierror(
            socket.EAI_FAIL, "Non-recoverable failure in name resolution")))
        self.assertUnresolvable("lookup_failed", failing(OSError("resolver gone")))
        self.assertUnresolvable("lookup_failed", failing(UnicodeError("label too long")))

    def test_lookup_timeout(self):
        release = threading.Event()

        def hanging(*args):
            release.wait(10)
            return addrinfo("10.0.0.1")

        start = time.monotonic()
        try:
            self.assertUnresolvable("timeout", hanging, lookup_timeout=0.05)
        finally:
            release.set()
        self.assertLess(time.monotonic() - start, 2.0)

    def test_empty_and_unspecified_answers(self):
        self.assertUnresolvable("empty", resolving_to())
        self.assertUnresolvable("empty", lambda *a: [
            (socket.AF_UNIX, socket.SOCK_STREAM, 0, "", "/run/x")])
        for addresses in (("0.0.0.0",), ("::",), ("0.0.0.0", "::"),
                          ("::ffff:0.0.0.0",), ("0.0.0.0", "0.0.0.0")):
            with self.subTest(addresses=addresses):
                self.assertUnresolvable("unspecified_only", resolving_to(*addresses))

    def test_unspecified_next_to_real_addresses_is_a_failed_lookup(self):
        """Owner decision (2026-12-10): a partially blocked answer is a
        failed lookup, never a refusal (so never drift)."""
        for addresses in (("0.0.0.0", "10.0.0.1"), ("0.0.0.0", "8.8.8.8"),
                          ("::", "8.8.8.8"), ("fd00::5", "0.0.0.0"),
                          ("::ffff:0.0.0.0", "2606:4700::1111"),
                          ("10.0.0.1", "8.8.8.8", "::")):
            with self.subTest(addresses=addresses):
                self.assertUnresolvable("partially_blocked", resolving_to(*addresses))

    def test_a_refused_address_wins_over_a_blocked_one(self):
        for addresses in (("0.0.0.0", "169.254.1.1"), ("169.254.1.1", "0.0.0.0"),
                          ("::", "fe80::1", "10.0.0.1")):
            with self.subTest(addresses=addresses):
                with self.assertRaises(B.Refused) as caught:
                    B.classify_url(self.URL, resolver=resolving_to(*addresses))
                self.assertEqual(caught.exception.code, "address_not_allowed")

    def test_bad_answers(self):
        for answer in (None, [("x",)], [(socket.AF_INET, 1, 6, "", (None, 80))],
                       [(socket.AF_INET, 1, 6, "", ("not-an-ip", 80))]):
            with self.subTest(answer=answer):
                self.assertUnresolvable("bad_answer", lambda *a, _r=answer: _r)

    def test_a_resolver_bug_is_not_a_lookup_failure(self):
        with self.assertRaises(ZeroDivisionError):
            B.classify_url(self.URL, resolver=failing(ZeroDivisionError()))

    def test_saturated_lookups_are_busy_and_slots_come_back(self):
        release = threading.Event()
        started = threading.Event()

        def hanging(*args):
            started.set()
            release.wait(10)
            return addrinfo("10.0.0.1")

        with mock.patch.object(B, "_LOOKUP_SLOTS", threading.BoundedSemaphore(1)):
            try:
                self.assertUnresolvable("timeout", hanging, lookup_timeout=0.05)
                self.assertTrue(started.wait(2))
                # The abandoned lookup still holds the only slot.
                self.assertUnresolvable("busy", must_not_resolve)
            finally:
                release.set()
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    got = B.classify_url(self.URL, resolver=resolving_to("10.0.0.1"))
                    break
                except B.Unresolvable as exc:
                    self.assertEqual(exc.code, "busy")
                    time.sleep(0.01)
            else:
                self.fail("the slot never came back")
            self.assertEqual(got.address_class, B.PRIVATE)

    def test_a_lookup_thread_that_cannot_start_returns_its_slot(self):
        slots = threading.BoundedSemaphore(1)
        with mock.patch.object(B, "_LOOKUP_SLOTS", slots):
            with mock.patch.object(threading.Thread, "start",
                                   side_effect=RuntimeError("can't start new thread")):
                self.assertUnresolvable("lookup_failed", must_not_resolve)
            # The only slot is free again (a lost slot would read `busy`).
            self.assertTrue(slots.acquire(blocking=False))
            slots.release()
            got = B.classify_url(self.URL, resolver=resolving_to("10.0.0.1"))
        self.assertEqual(got.address_class, B.PRIVATE)

    def test_an_abandoned_lookup_returns_the_slot_it_took(self):
        """The slot goes back to the semaphore it came from, even if the
        module's semaphore was replaced meanwhile (as these tests do)."""
        release = threading.Event()
        started = threading.Event()

        def hanging(*args):
            started.set()
            release.wait(10)
            return addrinfo("10.0.0.1")

        first = threading.BoundedSemaphore(1)
        second = threading.BoundedSemaphore(1)
        try:
            with mock.patch.object(B, "_LOOKUP_SLOTS", first):
                self.assertUnresolvable("timeout", hanging, lookup_timeout=0.05)
                self.assertTrue(started.wait(2))
            with mock.patch.object(B, "_LOOKUP_SLOTS", second):
                release.set()  # the abandoned lookup ends now
                self.assertTrue(first.acquire(timeout=2), "the slot never came back")
                first.release()
                # `second` was never touched: exactly one free slot.
                self.assertTrue(second.acquire(blocking=False))
                self.assertFalse(second.acquire(blocking=False))
                second.release()
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
