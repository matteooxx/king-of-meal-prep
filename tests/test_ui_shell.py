"""The page shell: theme bootstrap and theme-colour metas.

- no page forces a theme on <html>: the stylesheet follows the device unless
  the person chose Light or Dark;
- both theme-colour metas (light and dark media) are in the head, before the
  inline head script;
- the head script reads only the choice key, inside a try (a storage that
  throws must not stop the page), and is the same in the shell and in the
  setup wizard;
- the shell script never reads or writes the old theme key, so a value left
  there by an earlier release cannot lock the page in one theme;
- one navigation with the five sections in order, the current one marked
  (Log counts as Today, Scan as Pantry, Settings as none);
- one settings button, and a settings panel holding the other destinations,
  the theme radios, the connection line and its Close button; nothing of the
  old drawer is left, and the shell script makes no request;
- the viewport reaches under a notch and never blocks zooming; fixed bars
  and buttons keep clear of the safe areas;
- a skip link comes first, and the brand links to Today;
- every page dialog has a head (its title, then a Close button) and, when it
  has actions, a foot that starts with its result line and ends with its
  primary button (a danger button first); the first focus of a dialog is
  chosen by one helper that skips hidden fields;
- Today: no "See week" link, "Plan week" is a secondary button, the training
  control is a switch, and every ring comes from one helper; its sub-title
  names the weekday, not the raw ISO date;
- Week: no back link to Today, the proposal button is the page's extended
  action button, every day section has an id the strip links to, and one
  layout (list or grid) is shown by CSS, not by the old two-class switch;
- Recipes: seven filter chips that carry aria-pressed ("All" pressed), no flag
  glyph, the add button is the page's extended action button, the cards are
  built as recipe cards with the last-cooked date written out, and the
  recipe form's three-field rows stack under 760 px;
- Log: no inline style, the add button is the page's extended action button
  with its words, the training control is a segmented one, every ring comes
  from the shared helper, and no date is shown raw;
- Guided cooking: the wake button names both failures "Screen may turn off"
  (no old label is left), the ingredients open from 760 px, the context line
  writes the date out, the step footer is fixed with the bottom safe area and
  the page fills the dynamic viewport height; no 820 or 540 px query is left;
- Pantry: Scan is a plain button in the header on every size, the add button
  is the page's extended action button, urgent rows use the warning icon (no
  glyph), every row action keeps its title and label, dates are written out,
  long names wrap, and the buckets sit side by side from 1024 px;
- Shopping: the done button is the page's extended action button (no sticky
  wrapper), the whole row is one label, quantities never break, the aisles
  are headings, the week is written out, and the offline texts are kept;
- Settings: a theme control (its own radios, synced by the shell) before the
  section list, twelve sections whose heads say whether they are open and
  name the body they open, no inline style in the template or the script, no
  old token name, and the two native dialogs' rules in the components layer;
  the dialog footer has no separator under it, a row with no Reset gives its
  control the whole width, Reset is neutral, a tag label that repeats the
  section title is for screen readers only, an idle status takes no room;
- Setup: no inline style, the step names in sentence case, the step label
  "Step N of 8" (never upper case), the progress fill empty by default in
  the stylesheet, Back neutral and Next primary in a footer that is sticky
  over the bottom safe area under 760 px, one centred 560 px column, the
  shared tag field, each step heading able to take focus, the review as
  label and value rows, and no legacy rule left for the page.

No network, no AI. Generic example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # refuses a DB_PATH outside the temporary directory

import re  # noqa: E402
import unittest  # noqa: E402
from html.parser import HTMLParser  # noqa: E402

# Imported first: it sets the test secret key the app needs at import.
from test_z_ai_routes import reset_database  # noqa: E402

from flask import render_template  # noqa: E402

from app import app as flask_app  # noqa: E402

from test_ui_tokens import layer, rules  # noqa: E402  (the CSS reader)

REPO = Path(__file__).resolve().parents[1]
META_LIGHT = '<meta name="theme-color" content="#FFFFFF" media="(prefers-color-scheme: light)">'
META_DARK = '<meta name="theme-color" content="#0A1B19" media="(prefers-color-scheme: dark)">'
INLINE_SCRIPT = re.compile(r"<script>(.*?)</script>", re.S)


def source(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def rendered_pages() -> dict[str, str]:
    reset_database()
    response = flask_app.test_client().get("/today")
    if response.status_code != 200:
        raise AssertionError("/today answered %d" % response.status_code)
    pages = {"/today": response.get_data(as_text=True)}
    with flask_app.test_request_context("/setup"):
        pages["setup"] = render_template("setup.html")
    return pages


def head_of(html: str) -> str:
    end = html.find("</head>")
    if end < 0:
        raise AssertionError("no </head>")
    return html[:end]


def head_script(html: str) -> str:
    scripts = INLINE_SCRIPT.findall(head_of(html))
    if len(scripts) != 1:
        raise AssertionError("%d inline scripts in the head, expected 1" % len(scripts))
    return scripts[0]


class ThemeBootstrapTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.pages = rendered_pages()

    def test_no_forced_theme_on_html(self):
        for page, html in self.pages.items():
            tag = re.search(r"<html\b[^>]*>", html)
            self.assertIsNotNone(tag, page)
            self.assertNotIn("data-theme", tag.group(0), page)

    def test_theme_color_metas(self):
        for page, html in self.pages.items():
            head = head_of(html)
            metas = re.findall(r'<meta name="theme-color"[^>]*>', html)
            self.assertEqual(sorted(metas), sorted([META_LIGHT, META_DARK]), page)
            script_at = head.find("<script>")
            self.assertGreater(script_at, 0, page)
            self.assertLess(head.find(META_LIGHT), script_at, page)
            self.assertLess(head.find(META_DARK), script_at, page)
            self.assertGreaterEqual(head.find(META_LIGHT), 0, page)
            self.assertGreaterEqual(head.find(META_DARK), 0, page)

    def test_head_script_reads_only_the_choice_key(self):
        scripts = {page: head_script(html) for page, html in self.pages.items()}
        for page, script in scripts.items():
            self.assertIn('"king-theme-choice"', script, page)
            self.assertNotRegex(script, r'"king-theme"', page)
            self.assertNotRegex(script, r"'king-theme'", page)
            self.assertIn("try", script, page)
        self.assertEqual(scripts["/today"], scripts["setup"])

    def test_shell_never_touches_the_old_key(self):
        js = source("static/js/shell.js")
        for quoted in ('"king-theme"', "'king-theme'"):
            self.assertFalse(quoted in js, "static/js/shell.js names %s" % quoted)


# ---- navigation, settings panel, safe areas -------------------------------

PAGES = ["/today", "/log", "/week", "/recipes", "/recipes/1", "/pantry", "/scan",
         "/shopping", "/settings", "/recipes/1/cook"]
FIVE = [("/today", "Today"), ("/week", "Week"), ("/recipes", "Recipes"),
        ("/pantry", "Pantry"), ("/shopping", "Shop")]
# The .nav-main link marked current on each page (None: no link).
CURRENT = {"/today": "/today", "/log": "/today", "/week": "/week",
           "/recipes": "/recipes", "/recipes/1": "/recipes", "/pantry": "/pantry",
           "/scan": "/pantry", "/shopping": "/shopping", "/settings": None}
PANEL_LINKS = [("/log", "Log"), ("/scan", "Scan"), ("/pantry#prepared", "Prepared portions"),
               ("/settings", "All settings")]
VIEWPORT = "width=device-width, initial-scale=1, viewport-fit=cover"
# Fixed elements whose rules (outside the legacy layer) must use the bottom
# safe-area inset.
SAFE_B = (".app-nav", ".toast-region", ".action-fab", ".modal-foot", ".recipe-cta", ".guided-step-nav")
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
        "source", "track", "wbr"}


class Node:
    def __init__(self, tag, attrs, parent=None):
        self.tag, self.attrs, self.parent = tag, dict(attrs), parent
        self.children, self.texts = [], []

    def classes(self):
        return (self.attrs.get("class") or "").split()

    def elements(self):
        return [c for c in self.children if isinstance(c, Node)]

    def walk(self):
        for child in self.elements():
            yield child
            yield from child.walk()

    def find(self, pred):
        return [n for n in self.walk() if pred(n)]

    def text(self):
        parts = list(self.texts)
        for child in self.elements():
            if child.tag not in ("svg", "script", "style"):
                parts.append(child.text())
        return " ".join(" ".join(parts).split())


class TreeBuilder(HTMLParser):
    """A small DOM of a rendered page (enough for these selectors)."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#document", [])
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        node = Node(tag, [(k, "" if v is None else v) for k, v in attrs], self.cur)
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        node = Node(tag, [(k, "" if v is None else v) for k, v in attrs], self.cur)
        self.cur.children.append(node)

    def handle_endtag(self, tag):
        node = self.cur
        while node is not self.root and node.tag != tag:
            node = node.parent
        if node is not self.root:
            self.cur = node.parent

    def handle_data(self, data):
        self.cur.texts.append(data)


