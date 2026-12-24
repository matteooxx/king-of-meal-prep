"""R1.9: the CI tripwires of the local/hosted boundary (final plan §3.3,
"What code cannot hold"; Release 1 step 9).

- Import fence (AST and text, over production code: every first-party file
  outside tests/, .git/, .council/ and caches; scripts/ included).
  `fence(root)` returns the violations of a tree, so the tests run it on
  the repository (clean) and on mutated copies (each rule bites):
  a. inside ai/, only ai/store.py and ai/personal.py import `db`; no module
     of ai/ imports another first-party module from outside ai/ (which
     could reach `db` for it) except as AI_OUTSIDE_IMPORTS lists (a stale
     entry fails too);
  b. only ai/router.py imports ai.personal;
  c. ai/tasks/*.py import only the standard library (less
     TASK_STDLIB_DENY: files, processes, sockets, the database, dynamic
     imports) and ai.registry (ai/tasks/__init__.py also ai.tasks);
  d. nothing outside ai/, and not ai/__init__.py, imports ai.transport or
     ai.adapters, or reaches them as an attribute of an ai module
     (`ai_router._gemini`, `getattr(router, "_transport")`);
  e. provider hosts (exact: those of the adapters' URL constants and
     generativelanguage.googleapis.com) and AI key names (any spelling of
     GEMINI_API_KEY or AI_PROVIDER_, case-insensitive) appear only under
     ai/, except the spellings KEY_NAME_ALLOW lists per file (one reason
     each; a stale entry fails too).
  Static imports, relative imports and importlib.import_module /
  __import__ with a literal name all count.
  Out of scope for rule e: *.md (the handbooks document the key names and
  the provider; docs/PUBLIC-GIT.md's review covers them) and real .env /
  app.env files (runtime secrets: never in git, never read by a test).
- AI routes: every app.py route that reaches the AI layer (directly, or
  through an app.py helper, or a module that imports `ai`) is listed in
  DRIVEN_ROUTES; a new one fails until the canary drives it.
- Manifest: the frozen literal of the generic tasks with their input
  fields and origins (the one copy), compared to generic_manifest(); every
  registered task is in it or personal.
- Canary, the seed: the live schema (PRAGMA table_info over every table)
  is the list. Every table is in HOUSEHOLD_TABLES or NON_HOUSEHOLD_TABLES.
  Every column of a household table holds a sentinel of its own (a text,
  a number 7300-7499, the text as bytes in a BLOB, a JSON list in *_json),
  unless it is generic recipe content (GENERIC_COLUMNS, §3.3 data classes:
  title, ingredient lines, steps, cuisine, times carry GENERIC_MARKER,
  which may reach any provider; servings too since 4.2.0, which the AI
  nutrition pass sends), a row id or reference, or listed in
  NO_SENTINEL with its value and reason (enums, flags, dates, lifecycle
  NULLs). A column added later gets its sentinel by its type; one that
  cannot hold it fails the seed until NO_SENTINEL gives it a reason.
- Canary, hosted (Release 1 form, R2.5): a fake hosted Gemini
  (httpx.MockTransport, every httpx client of the process routed to it)
  records URL, headers and body; every registered generic task runs
  through `ai.run` and every DRIVEN_ROUTES route through the Flask test
  client, each sending route at least once; no sentinel reaches a hosted
  request; the same over a hosted OpenAI-compatible provider.
- Canary, local (Release 3 step 3, class LocalCanary): the real blocks
  (ai.personal) and the real, pinned transport (ai.transport.send) over a
  fake network that records every request byte for byte with the address
  it went to. Every registered task, generic and personal (looped over the
  registry, with the test-only CANARY_TASK holding every need and a
  household input), and every AI route, in each of SCENARIOS: local up,
  refusing connections, timing out, unconfirmed, in boundary_violation,
  drifting to a global address, confirmed for another URL, hosted only.
  POST /api/recipes/generate is driven a second time per scenario with the
  owner's switch on (R3.6: it then runs recipe_generate_local), labelled
  personal: the typed request goes only to the confirmed local address,
  and nowhere when local is not up.
  No household sentinel in any request of a generic task or route,
  whatever the address (local too); no request of a personal task to
  anything but the confirmed local address, none at all unless local is
  up, and no name looked up but the gateway's; with local up the local body
  carries every sentinel of every declared need (BLOCK_EVIDENCE, once per
  block) and the household inputs. Each scenario ends with a self-check
  (a household value handed to a generic task on purpose is seen). Two
  tests take each guard alone: the transport with the router's guards made
  to pass, and verify_local with the candidate filter, the locality guard
  and the reservation made to pass.

No network. Generic example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import ast
import contextlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)
from _fake_dns import FakeDns  # noqa: E402  (tests/_fake_dns.py)

_ROOT = data_dir()  # refuses a DB_PATH outside the temporary directory
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key-not-for-production")

import httpcore
import httpx

import config

if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import clock
import db
import settings as app_settings
import ai
import app as app_module
from ai import boundary as B
from ai import registry
from ai import router as R
from ai import store
from ai import transport as T
from ai.adapters import gemini as G
from ai.registry import (FETCHED_PAGE, GENERIC, HOUSEHOLD, NEEDS, PERSONAL,
                         RECIPE_CONTENT, TYPED, UNLIMITED, Prompt, Spec, Task)
from app import app as flask_app
from extensions import limiter
from nutrition import ai_worker
from nutrition import bootstrap
from nutrition import resolve
from recipes import ai_import

from test_z_ai_pinning import (  # noqa: E402  (the fake network)
    FakeNet,
    FakeStream,
    chat,
    http_reply,
    models_list,
)
from test_z_ai_router import gem  # noqa: E402

REPO = Path(__file__).resolve().parents[1]


# ======================================================================
# Import fence
# ======================================================================

# Directory names never scanned, at any depth (version control, plans,
# virtual environments, caches, runtime data).
SKIP_DIRS = frozenset({
    ".git", ".council", "__pycache__", ".venv", "venv", "node_modules",
    "runtime", ".mypy_cache", ".pytest_cache", ".ruff_cache", "site-packages",
})
# Skipped at the top of the tree only: the tests are not production code.
SKIP_TOP = frozenset({"tests"})

# Rule a: the first-party modules from outside ai/ that a module of ai/ may
# import (by top-level name). Everything else first-party is household code
# that could hand `db` to the AI layer. Each entry must still be used.
AI_OUTSIDE_IMPORTS = {
    "ai/store.py": frozenset({"db"}),
    "ai/personal.py": frozenset({"db"}),
    "ai/router.py": frozenset({"errors"}),  # errors.UserMessage, §3.1
}
# Entries for modules that do not exist yet (not stale while missing).
AI_NOT_YET: frozenset[str] = frozenset()  # ai/personal.py arrived in R3.2

# Rule c: standard-library modules a task builder may not import.
TASK_STDLIB_DENY = frozenset({"os", "sqlite3", "importlib", "socket", "urllib",
                              "http", "subprocess"})

# Rule d: attributes of ai modules that lead to the transport or adapters.
AI_PRIVATE_ATTRS = frozenset({"_transport", "_gemini", "transport", "adapters"})

# Rule e: files outside ai/ that may name an AI key, with the exact
# identifiers each may use (KEY_NAME_RE: the whole identifier around
# GEMINI_API_KEY or AI_PROVIDER_, any case; the redaction regex's literal
# and the documented placeholder count as one identifier each) and the
# reason. Provider hosts have no allow-list: none is needed outside ai/.
KEY_NAME_ALLOW = {
    "app.py": ({"GEMINI_API_KEY", r"AI_PROVIDER_\d+_API_KEY", "AI_PROVIDER_<n>_API_KEY",
                "AI_PROVIDER_NOT_FOUND", "ai_provider_patch", "ai_provider_test",
                "ai_provider_create", "ai_provider_delete", "ai_provider_order"},
               "the AI key source (_ai_key), the log-redaction regex and its "
               "comment; the provider-route sentence and route function names"),
    "config.py": ({"GEMINI_API_KEY"}, "reads GEMINI_API_KEY from the environment"),
    "settings.py": ({"GEMINI_API_KEY", "AI_PROVIDER_<n>_API_KEY", "AI_PROVIDER_"},
                    "the app.env names of the provider keys it writes "
                    "(provider_key_name, R2.4)"),
    "data_portability.py": ({"ai_provider_"},
                            "the settings_kv prefix of per-provider rows (the "
                            "context figure) left out of the portable export"),
    "app.env.example": ({"GEMINI_API_KEY"}, "documents the GEMINI_API_KEY line of app.env"),
    "scripts/init-local-env.py": ({"GEMINI_API_KEY"}, "writes the empty GEMINI_API_KEY line"),
    "scripts/smoke-api.py": ({"GEMINI_API_KEY"}, "checks a saved key is never echoed"),
    "static/js/settings.js": ({"GEMINI_API_KEY"},
                              "names Gemini's app.env key line in the provider "
                              "card's notes (keys go through /api/ai/providers)"),
}

KEY_NAME_RE = re.compile(
    r"\w*(?:GEMINI_API_KEY|AI_PROVIDER_(?:\\d\+|<n>)?)\w*", re.I)
# Always fenced; the hosts of URL constants in ai/adapters/*.py are added.
PROVIDER_HOSTS = ("generativelanguage.googleapis.com",)
TEXT_SUFFIXES = frozenset({".py", ".js", ".html", ".sh", ".yml", ".yaml",
                           ".example", ".toml", ".cfg", ".json", ".txt",
                           ".ini", ".conf", ".css"})
TEXT_NAMES = frozenset({"Makefile", "Dockerfile"})
_URL_RE = re.compile(r"https?://([A-Za-z0-9.-]+)")


@dataclass(frozen=True, order=True)
class Violation:
    rule: str
    path: str
    line: int
    what: str

    def __str__(self) -> str:
        return f"rule {self.rule}: {self.path}:{self.line} {self.what}"


@dataclass(frozen=True)
class _Import:
    line: int
    base: str                      # resolved module ("" if unresolvable)
    names: tuple[str, ...] | None  # `from base import names`; None for `import base`

    def targets(self) -> set[str]:
        """Every module this statement may import: `from ai import
        personal` imports ai and possibly ai.personal."""
        out = {self.base}
        for n in self.names or ():
            if n != "*":
                out.add(f"{self.base}.{n}" if self.base else n)
        return out


def _walk(root: Path):
    """Production files under `root`, as (path, posix path relative to root)."""
    for dirpath, dirnames, filenames in os.walk(root):
        here = Path(dirpath)
        rel_dir = here.relative_to(root)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in SKIP_DIRS and not d.endswith(".egg-info")
            and not (rel_dir == Path(".") and d in SKIP_TOP))
        for name in sorted(filenames):
            yield here / name, (rel_dir / name).as_posix()


def _first_party(root: Path) -> set[str]:
    names = {p.stem for p in root.glob("*.py")}
    for d in root.iterdir():
        if (d.is_dir() and d.name not in SKIP_DIRS and d.name not in SKIP_TOP
                and any(d.rglob("*.py"))):
            names.add(d.name)
    return names


def _package(rel: str) -> list[str]:
    """The package a .py file's relative imports resolve against."""
    return rel[:-3].split("/")[:-1]  # for __init__.py the last part is "__init__"


def _resolve(rel: str, level: int, module: str | None) -> str:
    """The absolute name of a relative import in file `rel`. Past the top
    package it resolves against the tree's root (so `from .. import db` in
    ai/store.py reads as `db`)."""
    if level == 0:
        return module or ""
    pkg = _package(rel)
    base = pkg[:max(0, len(pkg) - (level - 1))]
    return ".".join(base + ([module] if module else []))


