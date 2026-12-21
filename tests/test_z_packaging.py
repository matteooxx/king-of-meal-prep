"""R1.10: the runtime image carries every first-party module it runs (a static
check; the real guard is scripts/container-smoke.sh on the built image).
Entry points: gunicorn's `<module>:<app>` and `python <script>` / `python -m
<module>` in CMD, ENTRYPOINT and HEALTHCHECK, plus OPERATOR_COMMANDS. Their
import closure (tests/_imports.py; a missing module fails) must land at its
own path through the runtime stage's COPY lines (`--from=` and URL ADDs
skipped, `--exclude` counted conservatively) and be excluded by no
.dockerignore line. What may bring repository files in a way this cannot
model (a local ADD, a variable, --parents, a heredoc, a computed import, a
multi-level glob ignore line, or a `!` line other than the one accepted:
`!tests/fixtures/ai/`, the AI golden samples) raises.

R2.9: compose.ai-network.example.yaml stays a template: app keeps `default`,
the one other network is external and named by the placeholder, and the
comment states the accepted exposure (owner H10).
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_ROOT = data_dir()  # every test module fences the test database first (unused here)

import fnmatch  # noqa: E402
import json  # noqa: E402
import posixpath  # noqa: E402
import re  # noqa: E402
import shlex  # noqa: E402
import shutil  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402

from _imports import UnmodelledImport, closure  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
OPERATOR_COMMANDS = ("python scripts/init-local-env.py", "python scripts/restore-backup.py",
                     "python -m nutrition.bootstrap")  # first start, restore, nutrition refresh


class PackagingParseError(UnmodelledImport):
    """Something that may bring repository files the test cannot model."""


def runtime_stage(root: Path) -> list[tuple[str, str]]:
    """(INSTRUCTION, arguments) after the last FROM, continuations joined."""
    out, buf = [], ""
    for line in (root / "Dockerfile").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if re.match(r"#\s*escape\s*=", line) and not out:
            raise PackagingParseError("the escape directive is not modelled")
        if line and not line.startswith("#"):
            buf += " " + line.rstrip("\\")
            if not line.endswith("\\"):
                keyword, _, args = buf.strip().partition(" ")
                if re.search(r"<<-?\s*['\"]?\w", args):
                    raise PackagingParseError(f"heredoc in {keyword} is not modelled")
                out.append((keyword.upper(), args.strip()))
                buf = ""
    return out[max(i for i, (k, _) in enumerate(out) if k == "FROM") + 1:]


def read_dockerfile(root: Path):
    """(workdir, [(source, where it lands, glob?, excludes)], [command tokens])."""
    workdir, copies, commands = "/", [], []
    for keyword, args in runtime_stage(root):
        if keyword in ("WORKDIR", "COPY", "ADD") and "$" in args:
            raise PackagingParseError(f"{keyword} {args}: variables are not modelled")
        if keyword == "WORKDIR":
            workdir = posixpath.normpath(posixpath.join(workdir, args))
        elif keyword in ("CMD", "ENTRYPOINT") or (keyword == "HEALTHCHECK" and " CMD " in f" {args} "):
            command = f" {args}".split(" CMD ", 1)[-1].strip()
            commands.append(json.loads(command) if command.startswith("[") else [command])
        elif keyword in ("COPY", "ADD"):
            tokens = json.loads(args) if args.startswith("[") else args.split()
            flags = [t for t in tokens if t.startswith("--")]
            *sources, dest = [t for t in tokens if not t.startswith("--")]
            if any(f.startswith("--from=") for f in flags) or (
                    keyword == "ADD" and all(re.match(r"(https?|git)://|git@", s) for s in sources)):
                continue  # nothing from the repository
            if keyword == "ADD" or any(not f.startswith(("--chown=", "--chmod=", "--link", "--exclude="))
                                       for f in flags):
                raise PackagingParseError(f"{keyword} {args}: not modelled")
            excludes = [f.split("=", 1)[1].strip("/").split("/")[0] for f in flags if f.startswith("--exclude=")]
            for source in map(posixpath.normpath, sources):
                glob = bool(re.search(r"[*?\[]", source))
                if glob and "/" in source:
                    raise PackagingParseError(f"COPY {source}: only top-level globs are modelled")
                whole = glob or (root / source).is_dir() or not dest.endswith("/")  # lands as dest itself
                lands = posixpath.join(workdir, dest, "" if whole else posixpath.basename(source))
                copies.append((source, posixpath.normpath(lands), glob, excludes))
    return workdir, copies, commands


def entry_points(tokens: list[str]) -> list[tuple[str, str]]:
    """[("module" | "script", name)] a command runs (`sh -c` strings split too)."""
    words = []
    for token in tokens:
        try:
            words += shlex.split(token)
        except ValueError:  # quotes inside `python -c` code
            words.append(token)
    found = []
    for i, word in enumerate(words):
        rest = [w for w in words[i + 1:] if w not in ("-u", "-B", "-O", "-I", "-E", "-s")]
        if posixpath.basename(word) == "gunicorn":
            # The last module:attr (option values such as `--bind unix:sock` come first).
            apps = [m.group(1) for w in rest if (m := re.fullmatch(r"([A-Za-z_][\w.]*):[A-Za-z_]\w*(\(\))?", w))]
            found += [("module", apps[-1])] if apps else []
        elif re.fullmatch(r"python3?(\.\d+)?", posixpath.basename(word)) and rest:
            if rest[0] == "-m" and len(rest) > 1:
                found.append(("module", rest[1]))
            elif rest[0].endswith(".py"):
                found.append(("script", rest[0]))
    return found


def _ignored(pattern: str, rel: str) -> bool:
    clean = posixpath.normpath(pattern.lstrip("/"))  # `./ai`, `ai/` and `/ai` are `ai`
    name = clean.removeprefix("**/")
    if pattern.startswith("!") or "/" in name and re.search(r"[*?\[]", name):
        raise PackagingParseError(f".dockerignore line {pattern!r} is not modelled")
    if clean.startswith("**/"):
        return any(fnmatch.fnmatchcase(part, name) for part in rel.split("/"))
    return rel == name or rel.startswith(name + "/") or fnmatch.fnmatchcase(rel.split("/")[0], name)


def _copied(key: str, root: Path, workdir: str, copies) -> bool:
    for source, lands, glob, excludes in copies:
        if glob:
            ok = "/" not in key and (root / key).is_file() and fnmatch.fnmatchcase(key, source) and lands == workdir
        else:
            inside = source == "." or key == source or key.startswith(source + "/")  # `COPY . .`
            ok = inside and lands == posixpath.normpath(posixpath.join(workdir, source))
        if ok and not any(fnmatch.fnmatchcase(key.split("/")[0], e) for e in excludes):
            return True
    return False


def image_entries(root: Path, workdir: str, commands) -> list:
    """[(kind, name, sys.path)] of what the image runs: modules from the app
    directory, scripts from their own directory and then the app directory
    (which the scripts add themselves)."""
    runs = [e for c in commands for e in entry_points(c)]
    if not any(kind == "module" for kind, _ in runs):
        raise PackagingParseError("no gunicorn app or python -m module in CMD/ENTRYPOINT")
    entries = []
    for kind, name in runs + [e for c in OPERATOR_COMMANDS for e in entry_points([c])]:
        rel = posixpath.relpath(posixpath.join(workdir, name), workdir)
        if kind == "module":
            entries.append((kind, name, (root,)))
        elif not rel.startswith(".."):  # scripts outside the app directory are not ours
            entries.append((kind, rel, (root / posixpath.dirname(rel), root)))
    return entries


def packaging_problems(root: Path) -> list[tuple[str, str]]:
    """[(module or path, what is wrong)] for the tree at `root`."""
    workdir, copies, commands = read_dockerfile(root)
    reached, problems = closure(root, image_entries(root, workdir, commands))
    ignore = root / ".dockerignore"
    rules = [s for s in map(str.strip, ignore.read_text(encoding="utf-8").splitlines())
             if s and not s.startswith("#")] if ignore.exists() else []
    # The one re-inclusion modelled: the AI golden samples (data, never imported).
    rules = [r for r in rules if r != AI_FIXTURES_KEEP]
    for rel in sorted(reached):
        top = rel.split("/")[0]
        key = top if (root / top / "__init__.py").is_file() else rel  # a package is copied whole
        if not _copied(key, root, workdir, copies):
            problems.append((key, "not copied to its own path in the runtime stage"))
        problems += [(key, f"excluded by .dockerignore ({p})") for p in rules if _ignored(p, rel)]
    return sorted(set(problems))


AI_COPY = "COPY --chown=king:king ai/ ai/\n"
AI_FIXTURES_KEEP = "!tests/fixtures/ai/"
NEWPKG = [("newpkg/__init__.py", None, "X = 1\n"),
          ("ai/store.py", "import db  #", "try:\n    import newpkg\nexcept ImportError:\n    pass\nimport db  #")]
# (what, [(file, old text or None to write the file, new text or None to delete it)], problems)
MUTATIONS = [
    ("ai COPY dropped", [("Dockerfile", AI_COPY, "")], {"ai"}),
    ("ai COPY in the builder only", [("Dockerfile", AI_COPY, ""), ("Dockerfile", "COPY requirements.txt .\n",
                                     "COPY requirements.txt .\n" + AI_COPY)], {"ai"}),
    ("new package imported in a try, not copied", NEWPKG, {"newpkg"}),
    ("new package copied", NEWPKG + [("Dockerfile", AI_COPY, AI_COPY + "COPY newpkg/ newpkg/\n")], set()),
    *((f".dockerignore {line}", [(".dockerignore", None, f"tests/\n{line}\n")], {"ai"})
      for line in ("ai", "ai/", "/ai", "./ai", "**/tasks", "a?")),
    ("import_module('.gtin', package=)", [("app.py", "\nimport ai\n", "\nimport ai\nimport importlib\n"
                                          "_GTIN = importlib.import_module('.gtin', package='barcodes')\n")], set()),
    ("clock.py deleted", [("clock.py", None, None)], {"clock"}),
    ("recipes/ai_import.py deleted", [("recipes/ai_import.py", None, None)], {"recipes.ai_import"}),
    ("restore script deleted", [("scripts/restore-backup.py", None, None)], {"scripts/restore-backup.py"}),
    ("HEALTHCHECK script not copied", [("scripts/probe.py", None, "import config\n"), ("Dockerfile",
     '["python", "-c",', '["python", "scripts/probe.py", "-c",')], {"scripts/probe.py"}),
    ("ENTRYPOINT module missing", [("Dockerfile", "USER 1000:1000\n",
                                    'USER 1000:1000\nENTRYPOINT ["python", "-m", "ghost"]\n')], {"ghost"}),
    ("ADD of a URL, COPY --exclude of other files", [
        ("Dockerfile", "EXPOSE 5002\n", "EXPOSE 5002\nADD https://example.com/x.txt /tmp/x.txt\n"),
        ("Dockerfile", AI_COPY, AI_COPY.replace("COPY", "COPY --exclude=*.md"))], set()),
    ("COPY --exclude inside ai", [("Dockerfile", AI_COPY, AI_COPY.replace("COPY", "COPY --exclude=ai/tasks"))],
     {"ai"}),  # conservatively not counted
    ("COPY . . instead of the list", [("Dockerfile", "COPY --chown=king:king *.py ./\n", "COPY . .\n"),
                                      ("Dockerfile", AI_COPY, "")], set()),
    ("gunicorn options with module:attr values", [("Dockerfile", "exec gunicorn --bind",
                                                   "exec gunicorn --user king:king --bind unix:sock --bind")], set()),
    *((f"third-party import {how}", [("app.py", "\nimport ai\n", f"\nimport ai\n{code}\n")], expected)
      for how, code, expected in (
          ("unguarded", "import notinstalled", {"notinstalled"}),
          ("under try/except ImportError", "try:\n    import notinstalled\nexcept ImportError:\n    pass", set()),
          ("under a bare except", "try:\n    import notinstalled\nexcept:\n    pass", set()),
          ("under try/except ValueError", "try:\n    import notinstalled\nexcept ValueError:\n    pass",
           {"notinstalled"}),
          ("under if TYPE_CHECKING", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
                                     "    import notinstalled", set()),
          ("under if typing.TYPE_CHECKING", "import typing\nif typing.TYPE_CHECKING:\n"
                                            "    from notinstalled import x", set()),
          ("in the else of if TYPE_CHECKING", "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n"
                                              "    pass\nelse:\n    import notinstalled", {"notinstalled"}))),
    ("guarded first-party module missing", [("app.py", "\nimport ai\n", "\nimport ai\n"
                                             "try:\n    import barcodes.nothere\nexcept ImportError:\n    pass\n")],
     {"barcodes.nothere"}),
]
UNMODELLED = [("Dockerfile", "ADD ai/ ai/\n"), ("Dockerfile", "COPY $SRC ai/\n"),
              ("Dockerfile", "COPY --parents ai/ ./\n"), ("Dockerfile", "COPY <<EOF x.py\nEOF\n"),
              (".dockerignore", "!ai/\n"), ("app.py", "import importlib\nimportlib.import_module(__name__)\n")]

AI_NET_OVERLAY = "compose.ai-network.example.yaml"
# Its whole YAML body (comments and blank lines dropped): any other network
# name, a `name:` key, or a missing `default` is a change to review here.
AI_NET_BODY = ["services:", "  app:", "    networks:", "      - default", "      - <ai-network>",
               "networks:", "  <ai-network>:", "    external: true"]
AI_NET_H10 = ("King has no login", "with owner rights", "does not limit this",
              "Only trusted containers may join this network")


class PackagingTests(unittest.TestCase):

    def tree(self) -> Path:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        shutil.copytree(REPO, tree := Path(temp.name) / "repo", ignore=shutil.ignore_patterns(
            ".git", ".council", "runtime", "datasets", "__pycache__", "static", "templates", "docs",
            ".venv", "venv", "node_modules"))
        return tree

    def test_the_repository_image_carries_everything_it_runs(self):
        self.assertEqual(packaging_problems(REPO), [])
        workdir, _, commands = read_dockerfile(REPO)
        entries = image_entries(REPO, workdir, commands)
        self.assertIn(("module", "app"), [e[:2] for e in entries])
        reached, _ = closure(REPO, entries)  # from-submodule imports, import_module("ai.tasks")
        self.assertLessEqual({"ai/tasks/recipe_generate.py", "ai/adapters/gemini.py", "clock.py",
                              "nutrition/bootstrap.py", "scripts/restore-backup.py"}, reached)

    def test_the_ai_check_script_and_its_samples_are_in_the_image(self):
        # scripts/check-ai-provider.py finds its samples at <its parent's parent>/tests/fixtures/ai.
        workdir, copies, _ = read_dockerfile(REPO)
        landed = {source: lands for source, lands, _, _ in copies}
        self.assertEqual(workdir, "/app")
        self.assertEqual(landed.get("scripts/check-ai-provider.py"), "/app/scripts/check-ai-provider.py")
        self.assertEqual(landed.get("tests/fixtures/ai"), "/app/tests/fixtures/ai")
        self.assertFalse([s for s in landed if s.startswith("tests") and s != "tests/fixtures/ai"])
        rules = (REPO / ".dockerignore").read_text(encoding="utf-8").split()
        # The last matching rule wins: nothing after the negation may exclude a sample again.
        self.assertIn(AI_FIXTURES_KEEP, rules)
        later = rules[len(rules) - rules[::-1].index(AI_FIXTURES_KEEP):]
        self.assertEqual([r for r in later if _ignored(r, "tests/fixtures/ai/x.json")], [])
        self.assertTrue((REPO / "tests/fixtures/ai").is_dir())

    def apply(self, tree: Path, edits) -> None:
        for rel, old, new in edits:
            path = tree / rel
            if old is None:
                path.unlink() if new is None else path.parent.mkdir(parents=True, exist_ok=True) or path.write_text(new)
            else:
                self.assertEqual(path.read_text().count(old), 1, old)
                path.write_text(path.read_text().replace(old, new))

    def test_each_mutation_is_caught(self):
        for what, edits, expected in MUTATIONS:
            with self.subTest(what):
                self.apply(tree := self.tree(), edits)
                self.assertEqual({name for name, _ in packaging_problems(tree)}, expected)

    def test_packages_in_an_in_repo_venv_count_as_installed(self):
        tree = self.tree()  # the docs create .venv at the repository root
        site = tree / ".venv" / "lib" / "python3.15" / "site-packages"
        self.apply(tree, [(".venv/lib/python3.15/site-packages/fakethird/__init__.py", None, ""),
                          ("app.py", "\nimport ai\n", "\nimport ai\nimport fakethird\n")])
        self.assertEqual({name for name, _ in packaging_problems(tree)}, {"fakethird"})  # not on sys.path
        sys.path.insert(0, str(site))
        self.addCleanup(sys.path.remove, str(site))
        self.assertEqual(packaging_problems(tree), [])

    def test_what_the_check_cannot_model_raises(self):
        for rel, added in UNMODELLED:
            with self.subTest(added):
                tree = self.tree()
                (tree / rel).write_text((tree / rel).read_text() + added)
                self.assertRaises(UnmodelledImport, packaging_problems, tree)

    def test_the_ai_net_overlay_is_a_placeholder_template(self):
        lines = (REPO / AI_NET_OVERLAY).read_text(encoding="utf-8").splitlines()
        body = [line.rstrip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(body, AI_NET_BODY)
        comment = " ".join(line.strip().lstrip("#").strip() for line in lines if line.lstrip().startswith("#"))
        for phrase in AI_NET_H10:
            self.assertIn(phrase, comment)


if __name__ == "__main__":
    unittest.main()
