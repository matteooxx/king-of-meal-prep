"""Static assets of the pages: one release version, versioned URLs and the
service worker's precache list.

- the version lives in templates/_version.html and static/sw.js, and both
  say the same release;
- every rendered page (and the setup wizard) asks for its static files with
  `?v=<version>`, except the fonts (a changed font ships under a new file
  name);
- every precache entry of the service worker exists under static/ and
  carries the same version query (a missing entry would make the worker's
  install fail silently);
- one bundled font, within its byte budget, listed in the notices with its
  SHA-256 and preloaded by both templates under its @font-face URL;
- every number input asks for a numeric keypad (`inputmode`), in templates
  and in first-party scripts, and each one is counted;
- the web app manifest names the dark ground colour and three PNG icons
  (192 and 512 `any`, 512 `maskable`); each PNG has the size it claims, the
  Apple touch icon is 180 px, and the maskable icon is opaque to its corners;
- the pages load a subset of the Lucide icon library, built by
  scripts/build-icon-subset.sh: its names file, its banner and the icons the
  templates and first-party scripts ask for are the same set (a computed
  icon name must be listed in DYNAMIC_ICONS), the full library is gone, and
  the subset is within its budget and listed in the notices with its SHA-256;
- the stylesheet stays within its byte budget, no template carries an inline
  style, and no template or stylesheet makes the browser fetch from another
  origin (src, srcset, link and script href, CSS url() and @import).

No network, no Node, no AI. Generic example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # refuses a DB_PATH outside the temporary directory

import hashlib  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import struct  # noqa: E402
import unittest  # noqa: E402
import zlib  # noqa: E402

# Imported first: it sets the test secret key the app needs at import.
from test_z_ai_routes import reset_database  # noqa: E402

from flask import render_template  # noqa: E402

from app import app as flask_app  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
VERSION = "5.0.0"
PAGES = ["/today", "/week", "/recipes", "/recipes/1", "/recipes/1/cook",
         "/pantry", "/log", "/shopping", "/scan", "/settings"]
STATIC_URL = re.compile(r'\b(?:src|href)="(/static/[^"]*)"')
FONT = "nunito-latin-var.woff2"
FONT_URL = "/static/fonts/" + FONT
FONT_BUDGET = 71580  # bytes: the two fonts it replaces, together


def source(rel: str) -> str:
    return (REPO / rel).read_text(encoding="utf-8")


def template_version() -> str:
    match = re.search(r'\{%\s*set\s+asset_version\s*=\s*"([^"]+)"\s*%\}',
                      source("templates/_version.html"))
    if not match:
        raise AssertionError("templates/_version.html sets no asset_version")
    return match.group(1)


def worker_version() -> str:
    match = re.search(r'^const VERSION = "([^"]+)";', source("static/sw.js"), re.M)
    if not match:
        raise AssertionError("static/sw.js declares no VERSION")
    return match.group(1)


def worker_assets() -> list[str]:
    """ASSETS of static/sw.js with `+ V` resolved to the version query."""
    js = source("static/sw.js")
    block = re.search(r"const ASSETS = \[(.*?)\];", js, re.S)
    if not block:
        raise AssertionError("static/sw.js declares no ASSETS")
    query = "?v=" + worker_version()
    entries = []
    for item in re.finditer(r'"([^"]+)"(\s*\+\s*V\b)?', block.group(1)):
        entries.append(item.group(1) + (query if item.group(2) else ""))
    return entries


class AssetVersionTest(unittest.TestCase):

    def test_one_version_in_two_places(self):
        self.assertEqual(template_version(), worker_version())
        self.assertEqual(template_version(), VERSION)
        self.assertEqual(worker_version(), VERSION)

    def test_every_static_url_is_versioned(self):
        reset_database()
        client = flask_app.test_client()
        rendered = {}
        for path in PAGES:
            response = client.get(path)
            self.assertEqual(response.status_code, 200, path)
            rendered[path] = response.get_data(as_text=True)
        with flask_app.test_request_context("/setup"):
            rendered["setup"] = render_template("setup.html")
        for page, html in rendered.items():
            urls = STATIC_URL.findall(html)
            self.assertTrue(urls, page)
            for url in urls:
                if url.startswith("/static/fonts/"):
                    self.assertNotIn("?", url, "%s: %s" % (page, url))
                else:
                    self.assertTrue(url.endswith("?v=" + VERSION),
                                    "%s: %s" % (page, url))

    def test_precache_lists_existing_files(self):
        entries = worker_assets()
        self.assertTrue(entries)
        query = "?v=" + worker_version()
        for entry in entries:
            path = entry.split("?", 1)[0]
            self.assertTrue(path.startswith("/static/"), entry)
            self.assertTrue((REPO / path.lstrip("/")).is_file(), entry)
            if not path.startswith("/static/fonts/"):
                self.assertTrue(entry.endswith(query), entry)


class FontTest(unittest.TestCase):

    def test_one_font_within_budget(self):
        fonts = sorted(p.name for p in (REPO / "static/fonts").glob("*.woff2"))
        self.assertEqual(fonts, [FONT])
        data = (REPO / "static/fonts" / FONT).read_bytes()
        self.assertLessEqual(len(data), FONT_BUDGET)
        texts = {"static/css/app.css": source("static/css/app.css"),
                 "static/sw.js": source("static/sw.js"),
                 "THIRD_PARTY_NOTICES.md": source("THIRD_PARTY_NOTICES.md")}
        for path in sorted((REPO / "templates").glob("*.html")):
            texts["templates/" + path.name] = path.read_text(encoding="utf-8")
        for rel, text in texts.items():
            for old in ("Plex", "JetBrains"):
                self.assertNotIn(old, text, rel)
        rows = re.findall(r"^\| Nunito \|.*`([0-9a-f]{64})` \|$",
                          texts["THIRD_PARTY_NOTICES.md"], re.M)
        self.assertEqual(rows, [hashlib.sha256(data).hexdigest()], "notices row")
        faces = re.findall(r"@font-face\s*\{[^}]*\}", texts["static/css/app.css"])
        urls = [u for face in faces
                for u in re.findall(r"""url\(\s*['"]?([^'")]+)""", face)]
        self.assertEqual(urls, [FONT_URL], "@font-face URLs")
        for tpl in ("templates/_shell.html", "templates/setup.html"):
            links = re.findall(r"<link\b[^>]*>", texts[tpl])
            preloads = [re.search(r'\bhref="([^"]*)"', link).group(1)
                        for link in links if 'rel="preload"' in link and 'as="font"' in link]
            self.assertEqual(preloads, [FONT_URL], tpl)