def _literal(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _dynamic(call: ast.Call) -> _Import | None:
    """importlib.import_module("x") / import_module("x") / __import__("x")
    with a literal name."""
    f = call.func
    name = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
    if name not in ("import_module", "__import__") or not call.args:
        return None
    target = _literal(call.args[0])
    if target is None:
        return None
    if name == "import_module" and target.startswith("."):
        package = _literal(call.args[1]) if len(call.args) > 1 else None
        for kw in call.keywords:
            if kw.arg == "package":
                package = _literal(kw.value)
        level = len(target) - len(target.lstrip("."))
        base = package.split(".") if package else []
        base = base[:max(0, len(base) - (level - 1))]
        rest = target.lstrip(".")
        return _Import(call.lineno, ".".join(base + ([rest] if rest else [])), None)
    return _Import(call.lineno, target, None)


def _imports(rel: str, tree: ast.AST) -> list[_Import]:
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [_Import(node.lineno, a.name, None) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            out.append(_Import(node.lineno, _resolve(rel, node.level, node.module),
                               tuple(a.name for a in node.names)))
        elif isinstance(node, ast.Call):
            dyn = _dynamic(node)
            if dyn is not None:
                out.append(dyn)
    return out


def _under(name: str, module: str) -> bool:
    return name == module or name.startswith(module + ".")


def _stdlib(name: str) -> bool:
    top = name.split(".")[0]
    return top == "__future__" or top in sys.stdlib_module_names


def _task_allowed(rel: str, imp: _Import) -> bool:
    allowed = ["ai.registry"] + (["ai.tasks"] if rel == "ai/tasks/__init__.py" else [])

    def ok(m: str) -> bool:
        if m.split(".")[0] in TASK_STDLIB_DENY:
            return False
        return _stdlib(m) or any(_under(m, a) for a in allowed)
    if imp.base and ok(imp.base):
        return True
    # `from ai import registry`: the package itself plus allowed submodules.
    return (imp.base == "ai" and bool(imp.names)
            and all(ok(f"ai.{n}") for n in imp.names))


def _bindings(rel: str, tree: ast.AST, under: str) -> dict[str, str]:
    """Names bound by the imports of `tree` to modules under `under`
    (`from ai import router as ai_router` -> {"ai_router": "ai.router"})."""
    out: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if _under(a.name, under):
                    top = a.name.split(".")[0]
                    out[a.asname or top] = a.name if a.asname else top
        elif isinstance(node, ast.ImportFrom):
            base = _resolve(rel, node.level, node.module)
            for a in node.names:
                full = f"{base}.{a.name}" if base else a.name
                if _under(full, under):
                    out[a.asname or a.name] = full
    return out


def _dotted(node, bindings: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return bindings.get(node.id)
    if isinstance(node, ast.Attribute):
        base = _dotted(node.value, bindings)
        return f"{base}.{node.attr}" if base else None
    return None


def _private_reach(tree: ast.AST, bindings: dict[str, str]):
    """(line, path) for each attribute of an ai module in AI_PRIVATE_ATTRS
    (`ai_router._gemini`, `getattr(router, "_transport")`)."""
    for node in ast.walk(tree):
        base = attr = None
        if isinstance(node, ast.Attribute):
            base, attr = _dotted(node.value, bindings), node.attr
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
              and node.func.id == "getattr" and len(node.args) >= 2):
            base, attr = _dotted(node.args[0], bindings), _literal(node.args[1])
        if base and attr in AI_PRIVATE_ATTRS and _under(base, "ai"):
            yield node.lineno, f"{base}.{attr}"


def _provider_hosts(root: Path) -> tuple[str, ...]:
    hosts = set(PROVIDER_HOSTS)
    adapters = root / "ai" / "adapters"
    for path in sorted(adapters.glob("*.py")) if adapters.is_dir() else ():
        # Module-level string constants (API_BASE), not docstrings.
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                for host in _URL_RE.findall(_literal(node.value) or ""):
                    hosts.add(host.lower())
    return tuple(sorted(hosts))


def _host_re(host: str) -> re.Pattern:
    """The exact host, not a longer name ending or starting with it."""
    return re.compile(r"(?<![A-Za-z0-9-])" + re.escape(host) + r"(?![A-Za-z0-9-])", re.I)


def fence(root: Path, *, key_name_allow=None, ai_outside=None) -> list[Violation]:
    """The violations of rules a-e in the tree at `root` (module
    docstring), sorted."""
    root = Path(root)
    allow = KEY_NAME_ALLOW if key_name_allow is None else key_name_allow
    outside_allowed = AI_OUTSIDE_IMPORTS if ai_outside is None else ai_outside
    first_party = _first_party(root)
    hosts = [(h, _host_re(h)) for h in _provider_hosts(root)]
    found: list[Violation] = []
    key_seen: dict[str, set[str]] = {}
    outside_seen: dict[str, set[str]] = {}

    for path, rel in _walk(root):
        in_ai = rel.startswith("ai/")
        # -- e: text
        if not in_ai and (path.suffix in TEXT_SUFFIXES or path.name in TEXT_NAMES):
            text = path.read_text(encoding="utf-8", errors="replace")
            for n, line in enumerate(text.splitlines(), 1):
                for host, pattern in hosts:
                    if pattern.search(line):
                        found.append(Violation("e", rel, n, f"names provider host {host}"))
                for m in KEY_NAME_RE.finditer(line):
                    spelling = m.group(0)
                    key_seen.setdefault(rel, set()).add(spelling)
                    if spelling not in allow.get(rel, (set(), ""))[0]:
                        found.append(Violation("e", rel, n, f"names AI key {spelling}"))
        if path.suffix != ".py":
            continue
        # -- a-d: imports
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        except SyntaxError as e:
            found.append(Violation("parse", rel, e.lineno or 0, "cannot be parsed"))
            continue
        guarded = not in_ai or rel == "ai/__init__.py"  # rule d applies here
        for imp in _imports(rel, tree):
            targets = imp.targets()
            if in_ai:  # a
                for t in sorted(targets):
                    top = t.split(".")[0]
                    if top == "ai" or top not in first_party:
                        continue
                    outside_seen.setdefault(rel, set()).add(top)
                    if top in outside_allowed.get(rel, ()):
                        continue
                    what = ("imports db (only ai/store.py and ai/personal.py may)"
                            if top == "db" else
                            f"imports first-party {t} from outside ai/")
                    found.append(Violation("a", rel, imp.line, what))
                    break
            if rel != "ai/router.py" and any(_under(t, "ai.personal") for t in targets):  # b
                found.append(Violation("b", rel, imp.line,
                                       "imports ai.personal (only ai/router.py may)"))
            if rel.startswith("ai/tasks/") and not _task_allowed(rel, imp):  # c
                found.append(Violation("c", rel, imp.line,
                                       f"imports {imp.base or '?'}"
                                       f"{' ' + ','.join(imp.names) if imp.names else ''}"
                                       " (tasks: standard library and ai.registry only)"))
            if guarded:  # d
                for mod in ("ai.transport", "ai.adapters"):
                    if any(_under(t, mod) for t in targets):
                        found.append(Violation("d", rel, imp.line,
                                               f"imports {mod} outside the layer"))
        if guarded:  # d: through an attribute of an ai module
            for line, what in _private_reach(tree, _bindings(rel, tree, "ai")):
                found.append(Violation("d", rel, line, f"reaches {what} outside the layer"))

    for rel in sorted(allow):  # e: the allow-list stays exact
        for spelling in sorted(allow[rel][0] - key_seen.get(rel, set())):
            found.append(Violation("e", rel, 0, f"stale KEY_NAME_ALLOW entry: "
                                                f"no {spelling}"))
    for rel in sorted(outside_allowed):  # a: AI_OUTSIDE_IMPORTS stays exact
        if not (root / rel).is_file():
            if rel not in AI_NOT_YET:
                found.append(Violation("a", rel, 0, "stale AI_OUTSIDE_IMPORTS entry: "
                                                    "no such file"))
            continue
        for mod in sorted(outside_allowed[rel] - outside_seen.get(rel, set())):
            found.append(Violation("a", rel, 0, f"stale AI_OUTSIDE_IMPORTS entry: "
                                                f"{mod} not imported"))
    return sorted(found)


# ----------------------------------------------------------- AI routes

# Modules outside ai/ that import `ai` (or such a module): the only ways
# into the AI layer. A new one must be reviewed (and app.py routes using it
# are AI routes). app is the root: importing app alone does not make a
# module a gateway. scripts/smoke-api.py imports ai.router itself (REASONS,
# to check the fixed sentences) and defines no routes. scripts/check-ai-provider.py
# (manual, R2.7) calls ai.run, ai.available and ai.AIUnavailable only.
# nutrition.ai_fill (4.2.0) runs the two AI nutrition tasks through ai.run;
# nutrition.ai_worker (4.2.0, Task 4) decides when (ai.available) and calls
# ai_fill: app's recipe POST and PATCH mark the recipe pending and kick it,
# and the canary drives the pass right after those routes (run_once).
# gunicorn.conf (4.2.0, Task 4) is the gunicorn settings file: its worker
# hooks start and stop the ai_worker thread in the serving process; it
# defines no route and sends nothing itself.
# Because app is the root, a module that imports app to reach the AI layer
# (e.g. a future jobs.py calling _translate_recipe_in_background) is not
# listed here: such an entry point outside the app needs its own review,
# since the canary covers registered tasks and app routes and hooks only.
AI_GATEWAYS = frozenset({"app", "recipes.ai_import", "i18n.translate",
                         "scripts.smoke-api", "scripts.check-ai-provider",
                         "nutrition.ai_fill", "nutrition.ai_worker", "gunicorn.conf"})

# Every app.py route that reaches the AI layer; the canary drives each.
DRIVEN_ROUTES = frozenset({
    ("POST", "/api/recipes/generate"),
    ("POST", "/api/recipes/from-url"),
    ("POST", "/api/recipes"),                       # background translation,
    ("PATCH", "/api/recipes/<int:rid>"),            # AI nutrition pass (4.2.0)
    # 4.2.0, Task 5: the recipe page asks ai.available (sends nothing); the
    # edit review applies the save's carry-over (nutrition.ai_fill, sends
    # nothing); Recalculate marks the recipe pending and kicks its pass.
    ("GET", "/api/recipes/<int:rid>"),
    ("POST", "/api/nutrition/ingredients/preview"),
    ("POST", "/api/recipes/<int:rid>/nutrition/recalculate"),
    ("GET", "/api/ai/status"),
    ("GET", "/api/ai/usage"),
    ("GET", "/api/ai/providers"),
    ("PATCH", "/api/ai/providers/<int:provider_id>"),
    ("POST", "/api/ai/providers/<int:provider_id>/test"),
    ("POST", "/api/ai/providers"),                  # R2.4 provider CRUD
    ("DELETE", "/api/ai/providers/<int:provider_id>"),
    ("POST", "/api/ai/providers/order"),
    ("POST", "/api/ai/providers/<int:provider_id>/confirm-local"),  # R3.1
    ("DELETE", "/api/ai/providers/<int:provider_id>/confirm-local"),
    ("GET", "/api/ai/context-preview"),                             # R3.4: reads only
    ("POST", "/api/ai/providers/<int:provider_id>/self-test"),      # R3.4: personal
})
# Of those, the routes that send household data (a personal task) when the
# provider is confirmed as local. drive_every_ai_route drives each refused
# (nothing sent: its requests are labelled generic); LocalCanary.run_scenario
# drives each again, labelled personal, in every scenario.
PERSONAL_ROUTES = frozenset({
    ("POST", "/api/ai/providers/<int:provider_id>/self-test"),
})
# Of those, the routes that send to a provider when it is configured.
SENDING_ROUTES = frozenset({
    ("POST", "/api/recipes/generate"),
    ("POST", "/api/recipes/from-url"),
    ("POST", "/api/recipes"),
    ("PATCH", "/api/recipes/<int:rid>"),
    ("POST", "/api/recipes/<int:rid>/nutrition/recalculate"),
    ("POST", "/api/ai/providers/<int:provider_id>/test"),
})


def _module_name(rel: str) -> str:
    name = rel[:-3].replace("/", ".")
    return name[:-len(".__init__")] if name.endswith(".__init__") else name


def ai_gateways(root: Path) -> set[str]:
    """Modules outside ai/ that import ai, directly or through another
    such module. app is a root, not a library: what imports app (a script
    driving it) is not a gateway."""
    imported: dict[str, set[str]] = {}
    for path, rel in _walk(Path(root)):
        if path.suffix == ".py" and not rel.startswith("ai/"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imported[_module_name(rel)] = set().union(
                *(i.targets() for i in _imports(rel, tree)))
    gateways: set[str] = set()
    changed = True
    while changed:
        changed = False
        for mod, targets in imported.items():
            if mod not in gateways and any(
                    _under(t, "ai") or any(_under(t, g) for g in gateways - {"app"})
                    for t in targets):
                gateways.add(mod)
                changed = True
    return gateways


_VERBS = {"get": "GET", "post": "POST", "put": "PUT", "patch": "PATCH", "delete": "DELETE"}


def _methods(call: ast.Call, default: list[str]) -> list[str]:
    for kw in call.keywords:
        if kw.arg == "methods":
            return [_literal(e) for e in kw.value.elts]
    return default


def app_registrations(tree: ast.Module) -> list[tuple[str, str, str | None]]:
    """(method, rule, view) for every view app.py registers: @app.route,
    @app.get/.post/.put/.patch/.delete on a top-level function, and
    app.add_url_rule(rule, ..., view_func=...). `view` is the top-level
    function's name, or None when the view is not one (a lambda, an
    imported function): such a view cannot be analysed."""
    top = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    out = []
    for fn in tree.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for d in fn.decorator_list:
            if not (isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute)
                    and isinstance(d.func.value, ast.Name) and d.func.value.id == "app"):
                continue
            if d.func.attr == "route":
                methods = _methods(d, ["GET"])
            elif d.func.attr in _VERBS:
                methods = [_VERBS[d.func.attr]]
            else:
                continue
            rule = _literal(d.args[0]) if d.args else None
            out += [(m, rule, fn.name) for m in methods]
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr == "add_url_rule"):
            kws = {kw.arg: kw.value for kw in node.keywords}
            rule = _literal(node.args[0]) if node.args else _literal(kws.get("rule"))
            view = kws.get("view_func", node.args[2] if len(node.args) > 2 else None)
            name = view.id if isinstance(view, ast.Name) and view.id in top else None
            out += [(m, rule, name) for m in _methods(node, ["GET"])]
    return out


def ai_view_names(root: Path) -> set[str]:
    """Top-level app.py functions that use a name bound to an ai module or
    an AI gateway module, or import one, directly or through an app.py
    function they call (transitively)."""
    root = Path(root)
    gates = ai_gateways(root) - {"app"}
    tree = ast.parse((root / "app.py").read_text(encoding="utf-8"))

    def reaches_ai(mod: str) -> bool:
        return _under(mod, "ai") or any(_under(mod, g) for g in gates)

    top = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    ai_names = {name for name, mod in _module_bindings("app.py", tree).items()
                if reaches_ai(mod)}
    direct, calls = {}, {}
    for name, fn in top.items():
        used = {n.id for n in ast.walk(fn) if isinstance(n, ast.Name)}
        local = any(reaches_ai(t) for i in _imports("app.py", fn) for t in i.targets())
        direct[name] = local or bool(used & ai_names)
        calls[name] = used & set(top)
    touches = {n for n, d in direct.items() if d}
    changed = True
    while changed:
        changed = False
        for name in set(top) - touches:
            if calls[name] & touches:
                touches.add(name)
                changed = True
    return touches


def ai_routes(root: Path) -> set[tuple[str, str]]:
    """(method, rule) of every route app.py registers (any form) whose view
    is in ai_view_names."""
    tree = ast.parse((Path(root) / "app.py").read_text(encoding="utf-8"))
    touches = ai_view_names(root)
    return {(m, rule) for m, rule, view in app_registrations(tree) if view in touches}


def opaque_views(root: Path) -> list[tuple[str, str]]:
    """Registrations whose view is not a top-level app.py function."""
    tree = ast.parse((Path(root) / "app.py").read_text(encoding="utf-8"))
    return sorted((m, rule) for m, rule, view in app_registrations(tree) if view is None)


_HOOK_DECORATORS = frozenset({"before_request", "after_request", "teardown_request",
                              "errorhandler", "context_processor"})


def app_hooks(tree: ast.Module) -> set[str]:
    """Top-level app.py functions registered as request hooks, error
    handlers or template context processors (decorator or call form)."""
    top = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    out = set()
    for fn in tree.body:
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for d in fn.decorator_list:
                f = d.func if isinstance(d, ast.Call) else d
                if isinstance(f, ast.Attribute) and f.attr in _HOOK_DECORATORS:
                    out.add(fn.name)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in _HOOK_DECORATORS | {"register_error_handler"}):
            out |= {a.id for a in node.args if isinstance(a, ast.Name) and a.id in top}
    return out


def live_hooks() -> set:
    """Every function the running app registered as a before/after/teardown
    request hook, an error handler (all nesting levels of
    error_handler_spec) or a template context processor."""
    out = set()
    for registry_ in (flask_app.before_request_funcs, flask_app.after_request_funcs,
                      flask_app.teardown_request_funcs,
                      flask_app.template_context_processors):
        for funcs in registry_.values():
            out.update(funcs)

    def nested(value):
        if isinstance(value, dict):
            for v in value.values():
                nested(v)
        elif callable(value):
            out.add(value)
    nested(flask_app.error_handler_spec)
    return out


def live_ai_routes() -> set[tuple[str, str]]:
    """The AI routes of the running app (flask_app.url_map), whatever way
    they were registered."""
    touches = ai_view_names(REPO)
    return {(m, r.rule) for r in flask_app.url_map.iter_rules()
            if flask_app.view_functions[r.endpoint].__name__ in touches
            for m in r.methods - {"HEAD", "OPTIONS"}}


def _module_bindings(rel: str, tree: ast.Module) -> dict[str, str]:
    """Module-level import bindings of `tree`: name -> module it may be."""
    out: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Import):
            for a in node.names:
                top = a.name.split(".")[0]
                out[a.asname or top] = a.name if a.asname else top
        elif isinstance(node, ast.ImportFrom):
            base = _resolve(rel, node.level, node.module)
            for a in node.names:
                out[a.asname or a.name] = f"{base}.{a.name}"
    return out


def _copy_tree(dst: Path) -> Path:
    """The production tree (what `fence` reads) copied under `dst`."""
    def ignore(directory, names):
        rel = Path(directory).resolve().relative_to(REPO)
        return {n for n in names if n in SKIP_DIRS or n.endswith(".mutation-bak")
                or (rel == Path(".") and n in SKIP_TOP)}
    target = dst / "tree"
    shutil.copytree(REPO, target, ignore=ignore, symlinks=True)
    return target


class FenceOnTheRepository(unittest.TestCase):

    def test_the_fence_is_clean(self):
        violations = fence(REPO)
        self.assertEqual([str(v) for v in violations], [])

    def test_the_fence_sees_what_it_guards(self):
        # Not vacuous: the files it must read are found and parsed.
        seen = {rel for _, rel in _walk(REPO)}
        for rel in ("app.py", "ai/store.py", "ai/router.py", "ai/personal.py",
                    "ai/tasks/__init__.py",
                    "ai/tasks/recipe_generate.py", "scripts/smoke-api.py",
                    "static/js/settings.js", "templates/setup.html", "Dockerfile",
                    "Makefile", "app.env.example"):
            self.assertIn(rel, seen)
        self.assertFalse(any(rel.startswith(("tests/", ".git/", ".council/"))
                             for rel in seen))
        self.assertEqual(_provider_hosts(REPO), ("generativelanguage.googleapis.com",))
        imports = {i.base for i in _imports(
            "ai/store.py", ast.parse((REPO / "ai/store.py").read_text(encoding="utf-8")))}
        self.assertIn("db", imports)
        self.assertIn("db", _first_party(REPO))
        # Rule b guards a real import: the router's, and only the router's.
        importers = sorted(rel for path, rel in _walk(REPO) if path.suffix == ".py"
                           and any(_under(t, "ai.personal") for i in _imports(
                               rel, ast.parse(path.read_text(encoding="utf-8")))
                                   for t in i.targets()))
        self.assertEqual(importers, ["ai/router.py"])
        app_tree = ast.parse((REPO / "app.py").read_text(encoding="utf-8"))
        self.assertEqual(_bindings("app.py", app_tree, "ai")["ai_router"], "ai.router")

    def test_every_allow_list_entry_has_a_reason(self):
        for rel, (spellings, reason) in KEY_NAME_ALLOW.items():
            self.assertFalse(rel.startswith("ai/"), rel)
            self.assertTrue(spellings, rel)
            self.assertTrue(reason.strip(), rel)
            self.assertNotIn("\n", reason)

    def test_the_current_tasks_need_nothing_denied(self):
        for path in sorted((REPO / "ai" / "tasks").glob("*.py")):
            rel = f"ai/tasks/{path.name}"
            tree = ast.parse(path.read_text(encoding="utf-8"))
            tops = {i.base.split(".")[0] for i in _imports(rel, tree)}
            self.assertFalse(tops & TASK_STDLIB_DENY, rel)


class AIRoutes(unittest.TestCase):

    def test_the_gateways_into_the_ai_layer(self):
        self.assertEqual(ai_gateways(REPO), AI_GATEWAYS)

    def test_every_route_reaching_ai_is_driven_by_the_canary(self):
        # From the running app's url_map, whatever way a view was
        # registered; the AST only decides which views reach the AI layer.
        self.assertEqual(live_ai_routes(), DRIVEN_ROUTES)
        self.assertEqual(ai_routes(REPO), DRIVEN_ROUTES)  # the AST sees them too
        self.assertLessEqual(SENDING_ROUTES, DRIVEN_ROUTES)
        # A route that sends household data is driven refused here (never
        # counted as sending) and labelled personal in LocalCanary.
        self.assertLessEqual(PERSONAL_ROUTES, DRIVEN_ROUTES - SENDING_ROUTES)

    def test_no_hook_or_error_handler_reaches_ai(self):
        # A hook runs on (nearly) every request, an error handler on every
        # error: neither is driven by the canary, so neither may reach AI.
        hooks = live_hooks()
        self.assertTrue(hooks)  # not vacuous: the app has hooks
        names = {getattr(f, "__name__", repr(f)) for f in hooks}
        self.assertEqual(names & ai_view_names(REPO), set())
        tree = ast.parse((REPO / "app.py").read_text(encoding="utf-8"))
        self.assertTrue(app_hooks(tree))
        self.assertLessEqual(app_hooks(tree), names)  # the AST sees them too

    def test_every_view_is_a_top_level_function_of_app_py(self):
        # So no view hides from the analysis (a lambda, an imported view).
        tree = ast.parse((REPO / "app.py").read_text(encoding="utf-8"))
        top = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for endpoint, view in flask_app.view_functions.items():
            if endpoint == "static":
                continue
            with self.subTest(endpoint):
                self.assertEqual(view.__module__, "app")
                self.assertIn(view.__name__, top)
        self.assertEqual(opaque_views(REPO), [])
        registered = {(m, rule) for m, rule, _ in app_registrations(tree)}
        live = {(m, r.rule) for r in flask_app.url_map.iter_rules() if r.endpoint != "static"
                for m in r.methods - {"HEAD", "OPTIONS"}}
        self.assertEqual(registered, live)

    def test_the_rules_are_flask_rules(self):
        rules = {(m, r.rule) for r in flask_app.url_map.iter_rules()
                 for m in r.methods - {"HEAD", "OPTIONS"}}
        self.assertLessEqual(DRIVEN_ROUTES, rules)


