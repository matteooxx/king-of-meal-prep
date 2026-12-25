"""Design tokens and the layers of static/css/app.css, read as text.

- the stylesheet declares its cascade layers first, and every rule but
  @font-face lives in a layer;
- the colour tokens are the published light and dark values, and every
  published contrast pair still holds (WCAG ratio recomputed here);
- a browser without light-dark() gets one block of light values;
- type, space, radius, motion and layout tokens keep their values;
- every var(--x) the stylesheet, templates and scripts use is declared;
- the previous stylesheet's layer and its old token names are gone, and
  !important lives only in the base layer (an !important declaration beats
  every normal one, whatever the layer);
- the width queries are the layout classes' breakpoints only.

No network, no AI. Generic example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # refuses a DB_PATH outside the temporary directory

import re  # noqa: E402
import unittest  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
LAYERS = "@layer tokens, base, components, pages"
FALLBACK = "@supports not (color: light-dark(#000, #fff))"

# Colour tokens: (light, dark).
SPEC = {
    "--ground": ("#FFFFFF", "#0A1B19"),
    "--surface": ("#F2F8F4", "#10292A"),
    "--surface-2": ("#E6F1EA", "#173436"),
    "--text": ("#13271E", "#E7F4EE"),
    "--muted": ("#4B6357", "#A3C2B8"),
    "--accent": ("#1A7F45", "#4FDB92"),
    "--on-accent": ("#FFFFFF", "#05261A"),
    "--accent-soft": ("#D8F1E1", "#14402F"),
    "--accent-ink": ("#115C32", "#93EBB9"),
    "--border": ("#D9E7DE", "#214345"),
    "--outline": ("#6B8678", "#5F8A82"),
    "--focus": ("#1646C8", "#A8CBFF"),
    "--track": ("#E1ECE5", "#1E3E3E"),
    "--plate": ("#FFFFFF", "#E8EFEA"),
    "--plate-ring": ("#E8E1D3", "#C9D3CC"),
    "--c-p": ("#2F6FD0", "#86B4FF"),
    "--c-c": ("#A63C93", "#F29EDF"),
    "--c-f": ("#0C7F83", "#4FD6D0"),
    "--danger": ("#B3261E", "#FFB4AB"),
    "--on-danger": ("#FFFFFF", "#5C0F0A"),
    "--danger-soft": ("#FCE8E6", "#4A1A16"),
    "--warn": ("#8A4B00", "#FFC56B"),
    "--warn-soft": ("#FFF0D4", "#3B2A0B"),
    "--scrim": ("rgb(19 39 30 / 0.45)", "rgb(0 0 0 / 0.6)"),
    # meals: tile, ink, solid
    "--t-breakfast": ("#FFEFC9", "#3B2E0F"),
    "--k-breakfast": ("#76460A", "#FFD684"),
    "--s-breakfast": ("#E89A0C", "#F6B73E"),
    "--t-lunch": ("#D9F2E1", "#123A2B"),
    "--k-lunch": ("#12603A", "#92EBB6"),
    "--s-lunch": ("#2AA55C", "#4FDB92"),
    "--t-dinner": ("#E3E5FF", "#26295C"),
    "--k-dinner": ("#3A3FA8", "#C3C7FF"),
    "--s-dinner": ("#5560E0", "#8E96FF"),
    "--t-snack": ("#FFE2DA", "#4B2219"),
    "--k-snack": ("#A23820", "#FFB8A7"),
    "--s-snack": ("#EE5F44", "#FF8D74"),
}
# light-dark() takes colours only, so the one shadow is composed from this.
SHADOW_COLOR = {"--shadow-color": ("rgb(20 60 40 / 0.10)", "rgb(0 0 0 / 0.35)")}

# (foreground, background, light ratio, dark ratio, needed); needed None
# means the figure is recorded but no threshold applies.
PAIRS = [
    ("--text", "--ground", 15.71, 15.69, 4.5),
    ("--text", "--surface", 14.60, 13.53, 4.5),
    ("--text", "--surface-2", 13.57, 11.75, 4.5),
    ("--muted", "--ground", 6.52, 9.26, 4.5),
    ("--muted", "--surface", 6.06, 7.99, 4.5),
    ("--muted", "--surface-2", 5.63, 6.94, 4.5),
    ("--on-accent", "--accent", 5.04, 9.15, 4.5),
    ("--accent", "--ground", 5.04, 10.04, 4.5),
    ("--accent-ink", "--accent-soft", 6.76, 8.22, 4.5),
    ("--accent-ink", "--ground", 8.07, 12.52, 4.5),
    ("--text", "--accent-soft", 13.16, 10.29, 4.5),
    ("--focus", "--ground", 7.65, 10.69, 3),
    ("--focus", "--surface", 7.11, 9.22, 3),
    ("--outline", "--ground", 3.96, 4.60, 3),
    ("--outline", "--surface", 3.68, 3.97, 3),
    ("--border", "--ground", 1.28, 1.65, None),
    ("--accent", "--track", 4.16, 6.55, 3),
    ("--c-p", "--track", 4.03, 5.51, 3),
    ("--c-c", "--track", 4.70, 5.92, 3),
    ("--c-f", "--track", 3.96, 6.54, 3),
    ("--danger", "--ground", 6.54, 10.45, 4.5),
    ("--danger", "--surface", 6.07, 9.01, 4.5),
    ("--danger", "--surface-2", 5.64, 7.82, 4.5),
    ("--on-danger", "--danger", 6.54, 8.10, 4.5),
    ("--danger", "--danger-soft", 5.55, 8.53, 4.5),
    ("--text", "--danger-soft", 13.34, 12.80, 4.5),
    ("--warn", "--ground", 6.80, 11.36, 4.5),
    ("--warn", "--surface", 6.32, 9.80, 4.5),
    ("--warn", "--warn-soft", 6.05, 8.84, 4.5),
    ("--text", "--warn-soft", 13.97, 12.20, 4.5),
    # meals: ink on tile, text on tile, ink on ground
    ("--k-breakfast", "--t-breakfast", 6.96, 9.60, 4.5),
    ("--text", "--t-breakfast", 13.80, 11.73, 4.5),
    ("--k-breakfast", "--ground", 7.92, 12.84, 4.5),
    ("--k-lunch", "--t-lunch", 6.43, 8.87, 4.5),
    ("--text", "--t-lunch", 13.27, 11.15, 4.5),
    ("--k-lunch", "--ground", 7.61, 12.49, 4.5),
    ("--k-dinner", "--t-dinner", 6.89, 8.32, 4.5),
    ("--text", "--t-dinner", 12.66, 11.95, 4.5),
    ("--k-dinner", "--ground", 8.55, 10.93, 4.5),
    ("--k-snack", "--t-snack", 5.49, 8.21, 4.5),
    ("--text", "--t-snack", 12.83, 12.04, 4.5),
    ("--k-snack", "--ground", 6.72, 10.70, 4.5),
]

# Every other token of the :root rule of the tokens layer.
OTHER_TOKENS = {
    "--shadow": "0 6px 20px var(--shadow-color)",
    "--ff": '"Nunito", "Nunito Fallback", ui-rounded, system-ui, -apple-system, "Segoe UI", sans-serif',
    "--fs-title": "2.125rem", "--lh-title": "1.1", "--fw-title": "900",
    "--fs-h2": "1.25rem", "--lh-h2": "1.3", "--fw-h2": "800",
    "--fs-h3": "1.125rem", "--lh-h3": "1.25", "--fw-h3": "800",
    "--fs-body": "1rem", "--lh-body": "1.5", "--fw-body": "500",
    "--fs-meta": "0.9375rem", "--lh-meta": "1.4", "--fw-meta": "700",
    "--fs-small": "0.875rem", "--lh-small": "1.35", "--fw-small": "700",
    "--fs-nav": "0.8125rem", "--lh-nav": "1.2", "--fw-nav": "700",
    "--fs-num-lg": "2rem", "--lh-num-lg": "1.1", "--fw-num-lg": "900",
    "--sp-half": "2px", "--sp-1": "4px", "--sp-2": "8px", "--sp-3": "12px",
    "--sp-4": "16px", "--sp-5": "20px", "--sp-6": "24px", "--sp-7": "32px",
    "--sp-8": "40px", "--sp-9": "56px", "--sp-10": "80px",
    "--r-sm": "14px", "--r-tile": "18px", "--r-md": "20px", "--r-lg": "24px",
    "--r-pill": "999px",
    "--dur-press": "150ms", "--dur-screen": "220ms", "--dur-sheet-in": "280ms",
    "--dur-sheet-out": "200ms", "--dur-ring": "600ms",
    "--ease-out": "cubic-bezier(0.2, 0, 0, 1)", "--ease-in": "cubic-bezier(0.4, 0, 1, 1)",
    "--safe-t": "env(safe-area-inset-top, 0px)", "--safe-r": "env(safe-area-inset-right, 0px)",
    "--safe-b": "env(safe-area-inset-bottom, 0px)", "--safe-l": "env(safe-area-inset-left, 0px)",
    "--gutter": "16px", "--col": "720px", "--side-col": "360px", "--max": "1240px",
    "--rail-w": "96px", "--side-w": "248px", "--bar-item": "64px",
    "--bar-h": "calc(var(--bar-item) + var(--safe-b))",
}
# (enclosing at-rules, selector, declarations) of the other tokens-layer rules.
OTHER_RULES = [
    ((), ':root[data-theme="light"]', [("color-scheme", "light")]),
    ((), ':root[data-theme="dark"]', [("color-scheme", "dark")]),
    (("@media (max-width: 379.98px)",), ":root", [("--fs-title", "1.75rem")]),
    (("@media (min-width: 760px)",), ":root", [("--gutter", "32px"), ("--bar-h", "0px")]),
    (("@media (min-width: 1024px)",), ":root", [("--gutter", "40px")]),
    (("@media (min-width: 1200px)",), ":root", [("--gutter", "48px")]),
]

# The old token names the previous stylesheet used: none is declared or used.
OLD_TOKENS = (
    "--bg", "--bg-elev-1", "--bg-elev-2", "--hairline", "--hairline-strong",
    "--field-border", "--text-dim", "--text-muted", "--accent-ring", "--urgent",
    "--ff-body", "--ff-mono", "--fs-display-xl", "--fs-sm", "--fs-xs", "--fs-xxs",
    "--easing-a", "--t-fast", "--t-slow",
)
# The only width and height media features: small phone, compact, medium,
# two columns, expanded, and the short screen.
BREAKPOINTS = {
    ("max-width", "379.98px"), ("max-width", "759.98px"), ("min-width", "760px"),
    ("min-width", "1024px"), ("min-width", "1200px"), ("max-height", "479.98px"),
}


# ---- a small CSS reader ----------------------------------------------------

def source(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def squash(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?\*/", "", css, flags=re.S)


def _skip_string(text: str, j: int) -> int:
    """Index just past the string starting at text[j]."""
    quote, j = text[j], j + 1
    while j < len(text) and text[j] != quote:
        j += 2 if text[j] == "\\" else 1
    return j + 1


def parse(text: str) -> list[tuple]:
    """Top-level items of a CSS text without comments: ("stmt", text) for a
    statement ending in `;`, ("block", prelude, body) for `prelude { body }`
    (braces matched, strings skipped)."""
    items, i, n = [], 0, len(text)
    while True:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            return items
        j = i
        while True:
            if j >= n:
                raise AssertionError("unterminated CSS near: " + squash(text[i:i + 80]))
            c = text[j]
            if c in "\"'":
                j = _skip_string(text, j)
                continue
            if c == "}":
                raise AssertionError("unbalanced } near: " + squash(text[i:j + 1][-80:]))
            if c == ";":
                items.append(("stmt", squash(text[i:j])))
                i = j + 1
                break
            if c == "{":
                depth, k = 1, j + 1
                while depth:
                    if k >= n:
                        raise AssertionError("unclosed { after: " + squash(text[i:j]))
                    if text[k] in "\"'":
                        k = _skip_string(text, k)
                        continue
                    depth += {"{": 1, "}": -1}.get(text[k], 0)
                    k += 1
                items.append(("block", squash(text[i:j]), text[j + 1:k - 1]))
                i = k
                break
            j += 1


def declarations(body: str) -> list[tuple[str, str]]:
    """(property, value) of a rule body, in order; values squashed."""
    out = []
    for part in body.split(";"):
        if not part.strip():
            continue
        name, sep, value = part.partition(":")
        if not sep:
            raise AssertionError("not a declaration: " + squash(part))
        out.append((name.strip(), squash(value)))
    return out


def rules(body: str, context: tuple = ()):
    """Every style rule of a block body as (enclosing at-rules, selector,
    declarations); @media, @supports and @layer blocks are entered,
    @keyframes and @font-face skipped."""
    for item in parse(body):
        if item[0] != "block":
            continue
        _, prelude, inner = item
        if prelude.startswith(("@keyframes", "@font-face")):
            continue
        if prelude.startswith("@"):
            yield from rules(inner, context + (prelude,))
        else:
            yield context, prelude, declarations(inner)


def css() -> str:
    return strip_comments(source("static/css/app.css"))


def layer(name: str) -> str:
    """Body of every `@layer <name> { }` block of the stylesheet, joined."""
    bodies = [item[2] for item in parse(css())
              if item[0] == "block" and item[1] == "@layer " + name]
    if not bodies:
        raise AssertionError("app.css has no @layer %s block" % name)
    return "\n".join(bodies)


def light_dark(value: str) -> tuple[str, str] | None:
    """The two arguments of a value that is exactly light-dark(a, b)."""
    if not value.startswith("light-dark(") or not value.endswith(")"):
        return None
    inner, depth = value[len("light-dark("):-1], 0
    for i, c in enumerate(inner):
        depth += {"(": 1, ")": -1}.get(c, 0)
        if c == "," and depth == 0:
            return norm(inner[:i]), norm(inner[i + 1:])
    raise AssertionError("light-dark() with one argument: " + value)


def norm(value: str) -> str:
    value = squash(value)
    return value.upper() if value.startswith("#") else value


def root_tokens() -> dict[str, str]:
    """Declarations of the top-level `:root` rule of the tokens layer."""
    found = [decls for ctx, sel, decls in rules(layer("tokens")) if not ctx and sel == ":root"]
    if len(found) != 1:
        raise AssertionError("the tokens layer has %d top-level :root rules" % len(found))
    names = [name for name, _ in found[0]]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    if duplicates:
        raise AssertionError("declared twice in :root: %s" % duplicates)
    return dict(found[0])


def color_tokens() -> dict[str, tuple[str, str]]:
    out = {}
    for name, value in root_tokens().items():
        pair = light_dark(value)
        if pair:
            out[name] = pair
    return out


def luminance(hex_colour: str) -> float:
    rgb = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    la, lb = luminance(a), luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


class LayersAndTokensTest(unittest.TestCase):

    def test_layer_order(self):
        items = parse(css())
        self.assertTrue(items)
        self.assertEqual(items[0], ("stmt", LAYERS), "the first statement of app.css")
        stray = [item[1] for item in items[1:]
                 if not (item[0] == "block" and (
                     item[1] == "@font-face"
                     or re.fullmatch(r"@layer (tokens|base|components|pages)", item[1])))]
        self.assertEqual(stray, [], "rules outside a layer")

    def test_color_tokens_match_the_spec(self):
        self.assertEqual(color_tokens(), {**SPEC, **SHADOW_COLOR})

    def test_contrast_pairs(self):
        tokens = color_tokens()
        for fg, bg, light, dark, need in PAIRS:
            for theme, figure in ((0, light), (1, dark)):
                with self.subTest(pair="%s on %s" % (fg, bg), theme=("light", "dark")[theme]):
                    ratio = contrast(tokens[fg][theme], tokens[bg][theme])
                    self.assertLessEqual(abs(round(ratio, 2) - figure), 0.0100001,
                                         "%.3f against the published %.2f" % (ratio, figure))
                    if need is not None:
                        self.assertGreaterEqual(ratio, need)
        # the published examples, spelled out
        self.assertEqual(round(contrast(tokens["--text"][0], tokens["--ground"][0]), 2), 15.71)
        self.assertEqual(round(contrast(tokens["--outline"][0], tokens["--surface"][0]), 2), 3.68)
        self.assertEqual(round(contrast(tokens["--k-snack"][0], tokens["--t-snack"][0]), 2), 5.49)

    def test_fallback_block_is_the_light_theme(self):
        blocks = [item for item in parse(layer("tokens"))
                  if item[0] == "block" and item[1] == FALLBACK]
        self.assertEqual(len(blocks), 1, "one %s block in the tokens layer" % FALLBACK)
        inner = parse(blocks[0][2])
        self.assertEqual([(kind, prelude) for kind, prelude, *_ in inner],
                         [("block", ":root, :root[data-theme]")])
        decls = declarations(inner[0][2])
        expected = [("color-scheme", "light")] + [
            (name, light) for name, (light, _) in color_tokens().items()]
        self.assertEqual(sorted((name, norm(value)) for name, value in decls), sorted(expected))

    def test_type_space_radius_motion_tokens(self):
        tokens = root_tokens()
        self.assertEqual(tokens.get("color-scheme"), "light dark")
        others = {name: value for name, value in tokens.items()
                  if name != "color-scheme" and not light_dark(value)}
        self.assertEqual(others, OTHER_TOKENS)
        found = [(ctx, sel, decls) for ctx, sel, decls in rules(layer("tokens"))
                 if not (not ctx and sel == ":root") and FALLBACK not in ctx]
        self.assertEqual(found, OTHER_RULES)

    def test_every_var_is_defined(self):
        texts = {"static/css/app.css": css()}
        for path in sorted((REPO / "templates").glob("*.html")) + sorted((REPO / "static/js").glob("*.js")):
            texts[str(path.relative_to(REPO))] = path.read_text(encoding="utf-8")
        declared = set(re.findall(r"(--[\w-]+)\s*:", css()))
        for rel, text in texts.items():
            if rel != "static/css/app.css":  # set inline or by a script
                declared |= set(re.findall(r"(--[\w-]+)\s*:", text))
                declared |= set(re.findall(r"""setProperty\(\s*["'`](--[\w-]+)""", text))
        missing = sorted({"%s: %s" % (rel, name) for rel, text in texts.items()
                          for name in re.findall(r"var\(\s*(--[\w-]+)", text)
                          if name not in declared})
        self.assertEqual(missing, [])

    def test_important_only_in_base(self):
        found = sorted("%s %s { %s: %s }" % (name, sel, prop, value)
                       for name in ("tokens", "components", "pages")
                       for _, sel, decls in rules(layer(name))
                       for prop, value in decls if "!important" in value)
        self.assertEqual(found, [])

    def test_no_legacy_alias_left(self):
        items = parse(css())
        self.assertEqual(items[0], ("stmt", "@layer tokens, base, components, pages"))
        self.assertEqual([item[1] for item in items if item[0] == "block"
                          and item[1].startswith("@layer") and "legacy" in item[1]], [])
        texts = {"static/css/app.css": css()}
        for path in sorted((REPO / "templates").glob("*.html")) + sorted((REPO / "static/js").glob("*.js")):
            texts[str(path.relative_to(REPO))] = path.read_text(encoding="utf-8")
        found = sorted("%s: %s" % (rel, name) for rel, text in texts.items()
                       for name in OLD_TOKENS
                       if re.search(re.escape(name) + r"(?![\w-])", text))
        self.assertEqual(found, [])

    def test_only_the_four_breakpoints(self):
        preludes = []

        def walk(body):
            for item in parse(body):
                if item[0] == "block" and item[1].startswith("@"):
                    if item[1].startswith(("@media", "@container")):
                        preludes.append(item[1])
                    if not item[1].startswith(("@keyframes", "@font-face")):
                        walk(item[2])
        walk(css())
        found = set()
        for prelude in preludes:
            features = re.findall(r"\(\s*([\w-]*(?:width|height)[\w-]*)\s*:\s*([^)]*?)\s*\)", prelude)
            found |= {(name, value) for name, value in features}
            # range syntax such as (width < 760px), or a feature with no colon
            rest = re.sub(r"\(\s*[\w-]*(?:width|height)[\w-]*\s*:[^)]*\)", "", prelude)
            self.assertNotRegex(rest, r"width|height", prelude)
        self.assertTrue(found)
        self.assertLessEqual(found, BREAKPOINTS, "other width or height queries")

    def test_page_head_wrap_ignores_the_text(self):
        """The title block of .page-head may shrink below its content and has
        a fixed flex-basis at every width, so the subtitle the data fills in
        cannot push the actions to another row."""
        found = [(ctx, dict(decls)) for ctx, sel, decls in rules(layer("components"))
                 if ".page-head > :first-child" in [s.strip() for s in sel.split(",")]]
        top = [decls for ctx, decls in found if not ctx]
        self.assertEqual(len(top), 1, "one top-level .page-head > :first-child rule")
        self.assertEqual(top[0].get("min-width"), "0")
        length = r"\d+(\.\d+)?(%|px|rem|em|ch)"
        self.assertRegex(top[0].get("flex", ""), r"^1 1 " + length + "$")
        for ctx, decls in found:
            basis = decls.get("flex-basis") or (decls.get("flex", "").split() + [""] * 3)[2]
            self.assertRegex(basis, "^" + length + "$", "flex-basis in %s" % (ctx or "the top level"))


if __name__ == "__main__":
    unittest.main()