def dom(html: str) -> Node:
    builder = TreeBuilder()
    builder.feed(html)
    builder.close()
    return builder.root


def by_id(root: Node, ident: str) -> list[Node]:
    return root.find(lambda n: n.attrs.get("id") == ident)


def one(nodes: list[Node], what: str) -> Node:
    if len(nodes) != 1:
        raise AssertionError("%d of %s, expected 1" % (len(nodes), what))
    return nodes[0]


def has_class(name):
    return lambda n: name in n.classes()


def rendered_shell_pages() -> dict[str, str]:
    reset_database()
    client = flask_app.test_client()
    pages = {}
    for path in PAGES:
        response = client.get(path)
        if response.status_code != 200:
            raise AssertionError("%s answered %d" % (path, response.status_code))
        pages[path] = response.get_data(as_text=True)
    with flask_app.test_request_context("/setup"):
        pages["setup"] = render_template("setup.html")
    return pages


def nav_main_links(root: Node) -> list[Node]:
    nav = one(by_id(root, "appNav"), "#appNav")
    lists = nav.find(lambda n: n.tag == "ul" and "nav-main" in n.classes())
    return one(lists, "ul.nav-main").find(lambda n: n.tag == "a")


class ShellNavigationTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.html = rendered_shell_pages()
        cls.trees = {path: dom(html) for path, html in cls.html.items()}

    def shell_pages(self):
        return [(p, t) for p, t in self.trees.items() if p != "setup"]

    def test_five_destinations_in_order(self):
        for path, root in self.shell_pages():
            if path.endswith("/cook"):
                continue
            nav = one(by_id(root, "appNav"), "#appNav on %s" % path)
            self.assertEqual(nav.tag, "nav", path)
            self.assertEqual(nav.attrs.get("aria-label"), "Primary navigation", path)
            links = nav_main_links(root)
            self.assertEqual([(a.attrs.get("href"), a.text()) for a in links], FIVE, path)
            self.assertEqual([a.attrs.get("data-nav") for a in links],
                             ["today", "week", "recipes", "pantry", "shop"], path)
            for a in links:
                self.assertNotIn("desktop-only", a.classes(), "%s: %s" % (path, a.attrs))
                self.assertNotIn("mobile-only", a.classes(), "%s: %s" % (path, a.attrs))

    def test_current_item(self):
        for path, want in CURRENT.items():
            root = self.trees[path]
            current = [a.attrs.get("href") for a in nav_main_links(root)
                       if a.attrs.get("aria-current") == "page"]
            self.assertEqual(current, [want] if want else [], path)
            others = root.find(lambda n: "aria-current" in n.attrs
                               and n.tag == "a" and n not in nav_main_links(root))
            self.assertEqual([n.attrs for n in others], [], path)

    def test_panel_holds_the_secondary_destinations(self):
        for path, root in self.shell_pages():
            panel = one(by_id(root, "settingsPanel"), "#settingsPanel on %s" % path)
            self.assertEqual(panel.attrs.get("role"), "dialog", path)
            self.assertEqual(panel.attrs.get("aria-modal"), "true", path)
            self.assertEqual(panel.attrs.get("aria-labelledby"), "settingsPanelTitle", path)
            self.assertIn("hidden", panel.attrs, path)
            one(by_id(panel, "settingsPanelTitle"), "#settingsPanelTitle in the panel")
            one(by_id(root, "settingsScrim"), "#settingsScrim on %s" % path)
            links = [(a.attrs.get("href"), a.text()) for a in panel.find(lambda n: n.tag == "a")]
            for want in PANEL_LINKS:
                self.assertIn(want, links, path)
            radios = panel.find(lambda n: n.tag == "input" and "data-theme-choice" in n.attrs)
            self.assertEqual([(r.attrs.get("type"), r.attrs.get("name"), r.attrs.get("value"),
                               r.attrs.get("data-theme-choice")) for r in radios],
                             [("radio", "theme-panel", v, v) for v in ("system", "light", "dark")], path)
            self.assertTrue(panel.find(lambda n: "data-connection-label" in n.attrs), path)
            close = one(by_id(panel, "settingsPanelClose"), "#settingsPanelClose in the panel")
            self.assertEqual(close.tag, "button", path)
            self.assertEqual(close.attrs.get("type"), "button", path)
            # the only theme controls left are the panel's (and the Settings page's own)
            outside = root.find(lambda n: "data-theme-choice" in n.attrs and n.tag == "button")
            self.assertEqual(outside, [], path)

    def test_settings_button_once(self):
        for path, root in self.shell_pages():
            button = one(by_id(root, "settingsBtn"), "#settingsBtn on %s" % path)
            self.assertEqual(button.tag, "button", path)
            self.assertEqual(button.attrs.get("aria-haspopup"), "dialog", path)
            self.assertEqual(button.attrs.get("aria-expanded"), "false", path)
            self.assertEqual(button.attrs.get("aria-controls"), "settingsPanel", path)
            self.assertEqual(button.attrs.get("aria-label"), "Settings and more", path)
            main = one(root.find(lambda n: n.tag == "main"), "<main> on %s" % path)
            self.assertEqual(main.attrs.get("id"), "main", path)
            self.assertIs(main.elements()[0], button, path)

    def test_no_drawer_left(self):
        files = sorted((REPO / "templates").glob("*.html")) + sorted((REPO / "static/js").glob("*.js"))
        for path in files:
            text = path.read_text(encoding="utf-8")
            for name in ("profileDrawer", "profileTrigger", "drawerOverlay", "macroMini"):
                self.assertFalse(name in text, "%s names %s" % (path.relative_to(REPO), name))
        call = re.search(r"\bfetch(JSON)?\s*\(", source("static/js/shell.js"))
        self.assertIsNone(call, "static/js/shell.js makes a request: %s" % (call and call.group(0)))

    def test_viewport_fit_cover(self):
        for page in ("/today", "setup"):
            html = self.html[page]
            metas = re.findall(r'<meta name="viewport"[^>]*>', html)
            self.assertEqual(metas, ['<meta name="viewport" content="%s">' % VIEWPORT], page)
            self.assertNotIn("user-scalable", html, page)

    def test_fixed_elements_use_safe_insets(self):
        outside_legacy = [r for name in ("components", "pages") for r in rules(layer(name))]
        for selector in SAFE_B:
            mine = [(ctx, sel, decls) for ctx, sel, decls in outside_legacy
                    if selector in [s.strip() for s in sel.split(",")]]
            self.assertTrue(mine, "no rule for %s outside the legacy layer" % selector)
            values = [value for _, _, decls in mine for _, value in decls]
            self.assertTrue(any("var(--safe-b)" in v for v in values),
                            "%s: no rule uses var(--safe-b): %s" % (selector, mine))

    def test_skip_link_and_brand(self):
        for path, root in self.shell_pages():
            body = one(root.find(lambda n: n.tag == "body"), "<body> on %s" % path)
            skips = root.find(lambda n: n.tag == "a" and "skip-link" in n.classes())
            self.assertEqual(len(skips), 1, path)
            self.assertEqual(skips[0].attrs.get("href"), "#main", path)
            self.assertIs(body.elements()[0], skips[0], path)
            brand = one(root.find(has_class("nav-brand")), ".nav-brand on %s" % path)
            self.assertEqual(brand.tag, "a", path)
            self.assertEqual(brand.attrs.get("href"), "/today", path)