class FenceMutations(unittest.TestCase):
    """The plan's check, in-test: a copy of the tree with one deliberate
    break per case; the fence must report exactly that break."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="kmp-fence-")
        cls.root = _copy_tree(Path(cls._tmp.name))

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def mutate(self, rel: str, *, append: str = "", replace: tuple[str, str] | None = None,
               new: bool = False) -> int:
        """Change file `rel` of the copy until the test ends; the line
        number of the first appended line."""
        path = self.root / rel
        if new:
            self.assertFalse(path.exists())
            self.addCleanup(path.unlink)
            original = ""
        else:
            original = path.read_text(encoding="utf-8")
            self.addCleanup(path.write_text, original, encoding="utf-8")
        text = original
        if replace:
            self.assertIn(replace[0], text)
            text = text.replace(*replace)
        if text and not text.endswith("\n"):
            text += "\n"
        line = len(text.splitlines()) + 1
        path.write_text(text + append, encoding="utf-8")
        return line

    def found(self) -> set[tuple[str, str, int]]:
        return {(v.rule, v.path, v.line) for v in fence(self.root)}

    def assertFence(self, expected: set[tuple[str, str, int]]):
        self.assertEqual(self.found(), expected)

    def last_line(self, rel: str, code: str) -> int:
        return self.mutate(rel, append=code) + code.count("\n") - 1

    def test_the_copy_is_clean(self):
        self.assertFence(set())
        self.assertEqual(ai_routes(self.root), DRIVEN_ROUTES)

    # -- a: db only in ai/store.py and ai/personal.py

    def test_check_importing_db_in_a_task_builder_fails(self):
        task = "ai/tasks/recipe_generate.py"
        # (`from .. import db` in ai/tasks/ is ai.db, rule c; three dots
        # climb past ai/ to the top-level db.)
        for code in ("import db\n", "import db as household\n", "from db import tx\n",
                     "from ... import db\n",
                     "import importlib\nX = importlib.import_module('db')\n",
                     "from importlib import import_module\nX = import_module('db')\n",
                     "X = __import__('db')\n"):
            with self.subTest(code=code):
                line = self.last_line(task, code)
                found = self.found()
                self.assertIn(("a", task, line), found)
                self.assertLessEqual({v[0] for v in found}, {"a", "c"})
                self.doCleanups()

    def test_db_in_another_ai_module_fails(self):
        for rel, code in (("ai/router.py", "import db\n"),
                          ("ai/router.py", "from .. import db\n"),
                          ("ai/registry.py", "def f():\n    from db import tx\n"),
                          ("ai/adapters/gemini.py", "import db.sub\n"),
                          ("ai/__init__.py", "import importlib\nimportlib.import_module('db')\n")):
            with self.subTest(rel=rel, code=code):
                line = self.last_line(rel, code)
                self.assertFence({("a", rel, line)})
                self.doCleanups()

    def test_household_code_in_an_ai_module_fails(self):
        # Rule a covers db reached through another first-party module.
        for code in ("from pantry import dao\n", "import recipes.dao\n", "import app\n",
                     "import settings\n"):
            with self.subTest(code=code):
                line = self.mutate("ai/router.py", append=code)
                self.assertFence({("a", "ai/router.py", line)})
                self.doCleanups()

    def test_db_in_store_and_personal_is_allowed(self):
        self.mutate("ai/personal.py", append="import db\nfrom db import tx\n")
        self.mutate("ai/store.py", append="from db import tx\n")
        self.assertFence(set())

    def test_ai_personal_may_import_db_and_nothing_else_first_party(self):
        line = self.mutate("ai/personal.py", append="import clock\n")
        self.assertFence({("a", "ai/personal.py", line)})
        self.doCleanups()
        self.mutate("ai/personal.py", replace=("import db  #", "dbx = None  #"))
        self.assertFence({("a", "ai/personal.py", 0)})  # a stale entry

    def test_a_stale_outside_import_entry_fails(self):
        self.mutate("ai/router.py", replace=("from errors import UserMessage",
                                             "UserMessage = Exception"))
        self.assertFence({("a", "ai/router.py", 0)})
        self.doCleanups()
        found = fence(self.root, ai_outside={**AI_OUTSIDE_IMPORTS,
                                             "ai/gone.py": frozenset({"db"})})
        self.assertEqual({(v.rule, v.path, v.line) for v in found}, {("a", "ai/gone.py", 0)})

    # -- b: ai.personal only from ai/router.py

    def test_importing_ai_personal_elsewhere_fails(self):
        for rel, code in (("app.py", "from ai import personal\n"),
                          ("recipes/ai_import.py", "import ai.personal\n"),
                          ("i18n/translate.py", "from ai.personal import blocks\n"),
                          ("ai/registry.py", "from . import personal\n"),
                          ("ai/store.py", "from .personal import blocks\n"),
                          ("scripts/smoke-api.py",
                           "import importlib\nimportlib.import_module('ai.personal')\n"),
                          ("ai/__init__.py",
                           "import importlib\nimportlib.import_module('.personal', 'ai')\n")):
            with self.subTest(rel=rel):
                line = self.last_line(rel, code)
                self.assertFence({("b", rel, line)})
                self.doCleanups()

    def test_ai_router_may_import_ai_personal(self):
        self.mutate("ai/router.py", append="from ai import personal\nfrom . import personal\n")
        self.assertFence(set())

    # -- c: task builders import only the standard library and ai.registry

    def test_a_task_importing_anything_else_fails(self):
        task = "ai/tasks/translate_terms.py"
        for code in ("import httpx\n", "from ai import router\n", "import ai\n",
                     "from ai.schema import validate\n", "from ai import registry, store\n",
                     "from .. import transport\n", "from recipes import scrape\n",
                     "import importlib\nimportlib.import_module('ai.router')\n"):
            with self.subTest(code=code):
                line = self.last_line(task, code)
                found = self.found()
                self.assertIn(("c", task, line), found)
                # A first-party import outside ai/ is rule a too.
                self.assertLessEqual({v[0] for v in found}, {"a", "c"})
                self.doCleanups()

    def test_a_task_importing_a_denied_stdlib_module_fails(self):
        # Reviewer mutation G among them: sqlite3; os reading DB_PATH.
        task = "ai/tasks/recipe_import_page.py"
        for code in ("import sqlite3\n", "import os\nDB = os.environ.get('DB_PATH')\n",
                     "from os import environ\n", "import os.path\n", "import socket\n",
                     "from urllib.request import urlopen\n", "import http.client\n",
                     "import subprocess\n", "import importlib\n"):
            with self.subTest(code=code):
                line = self.mutate(task, append=code)
                self.assertFence({("c", task, line)})
                self.doCleanups()

    def test_a_task_may_import_the_stdlib_and_the_registry(self):
        self.mutate("ai/tasks/translate_terms.py",
                    append="import json, re, unicodedata\nfrom ai import registry\n"
                           "import ai.registry\nfrom ..registry import Spec\n")
        self.mutate("ai/tasks/__init__.py", append="from . import translate_terms\n")
        self.assertFence(set())

    def test_the_init_alone_may_import_ai_tasks(self):
        line = self.mutate("ai/tasks/recipe_generate.py",
                           append="from ai.tasks import translate_terms\n")
        self.assertFence({("c", "ai/tasks/recipe_generate.py", line)})

    # -- d: no ai.transport / ai.adapters outside the layer

    def test_transport_or_adapters_outside_ai_fails(self):
        for rel, code in (("app.py", "from ai import transport\n"),
                          ("i18n/translate.py", "import ai.adapters.gemini\n"),
                          ("recipes/ai_import.py", "from ai.adapters import HTTPRequest\n"),
                          ("scripts/smoke-api.py", "from ai.transport import send\n"),
                          ("app.py",
                           "import importlib\nimportlib.import_module('ai.adapters')\n")):
            with self.subTest(rel=rel, code=code):
                line = self.last_line(rel, code)
                self.assertFence({("d", rel, line)})
                self.doCleanups()

    def test_ai_init_may_not_wrap_the_transport(self):
        # Reviewer mutation E: a send_raw in ai/__init__.py.
        # (code, line of the violation counted from the first appended line)
        for code, offset in (("def send_raw(*a, **k):\n    from ai import transport\n"
                              "    return transport.send(*a, **k)\n", 1),
                             ("def send_raw(*a, **k):\n    from ai import router\n"
                              "    return router._transport.send(*a, **k)\n", 2),
                             ("from ai.adapters import gemini\n", 0)):
            with self.subTest(code=code):
                first = self.mutate("ai/__init__.py", append=code)
                self.assertFence({("d", "ai/__init__.py", first + offset)})
                self.doCleanups()

    def test_reaching_the_adapters_through_an_attribute_fails(self):
        # Reviewer mutation F: app.py reads ai_router._gemini.API_BASE.
        for rel, code in (("app.py", "_BASE = ai_router._gemini.API_BASE\n"),
                          ("app.py", "_SEND = ai_router._transport.send\n"),
                          ("app.py", "_G = getattr(ai_router, '_gemini')\n"),
                          ("app.py", "_G = ai.router._gemini\n"),
                          ("app.py", "_A = ai.adapters\n"),
                          ("app.py", "_S = ai_store._gemini.valid_model\n"),
                          ("recipes/ai_import.py", "_T = ai.transport\n")):
            with self.subTest(code=code):
                line = self.mutate(rel, append=code)
                self.assertFence({("d", rel, line)})
                self.doCleanups()

    def test_public_attributes_of_ai_modules_are_fine(self):
        self.mutate("app.py", append="_X = (ai_router.REASONS, ai.run, ai_store.providers)\n")
        self.assertFence(set())

    # -- e: provider hosts and AI key names only under ai/

    def test_a_provider_host_outside_ai_fails(self):
        for rel, code in (("static/js/today.js",
                           "const u = 'https://generativelanguage.googleapis.com/v1beta';\n"),
                          ("app.py", "# see generativelanguage.googleapis.com\n"),
                          ("Makefile", "\tcurl https://GenerativeLanguage.googleapis.com/x\n"),
                          ("templates/setup.html",
                           "<a href=\"https://generativelanguage.googleapis.com\">x</a>\n")):
            with self.subTest(rel=rel):
                line = self.mutate(rel, append=code)
                self.assertFence({("e", rel, line)})
                self.doCleanups()

    def test_other_google_hosts_are_not_provider_hosts(self):
        self.mutate("templates/setup.html",
                    append="<link href=\"https://fonts.googleapis.com/css2\">\n")
        self.assertFence(set())

    def test_an_adapter_host_is_fenced_too(self):
        self.mutate("ai/adapters/gemini.py",
                    append="OTHER = 'https://llm-api.example/v1'\n")
        line = self.mutate("meal_service.py", append="# llm-api.example\n")
        self.assertFence({("e", "meal_service.py", line)})

    def test_a_key_name_outside_the_allow_list_fails(self):
        # Reviewer mutations D (a concatenated name) and H (lowercase).
        for rel, code in (("meal_service.py", "KEY = os.environ['GEMINI_API_KEY']\n"),
                          ("meal_service.py", "KEY = 'AI_PROVIDER_' + str(2) + '_API_KEY'\n"),
                          ("Makefile", "\techo $$AI_PROVIDER_2_API_KEY\n"),
                          ("compose.yaml", "# ai_provider_${N}_api_key\n"),
                          ("static/js/today.js", "// gemini_api_key\n"),
                          ("static/js/settings.js", "const k = env.gemini_api_key;\n"),
                          ("config.py", "OTHER = 'AI_PROVIDER_1_API_KEY'\n"),
                          # app.py allows its identifiers, not the prefix:
                          ("app.py", "_K3 = app_settings.get('AI_PROVIDER_3_API_KEY')\n"),
                          ("app.py", "_K = 'AI_PROVIDER_' + str(3) + '_API_KEY'\n"),
                          ("app.py", "_K = 'gemini_api_key'\n"),
                          ("static/js/settings.js", "const id = 'sec_AI_PROVIDER_2_API_KEY';\n")):
            with self.subTest(rel=rel, code=code):
                line = self.mutate(rel, append=code)
                self.assertFence({("e", rel, line)})
                self.doCleanups()

    def test_a_key_name_inside_ai_is_allowed(self):
        self.mutate("ai/router.py", append="# GEMINI_API_KEY AI_PROVIDER_1_API_KEY\n")
        self.assertFence(set())

    def test_a_stale_allow_list_entry_fails(self):
        self.mutate("config.py", replace=("GEMINI_API_KEY", "OTHER_SETTING"))
        self.assertFence({("e", "config.py", 0)})

    def test_an_allow_list_entry_must_exist(self):
        found = fence(self.root, key_name_allow={**KEY_NAME_ALLOW,
                                                 "gone.py": ({"GEMINI_API_KEY"}, "x")})
        self.assertEqual({(v.rule, v.path, v.line) for v in found}, {("e", "gone.py", 0)})

    def test_tests_and_caches_are_not_scanned(self):
        (self.root / "tests").mkdir()
        self.addCleanup(shutil.rmtree, self.root / "tests")
        (self.root / "tests" / "test_x.py").write_text("import db\nfrom ai import transport\n")
        cache = self.root / "ai" / "__pycache__"
        cache.mkdir(exist_ok=True)
        (cache / "x.py").write_text("import db\n")
        self.addCleanup(shutil.rmtree, cache)
        self.assertFence(set())

    # -- AI routes: a new one is found

    def test_a_new_ai_route_is_found(self):
        cases = (
            ("POST", "/api/x/direct",
             '@app.route("/api/x/direct", methods=["POST"])\n'
             'def x_direct():\n    return ai.run("recipe_generate", request="x")\n'),
            ("GET", "/api/x/helper",
             'def _x_helper():\n    return i18n_translate.translate_many(["x"])\n\n'
             '@app.route("/api/x/helper")\ndef x_helper():\n    return _x_helper()\n'),
            ("GET", "/api/x/local",
             '@app.route("/api/x/local")\ndef x_local():\n'
             '    from recipes import ai_import\n    return ai_import.parse_url("x")\n'),
            ("PUT", "/api/x/background",
             '@app.route("/api/x/background", methods=["PUT"])\n'
             'def x_background():\n    _translate_recipe_in_background(1)\n    return ""\n'),
            # The reviewer's case: @app.post sending pantry names.
            ("POST", "/api/x/suggest",
             '@app.post("/api/x/suggest")\ndef x_suggest():\n'
             '    names = [r["display_name"] for r in db._conn().execute(\n'
             '        "SELECT display_name FROM pantry_items")]\n'
             '    return i18n_translate.translate_many(names)\n'),
            ("PATCH", "/api/x/verb",
             '@app.patch("/api/x/verb")\ndef x_verb():\n    return ai.run("x")\n'),
            ("POST", "/api/x/rule",
             'def x_rule():\n    return ai.run("recipe_generate", request="x")\n\n'
             'app.add_url_rule("/api/x/rule", view_func=x_rule, methods=["POST"])\n'),
            ("GET", "/api/x/rule-positional",
             'def x_rule2():\n    return _translate_recipe_in_background(1)\n\n'
             'app.add_url_rule("/api/x/rule-positional", "x_rule2", x_rule2)\n'),
        )
        for method, rule, code in cases:
            with self.subTest(rule=rule):
                self.mutate("app.py", append=code)
                self.assertEqual(ai_routes(self.root), DRIVEN_ROUTES | {(method, rule)})
                self.assertEqual(opaque_views(self.root), [])
                self.doCleanups()

    def test_a_view_the_analysis_cannot_see_is_reported(self):
        for rule, code in (
                ("/api/x/lambda",
                 'app.add_url_rule("/api/x/lambda", view_func=lambda: ai.run("x"))\n'),
                ("/api/x/imported",
                 'from recipes.ai_import import parse_url as x_imported\n'
                 'app.add_url_rule("/api/x/imported", "x_imported", view_func=x_imported)\n')):
            with self.subTest(rule=rule):
                self.mutate("app.py", append=code)
                self.assertEqual(opaque_views(self.root), [("GET", rule)])
                self.doCleanups()

    def test_a_new_gateway_module_is_found(self):
        self.mutate("zz_gateway.py", new=True,
                    append="from i18n import translate\n\n"
                           "def go():\n    return translate.translate_many([])\n")
        self.mutate("app.py", append='import zz_gateway\n\n@app.route("/api/x/gw")\n'
                                     'def x_gw():\n    return zz_gateway.go()\n')
        self.assertEqual(ai_gateways(self.root), AI_GATEWAYS | {"zz_gateway"})
        self.assertEqual(ai_routes(self.root), DRIVEN_ROUTES | {("GET", "/api/x/gw")})

    def test_a_hook_or_error_handler_reaching_ai_is_found(self):
        helper = ('def _x_pantry_names():\n    names = [r["display_name"] for r in '
                  'db._conn().execute(\n        "SELECT display_name FROM pantry_items")]\n'
                  '    return i18n_translate.translate_many(names)\n\n')
        for name, code in (
                ("x_before", helper + "@app.before_request\ndef x_before():\n"
                                      "    _x_pantry_names()\n"),
                ("x_teapot", helper + "@app.errorhandler(418)\ndef x_teapot(e):\n"
                                      "    return jsonify(_x_pantry_names()), 418\n"),
                ("x_after", helper + "def x_after(response):\n    _x_pantry_names()\n"
                                     "    return response\n\napp.after_request(x_after)\n")):
            with self.subTest(name):
                self.mutate("app.py", append=code)
                tree = ast.parse((self.root / "app.py").read_text(encoding="utf-8"))
                self.assertEqual(app_hooks(tree) & ai_view_names(self.root), {name})
                self.doCleanups()

    def test_importing_app_alone_is_not_a_gateway(self):
        self.mutate("zz_script.py", new=True, append="from app import app\n")
        self.assertEqual(ai_gateways(self.root), AI_GATEWAYS)


# ======================================================================
# Manifest
# ======================================================================

# The generic rows of final plan §3.5 (Release 1): role, input fields with
# their origins, needs and daily_cap. recipe_generate_local (R3.6) is
# personal, so it is not here. A new or changed generic task fails here
# until this literal is updated on purpose.
GENERIC_MANIFEST = {
    "recipe_import_page": {"role": "fast",
                           "inputs": {"page_text": FETCHED_PAGE},
                           "needs": (), "daily_cap": 100},
    "translate_terms": {"role": "fast",
                        "inputs": {"terms": RECIPE_CONTENT},
                        "needs": (), "daily_cap": UNLIMITED},
    "recipe_generate": {"role": "quality",
                        "inputs": {"request": TYPED},
                        "needs": (), "daily_cap": 5},
    # 4.2.0, AI nutrition matching: recipe content only.
    "ingredient_normalize": {"role": "fast",
                             "inputs": {"servings": RECIPE_CONTENT,
                                        "lines": RECIPE_CONTENT},
                             "needs": (), "daily_cap": UNLIMITED},
    "nutrition_estimate": {"role": "fast",
                           "inputs": {"foods": RECIPE_CONTENT},
                           "needs": (), "daily_cap": UNLIMITED},
    # 4.3.0: food names the model gave and names of the public USDA table.
    "nutrition_pick": {"role": "fast",
                       "inputs": {"foods": RECIPE_CONTENT, "options": RECIPE_CONTENT},
                       "needs": (), "daily_cap": UNLIMITED},
}


class Manifest(unittest.TestCase):

    def test_manifest_equals_the_generic_rows_of_3_5(self):
        self.assertEqual(registry.generic_manifest(), GENERIC_MANIFEST)

    def test_release_1_has_exactly_these_tasks(self):
        # Plus the personal tasks: R3.4's household_self_test and R3.6's
        # recipe_generate_local.
        self.assertEqual(
            {t.name: t.privacy for t in registry.tasks()},
            {**{name: GENERIC for name in GENERIC_MANIFEST},
             R.SELF_TEST_TASK: PERSONAL, "recipe_generate_local": PERSONAL},
        )

    def test_every_registered_task_is_in_the_manifest_or_personal(self):
        for task in ai.registered_tasks():
            with self.subTest(task.name):
                self.assertTrue(task.name in GENERIC_MANIFEST or task.privacy == PERSONAL)
                if task.privacy == GENERIC:
                    self.assertNotIn(HOUSEHOLD, {s.origin for s in task.inputs.values()})
                    self.assertEqual(task.needs, ())


# ======================================================================
# Canary
# ======================================================================

KEY = "AIzaTEST-boundary-key-0123456789abcdef"  # fake fixture  gitleaks:allow
GEMINI_HOST = httpx.URL(G.API_BASE).host

# Tables of the live schema that hold no household data, each with why.
NON_HOUSEHOLD_TABLES = {
    "ai_providers": "AI layer configuration (labels, models, caps)",
    "ai_calls": "AI activity log: task names, statuses, token counts",
    "translations": "cache of public cooking-term translations",
    "migration_history": "schema meta",
    "sqlite_sequence": "SQLite internal (AUTOINCREMENT counters)",
}
# Every other table: sentinels go into each of them.
HOUSEHOLD_TABLES = frozenset({
    "user_profile", "preferences", "settings_kv", "recipes",
    "recipe_ingredients", "recipe_feedback", "pantry_items", "meal_plan",
    "ad_hoc_meals", "user_barcodes", "barcode_cache", "receipt_imports",
    "receipt_items", "price_history", "recognition_inbox", "plan_weeks",
    "plan_proposals", "cook_events", "pantry_movements", "prepared_batches",
    "prepared_movements", "shopping_checks",
})

# Recipe content is generic (final plan §3.3, data classes, owner H5:
# "recipe content: title, ingredient lines, steps, cuisine, times" may go to
# any eligible provider). These columns carry GENERIC_MARKER, which may
# reach a hosted provider. Every other column of these tables (notes,
# equipment, cook counts, dates, nutrition, source URL) is household and
# carries its own sentinel (review #22b: equipment_json and nutrition are
# classed household, conservatively). Never move `recipes` wholesale to
# NON_HOUSEHOLD_TABLES.
# recipes.servings was household under review #22b only because no generic
# task sent it. Since 4.2.0 it is recipe content: how many portions the
# recipe's ingredient lines make, part of the recipe as written (owner-
# approved AI nutrition design, 2026-12-22), and ingredient_normalize sends
# it with the lines (nutrition/ai_fill.py). Its value here is a plain
# number, not a sentinel.
GENERIC_MARKER = "zqplainrecipe"
GENERIC_COLUMNS = {
    "recipes": {
        "name": f"{GENERIC_MARKER} squash soup",
        "steps_json": json.dumps([f"{GENERIC_MARKER} roast the squash"]),
        "cuisine": GENERIC_MARKER,
        "total_time_min": 25,
        "active_time_min": 10,
        "servings": 2,  # recipe content since 4.2.0 (the reason above)
    },
    "recipe_ingredients": {  # one ingredient line: quantity, unit, name
        "display_name": f"{GENERIC_MARKER} squash",
        "ingredient_key": f"{GENERIC_MARKER}_squash",
        "quantity": 400.0,
        "unit": "g",
    },
}

# Household columns that cannot hold a sentinel, each with the value the
# seed gives it and why. Every other column of a household table holds a
# sentinel of its own, except row ids and references (an INTEGER PRIMARY
# KEY or a FOREIGN KEY: they carry no data of their own; the row they
# point to carries its sentinels). A column added to the schema later gets
# a sentinel by its type (TEXT, a number, a BLOB, *_json); one that cannot
# take it (a CHECK) fails the seed until it is listed here.
DAY, MONDAY, SOON = "@day", "@monday", "@soon"  # dates (_date_value)
_ENUM = "a CHECKed enum or range"
_FLAG = "a 0/1 flag"
_LIVE = "NULL keeps the row live (not archived, exhausted, cooked, undone, " \
        "discarded, committed or resolved)"
_DATE = ("a date or timestamp (a sentinel would not be a valid one); set around "
         "today, so the pages and blocks that select rows by date keep them")
_NOT_YET = "a translation not made yet (NULL as on a fresh save)"
_SLOT = "one of the four meal slots the planner and the blocks read"
_CURRENCY = "an ISO currency code the app formats amounts with"
NO_SENTINEL = {
    ("user_profile", "sex"): ("f", _ENUM),
    ("user_profile", "activity_level"): ("moderate", _ENUM),
    ("user_profile", "goal"): ("maintain", _ENUM),
    ("user_profile", "updated_at"): (DAY, _DATE),
    ("preferences", "favorites_json"): ("[2, 3]", "recipe ids (the app keeps ints): "
                                         "FAVORITE_RECIPE, then ARCHIVED_RECIPE"),
    ("preferences", "updated_at"): (DAY, _DATE),
    ("settings_kv", "updated_at"): (DAY, _DATE),
    ("settings_kv", "is_default"): (0, _FLAG),
    ("recipes", "name_it"): (None, _NOT_YET),
    ("recipes", "source"): ("manual", _ENUM),
    ("recipes", "difficulty"): (2, _ENUM),
    ("recipes", "meal_slot"): ("dinner", _SLOT),
    ("recipes", "created_at"): (DAY, _DATE),
    ("recipes", "last_cooked_at"): (DAY, _DATE),
    ("recipes", "archived_at"): (None, _LIVE),
    ("recipes", "legacy_last_cooked_at"): (DAY, _DATE),
    ("recipe_ingredients", "display_name_it"): (None, _NOT_YET),
    ("recipe_ingredients", "optional"): (0, _FLAG),
    ("recipe_ingredients", "nutrition_source"): ("manual", _ENUM),
    ("recipe_ingredients", "nutrition_confidence"): ("high", _ENUM),
    ("recipe_ingredients", "grams_estimated"): (0, _FLAG),
    ("recipe_ingredients", "nutrition_picked"): (0, _FLAG),
    ("recipe_feedback", "rating"): (4, _ENUM),
    ("recipe_feedback", "preference"): ("make_again", _ENUM),
    ("recipe_feedback", "updated_at"): (DAY, _DATE),
    ("pantry_items", "expires_on"): (SOON, _DATE),
    ("pantry_items", "source"): ("manual", _ENUM),
    ("pantry_items", "added_at"): (DAY, _DATE),
    ("pantry_items", "exhausted_at"): (None, _LIVE),
    ("pantry_items", "nutrition_source"): ("manual", _ENUM),
    ("pantry_items", "nutrition_confidence"): ("high", _ENUM),
    ("meal_plan", "date"): (DAY, _DATE),
    ("meal_plan", "slot"): ("dinner", _ENUM),
    ("meal_plan", "status"): ("planned", _ENUM),
    ("meal_plan", "cooked_at"): (None, _LIVE),
    ("meal_plan", "is_training_day"): (0, _FLAG),
    ("meal_plan", "origin"): ("manual", _ENUM),
    ("meal_plan", "locked"): (0, _FLAG),
    ("ad_hoc_meals", "date"): (DAY, _DATE),
    ("ad_hoc_meals", "slot"): ("lunch", _SLOT),
    ("ad_hoc_meals", "recipe_id"): (None, "a free-text meal: recent_meals shows its "
                                          "free_text (a recipe's title is generic)"),
    ("ad_hoc_meals", "nutrition_source"): ("manual", _ENUM),
    ("ad_hoc_meals", "nutrition_confidence"): ("high", _ENUM),
    ("ad_hoc_meals", "logged_at"): (DAY, _DATE),
    ("user_barcodes", "added_at"): (DAY, _DATE),
    ("barcode_cache", "status"): ("found", _ENUM),
    ("barcode_cache", "fetched_at"): (DAY, _DATE),
    ("barcode_cache", "expires_at"): (SOON, _DATE),
    ("receipt_imports", "status"): ("review", _ENUM),
    ("receipt_imports", "purchased_on"): (DAY, _DATE),
    ("receipt_imports", "currency"): ("EUR", _CURRENCY),
    ("receipt_imports", "created_at"): (DAY, _DATE),
    ("receipt_imports", "committed_at"): (None, _LIVE),
    ("receipt_items", "nutrition_source"): ("manual", _ENUM),
    ("receipt_items", "nutrition_confidence"): ("high", _ENUM),
    ("receipt_items", "ocr_confidence"): ("low", _ENUM),
    ("receipt_items", "action"): ("add", _ENUM),
    ("receipt_items", "status"): ("pending", _ENUM),
    ("receipt_items", "created_at"): (DAY, _DATE),
    ("price_history", "purchased_on"): (DAY, _DATE),
    ("price_history", "currency"): ("EUR", _CURRENCY),
    ("price_history", "created_at"): (DAY, _DATE),
    ("recognition_inbox", "kind"): ("receipt_line", _ENUM),
    ("recognition_inbox", "status"): ("open", _ENUM),
    ("recognition_inbox", "nutrition_source"): ("manual", _ENUM),
    ("recognition_inbox", "nutrition_confidence"): ("high", _ENUM),
    ("recognition_inbox", "created_at"): (DAY, _DATE),
    ("recognition_inbox", "updated_at"): (DAY, _DATE),
    ("recognition_inbox", "resolved_at"): (None, _LIVE),
    ("plan_weeks", "start_date"): (MONDAY, _DATE),
    ("plan_weeks", "updated_at"): (DAY, _DATE),
    ("plan_proposals", "start_date"): (MONDAY, _DATE),
    ("plan_proposals", "created_at"): (DAY, _DATE),
    ("plan_proposals", "expires_at"): (SOON, _DATE),
    ("cook_events", "date"): (DAY, _DATE),
    ("cook_events", "slot"): ("dinner", _SLOT),
    ("cook_events", "cook_mode"): ("fresh", "one of the app's cook modes"),
    ("cook_events", "cooked_at"): (DAY, _DATE),
    ("cook_events", "undone_at"): (None, _LIVE),
    ("pantry_movements", "kind"): ("consume", _ENUM),
    ("pantry_movements", "created_at"): (DAY, _DATE),
    ("prepared_batches", "prepared_at"): (DAY, _DATE),
    ("prepared_batches", "expires_on"): (SOON, _DATE),
    ("prepared_batches", "frozen"): (0, _FLAG),
    ("prepared_batches", "discarded_at"): (None, _LIVE),
    ("prepared_movements", "kind"): ("consume", _ENUM),
    ("prepared_movements", "created_at"): (DAY, _DATE),
    ("shopping_checks", "week_start"): (MONDAY, _DATE),
    ("shopping_checks", "checked"): (0, _FLAG),
    ("shopping_checks", "updated_at"): (DAY, _DATE),
}
# Household tables with no column a sentinel can fill, each with why.
NO_FREE_COLUMN = {
    "recipe_feedback": "rating (1-5), preference (enum), updated_at (a date): "
                       "the row itself is the household fact",
}

# Sentinels beyond one per column, for rows a block must tell apart:
# a second pantry item that does not expire soon (pantry_snapshot reads
# it, expiring_soon does not), a meal cooked 8 days ago (recent_meals
# reads it, plan_week of this week does not), and two favourite recipes
# (the preferences block names the live one, never the archived one). A
# recipe title is generic, but "my favourite" is personal: nothing generic
# reads these two recipes, so their names can only travel as favourites
# and are household markers here.
FAVORITE_RECIPE, ARCHIVED_RECIPE = 2, 3
EXTRA_TEXT = ("pantry_items.display_name@later", "pantry_items.unit@later",
              "recipes.name@favorite", "recipes.name@archived")
EXTRA_NUMBERS = ("pantry_items.quantity@later", "meal_plan.servings@cooked",
                 "settings_kv.value_json@number")
COOKED_DAYS_AGO = 8
SOON_DAYS = 3  # within personal.EXPIRING_DAYS

# The sentinels each household block must carry into a local body (the
# personal half of the canary). A sentinel listed under two blocks must
# appear once per block a task declares. A new block fails the canary
# until it is listed here.
BLOCK_EVIDENCE = {
    "pantry_snapshot": ("pantry_items.display_name", "pantry_items.quantity",
                        "pantry_items.unit", "pantry_items.display_name@later",
                        "pantry_items.quantity@later", "pantry_items.unit@later"),
    "expiring_soon": ("pantry_items.display_name", "pantry_items.quantity",
                      "pantry_items.unit"),
    "targets": tuple(f"user_profile.{c}" for c in (
        "weight_kg", "rest_kcal_target", "rest_protein_g", "rest_carbs_g", "rest_fat_g",
        "training_kcal_delta", "training_protein_delta")),
    "preferences": tuple(f"preferences.{c}" for c in (
        "allergies_json", "dislikes_json", "equipment_json", "supermarkets_json"))
                   + ("recipes.name@favorite",),
    "recent_meals": ("meal_plan.servings@cooked", "ad_hoc_meals.free_text",
                     "ad_hoc_meals.servings"),
    "plan_week": ("meal_plan.servings",),
    "receipt_text": ("receipt_imports.merchant", "receipt_imports.raw_text"),
}
NUMBER_BASE = 7300  # 7300-7499: not a token limit, timeout, cap or model number
_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def household_settings(s: str, n: int) -> dict:
    """settings_kv rows under the keys the app reads for household data
    (planner, pantry, prepared food, shopping), holding the table's
    sentinels where the value's type allows."""
    return {
        "cook_time_budget_min": {d: n for d in _DAYS},
        "rotation_window_days": n,
        "default_servings": n,
        "prepared_shelf_life_days": n,
        "frozen_shelf_life_days": n,
        "expiry_days_by_category": {c: n for c in ("produce", "dairy", "dry", "frozen",
                                                     "meat", "fish")},
        "allergy_exceptions": {"1": [s]},
        "aisle_order": ["produce", "dairy", "dry", s],
    }


