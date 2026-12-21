"""R3.1: confirming a private provider as local, and revoking it (final plan
§3.3, Release 3 step 1 and its Check).

- POST /api/ai/providers/<id>/confirm-local is refused for Gemini, for a
  hosted provider, for a provider whose base URL, classified again at
  confirm time, is not private (hosted, refused) or does not resolve, and
  for a provider with a boundary violation; nothing is written then.
- The confirmation is stored with the URL it was given for and holds only
  while the provider has that URL: an edit of the URL clears it.
- DELETE /api/ai/providers/<id>/confirm-local revokes it.
- A confirmed provider's attempts record locality 'local'; a later
  resolution of its name to a global address sets boundary_violation_at
  and the provider serves no task; a 3xx from a confirmed provider (in a
  run or a Test) sets boundary_violation_at. Every drift ends the
  confirmation in the same write (owner decision 2026-12-21); a passing
  Test clears the mark only: the provider is private and unconfirmed until
  the owner confirms again; clearing the mark also clears a confirmation
  a hand-edited row still holds (R3.3). Revoke never clears a mark.
- The confirmation date is shown readable; Revoke is offered only for a
  confirmed provider.
- Both routes are rate limited (30 an hour), need the CSRF headers and are
  closed during setup.
- The Settings control is a native modal <dialog> carrying the one
  CONFIRM_LOCAL_SENTENCE constant (source-level checks); that constant is
  the upstream caveat of SECURITY.md "AI Provider Privacy", word for word
  (R3.8a).

No network: names resolve through tests/_fake_dns.py, sockets are the fake
network of tests/test_z_ai_pinning.py. Generic example addresses only
(docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import re
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _fake_dns import nxdomain  # noqa: E402  (tests/_fake_dns.py)
from test_z_ai_provider_crud import (  # noqa: E402  (shared fixtures)
    HOSTED_URL,
    NAME,
    PRIVATE_URL,
    CrudCase,
    provider_rows,
)
from test_z_ai_pinning import (  # noqa: E402  (shared fixtures)
    PRIVATE_V4,
    DriftCase,
    FakeNet,
    SendSpy,
    chat,
    http_reply,
    models_list,
)
from test_z_ai_router import answer, reset_database, rows  # noqa: E402

import app as app_module  # noqa: E402
import db  # noqa: E402
from ai import router as R  # noqa: E402
from ai import store  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
OTHER_PRIVATE_URL = "http://10.0.0.1:8080/v1"
CONFIRM_COLUMNS = ("local_confirmed_at", "local_confirmed_url")


def path(provider_id: int) -> str:
    return f"/api/ai/providers/{provider_id}/confirm-local"


def stored(provider_id: int) -> dict:
    return next(r for r in provider_rows() if r["id"] == provider_id)


# ----------------------------------------------------------------- routes


class ConfirmRouteCase(CrudCase):

    def confirm(self, provider_id, expect=200, body=None):
        response = self.client.post(path(provider_id), json=body or {},
                                    headers=self.headers)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response

    def revoke(self, provider_id, expect=200, body=None):
        response = self.client.delete(path(provider_id), json=body,
                                      headers=self.headers)
        self.assertEqual(response.status_code, expect, response.get_data(as_text=True))
        return response

    def assertNotConfirmed(self, provider_id):
        row = stored(provider_id)
        self.assertEqual(tuple(row[c] for c in CONFIRM_COLUMNS), (None, None))
        self.assertFalse(store.provider(provider_id).confirmed)


class RefusalTests(ConfirmRouteCase):

    def test_check_refused_for_gemini(self):
        before = self.snapshot()
        response = self.confirm(self.gemini.id, expect=400)
        self.assertRefused(response, store.CONFIRM_GEMINI)
        self.assertNothingStored(*before)
        self.assertNotConfirmed(self.gemini.id)
        self.assertEqual(self.dns.calls, [])  # refused before any lookup

    def test_check_refused_for_a_hosted_provider(self):
        hosted = self.create({"kind": "openai_compat", "label": "Cloud",
                              "base_url": HOSTED_URL, "enabled": False,
                              "models": {"fast": "m"}}).get_json()["provider"]
        self.assertEqual(hosted["locality"], "hosted")
        before = self.snapshot()
        self.assertRefused(self.confirm(hosted["id"], expect=400),
                           store.CONFIRM_NOT_PRIVATE)
        self.assertNothingStored(*before)

    def test_check_refused_when_the_recomputed_class_is_not_private(self):
        # Saved private; at confirm time the name answers otherwise.
        for url, answer_, why in (
                (PRIVATE_URL, ["8.8.8.8"], "http and now global: refused https_required"),
                (f"https://{NAME}/v1", ["8.8.8.8"], "now hosted"),
                (PRIVATE_URL, ["169.254.1.1"], "now link-local: refused"),
                (PRIVATE_URL, [PRIVATE_V4, "8.8.8.8"], "mixed: refused")):
            with self.subTest(why):
                self.dns.table[NAME] = [PRIVATE_V4]
                p = self.private(base_url=url, label=f"Home {len(provider_rows())}")
                self.assertEqual(p["locality"], "private")
                self.dns.table[NAME] = answer_
                self.dns.calls.clear()
                before = self.snapshot()
                self.assertRefused(self.confirm(p["id"], expect=400),
                                   store.CONFIRM_NOT_PRIVATE)
                self.assertEqual(self.dns.calls, [NAME])  # classified again
                self.assertNothingStored(*before)
                # A refusal records no drift: the next attempt does.
                self.assertIsNone(stored(p["id"])["boundary_violation_at"])

    def test_check_refused_when_the_address_does_not_resolve(self):
        p = self.private()
        for failure in (nxdomain(), ["0.0.0.0"]):
            with self.subTest(failure=repr(failure)[:30]):
                self.dns.table[NAME] = failure
                before = self.snapshot()
                self.assertRefused(self.confirm(p["id"], expect=400),
                                   store.CONFIRM_UNRESOLVABLE)
                self.assertNothingStored(*before)

    def test_refused_while_the_provider_has_a_boundary_violation(self):
        p = self.private()
        db._conn().execute("UPDATE ai_providers SET boundary_violation_at = "
                           "'2026-12-20T10:00:00+00:00' WHERE id = ?", (p["id"],))
        before = self.snapshot()
        self.assertRefused(self.confirm(p["id"], expect=400), store.CONFIRM_VIOLATION)
        self.assertNothingStored(*before)

    def test_a_provider_that_changed_during_the_lookup_is_not_confirmed(self):
        p = self.private()

        def moved_meanwhile():
            db._conn().execute("UPDATE ai_providers SET base_url = ? WHERE id = ?",
                               (OTHER_PRIVATE_URL, p["id"]))
            return [PRIVATE_V4]
        self.dns.table[NAME] = moved_meanwhile
        self.assertRefused(self.confirm(p["id"], expect=400), store.CONFIRM_CHANGED)
        self.assertNotConfirmed(p["id"])

    def test_unknown_provider_bodies_and_csrf(self):
        self.assertEqual(self.confirm(999, expect=404).get_json(),
                         {"error": app_module.AI_PROVIDER_NOT_FOUND})
        self.assertEqual(self.revoke(999, expect=404).get_json(),
                         {"error": app_module.AI_PROVIDER_NOT_FOUND})
        p = self.private()
        self.assertRefused(self.confirm(p["id"], expect=400, body={"url": PRIVATE_URL}),
                           app_module.AI_CONFIRM_NO_BODY)
        self.assertRefused(self.revoke(p["id"], expect=400, body={"x": 1}),
                           app_module.AI_REVOKE_NO_BODY)
        self.assertNotConfirmed(p["id"])
        for headers in ({"X-CSRF-Token": self.headers["X-CSRF-Token"]},
                        {"X-Requested-With": "XMLHttpRequest"}):
            for method in ("POST", "DELETE"):
                with self.subTest(method=method, headers=sorted(headers)):
                    response = self.client.open(path(p["id"]), method=method, json={},
                                                headers=headers)
                    self.assertEqual(response.status_code, 403)
        self.assertNotConfirmed(p["id"])


class ConfirmAndRevokeTests(ConfirmRouteCase):

    def test_check_stored_with_the_url(self):
        p = self.private()
        before = stored(p["id"])
        self.dns.calls.clear()
        body = self.confirm(p["id"]).get_json()
        self.assertEqual(self.dns.calls, [NAME])  # classified at confirm time
        view = body["provider"]
        self.assertTrue(body["ok"])
        self.assertEqual((view["local_confirmed"], view["locality"]), (True, "local"))
        row = stored(p["id"])
        self.assertEqual(row["local_confirmed_url"], PRIVATE_URL)
        self.assertEqual(row["local_confirmed_url"], row["base_url"])
        self.assertEqual(view["local_confirmed_at"], row["local_confirmed_at"])
        self.assertIsNotNone(row["local_confirmed_at"])
        self.assertGreater(row["updated_at"], before["updated_at"])
        # The URL it was given for is not shown beyond base_url.
        self.assertNotIn("local_confirmed_url", view)
        self.assertEqual(self.view(p["id"])["local_confirmed"], True)

    def test_the_stamp_is_the_time_of_confirmation(self):
        p = self.private()
        at = datetime(2026, 12, 21, 9, 30, tzinfo=timezone.utc)
        confirmed = store.confirm_local(p["id"], resolver=self.dns, now=at)
        self.assertEqual(confirmed.local_confirmed_at, "2026-12-21T09:30:00.000000+00:00")
        self.assertEqual(confirmed.local_confirmed_url, PRIVATE_URL)
        self.assertTrue(confirmed.confirmed)

    def test_check_the_confirmation_holds_only_for_its_url(self):
        p = self.private()
        self.confirm(p["id"])
        # A row whose URL moved without the store (a restored or hand-edited
        # database) is not confirmed: the binding is to the URL.
        db._conn().execute("UPDATE ai_providers SET base_url = ? WHERE id = ?",
                           (OTHER_PRIVATE_URL, p["id"]))
        moved = store.provider(p["id"])
        self.assertIsNotNone(moved.local_confirmed_at)
        self.assertFalse(moved.confirmed)
        self.assertEqual(moved.locality, "private")
        view = self.view(p["id"])
        self.assertEqual((view["local_confirmed"], view["local_confirmed_at"],
                          view["locality"]), (False, None, "private"))

    def test_check_a_url_change_clears_it(self):
        p = self.private()
        self.confirm(p["id"])
        view = self.patch(p["id"], {"base_url": OTHER_PRIVATE_URL}).get_json()["provider"]
        self.assertEqual((view["local_confirmed"], view["locality"]), (False, "private"))
        self.assertNotConfirmed(p["id"])
        # The same URL again is not an edit: the confirmation stays.
        self.confirm(p["id"])
        self.patch(p["id"], {"base_url": f"  {OTHER_PRIVATE_URL} ", "label": "Renamed"})
        self.assertTrue(store.provider(p["id"]).confirmed)

    def test_check_revoke(self):
        p = self.private()
        self.confirm(p["id"])
        before = stored(p["id"])
        body = self.revoke(p["id"]).get_json()
        self.assertTrue(body["ok"])
        self.assertEqual((body["provider"]["local_confirmed"],
                          body["provider"]["local_confirmed_at"],
                          body["provider"]["locality"]), (False, None, "private"))
        self.assertNotConfirmed(p["id"])
        self.assertGreater(stored(p["id"])["updated_at"], before["updated_at"])
        # Nothing to revoke: answered as it is, nothing written.
        unchanged = stored(p["id"])
        self.revoke(p["id"])
        self.revoke(self.gemini.id)
        self.assertEqual(stored(p["id"]), unchanged)
        # Confirmed again after a revoke.
        self.assertTrue(self.confirm(p["id"]).get_json()["provider"]["local_confirmed"])

    def test_revoke_never_clears_a_boundary_violation(self):
        # Review FIX (R3.1): a provider with a violation is revoked; the
        # mark stays and the provider still serves no task. Since drift
        # ends a confirmation, the marked provider is an unconfirmed one.
        p = self.private()
        mark = "2026-12-20T10:00:00.000000+00:00"
        db._conn().execute("UPDATE ai_providers SET boundary_violation_at = ? "
                           "WHERE id = ?", (mark, p["id"]))
        body = self.revoke(p["id"]).get_json()
        self.assertEqual((body["provider"]["state"], body["provider"]["local_confirmed"]),
                         ("boundary_violation", False))
        self.assertEqual(stored(p["id"])["boundary_violation_at"], mark)
        self.assertEqual(self.view(p["id"])["state"], "boundary_violation")
        with self.assertRaises(R.AIUnavailable) as cm:
            self.router.run("translate_terms", {"terms": ["leek"]})
        self.assertEqual(cm.exception.reason, "not_configured")
        self.assertEqual(self.status()["translate_terms"]["state"], "off")
        self.assertEqual(self.sent, [])
        # A row both confirmed and marked exists only by hand (a restored
        # or edited database): revoke clears the confirmation, not the mark.
        db._conn().execute("UPDATE ai_providers SET local_confirmed_at = ?, "
                           "local_confirmed_url = base_url WHERE id = ?", (mark, p["id"]))
        self.revoke(p["id"])
        self.assertEqual((stored(p["id"])["local_confirmed_at"],
                          stored(p["id"])["boundary_violation_at"]), (None, mark))
        self.assertEqual(self.view(p["id"])["state"], "boundary_violation")


class LimitAndSetupTests(ConfirmRouteCase):

    def test_check_confirm_is_limited_to_30_an_hour(self):
        p = self.private()
        for _ in range(30):
            self.confirm(p["id"])
        response = self.confirm(p["id"], expect=429)
        self.assertEqual(response.get_json(), {"error": app_module.TOO_MANY_REQUESTS})

    def test_check_revoke_is_limited_to_30_an_hour(self):
        p = self.private()
        for _ in range(30):
            self.revoke(p["id"])
        response = self.revoke(p["id"], expect=429)
        self.assertEqual(response.get_json(), {"error": app_module.TOO_MANY_REQUESTS})

    def test_both_routes_are_closed_during_setup(self):
        p = self.private()
        db._conn().execute("DELETE FROM settings_kv WHERE key = 'setup_completed_at'")
        self.assertFalse(db.setup_completed())
        for method in ("POST", "DELETE"):
            with self.subTest(method=method):
                self.assertFalse(app_module._setup_api_allowed(method, path(p["id"])))
                response = self.client.open(path(p["id"]), method=method, json={},
                                            headers=self.headers)
                self.assertEqual(response.status_code, 409)
                self.assertEqual(response.get_json(), {"error": "setup_required"})
        self.assertNotConfirmed(p["id"])


# ----------------------------------------------------------------- router


class ConfirmedRoutingTests(DriftCase):

    def confirmed(self, url=None) -> int:
        pid = self.private_only() if url is None else self.private_only(url)
        provider = store.confirm_local(pid, resolver=self.dns)
        self.assertTrue(provider.confirmed)
        return pid

    def assertConfirmationEnded(self, pid):
        """Owner decision 2026-12-21: drift ends a local confirmation, in
        the same write as the mark."""
        row = db._conn().execute(
            "SELECT boundary_violation_at, local_confirmed_at, local_confirmed_url "
            "FROM ai_providers WHERE id = ?", (pid,)).fetchone()
        self.assertIsNotNone(row[0])
        self.assertEqual((row[1], row[2]), (None, None))
        self.assertFalse(store.provider(pid).confirmed)
        self.assertEqual(store.provider(pid).locality, "private")

    def passing_test_brings_it_back_unconfirmed(self, pid, r):
        """After a passing Test: no mark, private and unconfirmed (its rows
        say 'private'); confirm-local works again and makes it 'local'."""
        self.dns.table[NAME] = [PRIVATE_V4]
        self.net.serve(PRIVATE_V4, http_reply(200, models_list("m-fast", "m-quality")))
        self.assertTrue(r.test_provider(pid).ok)
        self.assertIsNone(self.violation(pid))
        self.assertFalse(store.provider(pid).confirmed)
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer("back"))))
        self.assertEqual(r.run("fake_generic", {"text": "x"}).locality, "private")
        self.assertEqual(rows()[-1]["locality"], "private")
        self.assertTrue(store.confirm_local(pid, resolver=self.dns).confirmed)
        self.assertEqual(r.run("fake_generic", {"text": "x"}).locality, "local")
        self.assertEqual(rows()[-1]["locality"], "local")

    def test_check_a_confirmed_provider_records_locality_local(self):
        pid = self.confirmed()
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer("one"))))
        r = self.router()
        result = r.run("fake_generic", {"text": "x"})
        self.assertEqual((result.data, result.locality), ({"answer": "one"}, "local"))
        self.assertEqual([(x["locality"], x["status"]) for x in rows()], [("local", "ok")])
        # Revoked: the same provider's next attempt is 'private'.
        store.revoke_local(pid)
        self.assertEqual(r.run("fake_generic", {"text": "x"}).locality, "private")
        self.assertEqual([x["locality"] for x in rows()], ["local", "private"])

    def test_check_a_later_global_resolution_marks_it_and_it_serves_no_task(self):
        pid = self.confirmed()
        self.dns.table[NAME] = ["8.8.8.8"]
        r = self.router()
        with self.assertRaises(R.AIUnavailable) as cm:
            r.run("fake_generic", {"text": "x"})
        self.assertEqual(cm.exception.reason, "local_ai_offline")
        self.assertIsNotNone(self.violation(pid))
        self.assertEqual((self.spy.calls, self.net.connects, rows()), ([], [], []))
        # It serves no task, even when the name answers privately again.
        self.dns.table[NAME] = [PRIVATE_V4]
        self.net.serve(PRIVATE_V4, http_reply(200, chat(answer())))
        with self.assertRaises(R.AIUnavailable) as cm:
            r.run("fake_generic", {"text": "x"})
        self.assertEqual(cm.exception.reason, "not_configured")
        self.assertEqual(r.available("fake_generic"), R.Availability("off", "not_configured"))
        self.assertEqual(r.provider_state(store.provider(pid)), "boundary_violation")
        self.assertEqual(self.spy.calls, [])
        # The drift ended the confirmation; a confirm now is refused.
        self.assertConfirmationEnded(pid)
        with self.assertRaises(store.InvalidChange) as refused:
            store.confirm_local(pid, resolver=self.dns)
        self.assertEqual(refused.exception.message, store.CONFIRM_VIOLATION)
        self.passing_test_brings_it_back_unconfirmed(pid, r)

    def test_check_a_refused_answer_ends_the_confirmation(self):
        for answer_ in (["169.254.1.1"], [PRIVATE_V4, "8.8.8.8"]):
            with self.subTest(answer_):
                reset_database()
                self.net = FakeNet()
                self.spy = SendSpy(self.net)
                pid = self.confirmed()
                self.dns.table[NAME] = answer_
                r = self.router()
                with self.assertRaises(R.AIUnavailable):
                    r.run("fake_generic", {"text": "x"})
                self.assertConfirmationEnded(pid)
                self.assertEqual(self.spy.calls, [])
                self.passing_test_brings_it_back_unconfirmed(pid, r)

    def test_check_a_class_change_at_attempt_time_ends_the_confirmation(self):
        # https: the boundary computes 'hosted' (not Refused) for the name.
        pid = self.confirmed(f"https://{NAME}/v1")
        self.dns.table[NAME] = ["8.8.8.8"]
        with self.assertRaises(R.AIUnavailable):
            self.router().run("fake_generic", {"text": "x"})
        self.assertConfirmationEnded(pid)
        self.assertEqual(self.spy.calls, [])

    def test_check_a_3xx_from_a_confirmed_provider_marks_it(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status):
                reset_database()
                self.net = FakeNet().serve(PRIVATE_V4, http_reply(
                    status, None, reason="Redirect",
                    headers={"Location": "https://example.com/v1/chat/completions"}))
                self.spy = SendSpy(self.net)
                pid = self.confirmed()
                r = self.router()
                with self.assertLogs("king-of-meal-prep.ai", "WARNING") as logs:
                    with self.assertRaises(R.AIUnavailable):
                        r.run("fake_generic", {"text": "x"})
                self.assertIn("redirect from a confirmed provider", " ".join(logs.output))
                self.assertIsNotNone(self.violation(pid))
                self.assertEqual([(x["locality"], x["status"], x["error_code"])
                                  for x in rows()], [("local", "error", "redirect")])
                self.assertEqual(len(self.net.connects), 1)  # never followed
                self.assertConfirmationEnded(pid)
                # Serves no task now.
                with self.assertRaises(R.AIUnavailable) as cm:
                    r.run("fake_generic", {"text": "x"})
                self.assertEqual(cm.exception.reason, "not_configured")
                self.assertEqual(len(self.net.connects), 1)

    def test_a_3xx_from_an_unconfirmed_provider_is_a_plain_failure(self):
        pid = self.private_only()
        self.net.serve(PRIVATE_V4, http_reply(307, None, reason="Redirect",
                                              headers={"Location": "https://example.com/"}))
        with self.assertRaises(R.AIUnavailable):
            self.router().run("fake_generic", {"text": "x"})
        self.assertIsNone(self.violation(pid))
        self.assertEqual([(x["locality"], x["error_code"]) for x in rows()],
                         [("private", "redirect")])

    def test_check_a_3xx_in_the_test_of_a_confirmed_provider_marks_it(self):
        pid = self.confirmed()
        redirect = http_reply(307, None, reason="Redirect",
                              headers={"Location": "https://example.com/v1/models"})
        self.net.serve(PRIVATE_V4, redirect)
        r = self.router()
        self.assertEqual(r.test_provider(pid).code, "redirect")
        self.assertConfirmationEnded(pid)
        # A passing Test later clears the mark, not the confirmation's end.
        self.passing_test_brings_it_back_unconfirmed(pid, r)

    def test_the_mark_and_the_end_of_the_confirmation_are_one_write(self):
        pid = self.confirmed()
        provider = store.provider(pid)
        # A mark for another URL writes nothing: the confirmation stays.
        self.assertFalse(store.mark_boundary_violation(
            pid, base_url="http://10.0.0.1:8080/v1", address_class="private"))
        self.assertTrue(store.provider(pid).confirmed)
        self.assertTrue(store.mark_boundary_violation(
            pid, base_url=provider.base_url, address_class="private"))
        self.assertConfirmationEnded(pid)
        self.assertEqual(store.provider(pid).updated_at, provider.updated_at)

    def test_clearing_a_mark_ends_a_hand_made_confirmation_too(self):
        # R3.3 hardening (reviews #52, #55): a row both marked and confirmed
        # (the app never writes one; a hand-edited database can) comes back
        # unconfirmed when the mark is cleared, by the store or by a Test.
        for via_test in (False, True):
            with self.subTest(via_test=via_test):
                reset_database()
                self.net = FakeNet()
                self.spy = SendSpy(self.net)
                pid = self.confirmed()
                url = store.provider(pid).base_url
                db._conn().execute("UPDATE ai_providers SET boundary_violation_at = "
                                   "'2026-12-21T09:00:00+00:00' WHERE id = ?", (pid,))
                self.assertIsNotNone(store.provider(pid).local_confirmed_at)
                if via_test:
                    self.net.serve(PRIVATE_V4, http_reply(
                        200, models_list("m-fast", "m-quality")))
                    self.assertTrue(self.router().test_provider(pid).ok)
                else:
                    self.assertTrue(store.clear_boundary_violation(
                        pid, base_url=url, address_class="private"))
                row = db._conn().execute(
                    "SELECT boundary_violation_at, local_confirmed_at, "
                    "local_confirmed_url FROM ai_providers WHERE id = ?", (pid,)).fetchone()
                self.assertEqual(tuple(row), (None, None, None))
                self.assertFalse(store.provider(pid).confirmed)

    def test_a_3xx_in_the_test_of_an_unconfirmed_provider_marks_nothing(self):
        pid = self.private_only()
        self.net.serve(PRIVATE_V4, http_reply(307, None, reason="Redirect",
                                              headers={"Location": "https://example.com/"}))
        self.assertEqual(self.router().test_provider(pid).code, "redirect")
        self.assertIsNone(self.violation(pid))



# --------------------------------------------------------------- the page


def source(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


class ConfirmDialogSourceTests(unittest.TestCase):

    def dialog_function(self) -> str:
        text = source("static/js/settings.js")
        body = re.search(r"\n  function confirmLocalDialog\(label, onConfirm\) \{\n(.*?)\n  \}\n",
                         text, re.S)
        self.assertIsNotNone(body, "confirmLocalDialog() is gone from settings.js")
        return body.group(1)

    def test_the_confirm_local_ui_is_a_native_modal_dialog(self):
        body = self.dialog_function()
        for needle in ('el("dialog"', "dialog.showModal();",
                       '"aria-labelledby": "confirm-local-title"',
                       'el("h1", { id: "confirm-local-title"',
                       'method: "dialog"', 'value: "cancel", autofocus: ""',
                       'value: "confirm"', "text: CONFIRM_LOCAL_SENTENCE",
                       'dialog.addEventListener("close"', "dialog.returnValue = \"\";",
                       'if (choice === "confirm") onConfirm();'):
            with self.subTest(needle=needle):
                self.assertIn(needle, body)
        for banned in ("role", "aria-modal", ".show()", "innerHTML", "keydown", "inert"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, body)
        text = source("static/js/settings.js")
        self.assertNotRegex(text, r"""role["']?\s*[:=]\s*["']dialog""")
        self.assertNotIn("confirm(CONFIRM_LOCAL_SENTENCE)", text)
        self.assertEqual(text.count("const CONFIRM_LOCAL_SENTENCE ="), 1)
        self.assertEqual(text.count("text: CONFIRM_LOCAL_SENTENCE"), 1)  # shown once

    def confirm_sentence(self) -> str:
        """CONFIRM_LOCAL_SENTENCE's value: its string literals joined (the
        constant is plain "..." + "..." literals, no quotes or escapes)."""
        text = source("static/js/settings.js")
        decl = re.search(r'\n  const CONFIRM_LOCAL_SENTENCE =\s*((?:"[^"\\\n]*"\s*\+\s*)*'
                         r'"[^"\\\n]*")\s*;\n', text)
        self.assertIsNotNone(decl, "CONFIRM_LOCAL_SENTENCE is not plain string literals")
        return "".join(re.findall(r'"([^"\\\n]*)"', decl.group(1)))

    def test_the_dialog_shows_the_upstream_caveat_of_security_md(self):
        # R3.8a (final plan Release 3 step 8, its Check): the confirm dialog
        # shows the constant, and the constant is the caveat sentence of
        # SECURITY.md "AI Provider Privacy", word for word.
        sentence = self.confirm_sentence()
        self.assertIn('el("p", { text: CONFIRM_LOCAL_SENTENCE })', self.dialog_function())
        # One sentence, carrying the plan's three points: forward only to
        # the owner's machines, the app cannot see behind a gateway, revoke
        # when the upstreams change.
        self.assertRegex(sentence, r"\A[A-Z][^.!?]*\.\Z")
        for needle in ("forwards requests only to machines you run",
                       "King cannot see behind a gateway",
                       "if where it forwards requests changes, revoke the confirmation"):
            with self.subTest(needle=needle):
                self.assertIn(needle, sentence)
        doc = source("SECURITY.md")
        section = re.search(r"\n## AI Provider Privacy\n(.*?)(?=\n## |\Z)", doc, re.S)
        self.assertIsNotNone(section, 'SECURITY.md has no "AI Provider Privacy" section')
        # Markdown wraps lines and may quote them ("> "): compare the words.
        words = " ".join(re.sub(r"^\s*>\s?", "", line)
                         for line in section.group(1).splitlines()).split()
        self.assertEqual(" ".join(words).count(sentence), 1,
                         "SECURITY.md does not carry the dialog's sentence word for word")

    def test_the_card_offers_confirm_and_revoke_through_the_routes(self):
        text = source("static/js/settings.js")
        self.assertIn('} else if (p.kind !== "gemini" && p.locality === "private" &&', text)
        self.assertIn('button("provider-confirm-local", "Confirm as local")', text)
        # Revoke only when there is a confirmation to revoke.
        self.assertIn('    if (p.local_confirmed) {\n'
                      '      actions.push(button("provider-revoke-local", "Revoke"));\n'
                      '    } else if', text)
        self.assertEqual(text.count('"provider-revoke-local"'), 2)  # button, handler
        self.assertIn("confirmLocalDialog(p.label, () => busy(btn", text)
        self.assertIn("/confirm-local`, {\n            method: \"POST\"", text)
        self.assertIn('/confirm-local`, { method: "DELETE" }', text)

    def test_the_confirmation_date_is_readable(self):
        text = source("static/js/settings.js")
        self.assertIn("Confirmed as local on ${readableDate(p.local_confirmed_at)}", text)
        self.assertNotIn("${p.local_confirmed_at}", text)
        body = re.search(r"\n  function readableDate\(stamp\) \{\n(.*?)\n  \}\n", text, re.S)
        self.assertIsNotNone(body, "readableDate() is gone from settings.js")
        self.assertIn('toLocaleDateString("en-IE"', body.group(1))
        self.assertIn("timeZone: king.timezone", body.group(1))
        self.assertIn("String(stamp).slice(0, 19)", body.group(1))

    def test_the_mandatory_dialog_css(self):
        css = re.sub(r"\s+", " ", source("static/css/app.css"))
        self.assertIn("dialog:modal { overscroll-behavior: contain; }", css)
        self.assertIn("dialog::backdrop { overflow: hidden; overscroll-behavior: contain; }",
                      css)
        self.assertNotRegex(css, r"(?<![\w.-])(?:html|body)\s*\{[^}]*overflow:\s*hidden")


if __name__ == "__main__":
    unittest.main()