# ---- page dialogs -----------------------------------------------------------

# Dialog id -> the page that renders it (the shell's dialogs are on every
# page; "recipe_detail.js" means the markup string in that script).
DIALOGS = {"cookModal": "/today", "feedbackModal": "/today", "planPreviewModal": "/today",
           "cellActionModal": "/week", "recipePickerModal": "/week", "swapModal": "/week",
           "weekProposalModal": "/week", "addModal": "/recipes", "formModal": "/recipes",
           "adHocModal": "/log", "pantryModal": "/pantry", "preparedModal": "/pantry",
           "planSlotModal": "recipe_detail.js"}
# Dialogs with actions -> (result line id or None, primary button id or None).
FOOTS = {"cookModal": ("cookResult", "cookConfirm"), "feedbackModal": ("feedbackResult", "feedbackSave"),
         "planPreviewModal": (None, "planPreviewConfirm"), "weekProposalModal": (None, "weekProposalConfirm"),
         "addModal": (None, None), "formModal": ("formResult", "formSaveBtn"), "adHocModal": ("ahResult", "ahSave"),
         "pantryModal": ("pantryResult", "pantrySave"), "preparedModal": ("preparedResult", "preparedSave"),
         "planSlotModal": ("planSlotResult", "planSlotConfirm")}
# The Close buttons the recipe dialogs gain; app.js closes them.
NEW_CLOSE = {"addModal": "addModalX", "formModal": "formModalX"}


def dialog_trees() -> dict[str, Node]:
    reset_database()
    client = flask_app.test_client()
    trees = {}
    for path in sorted({p for p in DIALOGS.values() if p.startswith("/")}):
        response = client.get(path)
        if response.status_code != 200:
            raise AssertionError("%s answered %d" % (path, response.status_code))
        trees[path] = dom(response.get_data(as_text=True))
    js = source("static/js/recipe_detail.js")
    start = js.find('<div class="modal" id="planSlotModal"')
    if start < 0:
        raise AssertionError("planSlotModal is gone from recipe_detail.js")
    end = js.find("`", start)
    trees["recipe_detail.js"] = dom(js[start:end])
    return trees


def buttons(node: Node) -> list[Node]:
    return node.find(lambda n: n.tag == "button")


class DialogMarkupTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.trees = dialog_trees()

    def modal(self, ident: str) -> Node:
        node = one(by_id(self.trees[DIALOGS[ident]], ident), "#%s" % ident)
        self.assertIn("modal", node.classes(), ident)
        return node

    def card(self, ident: str) -> Node:
        modal = self.modal(ident)
        cards = [n for n in modal.elements() if "modal-card" in n.classes()]
        return one(cards, ".modal-card child of #%s" % ident)

    def test_every_dialog_has_head_and_close(self):
        self.assertEqual(len(DIALOGS), 13)
        for ident in DIALOGS:
            modal, card = self.modal(ident), self.card(ident)
            title_id = modal.attrs.get("aria-labelledby")
            self.assertTrue(title_id, ident)
            head = card.elements()[0]
            self.assertIn("modal-head", head.classes(), "%s: first child of the card" % ident)
            title = one(by_id(head, title_id), "#%s in the head of #%s" % (title_id, ident))
            self.assertEqual(title.tag, "h2", ident)
            close = head.elements()[-1]
            self.assertEqual(close.tag, "button", "%s: the head ends with its Close" % ident)
            self.assertEqual(close.attrs.get("aria-label"), "Close", ident)
            self.assertEqual(close.attrs.get("type"), "button", ident)
            self.assertIn("icon-btn", close.classes(), ident)
            self.assertIn("modal-x", close.classes(), ident)
            order = list(head.walk())
            self.assertLess(order.index(title), order.index(close), ident)
            if ident in NEW_CLOSE:
                self.assertEqual(close.attrs.get("id"), NEW_CLOSE[ident], ident)
                self.assertIn("data-modal-close", close.attrs, ident)
            styled = [n.attrs for n in card.walk() if "style" in n.attrs]
            self.assertEqual(styled, [], "%s: inline styles in the dialog" % ident)

    def test_foot_order(self):
        for ident, (result_id, primary_id) in FOOTS.items():
            card = self.card(ident)
            feet = [n for n in card.elements() if "modal-foot" in n.classes()]
            foot = one(feet, ".modal-foot child of #%s" % ident)
            self.assertIs(card.elements()[-1], foot, "%s: the foot ends the card" % ident)
            parts = foot.elements()
            if result_id:
                self.assertEqual(parts[0].attrs.get("id"), result_id, "%s: the foot starts with its result" % ident)
                self.assertIn("result", parts[0].classes(), ident)
            actions = one([n for n in parts if "modal-actions" in n.classes()], ".modal-actions in #%s" % ident)
            self.assertIs(parts[-1], actions, ident)
            row = buttons(actions)
            self.assertTrue(row, ident)
            if primary_id:
                self.assertEqual(row[-1].attrs.get("id"), primary_id, "%s: the primary comes last" % ident)
                self.assertIn("btn-primary", row[-1].classes(), ident)
            danger = [i for i, b in enumerate(row) if "btn-danger" in b.classes()]
            self.assertIn(danger, ([], [0]), "%s: a danger button comes first" % ident)
        row = [b.attrs.get("id") for b in buttons(self.card("preparedModal"))
               if b.attrs.get("id") in ("preparedDiscard", "preparedCancel", "preparedSave")]
        self.assertEqual(row, ["preparedDiscard", "preparedCancel", "preparedSave"])

    def test_first_focus_rule_source(self):
        js = source("static/js/app.js")
        self.assertIsNotNone(re.search(r"\bking\.firstFocus\s*=", js), "app.js defines no king.firstFocus")
        body = re.search(r"\nking\.openModal = \(id\) => \{\n(.*?)\n\};", js, re.S)
        self.assertIsNotNone(body, "king.openModal is gone from app.js")
        self.assertIn("king.firstFocus(", body.group(1))
        self.assertNotIn("el.querySelector(", body.group(1))
        self.assertIn("[data-modal-close]", js)
        # The native Settings dialogs (removed when they close) never stand in
        # for the opener of a page dialog.
        self.assertTrue('if (!event.target.closest?.(".modal, dialog")) lastFocusOutside' in js,
                        "the focus tracking does not skip native dialogs")

    def test_page_dialog_rules_leave_native_dialogs_alone(self):
        # The Settings dialogs are <dialog class="modal-card"> with a
        # .modal-head and a form.modal-actions, outside any .modal: the page
        # dialogs' sheet rules must reach those classes only through .modal
        # (or an id), or they restyle the native dialogs.
        seen = 0
        for name in ("components", "pages"):
            for _, prelude, _ in rules(layer(name)):
                for selector in prelude.split(","):
                    for hit in re.finditer(r"\.modal-(?:card|head|actions)\b", selector):
                        seen += 1
                        before = selector[:hit.start()]
                        self.assertTrue(re.search(r"\.modal\s|#[\w-]", before),
                                        "%r reaches the native dialogs" % selector.strip())
        self.assertGreater(seen, 10)

class TodayPageTest(unittest.TestCase):

    def test_today_structure(self):
        html = rendered_pages()["/today"]
        self.assertNotIn("See week", html)
        root = dom(html)
        plan = one(by_id(root, "planWeekBtn"), "#planWeekBtn")
        self.assertEqual(plan.tag, "button")
        self.assertIn("btn", plan.classes())
        self.assertNotIn("btn-primary", plan.classes())
        self.assertEqual(len(by_id(root, "dayRibbon")), 1)
        self.assertIn("day-strip", one(by_id(root, "dayRibbon"), "#dayRibbon").classes())
        js = source("static/js/today.js")
        self.assertIn('id="trainingToggleBtn"', js)
        self.assertIn('role="switch"', js)
        self.assertIn("aria-checked", js)
        self.assertNotIn("day-macro-strip", js)
        self.assertNotIn("<circle", js)
        self.assertNotIn("ring-fill", js)
        # kcal, protein, carbs and fat: four rings, all through the helper.
        self.assertEqual(len(re.findall(r"king\.ringHTML\(", js)), 4)
        for label in ("Calories", "Protein", "Carbs", "Fat"):
            self.assertRegex(js, r'king\.ringHTML\(\{ label: "%s"' % label)
        self.assertRegex(source("static/js/app.js"), r"\bking\.ringHTML\s*=")
        # The sub-title says "Friday 25 December", never the ISO date.
        self.assertNotIn("`${d.date}` +", js)
        self.assertRegex(js, r'\$\("todaySub"\)\.textContent =\s*new Date\(d\.date')
        self.assertIn("weekday: \"long\", day: \"numeric\", month: \"long\"", js)


class WeekPageTest(unittest.TestCase):

    def test_week_structure(self):
        reset_database()
        response = flask_app.test_client().get("/week")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        root = dom(html)
        main = one(root.find(lambda n: n.tag == "main"), "main")
        self.assertEqual(main.find(lambda n: n.tag == "a" and n.attrs.get("href") == "/today"), [])
        plan = one(by_id(root, "planWeekBtn"), "#planWeekBtn")
        self.assertIn("action-fab", plan.classes())
        js = source("static/js/week.js")
        self.assertNotIn("Week of ", js)
        self.assertIn("toLocaleDateString(", js)
        self.assertIn('id="day-', js)
        self.assertIn('href="#day-', js)
        self.assertIn("week-strip", js)
        self.assertIn('aria-label="Days of this week"', js)
        self.assertNotIn("desktop-only", js)
        self.assertNotIn("mobile-only", js)
        # The two layouts are switched by the page rules at 1024: the grid is
        # shown from there, the day list under it.
        shown = {}
        for context, selector, decls in rules(layer("pages")):
            for sel in [x.strip() for x in selector.split(",")]:
                if sel in (".week-grid", ".week-day-list"):
                    shown.setdefault(sel, []).append((context, dict(decls).get("display")))
        self.assertIn((("@media (min-width: 1024px)",), "grid"), shown[".week-grid"])
        self.assertIn((("@media (min-width: 1024px)",), "none"), shown[".week-day-list"])