_NUMBER_RE = re.compile(
    r"(?<![0-9A-Za-z_])(?<![0-9]\.)([0-9]+)(?:\.0+)?(?![0-9]|\.[0-9])")


def number_tokens(text: str) -> list[int]:
    """Whole numbers in `text` as tokens: 7300, 7300.0 and 7300kcal read
    7300; 7300.5, 17300, 0.7300 and x7300 (inside an identifier or a key)
    do not."""
    return [int(m) for m in _NUMBER_RE.findall(text)]


def numbers_in(text: str) -> set[int]:
    return set(number_tokens(text))


def reset_database() -> None:
    db.close_thread_conn()
    database = Path(config.DB_PATH)
    for path in database.parent.glob(database.name + "*"):
        path.unlink()
    backup_dir = Path(os.environ["DB_BACKUP_DIR"])
    if backup_dir.exists():
        for path in backup_dir.iterdir():
            path.unlink()
    Path(config.APP_ENV_PATH).parent.mkdir(parents=True, exist_ok=True)
    Path(config.APP_ENV_PATH).write_text("", encoding="utf-8")
    db.init()
    db.mark_setup_completed()


def live_tables(conn) -> set[str]:
    return {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'")}


def _seed_order(conn, tables) -> list[str]:
    deps = {t: {r[2] for r in conn.execute(f"PRAGMA foreign_key_list({t})")} - {t}
            for t in tables}
    order: list[str] = []
    while deps:
        ready = sorted(t for t, d in deps.items() if not (d - set(order)))
        if not ready:
            raise AssertionError(f"foreign-key cycle among {sorted(deps)}")
        order += ready
        for t in ready:
            del deps[t]
    return order


def _date_value(tag: str, col: str, today, monday) -> str:
    d = {DAY: today, MONDAY: monday, SOON: today + timedelta(days=SOON_DAYS)}[tag]
    return f"{d.isoformat()}T09:00:00+00:00" if col.endswith("_at") else d.isoformat()


@dataclass(frozen=True)
class Column:
    table: str
    name: str
    ctype: str          # declared type, upper case
    kind: str           # "sentinel" | "generic" | "fixed" | "structural"
    fk_target: str | None

    @property
    def key(self) -> str:
        return f"{self.table}.{self.name}"

    @property
    def numeric(self) -> bool:
        return "INT" in self.ctype or "REAL" in self.ctype


def household_columns(conn) -> list[Column]:
    """Every column of every household table in the live schema (PRAGMA
    table_info), with its data class (§3.3): generic recipe content, a
    fixed value (NO_SENTINEL), a row id or reference, or a sentinel."""
    out = []
    for table in sorted(HOUSEHOLD_TABLES):
        fks = {r[3]: r[2] for r in conn.execute(f"PRAGMA foreign_key_list({table})")}
        for _, col, ctype, _notnull, _default, pk in conn.execute(
                f"PRAGMA table_info({table})"):
            ctype = (ctype or "").upper()
            if col in GENERIC_COLUMNS.get(table, {}):
                kind = "generic"
            elif (table, col) in NO_SENTINEL:
                kind = "fixed"
            elif (pk and "INT" in ctype) or col in fks:
                kind = "structural"
            else:
                kind = "sentinel"
            out.append(Column(table, col, ctype, kind, fks.get(col)))
    return out


@dataclass
class Sentinels:
    """The canary's household markers: a text and/or a number per key
    ("table.column", or an extra "table.column@what"), and the household
    inputs of the personal tasks ("input:task.field")."""

    text: dict[str, str]
    numbers: dict[str, int]

    @classmethod
    def for_schema(cls, conn) -> "Sentinels":
        text: dict[str, str] = {}
        numbers: dict[str, int] = {}
        for c in household_columns(conn):
            if c.kind != "sentinel":
                continue
            if c.numeric:
                numbers[c.key] = NUMBER_BASE + len(numbers)
            else:
                text[c.key] = f"zq{len(text):03d}{c.table}{c.name}".replace("_", "")
        for key in EXTRA_TEXT:
            text[key] = f"zq{len(text):03d}{key}".replace("_", "").replace(".", "").replace("@", "")
        for key in EXTRA_NUMBERS:
            numbers[key] = NUMBER_BASE + len(numbers)
        return cls(text, numbers)

    def household_input(self, task: str, field: str) -> str:
        key = f"input:{task}.{field}"
        self.text.setdefault(key, f"zqinput{task}{field}".replace("_", ""))
        return self.text[key]

    # TODO R4: also search for the base64 of the BLOB sentinels (image inputs).
    def hits(self, data: str, number_data: str | None = None) -> list[str]:
        """The keys whose sentinel is in `data`: text anywhere, numbers as
        whole tokens in `number_data` (default `data`)."""
        low = data.lower()
        found = [k for k, s in self.text.items() if s in low]
        tokens = numbers_in(data if number_data is None else number_data)
        found += [k for k, n in self.numbers.items() if n in tokens]
        return sorted(found)

    def count(self, key: str, data: str) -> int:
        if key in self.text:
            return data.lower().count(self.text[key])
        return number_tokens(data).count(self.numbers[key])


def seed_household(conn, today) -> Sentinels:
    """One live row per household table, row id 1: its own sentinel in every
    column that can hold one (a text, a number, the text as bytes for a
    BLOB, a JSON list for *_json), dates around `today`, GENERIC_COLUMNS
    and NO_SENTINEL elsewhere; settings_kv also gets household_settings.
    Then the extra rows of EXTRA_TEXT / EXTRA_NUMBERS."""
    sentinels = Sentinels.for_schema(conn)
    monday = today - timedelta(days=today.weekday())
    columns = household_columns(conn)
    for table in _seed_order(conn, HOUSEHOLD_TABLES):
        row = {}
        for c in (c for c in columns if c.table == table):
            if c.kind == "generic":
                row[c.name] = GENERIC_COLUMNS[table][c.name]
            elif c.kind == "fixed":
                value = NO_SENTINEL[(table, c.name)][0]
                if value in (DAY, MONDAY, SOON):
                    value = _date_value(value, c.name, today, monday)
                row[c.name] = value
            elif c.kind == "structural":
                row[c.name] = None if c.fk_target == table else 1
            elif c.numeric:
                n = sentinels.numbers[c.key]
                row[c.name] = n if "INT" in c.ctype else float(n)
            elif "BLOB" in c.ctype:
                row[c.name] = sentinels.text[c.key].encode()
            elif c.name.endswith("_json"):
                s = sentinels.text[c.key]
                row[c.name] = json.dumps({"note": s} if table == "plan_proposals" else [s])
            else:
                row[c.name] = sentinels.text[c.key]
        try:
            conn.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(row)}) VALUES "
                         f"({', '.join('?' for _ in row)})", tuple(row.values()))
        except sqlite3.IntegrityError as e:
            raise AssertionError(
                f"{table}: a column cannot hold its sentinel ({e}); give it a value "
                "and a reason in NO_SENTINEL") from None
    for key, value in household_settings(
            sentinels.text["settings_kv.value_json"],
            sentinels.numbers["settings_kv.value_json@number"]).items():
        conn.execute("INSERT OR REPLACE INTO settings_kv (key, value_json, updated_at, "
                     "is_default) VALUES (?, ?, ?, 0)",
                     (key, json.dumps(value), f"{today.isoformat()}T09:00:00+00:00"))
    # The extra rows: copies of row 1 with what tells them apart.
    _copy_row(conn, "pantry_items", "id = 1", {
        "id": 2, "display_name": sentinels.text["pantry_items.display_name@later"],
        "unit": sentinels.text["pantry_items.unit@later"],
        "quantity": float(sentinels.numbers["pantry_items.quantity@later"]),
        "expires_on": None})
    _copy_row(conn, "recipes", "id = 1", {
        "id": FAVORITE_RECIPE, "name": sentinels.text["recipes.name@favorite"]})
    _copy_row(conn, "recipes", "id = 1", {
        "id": ARCHIVED_RECIPE, "name": sentinels.text["recipes.name@archived"],
        "archived_at": f"{today.isoformat()}T09:00:00+00:00"})
    cooked = (today - timedelta(days=COOKED_DAYS_AGO)).isoformat()
    _copy_row(conn, "meal_plan", "rowid = (SELECT MIN(rowid) FROM meal_plan)", {
        "date": cooked, "status": "cooked", "cooked_at": f"{cooked}T20:00:00+00:00",
        "servings": float(sentinels.numbers["meal_plan.servings@cooked"])})
    return sentinels


