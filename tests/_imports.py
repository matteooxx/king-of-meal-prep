"""The import walker of the packaging test (tests/test_z_packaging.py): every
module name a Python file imports, wherever the import sits (module level,
inside a function, a `try` or an `if`), relative names made absolute, and
importlib.import_module / __import__ calls with a literal name (`package=`
given by position or keyword). An import is "guarded" inside an `if
TYPE_CHECKING:` body or a `try` that catches ImportError (or a parent of
it, or everything). `closure` follows them through a tree.
tests/test_z_ai_boundary.py keeps its own copy of the walking rules (to be
merged in a later cleanup).

The file name starts with an underscore, so unittest discovery (pattern
test*.py) never collects it.
"""
from __future__ import annotations

import ast
import sys
from importlib.machinery import PathFinder
from dataclasses import dataclass
from pathlib import Path

_REPO = Path(__file__).resolve().parents[1]


class UnmodelledImport(ValueError):
    """An import whose module name is computed at run time."""


@dataclass(frozen=True)
class Imported:
    line: int
    module: str | None              # absolute dotted name; None: computed at run time
    names: tuple[str, ...] | None   # `from module import names`; None for `import module`
    guarded: bool = False           # may fail at run time without harm (see the docstring)


def _absolute(package: str, level: int, name: str) -> str:
    """`name` imported `level` dots up from `package` ("" for a script or a
    top-level module, where Python refuses any relative import)."""
    if level == 0:
        return name
    parts = package.split(".") if package else []
    if level > len(parts):
        raise ImportError(f"relative import beyond the top package ({level} dots from {package!r})")
    base = parts[:len(parts) - level + 1]
    return ".".join(base + ([name] if name else []))


def _literal(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _dynamic(call: ast.Call) -> Imported | None:
    func = call.func
    called = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
    if called not in ("import_module", "__import__") or not call.args:
        return None
    name = _literal(call.args[0])
    if name is None:
        return Imported(call.lineno, None, None)
    if called == "import_module" and name.startswith("."):
        package = _literal(call.args[1]) if len(call.args) > 1 else None
        for keyword in call.keywords:
            if keyword.arg == "package":
                package = _literal(keyword.value)
        if package is None:
            return Imported(call.lineno, None, None)
        level = len(name) - len(name.lstrip("."))
        name = _absolute(package, level, name.lstrip("."))
    return Imported(call.lineno, name, None)


_IMPORT_ERRORS = {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}


def _guards(node) -> bool:
    """`if TYPE_CHECKING:` / `if typing.TYPE_CHECKING:`, or a `try` with a
    handler for ImportError, a parent of it, or anything (bare `except:`)."""
    if isinstance(node, ast.If):
        test = node.test
        return (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING")
    if isinstance(node, ast.Try):
        for handler in node.handlers:
            kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
            if handler.type is None or any(
                    getattr(k, "id", getattr(k, "attr", None)) in _IMPORT_ERRORS for k in kinds):
                return True
    return False


def _walk(node, guarded: bool = False):
    """(node, guarded) for every node: like ast.walk, but only the body of
    a guarding `if` or `try` is guarded (not its else, handlers or finally)."""
    yield node, guarded
    if _guards(node):
        guarded_part = node.body
        rest = [node.test] if isinstance(node, ast.If) else node.handlers + node.finalbody
        rest += node.orelse
    else:
        guarded_part, rest = [], list(ast.iter_child_nodes(node))
    for child in guarded_part:
        yield from _walk(child, True)
    for child in rest:
        yield from _walk(child, guarded)


def imports(path: Path, package: str) -> list[Imported]:
    """What `path` imports; `package` is the package its relative imports
    resolve against (for a/b/__init__.py "a.b", for a/b/c.py "a.b", for a
    top-level module or a script "")."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    out = []
    for node, guarded in _walk(tree):
        if isinstance(node, ast.Import):
            out += [Imported(node.lineno, alias.name, None, guarded) for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            module = _absolute(package, node.level, node.module or "")
            out.append(Imported(node.lineno, module, tuple(a.name for a in node.names), guarded))
        elif isinstance(node, ast.Call) and (found := _dynamic(node)) is not None:
            out.append(Imported(found.line, found.module, found.names, guarded))
    return out


def bound_names(path: Path) -> set[str] | None:
    """Names a module binds anywhere (assignments, defs, classes, imports);
    None when it may bind anything (`import *` or a module `__getattr__`)."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == "__getattr__":
                return None
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    return None
                names.add(alias.asname or alias.name.split(".")[0])
    return names


def _locate(dotted: str, search) -> list[Path] | None:
    """Files that importing `dotted` runs (packages first); [] when it is not
    first-party, None when its top-level name is but the module is missing."""
    parts = dotted.split(".")
    base = next((b for b in search if (b / f"{parts[0]}.py").is_file() or (b / parts[0]).is_dir()), None)
    files = []
    for i in range(len(parts) if base else 0):
        path = base.joinpath(*parts[:i + 1])
        if (path / "__init__.py").is_file():
            files.append(path / "__init__.py")
        elif path.with_suffix(".py").is_file():
            files.append(path.with_suffix(".py"))
        elif not (path.is_dir() and any(path.glob("*.py"))):  # namespace packages pass
            return None
    return files


def _installed(top: str, root: Path) -> bool:
    """Standard library, built in, or found on sys.path without the
    repository's own top-level directories (REPO, `root` and tests/, where
    a first-party module would be found): an in-repo .venv still counts."""
    if top == "__future__" or top in sys.stdlib_module_names or top in sys.builtin_module_names:
        return True
    ours = {_REPO, root.resolve(), _REPO / "tests"}
    path = [p for p in sys.path if Path(p or ".").resolve() not in ours]
    return PathFinder.find_spec(top, path) is not None


def closure(root: Path, entries) -> tuple[set[str], list[tuple[str, str]]]:
    """(repository-relative files reached, [(name, problem)]) from `entries`,
    [(kind "module" | "script", name, sys.path)]: every first-party import,
    followed. An import found in neither the tree, the standard library nor
    the installed packages is a problem, and so is `from package import n`
    when `n` is neither a submodule nor bound in the package."""
    reached, problems = set(), []
    for kind, name, search in entries:
        queue = _locate(name, search) if kind == "module" else [root / name] * (root / name).is_file()
        if not queue and not (kind == "module" and queue == [] and _installed(name.split(".")[0], root)):
            problems.append((name, "run by the image but not in the repository"))
        while queue:
            path = queue.pop()
            rel = path.relative_to(root).as_posix()
            if rel in reached:
                continue
            reached.add(rel)
            base = max((b for b in search if path.is_relative_to(b)), key=lambda b: len(b.parts))
            for imp in imports(path, ".".join(path.parent.relative_to(base).parts)):
                if imp.module is None:
                    raise UnmodelledImport(f"{rel}:{imp.line}: import with a computed name")
                files = _locate(imp.module, search)
                if files == [] and imp.guarded:  # optional third-party import
                    continue
                if not files and not (files == [] and _installed(imp.module.split(".")[0], root)):
                    problems.append((imp.module, f"imported by {rel} but not found"))
                elif files:
                    queue += files
                    bound = bound_names(files[-1]) if files[-1].name == "__init__.py" else None
                    for n in imp.names or ():
                        sub = _locate(f"{imp.module}.{n}", search)
                        queue += sub or []
                        if not sub and bound is not None and n != "*" and n not in bound:
                            problems.append((f"{imp.module}.{n}", f"imported by {rel} but not found"))
    return reached, problems