class RecipesPageTest(unittest.TestCase):

    def test_recipes_structure(self):
        reset_database()
        response = flask_app.test_client().get("/recipes")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertNotIn("\u2691", html)
        root = dom(html)
        chips = root.find(has_class("filter-chip"))
        self.assertEqual(len(chips), 7)
        self.assertEqual([c.attrs.get("aria-pressed") for c in chips],
                         ["true"] + ["false"] * 6)
        add = one(by_id(root, "addRecipeBtn"), "#addRecipeBtn")
        self.assertIn("action-fab", add.classes())
        self.assertIn("recipe-grid", one(by_id(root, "recipeList"), "#recipeList").classes())
        self.assertIn('<div class="result" id="formResult" role="status"></div>', html)
        self.assertIn('<div class="result" id="genResult" role="status"></div>', html)
        # Three-column rows of the form: the class stacks them under 760 px.
        self.assertEqual(len(root.find(has_class("form-row-3"))), 2)
        stacked = [dict(decls).get("grid-template-columns")
                   for context, selector, decls in [*rules(layer("components")), *rules(layer("pages"))]
                   if context == ("@media (max-width: 759.98px)",)
                   and ".form-row-3" in [x.strip() for x in selector.split(",")]]
        self.assertTrue(stacked and all(v and "repeat" not in v for v in stacked), stacked)
        # The round 52 px bubble is declared once and no later group resizes it.
        ico = [dict(decls) for context, selector, decls in [*rules(layer("components")), *rules(layer("pages"))]
               if ".recipe-ico" in [x.strip() for x in selector.split(",")]]
        self.assertEqual(len(ico), 1, ico)
        self.assertEqual((ico[0].get("width"), ico[0].get("border-radius")), ("52px", "50%"))
        js = source("static/js/recipes.js")
        self.assertIn('setAttribute("aria-pressed"', js)
        self.assertNotIn("\u2691", js)
        self.assertNotIn('classList.add("active")', js)
        self.assertIn("recipe-card", js)
        self.assertIn("lastCooked(", js)
        # The list shows "12 Dec", never the stored ISO timestamp.
        self.assertNotIn("r.last_cooked_at.slice", js)


class RecipeDetailPageTest(unittest.TestCase):

    def test_detail_order(self):
        js = source("static/js/recipe_detail.js")
        start = js.index("root.innerHTML = `")
        end = js.index("<!-- Plan-into-slot picker")
        markup = js[start:end]
        marks = ['class="recipe-detail-head', 'class="recipe-cta"', 'class="prepared-banner"',
                 'id="nutritionAi"', 'id="recipeIngredientsTitle"', 'id="recipeStepsTitle"']
        at = [markup.find(m) for m in marks]
        self.assertNotIn(-1, at, dict(zip(marks, at)))
        self.assertEqual(at, sorted(at), dict(zip(marks, at)))
        # Use prepared lives in the banner and nowhere else; the banner is
        # rendered only with prepared portions, so the button exists exactly then.
        buttons = [m.start() for m in re.finditer('id="usePreparedBtn"', js)]
        self.assertEqual(len(buttons), 1)
        banner = markup.index('class="prepared-banner"')
        self.assertTrue(banner < markup.index('id="usePreparedBtn"') < markup.index('id="nutritionAi"'))
        cta = markup[markup.index('class="recipe-cta"'):banner]
        self.assertNotIn("usePreparedBtn", cta)
        self.assertIn("portions > 0", markup)
        for ident in ("cookNowBtn", "planSlotBtn"):
            self.assertIn('id="%s"' % ident, cta)
        # A touch tap on the confidence badge shows its title, as on the Italian names.
        app = source("static/js/app.js")
        self.assertIn('".has-it[title], .recipe-title-it[title], .confidence-badge[title]"', app)
        self.assertNotIn("style=", js[js.index("function render()"):js.index("function likelySlot")])
        # The action block is fixed on the phone and static from 760 px.
        fixed = {}
        for context, selector, decls in rules(layer("pages")):
            if ".recipe-cta" in [x.strip() for x in selector.split(",")]:
                fixed.setdefault(context, []).append(dict(decls).get("position"))
        self.assertIn("fixed", fixed[()])
        self.assertIn("static", fixed[("@media (min-width: 760px)",)])


class LogPageTest(unittest.TestCase):

    def test_log_structure(self):
        reset_database()
        response = flask_app.test_client().get("/log")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        root = dom(html)
        self.assertNotIn("style=", html[html.index('class="log-page"'):html.index('id="adHocModal"')])
        # The page is titled "Log" whatever the day: the day is in the subtitle
        # (the Today page is the one titled "Today").
        self.assertIn("<title>Log — KING</title>", html)
        self.assertEqual("".join(one(by_id(root, "logTitle"), "#logTitle").texts).strip(), "Log")
        self.assertNotIn("logTitle", source("static/js/log.js"))
        fab = one(by_id(root, "adHocFab"), "#adHocFab")
        self.assertIn("action-fab", fab.classes())
        self.assertIn("Log meal", "".join(fab.texts))
        self.assertIn("desktop-only", one(by_id(root, "adHocBtn"), "#adHocBtn").classes())
        training = one(by_id(root, "trainingToggle"), "#trainingToggle")
        self.assertIn("segmented", training.classes())
        radios = training.find(lambda n: n.tag == "input" and n.attrs.get("name") == "train")
        self.assertEqual([r.attrs.get("value") for r in radios], ["0", "1"])
        self.assertEqual([h.texts[0].strip() for h in root.find(lambda n: n.tag == "h2" and n.attrs.get("id") in ("logPlannedTitle", "logLoggedTitle"))],
                         ["Planned", "Logged"])
        js = source("static/js/log.js")
        self.assertEqual(len(re.findall(r"king\.ringHTML\(", js)), 4)
        self.assertNotIn("<circle", js)
        self.assertNotRegex(js, r"function ringHTML|\bringHTML\s*=\s*\(")
        self.assertNotIn("var(--macro-", js)
        self.assertIn('role="status"', js)
        self.assertIn("Day on target", js)
        # Dates are written out, never the stored ISO form.
        self.assertNotIn("textContent = d.date", js)
        self.assertNotIn("for ${d.date}", js)
        self.assertIn("[...d.planned]", js)
        self.assertNotIn(".log-row-facts span:not(:last-child)::after", source("static/css/app.css"))
        self.assertIn('toLocaleDateString("en-IE"', js)


