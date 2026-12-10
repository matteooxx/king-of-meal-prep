"""The shared test guard (tests/_db_guard.py, owner decision in R1.6
reviews #14b, #14c and #14d): the tests make their own temporary database,
accept only absolute locations strictly under the system temporary
directory, refuse a `config` imported before the guard and a temporary
directory too wide (or inside the repository) to fence anything, and every
test module calls the guard at its top.

Each test runs with tempfile's temporary directory pointed at a fresh
scratch/t, so "outside the temporary directory" is scratch/outside: nothing
here writes outside the real temporary directory, and the repository's
./runtime is only ever named, never written. Subprocess runs get
TMPDIR=scratch/t and a scratch working directory."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
REPO = TESTS.parent
sys.path.insert(0, str(TESTS))
import _db_guard as guard  # noqa: E402

_DATA = guard.data_dir()  # every test module fences the test database first

VARIABLES = ("DB_PATH", "DB_BACKUP_DIR", "APP_ENV_PATH", "NUTRITION_DB",
             "ENV_MARKER_PATH")
SENTINEL = b"sentinel: the real database would be here"


def snapshot(path: Path) -> list[str] | None:
    """Every file and directory under `path` (None if it does not exist)."""
    if not path.exists():
        return None
    return sorted(str(p.relative_to(path)) for p in path.rglob("*"))


def clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in VARIABLES}
    env.update(extra)
    return env


class GuardCase(unittest.TestCase):

    def setUp(self):
        # scratch lives in the real temporary directory; the guard sees
        # scratch/t as the temporary directory, so scratch/outside is
        # outside it. The run's environment, modules and directory come back.
        self.scratch = Path(tempfile.mkdtemp(prefix="db-guard-")).resolve()
        self.addCleanup(shutil.rmtree, self.scratch, True)
        self.temp = self.scratch / "t"
        self.temp.mkdir()
        self.outside = self.scratch / "outside"
        for patcher in (mock.patch.dict(os.environ), mock.patch.dict(sys.modules),
                        mock.patch.object(tempfile, "tempdir", str(self.temp))):
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in VARIABLES:
            os.environ.pop(name, None)
        sys.modules.pop("config", None)
        kept = list(guard._KEPT)
        self.addCleanup(self._drop_new_dirs, kept)
        self.addCleanup(os.chdir, os.getcwd())

    @staticmethod
    def _drop_new_dirs(kept):
        for directory in guard._KEPT[len(kept):]:
            directory.cleanup()
        guard._KEPT[:] = kept

    def outside_probe(self) -> Path:
        """scratch/outside, holding one sentinel file: outside the guard's
        temporary directory, inside the real one."""
        self.outside.mkdir(exist_ok=True)
        (self.outside / "data.db").write_bytes(SENTINEL)
        self.assertFalse(guard.is_under_tempdir(str(self.outside / "data.db")))
        return self.outside

    def work_dir(self, *, sentinels=()) -> Path:
        """A working directory under the guard's temporary directory (so a
        relative path resolves inside it), with sentinel files."""
        work = self.temp / "work"
        work.mkdir(exist_ok=True)
        for rel in sentinels:
            (work / rel).parent.mkdir(parents=True, exist_ok=True)
            (work / rel).write_bytes(SENTINEL)
        return work

    def assertProbeIntact(self, probe: Path):
        self.assertEqual(snapshot(probe), ["data.db"])  # nothing deleted or added
        self.assertEqual((probe / "data.db").read_bytes(), SENTINEL)

    def assertSentinels(self, work: Path, rels):
        for rel in rels:
            self.assertEqual((work / rel).read_bytes(), SENTINEL, rel)

    def assertRefused(self, value: str = "", *, says: str):
        before = dict(os.environ)
        with self.assertRaises(guard.UnsafeDBPath) as caught:
            guard.data_dir()
        message = str(caught.exception)
        self.assertIn(says, message)
        if value:
            self.assertNotIn(value, message)
        self.assertNotIn("/", message)  # no path of any kind
        self.assertEqual(dict(os.environ), before)  # nothing set or changed
        return caught.exception


class UnsetTests(GuardCase):

    def test_the_fenced_variables(self):
        self.assertEqual(guard.VARIABLES, VARIABLES)
        self.assertEqual(guard.CONFIG_CACHED,
                         ("DB_PATH", "APP_ENV_PATH", "NUTRITION_DB", "ENV_MARKER_PATH"))

    def test_unset_makes_a_temporary_directory_for_all_five(self):
        root = guard.data_dir()
        self.assertTrue(root.is_dir())
        self.assertTrue(guard.is_under_tempdir(str(root)))
        self.assertEqual(os.environ["DB_PATH"], str(root / "data.db"))
        self.assertEqual(os.environ["DB_BACKUP_DIR"], str(root / "backups"))
        self.assertEqual(os.environ["APP_ENV_PATH"], str(root / "app.env"))
        self.assertEqual(os.environ["NUTRITION_DB"], str(root / "nutrition.db"))
        self.assertEqual(os.environ["ENV_MARKER_PATH"], str(root / ".env-changed"))
        # The directory is kept for the life of the process.
        self.assertEqual(Path(guard._KEPT[-1].name), root)

    def test_a_second_call_reuses_the_first_directory(self):
        root = guard.data_dir()
        self.assertEqual(guard.data_dir(), root)
        self.assertEqual(os.environ["DB_PATH"], str(root / "data.db"))

    def test_an_exported_marker_is_replaced_when_db_path_is_unset(self):
        # Review #14d, E3: ENV_MARKER_PATH=./runtime/.env-changed exported.
        os.environ["ENV_MARKER_PATH"] = "./runtime/.env-changed"
        root = guard.data_dir()
        self.assertEqual(os.environ["ENV_MARKER_PATH"], str(root / ".env-changed"))


class SetUnderTempTests(GuardCase):

    def test_a_path_under_the_temporary_directory_is_accepted(self):
        database = self.temp / "db" / "data.db"
        os.environ["DB_PATH"] = str(database)
        self.assertEqual(guard.data_dir(), database.parent)
        self.assertEqual(os.environ["DB_PATH"], str(database))
        # Unset siblings go next to the database, never to ./runtime.
        for name, file in (("DB_BACKUP_DIR", "backups"), ("APP_ENV_PATH", "app.env"),
                           ("NUTRITION_DB", "nutrition.db"),
                           ("ENV_MARKER_PATH", ".env-changed")):
            self.assertEqual(os.environ[name], str(database.parent / file))

    def test_siblings_already_under_the_temporary_directory_are_kept(self):
        os.environ["DB_PATH"] = str(self.temp / "data.db")
        os.environ["DB_BACKUP_DIR"] = str(self.temp / "elsewhere" / "backups")
        os.environ["ENV_MARKER_PATH"] = str(self.temp / "elsewhere" / ".marker")
        guard.data_dir()
        self.assertEqual(os.environ["DB_BACKUP_DIR"],
                         str(self.temp / "elsewhere" / "backups"))
        self.assertEqual(os.environ["ENV_MARKER_PATH"],
                         str(self.temp / "elsewhere" / ".marker"))

    def test_both_sides_are_resolved(self):
        # The temporary directory reached through a symlink (as /var ->
        # /private/var on macOS): a resolved DB_PATH is still under it, and
        # so is a DB_PATH spelled through the link.
        real = self.scratch / "real"
        real.mkdir()
        link = self.scratch / "link"
        link.symlink_to(real, target_is_directory=True)
        with mock.patch.object(tempfile, "tempdir", str(link)):
            for spelled in (real / "data.db", link / "data.db"):
                with self.subTest(str(spelled.relative_to(self.scratch))):
                    os.environ["DB_PATH"] = str(spelled)
                    self.assertEqual(guard.data_dir(), spelled.parent)

    def test_a_database_directly_in_the_temporary_directory_keeps_its_siblings_there(self):
        os.environ["DB_PATH"] = str(self.temp / "data.db")
        self.assertEqual(guard.data_dir(), self.temp)
        for name in VARIABLES[1:]:
            self.assertEqual(Path(os.environ[name]).parent, self.temp)

    def test_a_config_holding_exactly_the_guarded_values_is_accepted(self):
        database = self.temp / "data.db"
        os.environ["DB_PATH"] = str(database)
        sys.modules["config"] = types.SimpleNamespace(
            DB_PATH=str(database), APP_ENV_PATH=str(self.temp / "app.env"),
            NUTRITION_DB=str(self.temp / "nutrition.db"),
            ENV_MARKER_PATH=str(self.temp / ".env-changed"))
        self.assertEqual(guard.data_dir(), self.temp)


class SetElsewhereTests(GuardCase):

    def test_the_repository_runtime_database_is_refused(self):
        runtime = REPO / "runtime"
        before = snapshot(runtime)
        value = str(runtime / "data.db")
        os.environ["DB_PATH"] = value
        self.assertRefused(value, says="Unset DB_PATH")
        self.assertEqual(snapshot(runtime), before)

    def test_a_directory_outside_the_temporary_directory_is_refused(self):
        probe = self.outside_probe()
        value = str(probe / "data.db")
        os.environ["DB_PATH"] = value
        self.assertRefused(value, says="Unset DB_PATH")
        self.assertProbeIntact(probe)

    def test_dot_dot_out_of_the_temporary_directory_is_refused(self):
        probe = self.outside_probe()
        value = str(self.temp / ".." / "outside" / "data.db")
        self.assertTrue(value.startswith(str(self.temp)))  # looks like a temp path
        os.environ["DB_PATH"] = value
        self.assertRefused(value, says="Unset DB_PATH")
        self.assertProbeIntact(probe)

    def test_a_symlink_in_the_temporary_directory_to_elsewhere_is_refused(self):
        probe = self.outside_probe()
        link = self.temp / "looks-temporary"
        link.symlink_to(probe, target_is_directory=True)
        value = str(link / "data.db")
        os.environ["DB_PATH"] = value
        self.assertRefused(value, says="Unset DB_PATH")
        self.assertProbeIntact(probe)

    def test_a_sibling_directory_sharing_the_temp_name_prefix_is_refused(self):
        # temp = scratch/t; scratch/tX/data.db starts with the same
        # characters but is not under it.
        (self.scratch / "tX").mkdir()
        value = str(self.scratch / "tX" / "data.db")
        os.environ["DB_PATH"] = value
        self.assertRefused(value, says="Unset DB_PATH")

    def test_the_temporary_directory_itself_is_refused(self):
        # DB_PATH = $TMPDIR: its "siblings" would land beside the temporary
        # directory (on Linux /backups, /app.env).
        for value in (str(self.temp), str(self.temp) + "/", str(self.temp / "x" / "..")):
            with self.subTest(value=value.replace(str(self.scratch), "")):
                os.environ["DB_PATH"] = value
                self.assertRefused(value, says="Unset DB_PATH")
        self.assertFalse(guard.is_under_tempdir(str(self.temp)))
        self.assertTrue(guard.is_under_tempdir(str(self.temp / "data.db")))

    def test_relative_paths_are_refused_even_when_they_resolve_inside_temp(self):
        # Review #14d, 2: a relative DB_PATH resolved against a temporary
        # working directory was accepted; a subprocess with cwd=REPO then
        # opened REPO/runtime/data.db. The working directory here is
        # inside the temporary directory, so only the absolute rule refuses.
        work = self.work_dir()
        os.chdir(work)
        self.assertTrue(Path("runtime/data.db").resolve().is_relative_to(self.temp))
        for value in ("runtime/data.db", "./data.db", "db/../data.db"):
            with self.subTest(value=value):
                self.assertFalse(guard.is_under_tempdir(value))
                os.environ["DB_PATH"] = value
                self.assertRefused(says="Unset DB_PATH")
        for variable in VARIABLES[1:]:
            with self.subTest(variable):
                for name in VARIABLES:
                    os.environ.pop(name, None)
                os.environ["DB_PATH"] = str(self.temp / "data.db")
                os.environ[variable] = "runtime/x"
                self.assertRefused(says=f"Unset {variable} and DB_PATH")

    def test_empty_values_are_refused(self):
        # Path("") is the working directory, here inside the temporary
        # directory: only the empty/absolute check refuses it.
        os.chdir(self.work_dir())
        os.environ["DB_PATH"] = ""
        self.assertRefused(says="Unset DB_PATH")
        for variable in VARIABLES[1:]:
            with self.subTest(variable):
                for name in VARIABLES:
                    os.environ.pop(name, None)
                os.environ["DB_PATH"] = str(self.temp / "data.db")
                os.environ[variable] = ""
                self.assertRefused(says=f"Unset {variable} and DB_PATH")

    def test_a_sibling_outside_the_temporary_directory_is_refused(self):
        probe = self.outside_probe()
        for variable in VARIABLES[1:]:
            with self.subTest(variable):
                for name in VARIABLES:
                    os.environ.pop(name, None)
                os.environ["DB_PATH"] = str(self.temp / "data.db")
                value = str(probe / "x")
                os.environ[variable] = value
                self.assertRefused(value, says=f"Unset {variable} and DB_PATH")
        self.assertProbeIntact(probe)

    def test_an_exported_relative_marker_is_refused_when_db_path_is_set(self):
        # Review #14d, E3, the set branch.
        os.environ["DB_PATH"] = str(self.temp / "data.db")
        os.environ["ENV_MARKER_PATH"] = "./runtime/.env-changed"
        self.assertRefused(says="Unset ENV_MARKER_PATH and DB_PATH")


class TempdirSanityTests(GuardCase):
    """Review #14c, 5 and #14d, 3/5/D: a bad TMPDIR must not widen the
    guard, nor put the test database inside the checkout."""

    def assertTempdirRefused(self, temp: str):
        with mock.patch.object(tempfile, "tempdir", temp):
            for value in (None, str(Path(temp) / "x" / "data.db")):
                for v in VARIABLES:
                    os.environ.pop(v, None)
                if value is not None:
                    os.environ["DB_PATH"] = value
                self.assertRefused(says="Set TMPDIR")
            with self.assertRaises(guard.UnsafeDBPath):
                guard.is_under_tempdir(str(Path(temp) / "x" / "data.db"))

    def test_a_too_wide_temporary_directory_is_refused(self):
        wide = {"the filesystem root": "/", "the home directory": str(Path.home()),
                "the repository": str(REPO), "above the repository": str(REPO.parent),
                "inside the repository": str(REPO / "tmp"),
                "deep inside the repository": str(REPO / "a" / "b")}
        for name, temp in wide.items():
            with self.subTest(name):
                self.assertTempdirRefused(temp)

    def test_an_ancestor_of_the_repository_is_refused(self):
        # Review #14d, 3: tempdir = scratch/a, repository scratch/a/b/repo.
        # Only the "above the repository" rule can refuse it.
        repo = self.scratch / "a" / "b" / "repo"
        repo.mkdir(parents=True)
        with mock.patch.object(guard, "REPO", repo):
            self.assertTempdirRefused(str(self.scratch / "a"))
            self.assertTempdirRefused(str(self.scratch / "a" / "b"))

    def test_a_temporary_directory_inside_the_repository_is_refused(self):
        # Review #14d, 5: repository scratch/repo, tempdir scratch/repo/tmp.
        repo = self.scratch / "repo"
        (repo / "tmp").mkdir(parents=True)
        with mock.patch.object(guard, "REPO", repo):
            self.assertTempdirRefused(str(repo / "tmp"))
            self.assertTempdirRefused(str(repo))

    def test_no_home_directory_skips_only_the_home_check(self):
        # Review #14d, D.
        with mock.patch.object(Path, "home", side_effect=RuntimeError("no home")):
            self.assertEqual(guard.temp_root(), self.temp)
            root = guard.data_dir()
            self.assertTrue(guard.is_under_tempdir(str(root / "data.db")))
            with mock.patch.object(tempfile, "tempdir", "/"):
                with self.assertRaises(guard.UnsafeDBPath):
                    guard.temp_root()

    def test_the_real_temporary_directory_is_sane(self):
        with mock.patch.object(tempfile, "tempdir", None):
            self.assertEqual(guard.temp_root(), Path(tempfile.gettempdir()).resolve())


class ConfigFirstTests(GuardCase):
    """Review #14c, 1: config caches DB_PATH and its siblings at its first
    import; a config imported before the guard is refused."""

    def good(self) -> dict[str, str]:
        return dict(DB_PATH=str(self.temp / "data.db"),
                    APP_ENV_PATH=str(self.temp / "app.env"),
                    NUTRITION_DB=str(self.temp / "nutrition.db"),
                    ENV_MARKER_PATH=str(self.temp / ".env-changed"))

    def fake_config(self, **values):
        defaults = dict(DB_PATH="./runtime/data.db", APP_ENV_PATH="./runtime/app.env",
                        NUTRITION_DB="./datasets/nutrition.db",
                        ENV_MARKER_PATH="./runtime/.env-changed")
        defaults.update(values)
        sys.modules["config"] = types.SimpleNamespace(**defaults)

    def test_a_config_imported_first_with_outside_paths_is_refused(self):
        probe = self.outside_probe()
        self.fake_config(DB_PATH=str(probe / "data.db"))
        kept = len(guard._KEPT)
        self.assertRefused(says="config was imported before the test database guard")
        self.assertEqual(len(guard._KEPT), kept)  # no directory made either
        os.environ["DB_PATH"] = str(self.temp / "data.db")
        self.assertRefused(says="config was imported before the test database guard")
        self.assertProbeIntact(probe)

    def test_any_cached_value_that_differs_is_refused(self):
        for name in guard.CONFIG_CACHED:
            # Under temp but not the guarded value; or the repo default.
            for bad in (str(self.temp / "other" / Path(self.good()[name]).name),
                        "./runtime/" + Path(self.good()[name]).name):
                with self.subTest(name=name, bad=bad.replace(str(self.temp), "")):
                    for v in VARIABLES:
                        os.environ.pop(v, None)
                    os.environ["DB_PATH"] = self.good()["DB_PATH"]
                    self.fake_config(**{**self.good(), name: bad})
                    self.assertRefused(says="config was imported before")

    def test_units_then_db_tx_in_one_run_leaves_a_runtime_database_alone(self):
        # The reviewer's repro (#14c): tests.test_units imports nutrition
        # (and so config) before tests.test_z_db_tx, whose reset unlinks the
        # database config holds. The working directory holds a sentinel
        # runtime/data.db standing in for the real one.
        rels = ("runtime/data.db", "runtime/backups/keep", "runtime/.env-changed")
        work = self.work_dir(sentinels=rels)
        before = snapshot(work)
        out = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_units", "tests.test_z_db_tx"],
            cwd=work, env=clean_env(PYTHONPATH=str(REPO), TMPDIR=str(self.temp)),
            capture_output=True, text=True, timeout=300)
        self.assertSentinels(work, rels)
        self.assertEqual(snapshot(work), before)
        # Either it ran safely or it refused; never anything else.
        safe = out.returncode == 0 and "OK" in out.stderr
        refused = "UnsafeDBPath" in out.stderr
        self.assertTrue(safe or refused, out.stderr[-2000:])

    def test_an_exported_marker_does_not_break_the_next_module(self):
        # Review #14d, E3: with ENV_MARKER_PATH=./runtime/.env-changed
        # exported, the first module used to accept the run and the next
        # ones failed as "config was imported before the guard".
        rels = ("runtime/data.db", "runtime/.env-changed")
        work = self.work_dir(sentinels=rels)
        out = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_z_db_tx", "tests.test_units",
             "tests.test_z_ai_translate_cache"],
            cwd=work, env=clean_env(PYTHONPATH=str(REPO), TMPDIR=str(self.temp),
                                    ENV_MARKER_PATH="./runtime/.env-changed"),
            capture_output=True, text=True, timeout=300)
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        self.assertNotIn("UnsafeDBPath", out.stderr)
        self.assertSentinels(work, rels)

    def test_a_relative_db_path_never_reaches_the_store_children(self):
        # Review #14d, 2: a relative DB_PATH, resolved against a temporary
        # working directory, was accepted; test_z_ai_store's children (cwd
        # REPO) then opened REPO/runtime/data.db. Now it is refused at once.
        rels = ("runtime/data.db",)
        work = self.work_dir(sentinels=rels)
        runtime = REPO / "runtime"
        before = snapshot(runtime)
        out = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_z_ai_store"],
            cwd=work, env=clean_env(PYTHONPATH=str(REPO), TMPDIR=str(self.temp),
                                    DB_PATH="runtime/data.db"),
            capture_output=True, text=True, timeout=300)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("UnsafeDBPath", out.stderr)
        self.assertSentinels(work, rels)
        self.assertEqual(snapshot(runtime), before)

    def test_a_test_module_run_with_an_unsafe_db_path_stops_at_import(self):
        probe = self.outside_probe()
        work = self.work_dir()
        out = subprocess.run(
            [sys.executable, "-m", "unittest", "tests.test_z_db_tx"],
            cwd=work, env=clean_env(PYTHONPATH=str(REPO), TMPDIR=str(self.temp),
                                    DB_PATH=str(probe / "data.db")),
            capture_output=True, text=True, timeout=60)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("UnsafeDBPath", out.stderr)
        self.assertIn("Unset DB_PATH", out.stderr)
        self.assertNotIn(str(probe), out.stderr + out.stdout)
        self.assertProbeIntact(probe)


# ------------------------------------------------------- behaviour of modules

_CHILD = r"""
import importlib, json, os, sys
directory, tests, repo, name = sys.argv[1:5]
sys.path[:0] = [directory, tests, repo]
variables = json.loads(sys.argv[5])
out = {"error": None}
try:
    importlib.import_module(name)