ICONS = "static/icons/"
MANIFEST_ICONS = [
    {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
    {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
    {"src": "/static/icons/icon-512-maskable.png", "sizes": "512x512", "type": "image/png",
     "purpose": "maskable"},
]


def png_chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError("not a PNG")
    chunks, at = [], 8
    while at < len(data):
        (length,) = struct.unpack(">I", data[at:at + 4])
        kind = data[at + 4:at + 8]
        chunks.append((kind, data[at + 8:at + 8 + length]))
        at += 12 + length
    return chunks


def png_size(data: bytes) -> tuple[int, int]:
    kind, body = png_chunks(data)[0]
    if kind != b"IHDR":
        raise AssertionError("first chunk is not IHDR")
    return struct.unpack(">II", body[:8])


def png_corner_pixels(data: bytes) -> tuple[int, list[tuple[int, ...]]]:
    """Colour type and the four corner pixels of an 8-bit RGB/RGBA PNG,
    from the zlib-inflated IDAT stream with the row filters undone."""
    chunks = png_chunks(data)
    width, height, depth, ctype, _c, _f, interlace = struct.unpack(">IIBBBBB", chunks[0][1])
    if depth != 8 or ctype not in (2, 6) or interlace:
        return ctype, []
    bpp = 3 if ctype == 2 else 4
    stride = width * bpp
    raw = zlib.decompress(b"".join(body for kind, body in chunks if kind == b"IDAT"))
    rows, prev = [], bytearray(stride)
    for y in range(height):
        kind = raw[y * (stride + 1)]
        line = bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if kind == 1:
                line[i] = (line[i] + a) & 255
            elif kind == 2:
                line[i] = (line[i] + b) & 255
            elif kind == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(line)
        prev = line
    corners = []
    for line in (rows[0], rows[-1]):
        for x in (0, width - 1):
            corners.append(tuple(line[x * bpp:(x + 1) * bpp]))
    return ctype, corners

def _input_span(text: str, at: int) -> tuple[int, int]:
    """Start and end of the input markup or el() call around text[at]."""
    html = text.rfind("<input", 0, at)
    call = text.rfind('el("input"', 0, at)
    helper = text.rfind("const t = (", 0, at)
    start = max(html, call, helper)
    if start == helper:
        return start, text.find("</div>`;", at)
    if start == call:
        return start, text.find("})", at)
    depth, i = 0, at
    while i < len(text):
        if text.startswith("${", i):
            depth += 1
        elif text[i] == "}" and depth:
            depth -= 1
        elif text[i] == ">" and not depth:
            break
        i += 1
    return start, i


def number_input_sites() -> list[tuple[str, str]]:
    """(file, markup) of every number input in templates and first-party JS."""
    sites = []
    files = sorted((REPO / "templates").glob("*.html"))
    files += sorted(p for p in (REPO / "static" / "js").glob("*.js"))
    for path in files:
        text = path.read_text(encoding="utf-8")
        for hit in re.finditer(r'type\s*[:=]\s*"number"', text):
            start, end = _input_span(text, hit.start())
            sites.append((path.relative_to(REPO).as_posix(), text[start:end]))
    return sites


class NumberInputTest(unittest.TestCase):

    def test_every_number_input_has_inputmode(self):
        sites = number_input_sites()
        templates = [s for s in sites if s[0].startswith("templates/")]
        scripts = [s for s in sites if s[0].startswith("static/js/")]
        self.assertEqual(len(templates), 33)
        self.assertEqual(len(scripts), 10)
        for name, markup in sites:
            mode = re.search(r'inputmode[:=]\s*"(decimal|numeric)"', markup)
            self.assertTrue(mode, "%s: no inputmode in %s" % (name, markup[:90]))
            step = re.search(r'step[:=]\s*"([^"]*)"', markup)
            low = re.search(r'\bmin[:=]\s*"([^"]*)"', markup)
            if not step and name.startswith("static/js/"):
                continue  # a dynamic site without a step: either mode fits
            whole = (not step or re.fullmatch(r"\d+", step.group(1))) and \
                not (low and "." in low.group(1))
            self.assertEqual(mode.group(1), "numeric" if whole else "decimal",
                             "%s: %s" % (name, markup[:90]))


class IconTest(unittest.TestCase):

    def test_manifest_and_icons(self):
        manifest = json.loads(source("static/manifest.webmanifest"))
        self.assertEqual(manifest["background_color"], "#0A1B19")
        self.assertEqual(manifest["theme_color"], "#0A1B19")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["start_url"], "/today")
        self.assertEqual(manifest["icons"], MANIFEST_ICONS)
        sizes = {icon["src"].lstrip("/"): int(icon["sizes"].split("x")[0])
                 for icon in MANIFEST_ICONS}
        sizes[ICONS + "apple-touch-icon-180.png"] = 180
        for rel, side in sizes.items():
            data = (REPO / rel).read_bytes()
            self.assertEqual(png_size(data), (side, side), rel)
        rel = ICONS + "icon-512-maskable.png"
        ctype, corners = png_corner_pixels((REPO / rel).read_bytes())
        self.assertIn(ctype, (2, 6), rel + ": colour type")
        self.assertEqual(len(corners), 4, rel)
        for pixel in corners:
            if ctype == 6:
                self.assertEqual(pixel[3], 255, "%s: corner %r" % (rel, pixel))


ICON_SUBSET = "static/js/vendor/lucide-icons.min.js"
ICON_NAMES = "static/js/vendor/lucide-icons.txt"
ICON_SUBSET_BUDGET = 40000  # bytes
ICON_BANNER = re.compile(
    r"\A/\*! lucide v0\.468\.0 - ISC - subset of (\d+) icons: ([a-z0-9, -]*) \*/\n")
# Every computed icon name: file -> (occurrences of data-lucide="${ in it,
# every name those expressions can give). A new computed icon, or a new value
# of an existing one, is added here and to the names file; a quoted name
# inside one of these expressions must be in the file's set.
DYNAMIC_ICONS = {
    "static/js/guided_cook.js": (1, {"alarm-clock-check", "timer"}),
    "static/js/log.js": (1, {"package-check", "cooking-pot"}),
    "static/js/pantry.js": (1, {"triangle-alert", "snowflake", "package-check"}),
    "static/js/recipe_detail.js": (2, {"repeat-2", "minus", "ban", "coffee", "soup", "moon",
                                       "apple"}),
    "static/js/recipes.js": (2, {"circle-check", "circle-alert", "scale", "search-x",
                                 "database-zap", "circle-help", "coffee", "soup", "moon",
                                 "apple", "utensils"}),
    "static/js/today.js": (4, {"coffee", "soup", "moon", "apple", "package-check",
                               "cooking-pot"}),
    "static/js/week.js": (2, {"coffee", "soup", "moon", "apple"}),
}
ICON_NAME = r"[a-z0-9]+(?:-[a-z0-9]+)*"
ICON_LITERAL = re.compile(r'data-lucide="(%s)"' % ICON_NAME)
ICON_LITERAL_PROP = re.compile(r'"data-lucide":\s*"(%s)"' % ICON_NAME)  # el("i", {...})
ICON_COMPUTED = re.compile(r'data-lucide="\$\{')
ICON_EXPRESSION = re.compile(r'data-lucide="\$\{([^`]*?)\}"')  # the ${...} of one icon
ICON_QUOTED = re.compile(r"[\"']([^\"']*)[\"']")
ICON_SELECTOR = re.compile(r"\[data-lucide\]")


def icon_sources() -> dict[str, str]:
    """Templates and first-party scripts (not vendor/)."""
    out = {}
    for path in sorted((REPO / "templates").glob("*.html")):
        out["templates/" + path.name] = path.read_text(encoding="utf-8")
    for path in sorted((REPO / "static/js").glob("*.js")):
        out["static/js/" + path.name] = path.read_text(encoding="utf-8")
    return out


def pascal_case(name: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in name.split("-"))


class IconSubsetTest(unittest.TestCase):

    def test_icon_subset_is_exactly_the_icons_used(self):
        used = set()
        for rel, text in icon_sources().items():
            used |= set(ICON_LITERAL.findall(text)) | set(ICON_LITERAL_PROP.findall(text))
            computed = len(ICON_COMPUTED.findall(text))
            if rel in DYNAMIC_ICONS:
                count, names = DYNAMIC_ICONS[rel]
                self.assertEqual(computed, count,
                                 "%s: data-lucide=\"${ occurrences changed; update "
                                 "DYNAMIC_ICONS with the names they can give" % rel)
                used |= names
                expressions = ICON_EXPRESSION.findall(text)
                self.assertEqual(len(expressions), count, "%s: unparsed data-lucide=\"${" % rel)
                for expression in expressions:
                    for name in ICON_QUOTED.findall(expression):
                        self.assertIn(name, names,
                                      "%s: icon %r in data-lucide=\"${%s}\" is not in "
                                      "DYNAMIC_ICONS" % (rel, name, expression))
            else:
                self.assertEqual(computed, 0,
                                 "%s: computed icon name not in DYNAMIC_ICONS" % rel)
            # any other spelling would hide an icon from this test
            rest = ICON_SELECTOR.sub("", ICON_COMPUTED.sub("", ICON_LITERAL_PROP.sub(
                "", ICON_LITERAL.sub("", text))))
            self.assertNotIn("data-lucide", rest, "%s: unrecognised data-lucide form" % rel)
        listed = source(ICON_NAMES)
        self.assertTrue(listed.endswith("\n") and not listed.endswith("\n\n"), ICON_NAMES)
        lines = listed[:-1].split("\n")
        self.assertNotIn("", lines, ICON_NAMES + ": blank line")
        self.assertEqual(lines, sorted(lines), ICON_NAMES + ": not sorted")
        self.assertEqual(len(lines), len(set(lines)), ICON_NAMES + ": duplicate name")
        banner = ICON_BANNER.match(source(ICON_SUBSET))
        self.assertIsNotNone(banner, ICON_SUBSET + ": banner")
        in_banner = banner.group(2).split(", ")
        self.assertEqual(int(banner.group(1)), len(in_banner), "banner count")
        self.assertEqual(set(in_banner), set(lines), "banner and names file")
        self.assertEqual(set(lines), used,
                         "names file %s; used, not listed: %s; listed, not used: %s" % (
                             ICON_NAMES, sorted(used - set(lines)), sorted(set(lines) - used)))
        subset = source(ICON_SUBSET)
        for name in lines:
            self.assertRegex(subset, r"[{,]%s:\[" % pascal_case(name),
                             "%s: no data for %s" % (ICON_SUBSET, name))

    def test_full_icon_library_is_gone(self):
        self.assertFalse((REPO / "static/js/vendor/lucide.min.js").exists())
        texts = {"static/sw.js": source("static/sw.js")}
        for path in sorted((REPO / "templates").glob("*.html")):
            texts["templates/" + path.name] = path.read_text(encoding="utf-8")
        for rel, text in texts.items():
            self.assertNotIn("lucide.min.js", text, rel)
        self.assertIn('<script src="{{ asset("js/vendor/lucide-icons.min.js") }}"></script>',
                      texts["templates/_shell.html"])
        self.assertIn("/%s?v=%s" % (ICON_SUBSET, worker_version()), worker_assets())
        data = (REPO / ICON_SUBSET).read_bytes()
        self.assertLessEqual(len(data), ICON_SUBSET_BUDGET)
        notices = source("THIRD_PARTY_NOTICES.md")
        rows = re.findall(r"^\| Lucide \|.*$", notices, re.M)
        self.assertEqual(len(rows), 1, "one Lucide row")
        row = rows[0]
        for word in ("`lucide-icons.min.js`", "subset", "| ISC |"):
            self.assertIn(word, row)
        digest = re.search(r"`([0-9a-f]{64})` \|$", row)
        self.assertIsNotNone(digest, "notices row: SHA-256")
        self.assertEqual(digest.group(1), hashlib.sha256(data).hexdigest(), "notices row")


CSS_BUDGET = 115000  # bytes
# A reference that makes the browser fetch: src and srcset of any element,
# the href of <link> and <script>, url() and @import in CSS. Plain anchors
# (an outside page the user may open) and placeholders are not fetches.
CROSS_ORIGIN = re.compile(r"^\s*(?:https?:)?//", re.I)
FETCH_ATTRS = re.compile(r"""\b(?:src|srcset)\s*=\s*(["'])(.*?)\1""", re.I | re.S)
LINK_OR_SCRIPT = re.compile(r"<(?:link|script)\b[^>]*>", re.I)
HREF = re.compile(r"""\bhref\s*=\s*(["'])(.*?)\1""", re.I | re.S)
CSS_URL = re.compile(r"""url\(\s*(["']?)(.*?)\1\s*\)""", re.I | re.S)
CSS_IMPORT = re.compile(r"""@import\s+(["'])(.*?)\1""", re.I)


def page_sources() -> dict[str, str]:
    """Every template, by path."""
    return {"templates/" + path.name: path.read_text(encoding="utf-8")
            for path in sorted((REPO / "templates").glob("*.html"))}


class PageWeightTest(unittest.TestCase):

    def test_css_within_budget(self):
        size = (REPO / "static/css/app.css").stat().st_size
        self.assertLessEqual(size, CSS_BUDGET, "static/css/app.css: %d bytes" % size)

    def test_no_inline_style_in_templates(self):
        found = ["%s:%d" % (rel, text.count("\n", 0, at.start()) + 1)
                 for rel, text in page_sources().items()
                 for at in re.finditer(r"""\bstyle\s*=\s*["']""", text)]
        self.assertEqual(found, [])

    def test_no_cross_origin_reference(self):
        found = []
        for rel, text in page_sources().items():
            urls = [m.group(2) for m in FETCH_ATTRS.finditer(text)]
            for tag in LINK_OR_SCRIPT.findall(text):
                urls += [m.group(2) for m in HREF.finditer(tag)]
            urls += [m.group(2) for m in CSS_URL.finditer(text)]
            urls += [m.group(2) for m in CSS_IMPORT.finditer(text)]
            found += ["%s: %s" % (rel, url) for url in urls
                      for part in url.split(",") if CROSS_ORIGIN.match(part)]
        css = re.sub(r"/\*.*?\*/", "", source("static/css/app.css"), flags=re.S)
        urls = [m.group(2) for m in CSS_URL.finditer(css)]
        urls += [m.group(2) for m in CSS_IMPORT.finditer(css)]
        self.assertTrue(urls, "app.css names its font with url()")
        found += ["static/css/app.css: %s" % url for url in urls if CROSS_ORIGIN.match(url)]
        self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