class GuidedCookPageTest(unittest.TestCase):

    def test_guided_texts(self):
        js = source("static/js/guided_cook.js")
        # Both failures (no Wake Lock API, a refused request) say the same.
        self.assertEqual(js.count('"Screen may turn off"'), 2)
        self.assertNotIn("Wake Lock unavailable", js)
        self.assertNotIn('"Keep screen awake"', js)
        self.assertIn('"Screen awake"', js)
        self.assertIn('"Allow sleep"', js)
        # The ingredients open from 760 px, the compact boundary.
        self.assertIn('window.matchMedia(\n        "(max-width: 759.98px)"', js)
        self.assertNotIn("820px", js)
        # The context line writes the date out, never the ISO date.
        self.assertNotIn("`${date} - ", js)
        self.assertRegex(js, r'\$\("guidedContext"\)\.textContent =\s*`\$\{new Date\(`\$\{date\}T00:00:00Z`\)')
        reset_database()
        response = flask_app.test_client().get("/recipes/1/cook")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertNotIn("Keep screen awake", html)
        self.assertNotIn("Loading...", html)
        root = dom(html)
        self.assertEqual(one(by_id(root, "guidedExit"), "#guidedExit").tag, "a")
        wake = one(by_id(root, "wakeLockBtn"), "#wakeLockBtn")
        self.assertEqual(len(wake.find(lambda n: n.tag == "span")), 1)
        self.assertIn("progress", one(root.find(has_class("guided-progress")), ".guided-progress").classes())
        # The timer tray sits in the layout, after the step, and is no
        # longer fixed over the page.
        layout = one(by_id(root, "guidedCookLayout"), "#guidedCookLayout")
        self.assertEqual(len(layout.find(lambda n: n.attrs.get("id") == "guidedTimerTray")), 1)
        page = {}
        for context, selector, decls in rules(layer("pages")):
            for sel in [x.strip() for x in selector.split(",")]:
                page.setdefault((context, sel), {}).update(dict(decls))
        self.assertEqual(page[((), ".guided-step-nav")].get("position"), "fixed")
        self.assertEqual(page[((), ".guided-step-nav")].get("padding-bottom"),
                         "max(var(--sp-4), var(--safe-b))")
        self.assertEqual(page[((), ".guided-cook")].get("min-height"), "100dvh")
        self.assertNotIn("position", page.get(((), ".guided-timer-tray"), {}))
        css = source("static/css/app.css")
        for gone in ("@media (max-width: 820px)", "@media (max-width: 540px)", "Keep screen awake"):
            self.assertNotIn(gone, css)


class PantryPageTest(unittest.TestCase):

    def test_pantry_structure(self):
        reset_database()
        response = flask_app.test_client().get("/pantry")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        root = dom(html)
        self.assertNotIn("style=", html[html.index('class="pantry-page"'):html.index('id="pantryModal"')])
        self.assertNotIn("Loading...", html)
        header = one(root.find(lambda n: n.tag == "header" and "page-head" in n.classes()), "the page header")
        scan = one(header.find(lambda n: n.tag == "a" and n.attrs.get("href") == "/scan"), "the Scan link")
        self.assertIn("btn", scan.classes())
        self.assertNotIn("btn-ghost", scan.classes())
        wrapper = scan.parent
        self.assertIn("page-head-actions", wrapper.classes())
        self.assertNotIn("desktop-only", wrapper.classes())
        self.assertIn("desktop-only", one(by_id(root, "addPantryBtn"), "#addPantryBtn").classes())
        fab = one(by_id(root, "addPantryFab"), "#addPantryFab")
        self.assertIn("action-fab", fab.classes())
        self.assertIn("mobile-only", fab.classes())
        self.assertIn("Add item", fab.text())
        js = source("static/js/pantry.js")
        self.assertNotIn("\u26a0", js)
        self.assertNotIn("⚠", js)
        for title, label in (("Log food", "Log "), ("Use one portion", "Use one portion of "),
                             ("Edit", "Edit "), ("Remove", "Remove ")):
            self.assertRegex(js, r'title="%s"[^\n]*\n?[^\n]*aria-label="%s\$\{' % (title, label))
        self.assertIn('confirm("Remove this item from your pantry?")', js)
        # Dates are written out (day, short month, the year only when it is
        # not this year's), never the stored ISO form.
        self.assertIn('toLocaleDateString("en-IE", options)', js)
        self.assertIn('timeZone: "UTC"', js)
        self.assertNotRegex(js, r"\$\{(it|item)\.expires_on\}")
        self.assertNotRegex(js, r"escapeHTML\((it|item)\.expires_on")
        css = source("static/css/app.css")
        self.assertNotRegex(css, r"(?m)^\s*\.fab\b")
        page = {}
        for context, selector, decls in rules(layer("pages")):
            for sel in [x.strip() for x in selector.split(",")]:
                page.setdefault((context, sel), {}).update(dict(decls))
        self.assertEqual(page[((), ".pantry-name")].get("overflow-wrap"), "anywhere")
        self.assertEqual(page[((), ".p-actions")].get("flex-wrap"), "wrap")
        wide = [v for (ctx, sel), v in page.items() if sel == ".pantry-buckets" and ctx]
        self.assertTrue(any(v.get("grid-template-columns") == "repeat(auto-fill, minmax(440px, 1fr))"
                            for v in wide))


class ShoppingPageTest(unittest.TestCase):

    def test_shopping_structure(self):
        reset_database()
        response = flask_app.test_client().get("/shopping")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        root = dom(html)
        self.assertNotIn("style=", html[html.index('class="page-head"'):html.index('id="shopRoot"')])
        self.assertNotIn("Loading...", html)
        self.assertNotIn("sticky-done", html)
        fab = one(by_id(root, "doneBtnMobile"), "#doneBtnMobile")
        self.assertIn("action-fab", fab.classes())
        self.assertIn("mobile-only", fab.classes())
        self.assertIn("Stock checked", fab.text())
        self.assertIn("desktop-only", one(by_id(root, "doneBtn"), "#doneBtn").classes())
        js = source("static/js/shopping.js")
        self.assertIn('" · offline copy"', js)
        self.assertIn('"Saved offline; this check will sync later."', js)
        # The week is written out, never the stored ISO form.
        self.assertNotIn("Week of ${data.start}", js)
        self.assertIn('toLocaleDateString("en-IE"', js)
        self.assertIn('timeZone: "UTC"', js)
        # Aisles are headings; the quantity never breaks; the empty list is the shared state.
        self.assertIn('<h2 id="aisle-', js)
        self.assertRegex(js, r'class="shop-qty num nb"')
        self.assertIn("king.emptyStateHTML(", js)
        self.assertNotIn("empty-state", js)
        css = source("static/css/app.css")
        self.assertNotIn("sticky-done", css)
        page = {}
        for context, selector, decls in rules(layer("pages")):
            for sel in [x.strip() for x in selector.split(",")]:
                page.setdefault((context, sel), {}).update(dict(decls))
        # A ticked row keeps the surface; only the name is struck, never the quantity.
        ticked = page.get(((), ".shop-row.checked"), {})
        self.assertNotIn("background", ticked)
        self.assertNotIn("box-shadow", ticked)
        struck = page[((), ".shop-row.checked .shop-name")]
        self.assertIn("line-through", struck.get("text-decoration", ""))
        for (context, sel), decls in page.items():
            if "shop-qty" in sel:
                self.assertNotIn("line-through", decls.get("text-decoration", ""))
        self.assertIn("aisle.charAt(0).toUpperCase()", js)
        self.assertIn('" · offline copy"', js)
        self.assertIn('.join(" ·\\u00a0")', js)
        self.assertEqual(page[((), ".shop-row")].get("min-height"), "56px")
        self.assertEqual(page[((), ".shop-row .check")].get("width"), "24px")
        self.assertEqual(page[((), ".shop-name")].get("overflow-wrap"), "anywhere")
        wide = [v for (ctx, sel), v in page.items() if sel == ".shop-aisles" and ctx]
        self.assertTrue(any(v.get("grid-template-columns") == "repeat(auto-fill, minmax(400px, 1fr))"
                            for v in wide))


