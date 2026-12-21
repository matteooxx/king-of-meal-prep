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
- Canary (Release 1 form): a distinct text and numeric sentinel in every
  household table (rows live: lifecycle columns NULL, dates around
  today); recipe content (§3.3: generic) carries a separate marker that
  may reach a hosted provider. A fake hosted Gemini (httpx.MockTransport,
  every httpx client of the process routed to it) records URL, headers
  and body of each request; every registered generic task runs through
  `ai.run` and every DRIVEN_ROUTES route through the Flask test client,
  each sending route at least once; no sentinel reaches a hosted request.
  A registered fake personal task returns `local_ai_required` with zero
  hosted requests while the hosted fake is up. R2.5: the same run over a
  hosted OpenAI-compatible provider (a live hosted path since R2.5): every
  generic task and every sending route, no sentinel in its requests.
  Release 3 (local provider) adds the other half: sentinels do appear in
  the local body.

No network. Generic example data only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import ast
import json
import os
import re
import shutil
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

import httpx

import config

if not config.SECRET_KEY:
    config.SECRET_KEY = "unit-test-secret-key-not-for-production"

import clock
import db
import settings as app_settings
import ai
from ai import registry
from ai import router as R
from ai import store
from ai.adapters import gemini as G
from ai.registry import (FETCHED_PAGE, GENERIC, HOUSEHOLD, PERSONAL,
                         RECIPE_CONTENT, TYPED, UNLIMITED, Prompt, Spec, Task)
from app import app as flask_app
from extensions import limiter
from recipes import ai_import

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
AI_NOT_YET = frozenset({"ai/personal.py"})  # arrives in R3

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
# Because app is the root, a module that imports app to reach the AI layer
# (e.g. a future jobs.py calling _translate_recipe_in_background) is not
# listed here: such an entry point outside the app needs its own review,
# since the canary covers registered tasks and app routes and hooks only.
AI_GATEWAYS = frozenset({"app", "recipes.ai_import", "i18n.translate",
                         "scripts.smoke-api", "scripts.check-ai-provider"})

