"""Where the tests keep their database: a guard shared by every test module
(the owner's shared test guard, R1.6 reviews #14b, #14c and #14d).

Every tests/test*.py calls `data_dir()` at its top, before any other
project import, whether or not it uses the database itself (a later lazy
`import config` inside a test is then still fenced). test_z_db_guard checks
this by importing each module in a fresh interpreter.

- The system temporary directory itself must be sane: not "/", not the
  home directory, not the repository, a directory above it or one inside
  it (a bad TMPDIR would otherwise widen the guard, or put the test
  database into the checkout).
- DB_PATH unset: a fresh temporary directory (kept for the life of the
  process) holds the database, its backups, app.env, nutrition.db and the
  .env-changed marker; the five variables point there (any value they had
  is replaced) and the directory is returned.
- DB_PATH set (by an earlier test module of the same run, or by hand): it
  must be an absolute path that resolves strictly under the system
  temporary directory (never the directory itself), since the tests delete
  and rewrite the files next to it. DB_BACKUP_DIR, APP_ENV_PATH,
  NUTRITION_DB and ENV_MARKER_PATH are held to the same rule when set (an
  empty or relative value is refused: relative paths depend on the working
  directory, which subprocesses change); when unset they are put next to
  the database. The directory holding the database is returned.
- `config` already imported: config reads DB_PATH, APP_ENV_PATH,
  NUTRITION_DB and ENV_MARKER_PATH once, at its first import, and keeps
  them. If it was imported before the guard ran, it may hold ./runtime
  paths whatever the environment says now, so the guard refuses unless
  config's values are exactly the guarded ones. (DB_BACKUP_DIR is not
  checked there: config never holds it; db.py reads the variable at each
  backup, and the variable itself is fenced.)

Any refusal raises UnsafeDBPath before an environment variable is set or a
file is touched. Its message never shows a path. The file name starts
with an underscore, so unittest discovery (pattern test*.py) never
collects it.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

DB_VARIABLE = "DB_PATH"
# The other locations the tests write to, and their file next to the db.
SIBLINGS = {
    "DB_BACKUP_DIR": "backups",
    "APP_ENV_PATH": "app.env",
    "NUTRITION_DB": "nutrition.db",
    "ENV_MARKER_PATH": ".env-changed",
}
VARIABLES = (DB_VARIABLE, *SIBLINGS)
# The values `config` caches at its import (attribute == variable name).
CONFIG_CACHED = ("DB_PATH", "APP_ENV_PATH", "NUTRITION_DB", "ENV_MARKER_PATH")

REPO = Path(__file__).resolve().parents[1]

_KEPT: list[tempfile.TemporaryDirectory] = []  # alive until the process ends


class UnsafeDBPath(RuntimeError):
    """A test database location that is not safely temporary."""


def _message(variable: str) -> str:
    unset = "DB_PATH" if variable == DB_VARIABLE else f"{variable} and DB_PATH"
    return (f"{variable} is not an absolute path inside the system temporary "
            f"directory, and the tests delete and rewrite files there. Unset "
            f"{unset} and run the tests again: they then make their own "
            f"temporary database.")


CONFIG_FIRST = (
    "config was imported before the test database guard, so it may hold the "
    "real runtime paths. Call data_dir() from the tests' _db_guard module at "
    "the top of the test module, before anything that imports config.")
WIDE_TEMPDIR = (
    "The system temporary directory is the filesystem root, the home "
    "directory, the repository, a directory above it or one inside it, so it "
    "cannot fence the test database. Set TMPDIR to a private temporary "
    "directory outside the repository and run again.")


def _home() -> Path | None:
    try:
        return Path.home().resolve()
    except (RuntimeError, KeyError, OSError):  # no resolvable home: skip that check
        return None


def temp_root() -> Path:
    """The resolved system temporary directory, refused when too wide or
    inside the repository."""
    temp = Path(tempfile.gettempdir()).resolve()
    if (temp == Path(temp.anchor) or temp == _home()
            or temp == REPO or temp in REPO.parents or REPO in temp.parents):
        raise UnsafeDBPath(WIDE_TEMPDIR)
    return temp


def is_under_tempdir(path: str) -> bool:
    """True when `path` is absolute and, fully resolved (symlinks and `..`
    included), lies strictly under the resolved system temporary directory
    (never the directory itself). "" and relative paths are False."""
    if not isinstance(path, (str, os.PathLike)) or not os.path.isabs(path):
        return False
    temp = temp_root()
    resolved = Path(path).resolve()
    if resolved == temp:
        return False
    try:
        resolved.relative_to(temp)
    except ValueError:
        return False
    return True


def _check_config(wanted: dict[str, str]) -> None:
    config = sys.modules.get("config")
    if config is None:
        return
    for name in CONFIG_CACHED:
        if not hasattr(config, name):
            continue
        value = getattr(config, name)
        if value != wanted[name] or not is_under_tempdir(value):
            raise UnsafeDBPath(CONFIG_FIRST)


def data_dir() -> Path:
    """The directory of the test database; see the module docstring."""
    temp_root()
    current = os.environ.get(DB_VARIABLE)
    if current is None:
        if "config" in sys.modules:  # cached before any DB_PATH was chosen
            raise UnsafeDBPath(CONFIG_FIRST)
        kept = tempfile.TemporaryDirectory()
        _KEPT.append(kept)
        root = Path(kept.name)
        wanted = {DB_VARIABLE: str(root / "data.db")}
        wanted.update({v: str(root / name) for v, name in SIBLINGS.items()})
    else:
        root = Path(current).parent  # used only once DB_PATH passes below
        wanted = {DB_VARIABLE: current}
        for variable, name in SIBLINGS.items():
            # As set (an empty value included), else next to the database.
            wanted[variable] = os.environ.get(variable, str(root / name))
    for variable, value in wanted.items():
        # Every value, set or placed, must be absolute and strictly under temp.
        if not is_under_tempdir(value):
            raise UnsafeDBPath(_message(variable))
    _check_config(wanted)
    os.environ.update(wanted)
    return root