class ScanPageTest(unittest.TestCase):

    def test_scan_structure(self):
        reset_database()
        response = flask_app.test_client().get("/scan")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        root = dom(html)
        main = html[html.index('class="scan-page"'):html.index("</main>")]
        self.assertNotIn("style=", main)
        self.assertNotIn("Loading...", html)
        back = one(root.find(lambda n: n.tag == "a" and "back-link" in n.classes()), "the back link")
        self.assertEqual(back.text().strip(), "\u2190 Pantry")
        self.assertEqual(back.attrs.get("href"), "/pantry")
        tabs = root.find(lambda n: n.attrs.get("role") == "tab")
        self.assertEqual([t.attrs.get("id") for t in tabs], ["modeBarcode", "modeReceipt", "modeReview"])
        self.assertEqual([t.attrs.get("aria-selected") for t in tabs], ["true", "false", "false"])
        strip = one(root.find(lambda n: n.attrs.get("role") == "tablist"), "the tab list")
        self.assertIn("segmented", strip.classes())
        for ident, state in (("bcCard", "card"), ("receiptDetail", "card")):
            self.assertIn(state, one(by_id(root, ident), "#" + ident).classes())
        self.assertIn("card-foot", one(by_id(root, "receiptActions"), "#receiptActions").classes())
        js = source("static/js/scan.js")
        # Every state uses the shared empty state; dates are written out; the money never breaks.
        self.assertGreaterEqual(js.count("king.emptyStateHTML("), 4)
        self.assertNotIn("empty-state", js)
        self.assertNotIn("toggle-row", js)
        self.assertNotIn("style=", js)
        self.assertIn('toLocaleDateString("en-IE", options)', js)
        self.assertIn('timeZone: "UTC"', js)
        self.assertIn("dateLabel(receipt.purchased_on || receipt.created_at)", js)
        css = source("static/css/app.css")
        for gone in (".section-head", ".split-actions", ".action-spacer", ".receipt-history-row", ".label-tag"):
            self.assertNotIn(gone + " ", css)
            self.assertNotIn(gone + ",", css)
        page = {}
        for context, selector, decls in rules(layer("pages")):
            for sel in [x.strip() for x in selector.split(",")]:
                page.setdefault((context, sel), {}).update(dict(decls))
        wide = [v for (ctx, sel), v in page.items() if sel == ".scan-cols" and ctx]
        self.assertTrue(any(v.get("grid-template-columns") == "repeat(2, minmax(0, 1fr))" for v in wide))
        components = {}
        for context, selector, decls in rules(layer("components")):
            for sel in [x.strip() for x in selector.split(",")]:
                components.setdefault((context, sel), {}).update(dict(decls))
        self.assertEqual(components[((), ".back-link")].get("min-height"), "44px")
        picker = components[((), 'input[type="file"]::file-selector-button')]
        self.assertEqual(picker.get("min-height"), "48px")
        self.assertEqual(picker.get("font"), "inherit")
        self.assertIn("${king.escapeHTML(sourceLabel)} \u00b7 ${king.escapeHTML(level)}</span>", js)
        self.assertIn("capitalize(safe)", js)


class SettingsPageTest(unittest.TestCase):

    def test_settings_structure(self):
        template = source("templates/settings.html")
        self.assertNotIn("style=", template)
        radios = re.findall(r'<input type="radio" name="theme-settings" value="(\w+)" data-theme-choice="(\w+)">', template)
        self.assertEqual(radios, [("system", "system"), ("light", "light"), ("dark", "dark")])
        self.assertLess(template.index('name="theme-settings"'), template.index('id="settingsList"'))
        reset_database()
        response = flask_app.test_client().get("/settings")
        self.assertEqual(response.status_code, 200)
        html = response.get_data(as_text=True)
        self.assertEqual(html.count('data-section="'), 12)
        root = dom(html)
        heads = root.find(lambda n: "settings-section-head" in n.classes())
        self.assertEqual(len(heads), 12)
        for head in heads:
            self.assertEqual(head.attrs.get("aria-expanded"), "false")
            body = one(by_id(root, head.attrs.get("aria-controls") or "-"), "the body of a section head")
            self.assertIn("data-section-body", body.attrs)
            self.assertEqual(len(head.find(lambda n: n.tag == "span" and "label" in n.classes())), 1)
        js = source("static/js/settings.js")
        for old in ("var(--hairline)", "var(--urgent)", "var(--fs-sm)", "style=", "style:", ".style.",
                    "toggle-row", "data-tool", "section-summary", 'text: "Loading…"'):
            self.assertFalse(old in js, "settings.js still has %r" % old)
        css = source("static/css/app.css")
        for gone in (".toggle-row {", ".section-summary", ".data-tool", "dialog.modal-card"):
            self.assertFalse(gone in css, "app.css still has %r" % gone)
        native = [sel.strip() for _, sel, _ in rules(layer("components"))]
        for pinned in ("dialog:modal", "dialog::backdrop", "dialog.context-preview", ".context-preview pre"):
            self.assertIn(pinned, native)
        found = {}
        for context, sel, decls in rules(layer("components") + layer("pages")):
            found.setdefault((context, sel.strip()), {}).update(decls)
        compact = ("@media (max-width: 759.98px)",)
        # The dialog's footer has no separator or strip under its buttons.
        self.assertNotIn(".confirm-dialog > :is(:first-child, form)", css)
        foot = found[((), ".confirm-dialog > form")]
        self.assertNotIn("border-bottom", foot)
        self.assertEqual(foot["margin"], "0 calc(-1 * var(--pad))")
        self.assertIn("border-bottom", found[((), ".confirm-dialog > :first-child")])
        for context, sel, decls in rules(layer("components") + layer("pages")):
            if ".confirm-dialog > form" in [part.strip() for part in sel.split(",")]:
                self.assertFalse({"border-bottom", "margin-bottom"} & set(dict(decls)), sel)
        # A row with no Reset gives its control the whole width.
        self.assertEqual(found[((), ".kv-row:not(:has(.reset))")]["grid-template-columns"],
                         "minmax(0, 200px) minmax(0, 1fr)")
        self.assertEqual(found[(compact, ".kv-row:not(:has(.reset))")]["grid-template-columns"], "minmax(0, 1fr)")
        self.assertEqual(found[(compact, '.kv-row:has([role="switch"]):not(:has(.reset))')]["grid-template-columns"],
                         "minmax(0, 1fr) auto")
        # Reset is neutral: a quiet link per row, the outline button beside Save.
        self.assertNotIn("var(--danger)", found[((), ".kv-row .reset")]["color"])
        self.assertIn('reset.className = "btn";', js)
        self.assertIn('<button class="btn" type="button" data-act="kvmap-reset">Reset</button>', js)
        # A tag field's label that repeats the section title is for screen readers only.
        tags = js[js.index("function renderTagSection("):js.index("function appendKVHeader(")]
        self.assertIn('closest("[data-section]")', tags)
        self.assertIn('${title === name ? " sr-only" : ""}', tags)
        self.assertEqual(found[((), ".kv-row:has(> .sr-only)")]["grid-template-columns"], "minmax(0, 1fr)")
        # An idle status line takes no room until it has text.
        self.assertEqual(found[((), ".settings-page .result:empty")], {"min-height": "0", "margin": "0"})

    def test_backup_buttons_keep_their_element(self):
        # After an await the event has finished dispatching and its
        # currentTarget is null: each async handler keeps its button first.
        js = source("static/js/settings.js")
        self.assertNotIn("event.currentTarget.disabled", js)
        download = js.index('''[data-act="backup-download"]').addEventListener(''')
        validate = js.index('''[data-act="backup-validate"]').addEventListener(''')
        self.assertLess(download, validate)
        end = js.index('"ai-providers": (body) =>', validate)
        for name, handler in (("backup-download", js[download:validate]), ("backup-validate", js[validate:end])):
            first_await = handler.index("await")
            self.assertNotEqual(handler.find("const button = event.currentTarget;"), -1, name)
            self.assertLess(handler.find("const button = event.currentTarget;"), first_await, name)
            self.assertGreater(handler.find("button.disabled = false", handler.index("finally")),
                               handler.index("finally"), name)