except BaseException as e:
    out["error"] = type(e).__name__
out["env"] = {v: os.environ.get(v) for v in variables}
config = sys.modules.get("config")
if config is not None:
    out["config"] = {v: getattr(config, v) for v in variables
                     if isinstance(getattr(config, v, None), str)}
print("\n@@RESULT@@" + json.dumps(out))
"""


def import_each_module(env: dict[str, str], cwd: Path, directory: Path = TESTS,
                       timeout: float = 120) -> dict[str, dict]:
    """Import every test*.py of `directory` in its own fresh interpreter
    (as discovery names them) under `env`; what each left in the
    environment and in `config`. A child that hangs is killed."""
    names = sorted(p.stem for p in directory.glob("test*.py"))
    results, running = {}, []
    pending = list(names)
    while pending or running:
        while pending and len(running) < 8:
            name = pending.pop(0)
            running.append((name, subprocess.Popen(
                [sys.executable, "-c", _CHILD, str(directory), str(TESTS), str(REPO),
                 name, json.dumps(VARIABLES)],
                cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True)))
        name, proc = running.pop(0)
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            results[name] = {"error": "timeout"}
            continue
        marker = stdout.rsplit("@@RESULT@@", 1)
        results[name] = (json.loads(marker[1]) if len(marker) == 2
                         else {"error": "no result", "stderr": stderr[-500:]})
    return results


def problems(name: str, out: dict) -> list[str]:
    """What is wrong with a module imported with the variables unset:
    it must import cleanly, call data_dir() (DB_PATH set afterwards), and
    leave config, if it reached it, holding exactly the guarded, absolute
    paths under temp."""
    found = []
    if out["error"] is not None:
        found.append(f"{name}: import failed ({out['error']})")
        return found
    if out["env"].get("DB_PATH") is None:
        found.append(f"{name}: did not call data_dir()")
    for variable, value in out["env"].items():
        if value is not None and not guard.is_under_tempdir(value):
            found.append(f"{name}: {variable} not an absolute path under temp")
    for attr, value in out.get("config", {}).items():
        if attr not in guard.CONFIG_CACHED:
            continue
        if not guard.is_under_tempdir(value):  # the raw value: absolute only
            found.append(f"{name}: config.{attr} not an absolute path under temp")
        if value != out["env"].get(attr):
            found.append(f"{name}: config.{attr} is not the guarded value")
    return found


class ModuleBehaviourTests(GuardCase):
    """Review #14c, 2 and #14d, A: what each module does is found by
    importing it, not by reading its source."""

    def test_every_module_calls_the_guard_and_config_holds_only_its_paths(self):
        work = self.work_dir()
        results = import_each_module(clean_env(TMPDIR=str(self.temp)), work)
        self.assertGreaterEqual(len(results), 20)
        found = [p for name, out in results.items() for p in problems(name, out)]
        self.assertEqual(found, [])
        reached = {name for name, out in results.items() if "config" in out}
        # The ones the reviews named, and the database modules.
        self.assertLessEqual({"test_units", "test_user_messages", "test_data_trust",
                              "test_z_ai_router", "test_z_db_tx"}, reached)
        self.assertEqual(snapshot(work), [])

    def test_with_an_outside_db_path_every_module_refuses_at_import(self):
        probe = self.outside_probe()
        work = self.work_dir()
        results = import_each_module(
            clean_env(TMPDIR=str(self.temp), DB_PATH=str(probe / "data.db")), work)
        self.assertGreaterEqual(len(results), 20)
        for name, out in results.items():
            with self.subTest(name):
                self.assertEqual(out["error"], "UnsafeDBPath", out)
                self.assertNotIn("config", out)
        self.assertProbeIntact(probe)
        self.assertEqual(snapshot(work), [])

    def test_a_lazy_import_of_config_in_an_unguarded_module_is_caught(self):
        # Review #14d, A: config imported only inside a test method is
        # invisible at import time; the mandatory data_dir() call is not.
        fake = self.scratch / "fake_tests"
        fake.mkdir()
        (fake / "test_fake_lazy.py").write_text(
            "import unittest\n\n\nclass T(unittest.TestCase):\n"
            "    def test_reads_config(self):\n        import config  # noqa: F401\n")
        (fake / "test_fake_guarded.py").write_text(
            "from _db_guard import data_dir\n\n_DATA = data_dir()\n\n"
            "import unittest\n\n\nclass T(unittest.TestCase):\n"
            "    def test_reads_config(self):\n        import config  # noqa: F401\n")
        results = import_each_module(clean_env(TMPDIR=str(self.temp)), self.work_dir(),
                                     directory=fake)
        self.assertEqual(problems("test_fake_lazy", results["test_fake_lazy"]),
                         ["test_fake_lazy: did not call data_dir()"])
        self.assertEqual(problems("test_fake_guarded", results["test_fake_guarded"]), [])

    def test_a_hanging_child_is_killed(self):
        fake = self.scratch / "fake_tests"
        fake.mkdir()
        (fake / "test_fake_hang.py").write_text("import time\ntime.sleep(60)\n")
        started = time.monotonic()
        results = import_each_module(clean_env(TMPDIR=str(self.temp)), self.work_dir(),
                                     directory=fake, timeout=1)
        elapsed = time.monotonic() - started
        self.assertEqual(results, {"test_fake_hang": {"error": "timeout"}})
        # Killed, not waited for: well under the child's 60 s sleep.
        self.assertLess(elapsed, 30)


class UseTests(unittest.TestCase):

    def test_discovery_never_collects_the_helper(self):
        import fnmatch
        self.assertFalse(fnmatch.fnmatch("_db_guard.py", "test*.py"))


if __name__ == "__main__":
    unittest.main()