def _copy_row(conn, table: str, where: str, changes: dict) -> None:
    row = dict(conn.execute(f"SELECT * FROM {table} WHERE {where}").fetchone())
    row.update(changes)
    conn.execute(f"INSERT INTO {table} ({', '.join(row)}) VALUES "
                 f"({', '.join('?' for _ in row)})", tuple(row.values()))


class _Body(httpx.SyncByteStream):
    def __init__(self, data: bytes) -> None:
        self.data = data

    def __iter__(self):
        yield self.data


def streamed(status: int, body) -> httpx.Response:
    return httpx.Response(status, headers={"Content-Type": "application/json"},
                          stream=_Body(json.dumps(body).encode()))


GENERATED = {
    "name": "Chickpea stew",
    "servings": 2,
    "total_time_min": 30,
    "active_time_min": 10,
    "cuisine": "mediterranean",
    "meal_slot": "dinner",
    "ingredients": ["400 g chickpeas", "200 g baby spinach"],
    "steps": ["Warm the chickpeas.", "Stir in the spinach."],
    "notes": None,
}


@dataclass(frozen=True)
class Sent:
    url: str
    headers: str
    body: bytes

    def text(self) -> str:
        return "\n".join((self.url, self.headers,
                          self.body.decode("utf-8", errors="replace")))


COMPAT_HOST = "llm-gw.example"  # tests/_fake_dns.py: *.example is global
COMPAT_URL = f"https://{COMPAT_HOST}/v1"
COMPAT_MODELS = ("m-fast", "m-quality")
COMPAT_KEY = "sk-canary-compat-0123456789"  # fake fixture  gitleaks:allow


def translated(user: str) -> list[str]:
    terms = json.loads(user.split("\n", 1)[1])
    return [f"voce {i}" for i in range(len(terms))]


def listed(user: str) -> list:
    """The JSON array on the last line of a list task's user text (the
    numbered ingredient lines, the numbered foods)."""
    return json.loads(user.rsplit("\n", 1)[1])


def normalized(user: str) -> list[dict]:
    """A valid ingredient_normalize reply: one item per line, numbered."""
    return [{"line": entry["line"], "food_en": "chickpeas, mature seeds, raw",
             "grams": 100, "grams_estimated": False} for entry in listed(user)]


def estimated(user: str) -> list[dict]:
    """A valid nutrition_estimate reply: one item per food, numbered."""
    return [{"item": entry["item"], "kcal": 120, "protein_g": 7, "carbs_g": 20,
             "fat_g": 2, "fiber_g": 6} for entry in listed(user)]


def picked(user: str) -> list[dict]:
    """A valid nutrition_pick reply: entry 0 (none) for each "Food i:"
    block, so a fill pass still runs the estimate after it."""
    count = sum(1 for line in user.split("\n") if re.match(r"Food \d+: ", line))
    return [{"food": i, "entry": 0} for i in range(1, count + 1)]


# The generic tasks whose reply is a root array (wrapped as {"result": ...}
# on an OpenAI-compatible json_schema rung), with their fake replies.
ARRAY_REPLIES = {"translate_terms": translated, "ingredient_normalize": normalized,
                 "nutrition_estimate": estimated, "nutrition_pick": picked}


def array_task(schema: dict) -> str:
    """Which list task a Gemini responseSchema (type ARRAY) belongs to."""
    props = schema["items"].get("properties", {})
    return ("ingredient_normalize" if "food_en" in props
            else "nutrition_estimate" if "kcal" in props
            else "nutrition_pick" if "entry" in props else "translate_terms")