SETUP_NAMES = ["Welcome", "Body", "Equipment", "What you avoid", "Meal timing", "Rotation",
               "Translations", "Review"]


class SetupPageTest(unittest.TestCase):

    def test_setup_structure(self):
        template = source("templates/setup.html")
        self.assertNotIn("style=", template)
        self.assertEqual(re.findall(r'data-name="([^"]*)"', template), SETUP_NAMES)
        self.assertNotIn("STEP", template)
        self.assertIn('Step <span class="num" id="wizStepNum">1</span> of 8', template)
        with flask_app.test_request_context("/setup"):
            root = dom(render_template("setup.html"))
        self.assertEqual(one(by_id(root, "wizStepName"), "#wizStepName").text(), "Welcome")
        fill = one(by_id(root, "wizProgress"), "#wizProgress")
        self.assertIn("progress", fill.parent.classes())
        steps = root.find(has_class("wizard-step"))
        self.assertEqual(len(steps), 8)
        for step in steps:
            heading = one(step.find(lambda n: n.tag == "h1"), "h1 in step %s" % step.attrs.get("data-step"))
            self.assertEqual(heading.attrs.get("tabindex"), "-1")
        back = one(by_id(root, "wizBack"), "#wizBack")
        self.assertEqual(back.classes(), ["btn"])
        self.assertIn("btn-primary", one(by_id(root, "wizNext"), "#wizNext").classes())
        actions = one(root.find(has_class("wizard-actions")), ".wizard-actions")
        self.assertIs(back.parent, actions)
        for ident in ("equipmentTags", "allergiesTags", "dislikesTags"):
            self.assertIn("tag-field", one(by_id(root, ident), "#" + ident).classes())
        self.assertEqual(one(by_id(root, "reviewSummary"), "#reviewSummary").tag, "dl")
        found = {}
        for context, sel, decls in rules(layer("components") + layer("pages")):
            found.setdefault((context, sel.strip()), {}).update(decls)
        self.assertEqual(found[((), ".progress")]["--v"], "0%")
        self.assertEqual(found[((), ".wizard")]["max-width"], "560px")
        foot = found[(("@media (max-width: 759.98px)",), ".wizard-actions")]
        self.assertEqual((foot["position"], foot["bottom"]), ("sticky", "0"))
        self.assertIn("calc(var(--sp-3) + var(--safe-b))", foot["padding"])
        toast_rule = found[((), "body:has(> .wizard) .toast-region")]
        self.assertEqual(toast_rule["bottom"], "auto")
        self.assertIn("var(--safe-t)", toast_rule["top"])
        self.assertNotIn(((("@media (min-width: 760px)",)), "body:has(> .wizard) .toast-region"), found)
        self.assertEqual(found[((), ".wizard-step-label")]["font-kerning"], "none")
        self.assertIn("Very active", template)
        self.assertNotIn("V.Active", template)
        js = source("static/js/wizard.js")
        self.assertIn('king.toast("Fill in the marked fields.", "error")', js)
        # A new try drops the error toast an earlier try left on screen.
        self.assertIn('document.querySelectorAll("#toastRegion .toast.error").forEach((el) => el.remove());', js)
        self.assertNotIn("Missing:", js)
        self.assertIn('placeholder = "Type and press Enter"', js)
        self.assertNotIn("type and press Enter", js)
        show = js[js.index("function showStep("):js.index("// ---- tag inputs ----")]
        self.assertIn(".focus({ preventScroll: true })", show)
        review = js[js.index("function renderReview("):js.index("// ---- buttons ----")]
        self.assertIn('<div class="kv-row"><dt class="key">', review)
        self.assertIn("king.escapeHTML(", review)
        self.assertIn('radioText("sex", p.sex)', review)
        self.assertIn("equipment.map(equipText)", review)
        self.assertIn("${p.weight_kg||\"?\"} kg", review)
        legacy = layer("legacy") if "@layer legacy {" in source("static/css/app.css") else ""
        for gone in (".wizard", ".radio-row", ".equip-", ".tag-input", ".review-summary", ".optional-card", ".icon {"):
            self.assertNotIn(gone, legacy, "the legacy layer still has %r" % gone)


if __name__ == "__main__":
    unittest.main()