# Every app.py route that reaches the AI layer; the canary drives each.
DRIVEN_ROUTES = frozenset({
    ("POST", "/api/recipes/generate"),
    ("POST", "/api/recipes/from-url"),
    ("POST", "/api/recipes"),                       # background translation
    ("PATCH", "/api/recipes/<int:rid>"),            # background translation
    ("GET", "/api/ai/status"),
    ("GET", "/api/ai/usage"),
    ("GET", "/api/ai/providers"),
    ("PATCH", "/api/ai/providers/<int:provider_id>"),
    ("POST", "/api/ai/providers/<int:provider_id>/test"),
    ("POST", "/api/ai/providers"),                  # R2.4 provider CRUD
    ("DELETE", "/api/ai/providers/<int:provider_id>"),
    ("POST", "/api/ai/providers/order"),
})
# Of those, the routes that send to a provider when it is configured.
SENDING_ROUTES = frozenset({
    ("POST", "/api/recipes/generate"),
    ("POST", "/api/recipes/from-url"),
    ("POST", "/api/recipes"),
    ("PATCH", "/api/recipes/<int:rid>"),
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
        for rel in ("app.py", "ai/store.py", "ai/router.py", "ai/tasks/__init__.py",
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
        self.mutate("ai/personal.py", append="import db\nfrom db import tx\n", new=True)
        self.mutate("ai/store.py", append="from db import tx\n")
        self.assertFence(set())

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
# their origins, needs and daily_cap. recipe_generate_local is personal and
# arrives in Release 3. A new or changed generic task fails here until this
# literal is updated on purpose.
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
}


class Manifest(unittest.TestCase):

    def test_manifest_equals_the_generic_rows_of_3_5(self):
        self.assertEqual(registry.generic_manifest(), GENERIC_MANIFEST)

    def test_release_1_has_exactly_these_tasks(self):
        self.assertEqual(
            {t.name: t.privacy for t in registry.tasks()},
            {name: GENERIC for name in GENERIC_MANIFEST},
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

# Recipe content is generic (final plan §3.3, data classes: "recipe
# content: title, ingredient lines, steps, cuisine, times" may go to any
# eligible provider). These columns carry GENERIC_MARKER, which may reach a
# hosted provider; every other column of these tables (notes, servings,
# equipment, cook counts, dates, nutrition) keeps the household sentinels.
GENERIC_MARKER = "zqplainrecipe"
GENERIC_COLUMNS = {
    "recipes": {
        "name": f"{GENERIC_MARKER} squash soup",
        "steps_json": json.dumps([f"{GENERIC_MARKER} roast the squash"]),
        "cuisine": GENERIC_MARKER,
        "total_time_min": 25,
        "active_time_min": 10,
    },
    "recipe_ingredients": {  # one ingredient line: quantity, unit, name
        "display_name": f"{GENERIC_MARKER} squash",
        "ingredient_key": f"{GENERIC_MARKER}_squash",
        "quantity": 400.0,
        "unit": "g",
    },
}

# Columns a sentinel cannot fill: CHECKed enums and ranges, 0/1 flags, and
# lifecycle columns that must stay NULL for the row to be live (archived,
# exhausted, cooked, undone, discarded, committed, resolved); translations
# not made yet (name_it, display_name_it) are NULL as on a fresh save.
_NUTRITION = {"nutrition_source": "manual", "nutrition_confidence": "high"}
SEED_OVERRIDES = {
    "user_profile": {"sex": "f", "activity_level": "moderate", "goal": "maintain"},
    "preferences": {"favorites_json": "[1]"},
    "settings_kv": {"is_default": 0},
    "recipes": {"source": "manual", "meal_slot": "dinner", "difficulty": 2,
                "name_it": None, "archived_at": None},
    "recipe_ingredients": {**_NUTRITION, "optional": 0, "display_name_it": None},
    "recipe_feedback": {"preference": "make_again", "rating": 4},
    "pantry_items": {"source": "manual", **_NUTRITION, "exhausted_at": None},
    "meal_plan": {"slot": "dinner", "status": "planned", "origin": "manual",
                  "cooked_at": None, "is_training_day": 0, "locked": 0},
    "ad_hoc_meals": {"slot": "lunch", **_NUTRITION},
    "barcode_cache": {"status": "found"},
    "receipt_imports": {"status": "review", "currency": "EUR", "committed_at": None},
    "receipt_items": {"ocr_confidence": "low", "action": "add", "status": "pending",
                      **_NUTRITION},
    "price_history": {"currency": "EUR"},
    "recognition_inbox": {"kind": "receipt_line", "status": "open", **_NUTRITION,
                          "resolved_at": None},
    "cook_events": {"slot": "dinner", "cook_mode": "fresh", "undone_at": None},
    "pantry_movements": {"kind": "consume"},
    "prepared_batches": {"frozen": 0, "discarded_at": None},
    "prepared_movements": {"kind": "consume"},
    "shopping_checks": {"checked": 0},
}
# Household tables with no column a sentinel can fill, each with why.
NO_FREE_COLUMN = {
    "recipe_feedback": "rating (1-5), preference (enum), updated_at (a date): "
                       "the row itself is the household fact",
}
_DATE_COLUMN = re.compile(r"(^date$|_date$|^week_start$|_at$|_on$)")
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


def sentinel(table: str) -> str:
    return f"zqcanary7{table.replace('_', '')}"


def numeric_sentinel(table: str) -> int:
    # 7300-7321: not a token limit, timeout, cap or model number.
    return 7300 + sorted(HOUSEHOLD_TABLES).index(table)


_NUMBER_RE = re.compile(
    r"(?<![0-9A-Za-z_])(?<![0-9]\.)([0-9]+)(?:\.0+)?(?![0-9]|\.[0-9])")


def numbers_in(text: str) -> set[int]:
    """Whole numbers in `text` as tokens: 7300, 7300.0 and 7300kcal read
    7300; 7300.5, 17300, 0.7300 and x7300 (inside an identifier or a key)
    do not."""
    return {int(m) for m in _NUMBER_RE.findall(text)}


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


def _date_value(col: str, today, monday) -> str:
    if col in ("start_date", "week_start"):
        d = monday
    elif col.startswith("expires"):
        d = today + timedelta(days=10)
    else:
        d = today
    return f"{d.isoformat()}T09:00:00+00:00" if col.endswith("_at") else d.isoformat()


def seed_household(conn, today) -> None:
    """One live row per household table, row id 1: its text sentinel in
    every free text column, its numeric sentinel in every free number,
    dates around `today`; GENERIC_COLUMNS and SEED_OVERRIDES fill the rest.
    settings_kv also gets household_settings."""
    monday = today - timedelta(days=today.weekday())
    for table in _seed_order(conn, HOUSEHOLD_TABLES):
        s, n = sentinel(table), numeric_sentinel(table)
        fks = {r[3]: r[2] for r in conn.execute(f"PRAGMA foreign_key_list({table})")}
        fixed = {**SEED_OVERRIDES.get(table, {}), **GENERIC_COLUMNS.get(table, {})}
        row = {}
        for _, col, ctype, _notnull, _default, pk in conn.execute(f"PRAGMA table_info({table})"):
            ctype = (ctype or "").upper()
            if col in fixed:
                row[col] = fixed[col]
            elif pk and "INT" in ctype:
                row[col] = 1
            elif col in fks:
                row[col] = None if fks[col] == table else 1
            elif "INT" in ctype:
                row[col] = n
            elif "REAL" in ctype:
                row[col] = float(n)
            elif "BLOB" in ctype:
                row[col] = s.encode()
            elif col.endswith("_json"):
                row[col] = json.dumps({"note": s, "n": n} if table == "plan_proposals" else [s])
            elif _DATE_COLUMN.search(col):
                row[col] = _date_value(col, today, monday)
            else:
                row[col] = s
        conn.execute(f"INSERT OR REPLACE INTO {table} ({', '.join(row)}) VALUES "
                     f"({', '.join('?' for _ in row)})", tuple(row.values()))
    for key, value in household_settings(sentinel("settings_kv"),
                                         numeric_sentinel("settings_kv")).items():
        conn.execute("INSERT OR REPLACE INTO settings_kv (key, value_json, updated_at, "
                     "is_default) VALUES (?, ?, ?, 0)",
                     (key, json.dumps(value), f"{today.isoformat()}T09:00:00+00:00"))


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
        if payload["generationConfig"]["responseSchema"]["type"] == "ARRAY":
            user = payload["contents"][0]["parts"][0]["text"]
            terms = json.loads(user.split("\n", 1)[1])
            value = [f"voce {i}" for i in range(len(terms))]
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
        if schema["name"] == "translate_terms":  # its root array is wrapped
            user = payload["messages"][-1]["content"]
            terms = json.loads(user.split("\n", 1)[1])
            value = {"result": [f"voce {i}" for i in range(len(terms))]}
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
}


class Canary(unittest.TestCase):
    """A database with sentinels in every household table, Gemini keyed and
    reachable only through `self.hosted`."""

    def setUp(self):
        reset_database()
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
            seed_household(conn, self.today)
        self.sentinels = {t: sentinel(t) for t in HOUSEHOLD_TABLES}
        self.numbers = {numeric_sentinel(t): t for t in HOUSEHOLD_TABLES}
        self.client = flask_app.test_client()
        token = self.client.get("/api/csrf-token").get_json()["csrf_token"]
        self.headers = {"X-Requested-With": "XMLHttpRequest", "X-CSRF-Token": token}

    def leaks(self, sent_list=None) -> list[tuple[str, str, str]]:
        """(table, "text" | "number", url) for each sentinel in a hosted
        request: text sentinels anywhere (URL, headers, body), numeric ones
        in the URL and body only (a header such as content-length is a
        number the transport makes, not data)."""
        out = []
        for sent in self.hosted.sent if sent_list is None else sent_list:
            low = sent.text().lower()
            out += [(table, "text", sent.url) for table, s in sorted(self.sentinels.items())
                    if s.lower() in low]
            data = sent.url + "\n" + sent.body.decode("utf-8", errors="replace")
            out += [(self.numbers[n], "number", sent.url)
                    for n in sorted(numbers_in(data) & set(self.numbers))]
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

    def test_every_household_table_holds_its_sentinels(self):
        conn = db._conn()
        for table in sorted(HOUSEHOLD_TABLES):
            with self.subTest(table):
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
                values = [v for row in rows for v in tuple(row)]
                text = " ".join(str(v) for v in values)
                has_text = self.sentinels[table] in text
                has_number = numeric_sentinel(table) in numbers_in(text)
                self.assertTrue(rows)
                self.assertEqual(has_text or has_number, table not in NO_FREE_COLUMN)
        self.assertEqual(len(set(self.sentinels.values())), len(HOUSEHOLD_TABLES))
        self.assertEqual(len(self.numbers), len(HOUSEHOLD_TABLES))
        # Household settings under the keys the app reads.
        n = numeric_sentinel("settings_kv")
        self.assertEqual(app_settings.kv_get("rotation_window_days"), n)
        self.assertEqual(app_settings.kv_get("allergy_exceptions"),
                         {"1": [sentinel("settings_kv")]})
        # Profile targets carry numbers.
        profile = db.get_user_profile()
        self.assertEqual(profile["rest_kcal_target"], numeric_sentinel("user_profile"))

    def test_the_seeded_rows_are_live(self):
        recipes = self.get("/api/recipes")["items"]
        self.assertIn(1, [r["id"] for r in recipes])
        pantry = self.get("/api/pantry")
        items = [i for bucket in pantry["buckets"].values() for i in bucket]
        self.assertIn(self.sentinels["pantry_items"], [i["display_name"] for i in items])
        monday = self.today - timedelta(days=self.today.weekday())
        plan = self.get(f"/api/plan/week?start={monday.isoformat()}")["plan"]
        cell = plan[self.today.isoformat()]["dinner"]
        self.assertEqual((cell["recipe_id"], cell["status"]), (1, "planned"))
        recipe = self.get("/api/recipes/1")
        self.assertEqual(recipe["notes"], self.sentinels["recipes"])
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

    def drive(self, method: str, path: str, body=None, expect: int = 200):
        """One request through the test client; background threads it
        starts are joined; the hosted requests it caused are counted
        against its route in self.driven."""
        rule, _ = self.url_adapter.match(path, method=method, return_rule=True)
        before = len(self.hosted.sent)
        _JoinedThread.started = []
        with mock.patch.object(threading, "Thread", _JoinedThread):
            response = self.client.open(path, method=method, json=body, headers=self.headers)
        for t in _JoinedThread.started:
            t.join(timeout=30)
            self.assertFalse(t.is_alive())
        self.assertEqual(response.status_code, expect,
                         f"{method} {path}: {response.get_data(as_text=True)[:300]}")
        key = (method, rule.rule)
        self.driven[key] = self.driven.get(key, 0) + len(self.hosted.sent) - before
        return response.get_json()

    def test_ai_routes_send_no_household_data(self):
        self.url_adapter = flask_app.url_map.bind("localhost")
        self.driven: dict[tuple[str, str], int] = {}
        gemini = next(p for p in store.providers(enabled_only=False) if p.kind == "gemini")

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
        # other household columns are not.
        self.drive("POST", "/api/recipes", {
            "name": "Charred kabocha bowl",
            "ingredients": ["300 g charred kabocha wedges"],
            "steps": ["Roast the squash."],
            "accept_incomplete_nutrition": True,
        }, expect=201)
        self.drive("PATCH", "/api/recipes/1", {
            "ingredients": ["2 roasted leek halves"],
            "accept_incomplete_nutrition": True,
        })
        # Status, activity, providers, a provider change, the manual tests.
        for path in ("/api/ai/status", "/api/ai/usage", "/api/ai/providers"):
            self.drive("GET", path)
        self.drive("PATCH", f"/api/ai/providers/{gemini.id}", {"enabled": True})
        self.assertTrue(self.drive("POST", f"/api/ai/providers/{gemini.id}/test", {})["ok"])
        # Provider CRUD (R2.4): add, reorder, edit, delete; nothing is sent.
        created = self.drive("POST", "/api/ai/providers", {
            "kind": "openai_compat", "label": "Home server",
            "base_url": "http://10.0.0.1:8080/v1", "models": {"fast": "assistant"},
            "context_tokens": 8192, "key": "sk-canary-0123456789"}, expect=201)["provider"]  # fake fixture  gitleaks:allow
        ids = [p["id"] for p in self.get("/api/ai/providers")["providers"]]
        self.drive("POST", "/api/ai/providers/order", {"ids": list(reversed(ids))})
        self.drive("PATCH", f"/api/ai/providers/{created['id']}", {"key": None})
        self.drive("DELETE", f"/api/ai/providers/{created['id']}")

        self.assertLessEqual(DRIVEN_ROUTES, set(self.driven))
        for route in sorted(DRIVEN_ROUTES):
            with self.subTest(route=route):
                if route in SENDING_ROUTES:  # not vacuous
                    self.assertGreater(self.driven[route], 0)
                else:
                    self.assertEqual(self.driven[route], 0)
        self.assertEqual(self.ok_tasks(), self.generic_tasks())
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
            "steps": ["Roast the squash."], "accept_incomplete_nutrition": True}, expect=201)
        self.drive("PATCH", "/api/recipes/1", {
            "ingredients": ["2 roasted leek halves"], "accept_incomplete_nutrition": True})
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

    # -- the personal task

    # TODO R3: loop over every registered personal task (recipe_generate_local).
    # TODO R4: also search for the base64 of the BLOB sentinels (image inputs).
    def test_a_personal_task_makes_no_hosted_request(self):
        registry.tasks()  # the built-in tasks first
        patcher = mock.patch.dict(registry.REGISTRY._tasks)
        patcher.start()
        self.addCleanup(patcher.stop)
        registry.register(Task(
            name="canary_personal", privacy=PERSONAL, role="quality",
            inputs={"note": Spec("text", max=500, origin=HOUSEHOLD)},
            output_schema={"type": "object",
                           "properties": {"answer": {"type": "string", "maxLength": 50}},
                           "required": ["answer"]},
            build=lambda i: Prompt("Answer in JSON.", i["note"]),
            max_output_tokens=256, attempt_timeout_s=30, total_timeout_s=90,
            daily_cap=UNLIMITED, interactive=True,
        ))
        # The hosted fake is up: a generic task gets through.
        ai.run("translate_terms", terms=["chickpea stew"])
        before = len(self.hosted.sent)
        self.assertEqual(before, 1)
        note = db._conn().execute("SELECT display_name FROM pantry_items").fetchone()[0]
        self.assertEqual(note, self.sentinels["pantry_items"])
        with self.assertRaises(ai.AIUnavailable) as caught:
            ai.run("canary_personal", note=note)
        self.assertEqual(caught.exception.reason, "local_ai_required")
        self.assertEqual(ai.available("canary_personal"),
                         R.Availability("off", "local_ai_required"))
        status = self.get("/api/ai/status")["tasks"]
        self.assertEqual(status["canary_personal"]["state"], "off")
        self.assertEqual(len(self.hosted.sent), before)  # zero hosted requests
        row = db._conn().execute(
            "SELECT status, error_code, privacy, locality FROM ai_calls "
            "WHERE task = 'canary_personal'").fetchone()
        self.assertEqual(tuple(row), ("refused", "local_ai_required", "personal", "none"))
        self.assertNoLeak()
        # Release 2 step 3 adds a fake local provider: there the sentinels
        # must appear in the local request body.

    # -- the check itself

    def test_the_check_sees_a_sentinel_that_is_sent(self):
        # Not blind: household values handed to a generic task are caught,
        # text and numbers alike.
        leaked = db._conn().execute("SELECT display_name FROM pantry_items").fetchone()[0]
        kcal = db.get_user_profile()["rest_kcal_target"]
        ai.run("translate_terms", terms=[leaked, f"{kcal} kcal", f"{float(kcal)}"])
        self.assertEqual(sorted({(t, k) for t, k, _ in self.leaks()}),
                         [("pantry_items", "text"), ("user_profile", "number")])

    def test_a_header_number_is_not_a_leak(self):
        n = numeric_sentinel("prepared_movements")
        url = G.API_BASE + "/models/m:generateContent"
        quiet = Sent(url, f"content-length: {n}\nx-goog-api-key: {KEY}", b'{"a": "b"}')
        self.assertEqual(self.leaks([quiet]), [])
        loud = Sent(url, "content-length: 12", f'{{"a": {n}}}'.encode())
        self.assertEqual(self.leaks([loud]), [("prepared_movements", "number", url)])
        in_url = Sent(f"{url}?n={n}", "content-length: 12", b"{}")
        self.assertEqual([k for _, k, _ in self.leaks([in_url])], ["number"])

    def test_numbers_are_matched_as_whole_tokens(self):
        self.assertEqual(numbers_in("a 7300 b 7301.0, c 7302. d 7303kcal"),
                         {7300, 7301, 7302, 7303})
        self.assertEqual(numbers_in("17300 7300.5 0.7300 x7300 key-a7300") & {7300}, set())


if __name__ == "__main__":
    unittest.main()