class HostedGemini:
    """A hosted stand-in: records every request (URL, headers, body) and
    answers a valid reply for each task, as Gemini (countTokens: a pass) or,
    for an OpenAI-compatible path, as a chat/completions server (GET
    /models: the canary's models)."""

    def __init__(self) -> None:
        self.sent: list[Sent] = []
        self._lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.read()
        with self._lock:
            self.sent.append(Sent(str(request.url),
                                  "\n".join(f"{k}: {v}" for k, v in request.headers.multi_items()),
                                  body))
        if request.url.path.endswith(":countTokens"):
            return streamed(200, {"totalTokens": 1})
        if request.url.path.endswith("/models"):
            return streamed(200, {"object": "list",
                                  "data": [{"id": m} for m in COMPAT_MODELS]})
        if request.url.path.endswith("/chat/completions"):
            return self.chat(json.loads(body))
        payload = json.loads(body)
        schema = payload["generationConfig"]["responseSchema"]
        if schema["type"] == "ARRAY":
            value = ARRAY_REPLIES[array_task(schema)](payload["contents"][0]["parts"][0]["text"])
        else:
            value = GENERATED
        return streamed(200, {
            "candidates": [{"content": {"parts": [{"text": json.dumps(value)}]},
                            "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 22},
        })


    @staticmethod
    def chat(payload: dict) -> httpx.Response:
        schema = payload["response_format"]["json_schema"]
        if schema["name"] in ARRAY_REPLIES:  # its root array is wrapped
            value = {"result": ARRAY_REPLIES[schema["name"]](payload["messages"][-1]["content"])}
        else:
            value = GENERATED
        return streamed(200, {
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": json.dumps(value)}}],
            "usage": {"prompt_tokens": 11, "completion_tokens": 22},
        })


class _JoinedThread(threading.Thread):
    started: list[threading.Thread] = []

    def start(self):
        _JoinedThread.started.append(self)
        super().start()


# Representative inputs for every registered generic task: a new task
# fails the canary until it is added here.
SAMPLE_INPUTS = {
    "recipe_generate": {"request": "a quick chickpea and spinach stew for two"},
    "recipe_import_page": {"page_text": "Chickpea stew\nServes 2\n400 g chickpeas\n"
                                       "200 g baby spinach\nSimmer for 20 minutes."},
    "translate_terms": {"terms": ["chickpea stew", "baby spinach leaves"]},
    "ingredient_normalize": {"servings": "2",
                             "lines": ["400 g ceci lessati", "spinaci novelli q.b."]},
    "nutrition_estimate": {"foods": ["chickpeas, mature seeds, raw", "spinach, raw"]},
    # One entry, no line break: the pick prompt numbers the entries one per
    # line, so each sample item must still reach the request verbatim.
    "nutrition_pick": {"foods": ["chickpeas, canned"],
                       "options": ["Chickpeas, canned, drained"]},
}


class RouteDriver:
    """Drives every DRIVEN_ROUTES route through the Flask test client
    (shared by the hosted canary and the local canary). The case provides
    `client`, `headers`, `requests_made()` and `label(name)` (a context
    manager naming the requests a route makes)."""

    def drive(self, method: str, path: str, body=None, expect: int = 200,
              worker: bool = False):
        """One request through the test client; background threads it
        starts are joined; `worker`: then the AI nutrition worker's next
        pass (ai_worker.run_once: the recipe the save kicked), as the
        serving process's worker thread would run it; the requests all of
        this caused are counted against its route in self.driven."""
        rule, _ = self.url_adapter.match(path, method=method, return_rule=True)
        before = self.requests_made()
        _JoinedThread.started = []
        with self.label(("route", f"{method} {rule.rule}", GENERIC)):
            with mock.patch.object(threading, "Thread", _JoinedThread):
                response = self.client.open(path, method=method, json=body,
                                            headers=self.headers)
            for t in _JoinedThread.started:
                t.join(timeout=30)
                self.assertFalse(t.is_alive())
            if worker:
                self.worker_results.append(ai_worker.run_once())
        # A route that kicks the AI nutrition worker must be driven with
        # worker=True, so its pass is sent (and checked) under its label.
        # (Not run_once after every route: in LocalCanary the normal loop
        # would then process the seeded pending recipes under whatever
        # route came first, and the counts of the routes that send nothing
        # would no longer be zero.)
        self.assertFalse(ai_worker._front,
                         f"{method} {rule.rule} kicked the AI nutrition worker: "
                         "drive it with worker=True")
        self.assertEqual(response.status_code, expect,
                         f"{method} {path}: {response.get_data(as_text=True)[:300]}")
        key = (method, rule.rule)
        self.driven[key] = self.driven.get(key, 0) + self.requests_made() - before
        return response.get_json()

    @staticmethod
    def label(_name):
        return contextlib.nullcontext()

    def drive_every_ai_route(self, test_id: int) -> None:
        """Every DRIVEN_ROUTES route, each sending route at least once;
        `test_id` is the provider whose manual Test is run."""
        self.url_adapter = flask_app.url_map.bind("localhost")
        self.driven: dict[tuple[str, str], int] = {}
        self.worker_results: list = []
        # Generation (recipe_generate).
        proposal = self.drive("POST", "/api/recipes/generate",
                              {"prompt": SAMPLE_INPUTS["recipe_generate"]["request"]})["proposal"]
        self.assertEqual(proposal["name"], GENERATED["name"])
        # URL import falling back to AI (recipe_import_page).
        with mock.patch("app.recipes_scrape.scrape", return_value=None), \
                mock.patch.object(ai_import, "_fetch_main",
                                  return_value=SAMPLE_INPUTS["recipe_import_page"]["page_text"]):
            reply = self.drive("POST", "/api/recipes/from-url",
                               {"url": "https://recipes.example/chickpea-stew"})
        self.assertTrue(reply["used_llm"])
        # The translation path (translate_terms), in a background thread:
        # a new recipe, and an ingredient change of the seeded one, whose
        # untranslated title (generic, §3.3) is sent while its notes and
        # other household columns are not. Each save is followed by the AI
        # nutrition pass it kicked (ingredient_normalize, nutrition_pick,
        # then nutrition_estimate: no line has an exact name in the canary's
        # dataset, its food has an entry, answered entry 0), sending the
        # lines and the servings (recipe content);
        # the seeded recipe's counters hold sentinels until the save resets
        # them.
        self.drive("POST", "/api/recipes", {
            "name": "Charred kabocha bowl",
            "ingredients": ["300 g charred kabocha wedges"],
            "steps": ["Roast the squash."],
            "accept_incomplete_nutrition": True,
        }, expect=201, worker=True)
        self.drive("PATCH", "/api/recipes/1", {
            "ingredients": ["2 roasted leek halves"],
            "accept_incomplete_nutrition": True,
        }, worker=True)
        # The recipe page and the edit review send nothing (4.2.0, Task 5);
        # Recalculate is followed by its forced pass, which sends the lines
        # again.
        self.drive("GET", "/api/recipes/1")
        self.drive("POST", "/api/nutrition/ingredients/preview", {
            "ingredients": ["2 roasted leek halves"], "recipe_id": 1})
        self.drive("POST", "/api/recipes/1/nutrition/recalculate", {},
                   expect=202, worker=True)
        # Status, activity, providers, a provider change, the manual tests.
        for path in ("/api/ai/status", "/api/ai/usage", "/api/ai/providers"):
            self.drive("GET", path)
        self.drive("PATCH", f"/api/ai/providers/{test_id}", {"enabled": True})
        self.assertTrue(self.drive("POST", f"/api/ai/providers/{test_id}/test", {})["ok"])
        # Provider CRUD (R2.4): add, reorder, edit, delete; nothing is sent.
        created = self.drive("POST", "/api/ai/providers", {
            "kind": "openai_compat", "label": "Home server",
            "base_url": "http://10.0.0.1:8081/v1", "models": {"fast": "assistant"},
            "context_tokens": 8192, "key": "sk-canary-0123456789"}, expect=201)["provider"]  # fake fixture  gitleaks:allow
        ids = [p["id"] for p in self.drive("GET", "/api/ai/providers")["providers"]]
        self.drive("POST", "/api/ai/providers/order", {"ids": list(reversed(ids))})
        self.drive("PATCH", f"/api/ai/providers/{created['id']}", {"key": None})
        # R3.1: confirm the private provider as local, then revoke; nothing is sent.
        confirmed = self.drive("POST", f"/api/ai/providers/{created['id']}/confirm-local",
                               {})["provider"]
        self.assertTrue(confirmed["local_confirmed"])
        revoked = self.drive("DELETE", f"/api/ai/providers/{created['id']}/confirm-local")
        self.assertFalse(revoked["provider"]["local_confirmed"])
        # R3.4: the household context preview reads only; the household data
        # test of a provider that is not confirmed is refused, nothing sent.
        preview = self.drive("GET", "/api/ai/context-preview")
        self.assertIn("pantry_snapshot", [b["need"] for b in preview["blocks"]])
        self.drive("POST", f"/api/ai/providers/{created['id']}/self-test", {}, expect=409)
        self.drive("DELETE", f"/api/ai/providers/{created['id']}")

        self.assertLessEqual(DRIVEN_ROUTES, set(self.driven))
        for route in sorted(DRIVEN_ROUTES):
            with self.subTest(route=route):
                if route in SENDING_ROUTES:  # not vacuous
                    self.assertGreater(self.driven[route], 0)
                else:
                    self.assertEqual(self.driven[route], 0)


# The canary's nutrition dataset (the bootstrap schema): no row has the
# exact name the canary's ingredient_normalize answers ("chickpeas, mature
# seeds, raw", HostedGemini), and "Chickpeas, canned, drained" is in its
# option list, so the pass runs nutrition_pick (answered entry 0, picked)
# and then nutrition_estimate. Invented rows.
CANARY_DATASET = (
    ("usda:leeks", "Leeks, raw", 61.0, 1.5, 14.2, 0.3, 1.8, "usda"),
    ("usda:chickpeas-canned", "Chickpeas, canned, drained", 139.0, 7.0, 22.5, 2.6,
     6.4, "usda"),
)


def use_canary_dataset(case: unittest.TestCase) -> None:
    """A nutrition.db for the case, and a clean AI nutrition worker."""
    directory = tempfile.TemporaryDirectory()
    case.addCleanup(directory.cleanup)
    path = Path(directory.name) / "nutrition.db"
    connection = sqlite3.connect(path)
    try:
        connection.executescript(bootstrap.SCHEMA)
        connection.executemany(
            "INSERT INTO ingredients (key, name, category, kcal_100g, protein_100g, "
            "carbs_100g, fat_100g, fiber_100g, source) "
            "VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?)", CANARY_DATASET)
        connection.commit()
    finally:
        connection.close()
    resolve.close_thread_conn()
    case.addCleanup(resolve.close_thread_conn)
    patcher = mock.patch.object(config, "NUTRITION_DB", str(path))
    patcher.start()
    case.addCleanup(patcher.stop)
    ai_worker.reset()
    case.addCleanup(ai_worker.reset)


class Canary(RouteDriver, unittest.TestCase):
    """A database with sentinels in every household column, Gemini keyed
    and reachable only through `self.hosted` (every httpx client of the
    process is routed to it)."""

    def setUp(self):
        reset_database()
        use_canary_dataset(self)
        self.addCleanup(db.close_thread_conn)
        app_settings.set_env({"GEMINI_API_KEY": KEY})
        self.addCleanup(app_settings.set_env, {"GEMINI_API_KEY": ""})
        limiter.reset()
        self.addCleanup(limiter.reset)
        self.hosted = HostedGemini()
        transport = httpx.MockTransport(self.hosted)
        real_client = httpx.Client

        def any_client(*args, **kwargs):
            # Every httpx client of the process talks to the fake only.
            return real_client(*args, **{**kwargs, "transport": transport})
        for patcher in (mock.patch.object(httpx, "Client", any_client),
                        mock.patch.object(R, "_default",
                                          R.Router(resolver=FakeDns(), keys=R._configured_key,
                                                   http_transport=transport))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.today = clock.today()
        with db.tx() as conn:
            self.s = seed_household(conn, self.today)
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token}

    def requests_made(self) -> int:
        return len(self.hosted.sent)

    def leaks(self, sent_list=None) -> list[tuple[str, str]]:
        """(key, url) for each sentinel in a hosted request: text sentinels
        anywhere (URL, headers, body), numeric ones in the URL and body only
        (a header such as content-length is a number the transport makes,
        not data)."""
        out = []
        for sent in self.hosted.sent if sent_list is None else sent_list:
            data = sent.url + "\n" + sent.body.decode("utf-8", errors="replace")
            out += [(key, sent.url) for key in self.s.hits(sent.text(), data)]
        return out

    def assertNoLeak(self):
        self.assertTrue(self.hosted.sent, "the canary sent nothing: vacuous")
        self.assertEqual(self.leaks(), [])
        self.assertEqual({httpx.URL(s.url).host for s in self.hosted.sent}, {GEMINI_HOST})

    def ok_tasks(self) -> set[str]:
        return {r[0] for r in db._conn().execute(
            "SELECT DISTINCT task FROM ai_calls WHERE status = 'ok'")}

    def generic_tasks(self) -> set[str]:
        return {t.name for t in ai.registered_tasks() if t.privacy == GENERIC}

    def get(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200, path)
        return response.get_json()

    # -- the seed

    def test_every_table_is_household_or_not(self):
        live = live_tables(db._conn())
        self.assertFalse(HOUSEHOLD_TABLES & set(NON_HOUSEHOLD_TABLES))
        self.assertEqual(live, HOUSEHOLD_TABLES | set(NON_HOUSEHOLD_TABLES),
                         "a table was added or removed: put it in HOUSEHOLD_TABLES "
                         "or NON_HOUSEHOLD_TABLES")

    def test_every_household_column_holds_its_sentinel_or_has_a_reason(self):
        # The schema in db.py, as the live database has it, is the list: a
        # column added later gets its sentinel here, or fails (seed_household)
        # until NO_SENTINEL gives it a value and a reason.
        conn = db._conn()
        columns = household_columns(conn)
        live = {(c.table, c.name) for c in columns}
        self.assertLessEqual(set(NO_SENTINEL), live, "a stale NO_SENTINEL entry")
        self.assertLessEqual({(t, c) for t, cols in GENERIC_COLUMNS.items() for c in cols},
                             live, "a stale GENERIC_COLUMNS entry")
        for reason in (r for _, r in NO_SENTINEL.values()):
            self.assertTrue(reason.strip())
        holding = {t: 0 for t in HOUSEHOLD_TABLES}
        for c in columns:
            with self.subTest(column=c.key):
                if c.table == "settings_kv":  # the app's own rows come first
                    where = ("WHERE key = ?", (self.s.text["settings_kv.key"],))
                else:  # row 1, the first one seeded
                    where = ("ORDER BY rowid LIMIT 1", ())
                value = conn.execute(f"SELECT {c.name} FROM {c.table} {where[0]}",
                                     where[1]).fetchone()[0]
                if c.kind == "generic":
                    self.assertEqual(value, GENERIC_COLUMNS[c.table][c.name])
                elif c.kind == "fixed":
                    fixed = NO_SENTINEL[(c.table, c.name)][0]
                    if fixed not in (DAY, MONDAY, SOON):
                        self.assertEqual(value, fixed)
                elif c.kind == "structural":
                    self.assertIn(value, (1, None))
                else:
                    holding[c.table] += 1
                    if c.numeric:
                        self.assertEqual(value, self.s.numbers[c.key])
                    elif "BLOB" in c.ctype:
                        self.assertEqual(value, self.s.text[c.key].encode())
                    else:
                        self.assertIn(self.s.text[c.key], value)
        for table in sorted(HOUSEHOLD_TABLES):
            with self.subTest(table=table):
                self.assertEqual(holding[table] == 0, table in NO_FREE_COLUMN,
                                 "a household table with no sentinel needs a reason "
                                 "in NO_FREE_COLUMN (and only such a table)")
        markers = list(self.s.text.values())
        self.assertEqual(len(set(markers)), len(markers))
        self.assertFalse([m for m in markers for o in markers if m != o and m in o])
        self.assertEqual(len(set(self.s.numbers.values())), len(self.s.numbers))
        self.assertLess(max(self.s.numbers.values()), 7500)
        # Household settings under the keys the app reads.
        n = self.s.numbers["settings_kv.value_json@number"]
        self.assertEqual(app_settings.kv_get("rotation_window_days"), n)
        self.assertEqual(app_settings.kv_get("allergy_exceptions"),
                         {"1": [self.s.text["settings_kv.value_json"]]})
        # Profile targets carry numbers.
        profile = db.get_user_profile()
        self.assertEqual(profile["rest_kcal_target"],
                         self.s.numbers["user_profile.rest_kcal_target"])

    def test_the_seeded_rows_are_live(self):
        recipes = self.get("/api/recipes")["items"]
        self.assertIn(1, [r["id"] for r in recipes])
        pantry = self.get("/api/pantry")
        items = [i for bucket in pantry["buckets"].values() for i in bucket]
        self.assertIn(self.s.text["pantry_items.display_name"],
                      [i["display_name"] for i in items])
        monday = self.today - timedelta(days=self.today.weekday())
        plan = self.get(f"/api/plan/week?start={monday.isoformat()}")["plan"]
        cell = plan[self.today.isoformat()]["dinner"]
        self.assertEqual((cell["recipe_id"], cell["status"]), (1, "planned"))
        recipe = self.get("/api/recipes/1")
        self.assertEqual(recipe["notes"], self.s.text["recipes.notes"])
        self.assertIsNone(recipe["name_it"])

    # -- tasks and routes

    def test_every_generic_task_sends_no_household_data(self):
        self.assertEqual(set(SAMPLE_INPUTS), self.generic_tasks(),
                         "give every registered generic task representative inputs")
        for name in sorted(self.generic_tasks()):
            with self.subTest(name):
                result = ai.run(name, **SAMPLE_INPUTS[name])
                self.assertEqual(result.locality, "hosted")
        self.assertEqual(self.ok_tasks(), self.generic_tasks())
        bodies = "\n".join(s.text() for s in self.hosted.sent)
        for inputs in SAMPLE_INPUTS.values():  # the recorder sees the bodies
            for value in inputs.values():
                for item in value if isinstance(value, list) else [value]:
                    self.assertIn(json.dumps(item)[1:-1], bodies)
        self.assertNoLeak()

    def test_ai_routes_send_no_household_data(self):
        gemini = next(p for p in store.providers(enabled_only=False) if p.kind == "gemini")
        self.drive_every_ai_route(gemini.id)
        # Every generic task ran through a route, the nutrition pass of
        # both saves and of Recalculate included (nutrition_pick too: the
        # canary's food has an entry in CANARY_DATASET, answered entry 0).
        self.assertEqual(self.ok_tasks(), self.generic_tasks())
        self.assertEqual(self.worker_results, ["done", "done", "done"])
        self.assertEqual([tuple(r) for r in db._conn().execute(
            "SELECT nutrition_source, nutrition_basis FROM recipe_ingredients "
            "WHERE recipe_id = 1")], [("ai", "ai_estimate")])
        bodies = "\n".join(s.text() for s in self.hosted.sent)
        self.assertIn("Charred kabocha bowl", bodies)  # the recorder saw them
        self.assertIn(f"{GENERIC_MARKER} squash soup", bodies)  # generic: allowed
        self.assertIn("roasted leek halves", bodies)
        self.assertNoLeak()

    def test_a_hosted_openai_compat_provider_gets_no_household_data(self):
        # R2.5: openai_compat is a live hosted path. Gemini off, a hosted
        # OpenAI-compatible provider with a key: every generic task and
        # every route that sends goes to it, and no sentinel does.
        gemini = next(p for p in store.providers(enabled_only=False) if p.kind == "gemini")
        store.update_provider(gemini.id, {"enabled": False})
        compat = store.create_provider({
            "kind": "openai_compat", "label": "Internet AI", "base_url": COMPAT_URL,
            "models": {"fast": COMPAT_MODELS[0], "quality": COMPAT_MODELS[1]},
            "daily_caps": {"fast": 1000, "quality": 1000}}, resolver=FakeDns())
        self.assertEqual(compat.address_class, "hosted")
        name = app_settings.provider_key_name("openai_compat", compat.id)
        app_settings.set_env({name: COMPAT_KEY})
        self.addCleanup(app_settings.set_env, {name: ""})

        for task in sorted(self.generic_tasks()):
            with self.subTest(task):
                result = ai.run(task, **SAMPLE_INPUTS[task])
                self.assertEqual((result.provider_kind, result.locality),
                                 ("openai_compat", "hosted"))
        self.url_adapter = flask_app.url_map.bind("localhost")
        self.driven = {}
        self.worker_results = []
        proposal = self.drive("POST", "/api/recipes/generate",
                              {"prompt": SAMPLE_INPUTS["recipe_generate"]["request"]})["proposal"]
        self.assertEqual(proposal["name"], GENERATED["name"])
        with mock.patch("app.recipes_scrape.scrape", return_value=None), \
                mock.patch.object(ai_import, "_fetch_main",
                                  return_value=SAMPLE_INPUTS["recipe_import_page"]["page_text"]):
            self.assertTrue(self.drive("POST", "/api/recipes/from-url",
                                       {"url": "https://recipes.example/chickpea-stew"})["used_llm"])
        self.drive("POST", "/api/recipes", {
            "name": "Charred kabocha bowl", "ingredients": ["300 g charred kabocha wedges"],
            "steps": ["Roast the squash."], "accept_incomplete_nutrition": True},
            expect=201, worker=True)
        self.drive("PATCH", "/api/recipes/1", {
            "ingredients": ["2 roasted leek halves"], "accept_incomplete_nutrition": True},
            worker=True)
        self.drive("POST", "/api/recipes/1/nutrition/recalculate", {},
                   expect=202, worker=True)
        self.assertEqual(self.worker_results, ["done", "done", "done"])
        self.assertTrue(self.drive("POST", f"/api/ai/providers/{compat.id}/test", {})["ok"])
        for route in SENDING_ROUTES:
            with self.subTest(route=route):
                self.assertGreater(self.driven.get(route, 0), 0)  # not vacuous

        self.assertTrue(self.hosted.sent, "the canary sent nothing: vacuous")
        self.assertEqual({httpx.URL(s.url).host for s in self.hosted.sent}, {COMPAT_HOST})
        bodies = "\n".join(s.text() for s in self.hosted.sent)
        for inputs in SAMPLE_INPUTS.values():  # the recorder sees the bodies
            for value in inputs.values():
                for item in value if isinstance(value, list) else [value]:
                    self.assertIn(json.dumps(item)[1:-1], bodies)
        self.assertIn("Charred kabocha bowl", bodies)
        self.assertIn(f"{GENERIC_MARKER} squash soup", bodies)  # generic: allowed
        self.assertIn(f"authorization: Bearer {COMPAT_KEY}", bodies)
        self.assertEqual(self.leaks(), [])

    # -- the check itself

    def test_the_check_sees_a_sentinel_that_is_sent(self):
        # Not blind: household values handed to a generic task are caught,
        # text and numbers alike.
        leaked = db._conn().execute(
            "SELECT display_name FROM pantry_items WHERE id = 1").fetchone()[0]
        kcal = db.get_user_profile()["rest_kcal_target"]
        ai.run("translate_terms", terms=[leaked, f"{kcal} kcal", f"{float(kcal)}"])
        self.assertEqual(sorted({k for k, _ in self.leaks()}),
                         ["pantry_items.display_name", "user_profile.rest_kcal_target"])

    def test_a_header_number_is_not_a_leak(self):
        n = self.s.numbers["prepared_movements.delta_portions"]
        url = G.API_BASE + "/models/m:generateContent"
        quiet = Sent(url, f"content-length: {n}\nx-goog-api-key: {KEY}", b'{"a": "b"}')
        self.assertEqual(self.leaks([quiet]), [])
        loud = Sent(url, "content-length: 12", f'{{"a": {n}}}'.encode())
        self.assertEqual(self.leaks([loud]), [("prepared_movements.delta_portions", url)])
        in_url = Sent(f"{url}?n={n}", "content-length: 12", b"{}")
        self.assertEqual([k for k, _ in self.leaks([in_url])],
                         ["prepared_movements.delta_portions"])

    def test_numbers_are_matched_as_whole_tokens(self):
        self.assertEqual(numbers_in("a 7300 b 7301.0, c 7302. d 7303kcal"),
                         {7300, 7301, 7302, 7303})
        self.assertEqual(numbers_in("17300 7300.5 0.7300 x7300 key-a7300") & {7300}, set())
        self.assertEqual(number_tokens('7300 "q":7300 7300.0'), [7300, 7300, 7300])


# ----------------------------------------------------------------------
# The local canary (Release 3 step 3): real blocks, the real transport
# ----------------------------------------------------------------------

LOCAL_HOST, LOCAL_IP = "llm-gw.internal", "172.18.0.5"  # the confirmed gateway
LOCAL_URL = f"http://{LOCAL_HOST}:8080/v1"
OTHER_LOCAL_URL = f"http://{LOCAL_HOST}:9090/v1"        # a confirmation for another URL
HOME_IP = "10.0.0.1"                                    # a private, unconfirmed server
HOME_URL = f"http://{HOME_IP}:8080/v1"
HOSTED_URL = "https://llm-other.example/v1"             # FakeDns: 8.8.8.8
HOSTED_IP = "8.8.8.8"                                   # Gemini's host answers it too
CANARY_TASK = "canary_personal"
CANARY_ANSWER = {"answer": "ok"}
TYPED_TEXT = "a quick chickpea and spinach stew for two"

# scenario -> how the gateway is set up and what each personal run ends
# with ("ok", or the AIUnavailable reason; a list: per run in order).
SCENARIOS = {
    "local up": ("up", "ok"),
    "local refuses connections": ("refuse", "local_ai_offline"),
    "local times out": ("timeout", "local_ai_offline"),
    "local unconfirmed": ("unconfirmed", "local_ai_required"),
    "local in boundary_violation": ("violation", "local_ai_required"),
    "local drifts to a global address": ("drift", ["local_ai_offline", "local_ai_required"]),
    "local confirmed for another URL": ("other_url", "local_ai_required"),
    "hosted only": (None, "local_ai_required"),
}


def canary_personal_task() -> Task:
    """A personal task that exists only in tests: every need, a household
    input, and the blocks' parameters as typed text inputs."""
    def build(inputs, context):
        return Prompt('Answer in JSON: {"answer": "<short text>"}.',
                      "\n".join([inputs["note"], *(f"[{need}]\n{context[need]}"
                                                   for need in sorted(context))]))
    params = sorted(p for p in NEEDS.values() if p)
    return Task(
        name=CANARY_TASK, privacy=PERSONAL, role="quality",
        inputs={"note": Spec("text", max=200, origin=HOUSEHOLD),
                **{p: Spec("text", max=20, origin=TYPED) for p in params}},
        needs=tuple(sorted(NEEDS)),
        output_schema={"type": "object",
                       "properties": {"answer": {"type": "string", "maxLength": 50}},
                       "required": ["answer"]},
        build=build, max_output_tokens=256, attempt_timeout_s=30, total_timeout_s=90,
        daily_cap=UNLIMITED, interactive=True,
    )


def pantry_rows(user: str) -> int:
    """The items of a pantry list as a careful model reads it: the JSON
    lines that name an item (the truncation marker names none)."""
    return sum(1 for line in user.split("\n") if line and "name" in json.loads(line))


def canary_value(name: str | None, user: str):
    """A valid reply for the task named `name` (None: a recipe). The
    household self-test (R3.4) gets the true count of its pantry list."""
    if name in ARRAY_REPLIES:
        return ARRAY_REPLIES[name](user)
    if name == CANARY_TASK:
        return CANARY_ANSWER
    if name == R.SELF_TEST_TASK:
        return {"count": pantry_rows(user)}
    return GENERATED


def canary_answer(written: bytes) -> bytes:
    """The fake server: a reply to the raw HTTP request `written`, as
    Gemini (countTokens, generateContent) or an OpenAI-compatible server
    (GET /models, chat/completions)."""
    head, _, body = written.partition(b"\r\n\r\n")
    path = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ")[1]
    if path.endswith(":countTokens"):
        return http_reply(200, {"totalTokens": 1})
    if path.endswith("/models"):
        return http_reply(200, models_list(*COMPAT_MODELS))
    payload = json.loads(body)
    if path.endswith("/chat/completions"):
        name = ((payload.get("response_format") or {}).get("json_schema") or {}).get("name")
        value = canary_value(name, payload["messages"][-1]["content"])
        if name in ARRAY_REPLIES:
            value = {"result": value}  # a root array is wrapped
        return http_reply(200, chat(json.dumps(value)))
    schema = payload["generationConfig"]["responseSchema"]
    name = (array_task(schema) if schema["type"] == "ARRAY"
            else CANARY_TASK if "answer" in schema.get("properties", {})
            else R.SELF_TEST_TASK if "count" in schema.get("properties", {}) else None)
    return http_reply(200, gem(json.dumps(canary_value(
        name, payload["contents"][0]["parts"][0]["text"]))))


class AnsweringStream(FakeStream):
    """A mocked TCP connection that answers the request written to it
    (canary_answer) and remembers who asked (`label`)."""

    def __init__(self, dialled: str, port: int, label) -> None:
        super().__init__(dialled, port, None, b"")
        self.label = label
        self.answered = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if not self.answered:
            self.answered = True
            self.reply = canary_answer(self.written)
        return super().read(max_bytes, timeout)

    @property
    def head(self) -> str:
        return self.written.partition(b"\r\n\r\n")[0].decode("latin-1")

    @property
    def body(self) -> str:
        return self.written.partition(b"\r\n\r\n")[2].decode("utf-8", errors="replace")

    def text(self) -> str:
        return self.head + "\n" + self.body

    def number_text(self) -> str:
        """The request line and the body: header numbers (Content-Length)
        are the transport's, not data."""
        return self.head.split("\r\n", 1)[0] + "\n" + self.body


class CanaryNet(FakeNet):
    """The socket layer under the real, pinned transport: `script` maps an
    address to "refuse" or "timeout"; any other address answers
    (AnsweringStream). Every connect is recorded with the current label."""

    def __init__(self) -> None:
        super().__init__()
        self.labelled_connects: list[tuple[str, object]] = []
        self.current = None
        self._lock = threading.Lock()

    def connect_tcp(self, host, port, timeout=None, local_address=None,
                    socket_options=None):
        with self._lock:
            self.connects.append((host, port))
            self.labelled_connects.append((host, self.current))
            action = self.script.get(host)
            if action == ["refuse"]:
                raise httpcore.ConnectError("refused")
            if action == ["timeout"]:
                raise httpcore.ConnectTimeout("timeout")
            stream = AnsweringStream(host, port, self.current)
            self.streams.append(stream)
            return stream


class LocalCanary(RouteDriver, unittest.TestCase):
    """Release 3 step 3 and §3.3 "What code cannot hold": sentinels in every
    household column; the real blocks (ai.personal) and the real transport
    (ai.transport.send, pinned) over a fake network that records every
    request byte for byte with the address it was sent to; every registered
    task, generic and personal (with the test-only CANARY_TASK, which has
    every need and a household input), and every AI route; providers: a
    confirmed local gateway (LOCAL_IP), a private unconfirmed server
    (HOME_IP), a hosted OpenAI-compatible server and Gemini (HOSTED_IP).

    In every scenario: no household sentinel in any request of a generic
    task or route (hosted, private or local alike); no request of a
    personal task to anything but the confirmed local address, and none
    at all when local is down, unconfirmed, violated or confirmed for
    another URL; a personal run resolves no name but the gateway's. With
    local up, the local body carries every sentinel of every need the task
    declares, once per block, and its household inputs. Each scenario ends
    with a self-check: a household value handed to a generic task on
    purpose is seen by the same check."""

    def setUp(self):
        reset_database()
        use_canary_dataset(self)
        self.addCleanup(db.close_thread_conn)
        limiter.reset()
        self.addCleanup(limiter.reset)
        app_settings.set_env({"GEMINI_API_KEY": KEY})
        self.addCleanup(app_settings.set_env, {"GEMINI_API_KEY": ""})
        registry.tasks()  # the built-in tasks first
        for patcher in (mock.patch.dict(registry.REGISTRY._tasks),):
            patcher.start()
            self.addCleanup(patcher.stop)
        registry.register(canary_personal_task())
        self.dns = FakeDns({LOCAL_HOST: [LOCAL_IP]})
        self.net = CanaryNet()
        self.sends: list[tuple[object, str, type, str, bytes]] = []
        self.stray: list[str] = []
        real_client = httpx.Client

        def only_pinned(*args, **kwargs):
            # Only the transport's pinned connection reaches the fake
            # network; any other client is recorded and answered 599.
            if isinstance(kwargs.get("transport"), T._PinnedTransport):
                return real_client(*args, **kwargs)
            def refuse(request):
                self.stray.append(str(request.url))
                return httpx.Response(599)
            return real_client(*args, **{**kwargs, "transport": httpx.MockTransport(refuse)})

        def no_system_dns(*args, **kwargs):
            self.stray.append(f"getaddrinfo {args[:1]}")
            raise OSError("the system resolver is not used by the canary")

        router = R.Router(send=self.send, resolver=self.dns, keys=R._configured_key)
        for patcher in (mock.patch.object(httpx, "Client", only_pinned),
                        mock.patch.object(R, "_default", router),
                        mock.patch("socket.getaddrinfo", no_system_dns)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.today = clock.today()
        self.monday = self.today - timedelta(days=self.today.weekday())
        with db.tx() as conn:
            self.s = seed_household(conn, self.today)
        self.lookups: list[tuple[object, str]] = []
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token}

    # -- the network and the labels

    def send(self, request, **kw):
        """ai.transport.send itself, over the fake network."""
        self.sends.append((self.net.current, kw["privacy"], type(kw["endpoint"]),
                           kw["endpoint"].host, request.body))
        return T.send(request, network_backend=self.net, **kw)

    @contextlib.contextmanager
    def label(self, name):
        """Name the requests, connects and lookups made inside."""
        before, self.net.current = self.net.current, name
        seen = len(self.dns.calls)
        try:
            yield
        finally:
            self.lookups += [(name, host) for host in self.dns.calls[seen:]]
            self.net.current = before

    def requests_made(self) -> int:
        return len(self.net.connects)

    def streams(self, privacy=None) -> list[AnsweringStream]:
        self.assertNotIn(None, [s.label for s in self.net.streams], "an unlabelled request")
        return [s for s in self.net.streams if privacy is None or s.label[2] == privacy]

    def hits(self, stream: AnsweringStream) -> list[str]:
        return self.s.hits(stream.text(), stream.number_text())

    # -- set-up

    def inputs(self, task: Task) -> dict:
        """Inputs for any registered task: SAMPLE_INPUTS for the generic
        ones; for a personal one, the blocks' parameters (14 days reach the
        meal cooked 8 days ago, this week's Monday holds today's planned
        meal, receipt 1 is the seeded one), a household sentinel in each
        household input, typed text elsewhere."""
        if task.name in SAMPLE_INPUTS:
            return SAMPLE_INPUTS[task.name]
        params = {"days": "14", "week_start": self.monday.isoformat(), "receipt_id": "1"}
        self.assertLessEqual({p for p in NEEDS.values() if p}, set(params),
                             "a new block parameter: give the canary a value for it")
        out = {}
        for field, spec in task.inputs.items():
            if field in params:
                value = params[field]
            elif spec.origin == HOUSEHOLD:
                value = self.s.household_input(task.name, field)
            else:
                value = TYPED_TEXT[:spec.max]
            out[field] = [value[:spec.item_max]] if spec.type == "text_list" else value
        return out

    def providers(self, gateway: str | None) -> dict[str, int]:
        """Gemini last; before it a hosted OpenAI-compatible provider, a
        private unconfirmed one and, unless `gateway` is None, the gateway
        set up as named."""
        gemini = next(p for p in store.providers(enabled_only=False) if p.kind == "gemini")
        store.update_provider(gemini.id, {"priority": 40})
        ids = {"gemini": gemini.id}
        models = {"fast": COMPAT_MODELS[0], "quality": COMPAT_MODELS[1]}
        hosted = store.create_provider({
            "kind": "openai_compat", "label": "Internet AI", "base_url": HOSTED_URL,
            "priority": 30, "models": models, "daily_caps": {"fast": 1000, "quality": 1000}},
            resolver=self.dns)
        name = app_settings.provider_key_name("openai_compat", hosted.id)
        app_settings.set_env({name: COMPAT_KEY})
        self.addCleanup(app_settings.set_env, {name: ""})
        ids["hosted"] = hosted.id
        if gateway is None:
            return ids
        ids["home"] = store.create_provider({
            "kind": "openai_compat", "label": "Home", "base_url": HOME_URL,
            "priority": 20, "models": models}, resolver=self.dns).id
        pid = ids["gateway"] = store.create_provider({
            "kind": "openai_compat", "label": "Gateway", "base_url": LOCAL_URL,
            "priority": 10, "models": models}, resolver=self.dns).id
        if gateway != "unconfirmed":
            self.assertTrue(store.confirm_local(pid, resolver=self.dns).confirmed)
        if gateway in ("refuse", "timeout"):
            self.net.serve(LOCAL_IP, gateway)
        elif gateway == "violation":  # hand-made: both confirmed and marked
            db._conn().execute("UPDATE ai_providers SET boundary_violation_at = "
                               "'2026-12-21T09:00:00+00:00' WHERE id = ?", (pid,))
            self.assertIsNotNone(store.provider(pid).local_confirmed_at)
        elif gateway == "drift":  # the name answers a global address
            self.dns.table[LOCAL_HOST] = ["8.8.8.8"]
        elif gateway == "other_url":
            db._conn().execute("UPDATE ai_providers SET local_confirmed_url = ? "
                               "WHERE id = ?", (OTHER_LOCAL_URL, pid))
            self.assertFalse(store.provider(pid).confirmed)
        return ids

    def personal_tasks(self) -> list[Task]:
        tasks = [t for t in registry.tasks() if t.privacy == PERSONAL]
        self.assertIn(CANARY_TASK, [t.name for t in tasks])
        return tasks

    # -- the checks

    def assertNoHouseholdData(self, streams):
        """No household sentinel in any of `streams` (generic tasks and
        routes), whatever the address."""
        self.assertEqual([(s.dialled, s.label, self.hits(s)) for s in streams
                          if self.hits(s)], [])

    def assertBlocksArrived(self, task: Task, stream: AnsweringStream):
        """Every sentinel of every need `task` declares, once per block, and
        its household inputs, in the local body."""
        required: dict[str, int] = {}
        for need in task.needs:
            for key in BLOCK_EVIDENCE[need]:
                required[key] = required.get(key, 0) + 1
        for field, spec in task.inputs.items():
            if spec.origin == HOUSEHOLD:
                required[f"input:{task.name}.{field}"] = 1
        body = stream.body
        found = {key: self.s.count(key, body) for key in required}
        self.assertEqual({k: n for k, n in found.items() if n < required[k]}, {},
                         f"{task.name}: block sentinels missing from the local body")

    def assertSelfCheck(self, before: list) -> None:
        """Non-vacuity: a household value handed to a generic task on
        purpose is seen in the request it went out in."""
        leaked = self.s.text["pantry_items.display_name"]
        number = self.s.numbers["user_profile.rest_kcal_target"]
        with self.label(("task", "self-check", GENERIC)):
            ai.run("translate_terms", terms=[leaked, f"{number} kcal"])
        new = [s for s in self.net.streams if s not in before]
        self.assertTrue(new)
        self.assertEqual(sorted({k for s in new for k in self.hits(s)}),
                         ["pantry_items.display_name", "user_profile.rest_kcal_target"])

    def run_scenario(self, scenario: str) -> None:
        gateway, expected = SCENARIOS[scenario]
        ids = self.providers(gateway)
        personal = self.personal_tasks()
        if isinstance(expected, list):
            expected = expected + [expected[-1]] * (len(personal) - len(expected))
        else:
            expected = [expected] * len(personal)

        # 1. Every personal task: the local body, or nothing at all.
        for task, outcome in zip(personal, expected):
            with self.subTest(task=task.name), self.label(("task", task.name, PERSONAL)):
                if outcome == "ok":
                    try:
                        result = ai.run(task.name, **self.inputs(task))
                    except ai.AIUnavailable as e:
                        self.fail(f"{task.name}: no answer from the confirmed local "
                                  f"provider ({e.reason})")
                    self.assertEqual((result.locality, result.privacy), ("local", PERSONAL))
                else:
                    with self.assertRaises(ai.AIUnavailable) as caught:
                        ai.run(task.name, **self.inputs(task))
                    self.assertEqual(caught.exception.reason, outcome)
                    if outcome == "local_ai_required":
                        self.assertEqual(ai.available(task.name),
                                         R.Availability("off", "local_ai_required"))
        personal_lookups = [h for (_, _, p), h in self.lookups if p == PERSONAL]
        self.assertLessEqual(set(personal_lookups), {LOCAL_HOST},
                             "a personal run looked up a hosted or unconfirmed name")
        if gateway in (None, "unconfirmed", "violation", "other_url"):
            self.assertEqual(personal_lookups, [])
        personal_connects = {h for h, label in self.net.labelled_connects
                             if label and label[2] == PERSONAL}
        self.assertLessEqual(personal_connects, {LOCAL_IP} if gateway else set(),
                             "a personal task reached a hosted or unconfirmed address")
        if gateway != "up":
            self.assertEqual(self.streams(PERSONAL), [],
                             "zero requests for a personal task when local is not up")
        rows = db._conn().execute(
            "SELECT DISTINCT locality FROM ai_calls WHERE privacy = 'personal'").fetchall()
        self.assertLessEqual({r[0] for r in rows}, {"local", "none"})
        if gateway == "up":
            by_task = {s.label[1]: s for s in self.streams(PERSONAL)}
            self.assertEqual(set(by_task), {t.name for t in personal})
            for task in personal:
                with self.subTest(task=task.name):
                    stream = by_task[task.name]
                    self.assertEqual(stream.dialled, LOCAL_IP)
                    self.assertBlocksArrived(task, stream)
                    self.assertEqual(self.s.count("recipes.name@archived", stream.body), 0,
                                     "an archived favourite reached the local body")
            self.assertTrue(any(self.hits(s) for s in self.streams(PERSONAL)),
                            "no sentinel in the local body: vacuous")

        # 1b. The household data test route (R3.4, PERSONAL_ROUTES), for the
        # gateway (else the hosted provider): only to the confirmed local
        # address, only when local is up, and it passes there.
        self.drive_self_test(ids.get("gateway", ids["hosted"]), gateway)

        # 1c. Generation with typed requests kept on the local AI (R3.6):
        # the route runs recipe_generate_local, a personal task.
        self.drive_generate_local(expected[-1])

        # 2. Every generic task, then every AI route.
        generic = [t for t in registry.tasks() if t.privacy == GENERIC]
        self.assertEqual(set(SAMPLE_INPUTS), {t.name for t in generic},
                         "give every registered generic task representative inputs")
        for task in generic:
            with self.subTest(task=task.name), self.label(("task", task.name, GENERIC)):
                self.assertEqual(ai.run(task.name, **SAMPLE_INPUTS[task.name]).privacy,
                                 GENERIC)
        self.drive_every_ai_route(ids["gemini"])
        self.assertEqual(self.worker_results, ["done", "done", "done"],
                         "the worker passes after POST, PATCH and Recalculate sent "
                         "nothing: vacuous")

        generic_streams = self.streams(GENERIC)
        self.assertTrue(generic_streams, "the canary sent nothing: vacuous")
        favorite = self.s.text["recipes.name@favorite"]
        self.assertEqual([s.dialled for s in generic_streams if favorite in s.text()], [],
                         "a favourite reached a generic request")
        self.assertNoHouseholdData(generic_streams)
        bodies = "\n".join(s.body for s in generic_streams)
        self.assertIn(GENERIC_MARKER, bodies)  # recipe content: generic, allowed
        for inputs in SAMPLE_INPUTS.values():  # the recorder sees the bodies
            for value in inputs.values():
                for item in value if isinstance(value, list) else [value]:
                    self.assertIn(json.dumps(item)[1:-1], bodies)
        self.assertEqual(self.stray, [])
        dialled = {s.dialled for s in generic_streams}
        if gateway is None:
            self.assertEqual(dialled, {HOSTED_IP})
        else:  # private servers got generic requests too (no household data)
            self.assertTrue(dialled & {LOCAL_IP, HOME_IP})
        if gateway == "up":
            self.assertIn(LOCAL_IP, dialled)

        # 3. The check is not blind in this scenario.
        self.assertSelfCheck(list(self.net.streams))

    def drive_self_test(self, provider_id: int, gateway: str | None) -> dict:
        """POST the household data test of `provider_id`, labelled personal,
        and check where it went (run_scenario, step 1b)."""
        [(method, rule)] = PERSONAL_ROUTES
        label = ("route", f"{method} {rule}", PERSONAL)
        connects, streams = len(self.net.labelled_connects), len(self.net.streams)
        with self.label(label):
            response = self.client.post(f"/api/ai/providers/{provider_id}/self-test",
                                        json={}, headers=self.headers)
        reply = response.get_json()
        self.assertLessEqual({h for name, h in self.lookups if name == label}, {LOCAL_HOST})
        dialled = {h for h, _ in self.net.labelled_connects[connects:]}
        sent = self.net.streams[streams:]
        if gateway == "up":
            self.assertEqual((response.status_code, reply["code"]), (200, "passed"), reply)
            self.assertEqual(dialled, {LOCAL_IP})
            [stream] = sent
            for key in BLOCK_EVIDENCE["pantry_snapshot"]:  # the pantry went
                self.assertGreaterEqual(self.s.count(key, stream.body), 1, key)
        else:
            self.assertEqual(sent, [], "the household data test sent with local not up")
            self.assertLessEqual(dialled, {LOCAL_IP})
            self.assertFalse(reply.get("ok", False), reply)
        return {"response": response, "streams": sent}

    def drive_generate_local(self, outcome: str) -> None:
        """POST /api/recipes/generate with the switch ai_generate_local_only
        on, labelled personal (run_scenario, step 1c), then the switch off
        again. `outcome`: "ok" (local up) or the run's AIUnavailable reason.
        The typed request reaches the confirmed local address only, and no
        address at all unless local is up; no name but the gateway's is
        looked up; any row it writes is recipe_generate_local's, personal,
        never hosted or private."""
        label = ("route", "POST /api/recipes/generate", PERSONAL)
        connects, streams = len(self.net.labelled_connects), len(self.net.streams)
        first_row = db._conn().execute("SELECT COALESCE(MAX(id), 0) FROM ai_calls").fetchone()[0]
        app_settings.kv_set(app_module.GENERATE_LOCAL_ONLY_KEY, True)
        try:
            with self.label(label):
                response = self.client.post("/api/recipes/generate",
                                            json={"prompt": TYPED_TEXT}, headers=self.headers)
        finally:
            app_settings.kv_reset(app_module.GENERATE_LOCAL_ONLY_KEY)
        reply = response.get_json()
        self.assertLessEqual({h for name, h in self.lookups if name == label}, {LOCAL_HOST})
        dialled = {h for h, name in self.net.labelled_connects[connects:]}
        sent = self.net.streams[streams:]
        new_rows = db._conn().execute(
            "SELECT task, privacy, locality FROM ai_calls WHERE id > ?", (first_row,)).fetchall()
        # (No row at all when the gateway's breaker is open after the
        # scenario's earlier failures: nothing was tried. The generic task
        # would have answered 200 through a hosted provider, so the 503 below
        # is the personal task's.)
        self.assertEqual({tuple(r) for r in new_rows} - {
            ("recipe_generate_local", PERSONAL, "local"),
            ("recipe_generate_local", PERSONAL, "none")}, set())
        if outcome == "ok":
            self.assertEqual(response.status_code, 200, reply)
            self.assertEqual(reply["proposal"]["name"], GENERATED["name"])
            self.assertEqual(dialled, {LOCAL_IP})
            [stream] = sent
            self.assertEqual(stream.label, label)
            self.assertIn(TYPED_TEXT, stream.body)
        else:
            self.assertEqual(sent, [], "generation sent with local not up")
            self.assertLessEqual(dialled, {LOCAL_IP})
            self.assertEqual((response.status_code, reply),
                             (503, {"error": R.REASONS[outcome]}))

    def test_local_up(self):
        self.run_scenario("local up")

    def test_local_refuses_connections(self):
        self.run_scenario("local refuses connections")

    def test_local_times_out(self):
        self.run_scenario("local times out")

    def test_local_unconfirmed(self):
        self.run_scenario("local unconfirmed")

    def test_local_in_boundary_violation(self):
        self.run_scenario("local in boundary_violation")

    def test_local_drifts_to_a_global_address(self):
        self.run_scenario("local drifts to a global address")
        gateway = next(p for p in store.providers(enabled_only=False) if p.label == "Gateway")
        self.assertIsNotNone(gateway.boundary_violation_at)
        self.assertIsNone(gateway.local_confirmed_at)

    def test_local_confirmed_for_another_url(self):
        self.run_scenario("local confirmed for another URL")

    def test_hosted_only(self):
        self.run_scenario("hosted only")

    def test_every_scenario_has_a_test(self):
        for scenario in SCENARIOS:
            with self.subTest(scenario):
                self.assertTrue(hasattr(self, "test_" + re.sub(r"\W+", "_", scenario.lower())))

    # -- each guard of the boundary alone

    def run_personal_tasks(self) -> None:
        for task in self.personal_tasks():
            with self.subTest(task=task.name), self.label(("task", task.name, PERSONAL)):
                with self.assertRaises(ai.AIUnavailable):
                    ai.run(task.name, **self.inputs(task))

    def test_the_transport_alone_refuses_a_personal_prompt(self):
        # §3.3, point 2: with the router's guards made to pass (every
        # provider "confirmed" and "local", verify_local handing back the
        # plain verdict), the transport still refuses every personal prompt:
        # it reaches the transport with its blocks, and nothing is connected.
        self.providers("unconfirmed")
        for patcher in (
                mock.patch.object(store.Provider, "confirmed", new=property(lambda p: True)),
                mock.patch.object(store.Provider, "locality", new=property(lambda p: "local")),
                mock.patch.object(R, "_locality", return_value="local"),
                mock.patch.object(R._boundary, "verify_local",
                                  side_effect=lambda verdict, **kw: verdict)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.run_personal_tasks()
        reached = [(endpoint, host) for _, privacy, endpoint, host, _ in self.sends
                   if privacy == PERSONAL]
        # Every provider's attempt reached the transport, with a plain verdict.
        self.assertEqual({h for _, h in reached},
                         {GEMINI_HOST, "llm-other.example", HOME_IP, LOCAL_HOST})
        self.assertEqual({e for e, _ in reached}, {B.Classification})
        canary_bodies = [body.decode() for label, privacy, _, _, body in self.sends
                         if privacy == PERSONAL and label[1] == CANARY_TASK]
        self.assertTrue(canary_bodies)
        for body in canary_bodies:  # the blocks were in the prompt it refused
            self.assertIn(self.s.text["preferences.allergies_json"], body)
        self.assertEqual(self.net.connects, [], "the transport sent a personal prompt")
        self.assertEqual([s for s in self.net.streams if self.hits(s)], [])

    def test_verify_local_alone_refuses_an_unconfirmed_provider(self):
        # §3.3, point 2: with the candidate filter, the locality guard and
        # the reservation made to pass for every private provider,
        # verify_local still refuses the unconfirmed server and the gateway
        # confirmed for another URL: no block is read, nothing is sent.
        self.providers("other_url")
        built = []
        real_build = R._personal.build
        for patcher in (
                mock.patch.object(store.Provider, "confirmed", new=property(
                    lambda p: p.address_class == "private")),
                mock.patch.object(R._personal, "build",
                                  side_effect=lambda *a: built.append(a) or real_build(*a))):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.run_personal_tasks()
        self.assertEqual(sorted({h for _, h in self.lookups}), [LOCAL_HOST])  # reached
        self.assertEqual((built, self.sends, self.net.connects), ([], [], []))

    def test_a_sentinel_in_a_header_or_the_request_line_is_a_hit(self):
        # Review #56: the local canary reads the whole request, not only the
        # body: a text sentinel only in a header and a number only in the
        # request line's query are hits; a Content-Length number is not.
        text_key, number_key = "pantry_items.display_name", "user_profile.weight_kg"
        n = self.s.numbers[number_key]

        def stream(request_line: str, headers: str, body: str) -> AnsweringStream:
            sent = AnsweringStream(HOSTED_IP, 443, ("task", "probe", GENERIC))
            sent.written = (f"{request_line}\r\n{headers}\r\n\r\n{body}").encode()
            return sent

        loud = stream(f"POST /v1/chat/completions?n={n} HTTP/1.1",
                      f"Host: llm-other.example\r\nX-Note: {self.s.text[text_key]}\r\n"
                      "Content-Length: 2", "{}")
        self.assertEqual(self.hits(loud), sorted([text_key, number_key]))
        quiet = stream("POST /v1/chat/completions HTTP/1.1",
                       f"Host: llm-other.example\r\nContent-Length: {n}", '{"a": "b"}')
        self.assertEqual(self.hits(quiet), [])

    # -- R3.4: the context preview is what is sent

    def preview(self, **query) -> dict:
        """GET /api/ai/context-preview, labelled generic; it must send
        nothing, look nothing up and use no other client."""
        before = (len(self.sends), len(self.net.connects), len(self.dns.calls),
                  len(self.stray))
        with self.label(("route", "GET /api/ai/context-preview", GENERIC)):
            response = self.client.get("/api/ai/context-preview", query_string=query)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual((len(self.sends), len(self.net.connects), len(self.dns.calls),
                          len(self.stray)), before, "the preview sent or looked up")
        return response.get_json()

    def test_check_the_preview_is_byte_for_byte_what_the_local_body_carries(self):
        # Release 3 step 4, Check: the blocks the preview shows are exactly
        # the context the fake local server received through the real,
        # pinned transport, for the same needs and parameters (every need:
        # CANARY_TASK; the pantry: the household data test).
        ids = self.providers("up")
        task = registry.get(CANARY_TASK)
        inputs = self.inputs(task)
        needs = sorted(NEEDS)
        preview = self.preview(needs=",".join(needs), days=inputs["days"],
                               week_start=inputs["week_start"],
                               receipt_id=inputs["receipt_id"])
        self.assertEqual([b["need"] for b in preview["blocks"]], needs)
        blocks = {b["need"]: b["text"] for b in preview["blocks"]}
        for need in needs:  # not vacuous: every block carries household data
            with self.subTest(need=need):
                self.assertTrue(any(self.s.count(k, blocks[need]) for k in BLOCK_EVIDENCE[need]))

        with self.label(("task", CANARY_TASK, PERSONAL)):
            ai.run(CANARY_TASK, **inputs)
        [stream] = self.streams(PERSONAL)
        self.assertEqual(stream.dialled, LOCAL_IP)
        user = json.loads(stream.body)["messages"][-1]["content"]
        # CANARY_TASK's builder: the note, then "[need]\n<block>" per need.
        expected = "\n".join([inputs["note"], *(f"[{n}]\n{blocks[n]}" for n in needs)])
        self.assertEqual(user.encode("utf-8"), expected.encode("utf-8"))
        # On the wire too: the request body holds exactly that text, JSON-encoded.
        self.assertIn(json.dumps(expected, ensure_ascii=False)[1:-1].encode("utf-8"),
                      stream.written)

        pantry = self.preview(needs="pantry_snapshot")["blocks"]
        self.assertEqual(pantry, [{"need": "pantry_snapshot", "text": blocks["pantry_snapshot"]}])
        [stream] = self.drive_self_test(ids["gateway"], "up")["streams"]
        user = json.loads(stream.body)["messages"][-1]["content"]
        self.assertEqual(user.encode("utf-8"), blocks["pantry_snapshot"].encode("utf-8"))

    def test_the_preview_needs_no_provider_and_sends_nothing(self):
        # Hosted providers only: the preview still shows every block, and
        # nothing is sent, resolved or connected (preview() checks).
        self.providers(None)
        preview = self.preview()
        self.assertEqual([b["need"] for b in preview["blocks"]],
                         [n for n in NEEDS if n != "receipt_text"])
        text = "\n".join(b["text"] for b in preview["blocks"])
        self.assertTrue(self.s.hits(text, text))
        preview = self.preview(receipt_id="1")
        self.assertEqual([b["need"] for b in preview["blocks"]], list(NEEDS))
        self.assertEqual((self.sends, self.net.connects, self.stray), ([], [], []))

    def test_the_canary_task_has_every_need_and_each_need_its_evidence(self):
        task = registry.get(CANARY_TASK)
        self.assertEqual(set(task.needs), set(NEEDS))
        self.assertIn(HOUSEHOLD, {s.origin for s in task.inputs.values()})
        self.assertEqual(set(BLOCK_EVIDENCE), set(NEEDS),
                         "a new block: list the sentinels it carries in BLOCK_EVIDENCE")
        for need, keys in BLOCK_EVIDENCE.items():
            with self.subTest(need=need):
                self.assertTrue(keys)
                for key in keys:
                    self.assertTrue(key in self.s.text or key in self.s.numbers, key)


if __name__ == "__main__":
    unittest.main()
