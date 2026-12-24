"""Task declarations (final plan §3.1, §3.3, §3.4, §3.5).

A feature never writes a prompt to a provider: it names a registered task
and passes declared inputs. A task is declared once, in `ai/tasks/*.py`:

    register(Task(
        name="recipe_generate",
        privacy=GENERIC,                       # or PERSONAL; no default
        role="quality",                        # "fast" | "quality" | "vision"
        inputs={"request": Spec("text", max=2000, origin=TYPED)},
        needs=(),                              # household blocks, PERSONAL only
        output_schema={...},                   # ai.schema subset
        build=build,                           # inputs -> Prompt(system, user)
        check=check,                           # (data, inputs) -> data
        max_output_tokens=2048,
        min_output_tokens=1024,                # optional: see below
        attempt_timeout_s=30, total_timeout_s=90,
        daily_cap=5,                           # or UNLIMITED; no default
        cap_shared_with=("recipe_generate_local",),  # one count, optional
        interactive=True,
        model_setting=None,                    # or "nutrition" (role fast only)
    ))

Registration rejects (RegistrationError), so a bad declaration fails at
import time and in the tests:
- no privacy class, or one other than GENERIC/PERSONAL (Decision 4);
- no output schema, or one outside the ai.schema subset, or one whose
  numbers lack `minimum`/`maximum`, strings lack `maxLength` (enums
  excepted) or arrays lack `maxItems` (bounded output, review #6);
- an input without `Spec.max` (or, for a list, without `Spec.item_max`),
  without a known origin, or of an unknown type;
- an input with a name in RESERVED_INPUTS: `ai.run` takes those as its own
  keyword options (`allow_hosted`), so such an input could never be given;
- no `daily_cap` (a positive integer, or the explicit UNLIMITED);
- a `cap_shared_with` that is not a tuple of other task names (no
  repeats), or that comes with an UNLIMITED daily_cap; a task whose
  shared-count group disagrees with a registered task of that group
  (§3.5: tasks that share one daily total each name all the others and
  have the same daily_cap);
- a GENERIC task with `needs` or with a HOUSEHOLD-origin input (§3.3,
  Decision 3); a need not in NEEDS, or one with a parameter whose "text"
  input the task does not declare;
- a declaration that carries a `context` (set per attempt only);
- a `model_setting` other than None or a member of MODEL_SETTINGS, or
  "nutrition" on a task whose role is not "fast" (the provider's nutrition
  model replaces its fast model only, 4.3.0);
- a missing builder, role, token limit or timeouts outside the 90 s total
  budget (Decision 11); a duplicate name.
The declaration is first copied read-only (each mapping read once); that
copy is what is validated and stored.

`min_output_tokens` (optional; R2.5, owner decision 2026-12-15 "Riduci la
riserva") is the smallest output the task can still use: an int
1..max_output_tokens, or a callable inputs -> int for a task whose output
grows with its input (translate_terms). For a provider with a context
figure the router may send less than max_output_tokens (the window left
after the estimated prompt) but never less than `output_floor(inputs)`;
None means max_output_tokens (never reduced).

What a registered task guarantees to its caller (§3.4):
- `prompt(inputs)`: only the declared inputs, each checked by type and
  size, reach the builder; the builder returns a Prompt whose fixed text is
  in `system` and whose data is in `user`. A task with `needs` is built as
  `build(inputs, context)`, `context` holding one text per need: only the
  router gives it, through `with_context` after the attempt's local
  verification (§3.3); without it, prompt() raises TypeError. `Prompt.text()` joins the two
  with SEPARATOR for a provider without a system role; for the three R1
  tasks that join is byte for byte the single prompt sent before 3.2.0.
- `output_schema` is stored read-only (mappings and tuples); `schema_for`
  hands out a fresh plain copy, narrowed by `fit_schema` and re-checked
  (subset and bounds), so no caller can loosen a registered schema.
- `parse(reply_text, inputs)` / `accept(value, inputs)`: the reply is
  validated against the task's schema for these inputs (`schema_for`), then
  projected onto the declared properties (undeclared keys, at any depth,
  never reach the caller), then given to the task's `check`, which may
  normalise or raise CheckFailed. Both errors are InvalidOutput.

Standard library and `ai.schema` only: no household imports (`db`, `app`,
`settings`, `recipes`, `pantry`, `planner`, `i18n`, ...). Task modules
import only the standard library and this module.
"""
from __future__ import annotations

import dataclasses
import importlib
import math
import re
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Callable, Mapping

from ai.schema import InvalidOutput, SchemaError, check_schema, extract_json, validate

__all__ = [
    "CHECK_REASONS",
    "FETCHED_PAGE",
    "GENERIC",
    "GENERIC_ORIGINS",
    "HOUSEHOLD",
    "INPUT_TYPES",
    "MAX_TOTAL_TIMEOUT_S",
    "MIN_ATTEMPT_S",
    "MIN_TOTAL_TIMEOUT_S",
    "MODEL_SETTINGS",
    "NEEDS",
    "ORIGINS",
    "PERSONAL",
    "PRIVACY_CLASSES",
    "RECIPE_CONTENT",
    "REGISTRY",
    "RESERVED_INPUTS",
    "RESERVE_WAIT_S",
    "ROLES",
    "SEPARATOR",
    "TYPED",
    "UNLIMITED",
    "CheckFailed",
    "InputError",
    "InvalidOutput",
    "Prompt",
    "Registry",
    "RegistrationError",
    "Spec",
    "Task",
    "UnknownTask",
    "generic_manifest",
    "get",
    "project",
    "register",
    "tasks",
    "validate_task",
]

# ------------------------------------------------------------------ constants

GENERIC = "generic"    # may go to any eligible provider
PERSONAL = "personal"  # confirmed local providers only (§3.3)
PRIVACY_CLASSES = frozenset({GENERIC, PERSONAL})

ROLES = frozenset({"fast", "quality", "vision"})

# The provider settings a task may ask the router to use in place of its
# role's model (Task.model_setting, 4.3.0): "nutrition" is a private
# provider's optional nutrition model, used instead of its fast model.
MODEL_SETTINGS = frozenset({"nutrition"})

# Decision 11 / Step 0: no task's total budget exceeds 90 s.
MAX_TOTAL_TIMEOUT_S = 90
# The router's budget floor (ai/router.py, module docstring, Budget), kept
# here so the registry can check it without importing the router. An
# attempt needs at least MIN_ATTEMPT_S; a reservation can wait up to
# RESERVE_WAIT_S for SQLite's write lock (db.py: PRAGMA busy_timeout =
# 5000) and starts only with both left. A task whose total is below
# MIN_TOTAL_TIMEOUT_S could never send, so it is not registered.
MIN_ATTEMPT_S = 1.0
RESERVE_WAIT_S = 5.0
MIN_TOTAL_TIMEOUT_S = RESERVE_WAIT_S + MIN_ATTEMPT_S
MAX_OUTPUT_TOKENS = 65536

# Where an input's text comes from (§3.3 data classes). Every origin but
# HOUSEHOLD is generic data.
FETCHED_PAGE = "fetched_page"      # public page text fetched through safe_fetch
RECIPE_CONTENT = "recipe_content"  # title, ingredient lines, steps, cuisine, times
TYPED = "typed"                    # text typed into an AI request field (Decision 1)
HOUSEHOLD = "household"            # feature-computed household data (Decision 3)
GENERIC_ORIGINS = frozenset({FETCHED_PAGE, RECIPE_CONTENT, TYPED})
ORIGINS = GENERIC_ORIGINS | {HOUSEHOLD}

# The household blocks a PERSONAL task may declare in `needs` (§3.3,
# Decision 3), each with the name of the "text" input that carries its
# parameter (None: the block takes none). This is the one list:
# registration checks needs against it without a household import, and
# ai/personal.py, which builds the blocks, refuses to import unless it
# builds exactly these.
NEEDS: Mapping[str, str | None] = MappingProxyType({
    "pantry_snapshot": None,
    "expiring_soon": None,
    "targets": None,
    "preferences": None,
    "recent_meals": "days",        # a whole number of days, 1..14
    "plan_week": "week_start",     # an ISO date, YYYY-MM-DD
    "receipt_text": "receipt_id",  # a receipt_imports id
})

# Keyword options of ai.run (ai/__init__.py, ai/router.py run): no task
# input may carry one of these names (validate_task).
RESERVED_INPUTS = frozenset({"allow_hosted"})

# Input types: "text" is a str of at most `max` characters; "text_list" is a
# list of at most `max` strs, each of at most `item_max` characters.
INPUT_TYPES = frozenset({"text", "text_list"})

# Prompt.text() joins system and user text with this, for a provider (or a
# structured-output rung) without a system role.
SEPARATOR = "\n\n"

_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")


class _Unlimited:
    """The explicit "no per-task daily cap" marker (§3.1). Only provider
    caps per role apply to such a task."""

    _instance: "_Unlimited | None" = None

    def __new__(cls) -> "_Unlimited":
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNLIMITED"

    def __copy__(self) -> "_Unlimited":
        return self

    def __deepcopy__(self, memo: dict) -> "_Unlimited":
        return self


UNLIMITED = _Unlimited()

# ------------------------------------------------------------------- errors


class RegistrationError(ValueError):
    """A task declaration that breaks a registration rule (a code bug)."""


class UnknownTask(KeyError):
    """No task is registered under this name."""


class InputError(ValueError):
    """Inputs that do not match the task's declared Specs.

    `field` names the declared input (or "inputs"); `reason` is a fixed
    code. Neither contains input text."""

    def __init__(self, field: str, reason: str) -> None:
        self.field = field
        self.reason = reason
        super().__init__(f"{field}: {reason}")


CHECK_REASONS = frozenset({
    "blank",              # empty or whitespace-only after normalising
    "line_break",         # a line break inside a single-line value
    "control_character",  # NUL, other C0/C1 controls, format characters
    "markup",             # '<' or '>' in a value that is never markup
    "incomplete",         # a required part (ingredients, steps) is empty
    "too_long",           # longer than the task's limit once normalised
    "too_few_answers",    # nutrition_pick: fewer than half of the foods answered
})


class CheckFailed(InvalidOutput):
    """A schema-valid reply that the task's `check` refuses.

    An InvalidOutput, so a caller handling invalid output handles it too;
    `reason` is one of CHECK_REASONS and `path` a JSON path (no reply
    text)."""

    def __init__(self, reason: str, path: str = "$") -> None:
        if reason not in CHECK_REASONS:  # programming error, not bad output
            raise SchemaError(f"unknown CheckFailed reason {reason!r}")
        self.reason = reason
        self.path = path
        ValueError.__init__(self, f"{reason} at {path}")


# ------------------------------------------------------------ declarations


@dataclass(frozen=True)
class Spec:
    """One declared input: its type, size limit and origin (§3.1)."""

    type: str
    max: int | None = None
    origin: str | None = None
    item_max: int | None = None  # text_list only: characters per item


@dataclass(frozen=True)
class Prompt:
    """What a builder returns: fixed instructions in `system`, data in
    `user`."""

    system: str
    user: str

    def __post_init__(self) -> None:
        if not isinstance(self.system, str) or not isinstance(self.user, str):
            raise TypeError("Prompt.system and Prompt.user must be str")

    def text(self) -> str:
        """The single-message form, for a provider without a system role."""
        return self.system + SEPARATOR + self.user


@dataclass(frozen=True, kw_only=True)
class Task:
    """A task declaration (§3.1). Fields left as None are rejected by
    registration, except `check` and `fit_schema`, which are optional."""

    name: str
    privacy: str | None = None
    role: str | None = None
    inputs: Mapping[str, Spec] | None = None
    needs: tuple[str, ...] = ()
    output_schema: Mapping[str, Any] | None = None
    build: Callable[[Mapping[str, Any]], Prompt] | None = None
    check: Callable[[Any, Mapping[str, Any]], Any] | None = None
    # Optional per-call narrowing of output_schema (e.g. the array length of
    # translate_terms); gets a deep copy of the schema and the inputs.
    fit_schema: Callable[[dict, Mapping[str, Any]], Mapping[str, Any]] | None = None
    max_output_tokens: int | None = None
    # The household blocks of ONE attempt (with_context; never declared):
    # need name -> text. Kept out of repr, so a logged task shows none.
    context: Mapping[str, str] | None = field(default=None, repr=False, compare=False)
    # The least output worth asking for when a provider's window is tight
    # (module docstring): an int, a callable inputs -> int, or None (=
    # max_output_tokens).
    min_output_tokens: int | Callable[[Mapping[str, Any]], int] | None = None
    attempt_timeout_s: float | None = None
    total_timeout_s: float | None = None
    daily_cap: Any = None
    # The other tasks whose runs count against this task's daily_cap: one
    # total for the group (§3.5: recipe_generate and recipe_generate_local
    # share one 5-per-day count). Each task of a group names all the others
    # and has the same daily_cap (Registry.register).
    cap_shared_with: tuple[str, ...] = ()
    interactive: bool = True
    # None, or a member of MODEL_SETTINGS: "nutrition" asks the router for
    # the provider's nutrition model in place of its fast model (role
    # "fast" only), when the provider is private and has one set; there is
    # no fallback from that model to the fast one.
    model_setting: str | None = None

    @property
    def cap_tasks(self) -> tuple[str, ...]:
        """The tasks whose runs count against this task's daily_cap: this
        one, then cap_shared_with (store.reserve's `cap_tasks`)."""
        return (self.name, *self.cap_shared_with)

    # -- inputs and prompt

    def check_inputs(self, inputs: Mapping[str, Any]) -> dict[str, Any]:
        """Return a copy of `inputs` after checking it holds exactly the
        declared fields, each of its declared type and size (§3.4).
        Raises InputError."""
        if not isinstance(inputs, Mapping):
            raise InputError("inputs", "not_a_mapping")
        declared = self.inputs or {}
        for name in inputs:
            if name not in declared:
                raise InputError(str(name), "undeclared")
        out: dict[str, Any] = {}
        for name, spec in declared.items():
            if name not in inputs:
                raise InputError(name, "missing")
            value = inputs[name]
            if spec.type == "text":
                _check_text_input(name, value, spec.max)
                out[name] = value
            else:  # text_list
                if not isinstance(value, (list, tuple)):
                    raise InputError(name, "wrong_type")
                if not value:
                    raise InputError(name, "empty")
                if len(value) > spec.max:
                    raise InputError(name, "too_many_items")
                for item in value:
                    _check_text_input(name, item, spec.item_max)
                out[name] = list(value)
        return out

    def with_context(self, context: Mapping[str, str]) -> "Task":
        """This task with the household blocks of one attempt (module
        docstring): exactly one str per declared need. TypeError otherwise
        (a router bug; the message names no value)."""
        if (not self.needs or not isinstance(context, Mapping)
                or set(context) != set(self.needs)
                or not all(isinstance(v, str) for v in context.values())):
            raise TypeError(f"task {self.name}: context must hold one text per need")
        return dataclasses.replace(self, context=MappingProxyType(dict(context)))

    def prompt(self, inputs: Mapping[str, Any]) -> Prompt:
        """Check the inputs and build the prompt (with the context, for a
        task with needs)."""
        checked = self.check_inputs(inputs)
        if self.needs:
            if self.context is None:
                raise TypeError(f"task {self.name}: needs its household context")
            result = self.build(checked, dict(self.context))
        else:
            result = self.build(checked)
        if not isinstance(result, Prompt):
            raise TypeError(f"task {self.name}: build must return a Prompt")
        return result

    # -- output

    def output_floor(self, inputs: Mapping[str, Any]) -> int:
        """The least output tokens a request for these (checked) inputs may
        ask for: min_output_tokens (called with the inputs when it is a
        callable), clamped to 1..max_output_tokens; max_output_tokens when
        the task declares none."""
        floor = self.min_output_tokens
        if floor is None:
            return self.max_output_tokens
        if callable(floor):
            floor = floor(inputs)
        if type(floor) is not int:
            raise TypeError(f"task {self.name}: min_output_tokens must give an int")
        return max(1, min(floor, self.max_output_tokens))

    def schema_for(self, inputs: Mapping[str, Any]) -> dict[str, Any]:
        """The output schema for this call: a fresh, plain (dict and list)
        copy of output_schema, narrowed by fit_schema when the task has one.
        A narrowed schema must still be in the subset and bounded (raises
        SchemaError)."""
        schema = _thaw(self.output_schema)
        if self.fit_schema is not None:
            schema = self.fit_schema(schema, inputs)
            check_schema(schema)
            _check_bounded(schema, "$")
        return schema

    def accept(self, value: Any, inputs: Mapping[str, Any]) -> Any:
        """Validate a parsed reply, project it onto the declared properties
        and run the task's check. Raises InvalidOutput (CheckFailed
        included)."""
        schema = self.schema_for(inputs)
        validate(value, schema)
        data = project(value, schema)
        if self.check is not None:
            data = self.check(data, inputs)
        return data

    def parse(self, text: Any, inputs: Mapping[str, Any]) -> Any:
        """extract_json(reply text), then accept()."""
        return self.accept(extract_json(text), inputs)


def _check_text_input(name: str, value: Any, limit: int) -> None:
    if not isinstance(value, str):
        raise InputError(name, "wrong_type")
    if not value.strip():
        raise InputError(name, "blank")
    if len(value) > limit:
        raise InputError(name, "too_long")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise InputError(name, "invalid_string") from None


def project(value: Any, schema: Mapping[str, Any]) -> Any:
    """A copy of a schema-valid `value` holding only what the schema
    declares: undeclared object keys are dropped at every depth."""
    if isinstance(value, dict):
        props = schema.get("properties", {})
        return {k: project(v, props[k]) for k, v in value.items() if k in props}
    if isinstance(value, list):
        items = schema.get("items", {})
        return [project(v, items) for v in value]
    return value


# --------------------------------------------------------- registration rules


def _types(schema: Mapping[str, Any]) -> set[str]:
    t = schema["type"]
    return {t} if isinstance(t, str) else set(t)


def _check_bounded(schema: Mapping[str, Any], where: str) -> None:
    """Every number has minimum and maximum, every non-enum string a
    maxLength, every array a maxItems (review #6: 1e300 or a 4,300-digit
    integer passes an unbounded schema and overflows SQLite)."""
    types = _types(schema)
    if types & {"integer", "number"}:
        for k in ("minimum", "maximum"):
            if k not in schema:
                raise SchemaError(f"{where}: number without {k!r}")
    if "string" in types and "enum" not in schema and "maxLength" not in schema:
        raise SchemaError(f"{where}: string without 'maxLength'")
    if "array" in types:
        if "maxItems" not in schema:
            raise SchemaError(f"{where}: array without 'maxItems'")
        _check_bounded(schema["items"], f"{where}[]")
    if "object" in types:
        for name, sub in schema["properties"].items():
            _check_bounded(sub, f"{where}.{name}")


def _is_count(v: Any) -> bool:
    return type(v) is int and v >= 1


def _is_seconds(v: Any) -> bool:
    return (type(v) is int or type(v) is float) and math.isfinite(v) and v > 0


def validate_task(task: Any) -> None:
    """Raise RegistrationError unless `task` follows every rule in the module
    docstring."""
    if not isinstance(task, Task):
        raise RegistrationError("register() takes a Task")
    name = task.name
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise RegistrationError(f"task name {name!r} must match {_NAME_RE.pattern}")
    where = f"task {name}"

    if task.privacy is None:
        raise RegistrationError(f"{where}: privacy is required (GENERIC or PERSONAL)")
    if not isinstance(task.privacy, str) or task.privacy not in PRIVACY_CLASSES:
        raise RegistrationError(f"{where}: unknown privacy {task.privacy!r}")
    if not isinstance(task.role, str) or task.role not in ROLES:
        raise RegistrationError(f"{where}: role must be one of {sorted(ROLES)}")

    # inputs
    if not isinstance(task.inputs, Mapping):
        raise RegistrationError(f"{where}: inputs are required (a dict of Spec)")
    for field_name, spec in task.inputs.items():
        at = f"{where}: input {field_name!r}"
        if not isinstance(field_name, str) or not _NAME_RE.match(field_name):
            raise RegistrationError(f"{at}: bad field name")
        if field_name in RESERVED_INPUTS:
            raise RegistrationError(f"{at}: reserved by ai.run as an option")
        if not isinstance(spec, Spec):
            raise RegistrationError(f"{at}: must be a Spec")
        if not isinstance(spec.type, str) or spec.type not in INPUT_TYPES:
            raise RegistrationError(f"{at}: unknown type {spec.type!r}")
        if not _is_count(spec.max):
            raise RegistrationError(f"{at}: Spec.max is required (an integer >= 1)")
        if spec.type == "text_list":
            if not _is_count(spec.item_max):
                raise RegistrationError(f"{at}: Spec.item_max is required for a list")
        elif spec.item_max is not None:
            raise RegistrationError(f"{at}: Spec.item_max is for lists only")
        if spec.origin is None:
            raise RegistrationError(f"{at}: Spec.origin is required")
        if not isinstance(spec.origin, str) or spec.origin not in ORIGINS:
            raise RegistrationError(f"{at}: unknown origin {spec.origin!r}")
        if task.privacy == GENERIC and spec.origin not in GENERIC_ORIGINS:
            raise RegistrationError(
                f"{at}: a generic task may not take a {spec.origin} input"
            )

    # needs (household context blocks)
    if not isinstance(task.needs, tuple):
        raise RegistrationError(f"{where}: needs must be a tuple")
    if task.needs and task.privacy == GENERIC:
        raise RegistrationError(f"{where}: a generic task may not declare needs")
    for need in task.needs:
        if not isinstance(need, str) or not _NAME_RE.match(need):
            raise RegistrationError(f"{where}: bad need {need!r}")
        if need in task.inputs:
            raise RegistrationError(f"{where}: need {need!r} clashes with an input")
        if need not in NEEDS:
            raise RegistrationError(f"{where}: unknown need {need!r}")
        param = NEEDS[need]
        if param is not None and (param not in task.inputs
                                  or task.inputs[param].type != "text"):
            raise RegistrationError(
                f"{where}: need {need!r} takes its parameter from a text input {param!r}")
    if task.context is not None:
        raise RegistrationError(f"{where}: context is set per attempt, never declared")
    if len(set(task.needs)) != len(task.needs):
        raise RegistrationError(f"{where}: repeated need")

    # output
    if task.output_schema is None:
        raise RegistrationError(f"{where}: output_schema is required")
    schema = _thaw(task.output_schema)
    try:
        check_schema(schema)
        _check_bounded(schema, "$")
    except SchemaError as e:
        raise RegistrationError(f"{where}: output schema: {e}") from None

    if not callable(task.build):
        raise RegistrationError(f"{where}: build is required (a callable)")
    for fn_name in ("check", "fit_schema"):
        fn = getattr(task, fn_name)
        if fn is not None and not callable(fn):
            raise RegistrationError(f"{where}: {fn_name} must be callable")

    # limits
    if not _is_count(task.max_output_tokens) or task.max_output_tokens > MAX_OUTPUT_TOKENS:
        raise RegistrationError(f"{where}: max_output_tokens must be 1..{MAX_OUTPUT_TOKENS}")
    floor = task.min_output_tokens
    if floor is not None and not callable(floor) and (
            not _is_count(floor) or floor > task.max_output_tokens):
        raise RegistrationError(
            f"{where}: min_output_tokens must be 1..max_output_tokens or a callable")
    if not _is_seconds(task.attempt_timeout_s) or not _is_seconds(task.total_timeout_s):
        raise RegistrationError(f"{where}: timeouts are required (seconds > 0)")
    if task.attempt_timeout_s > task.total_timeout_s:
        raise RegistrationError(f"{where}: attempt timeout exceeds the total")
    if task.total_timeout_s > MAX_TOTAL_TIMEOUT_S:
        raise RegistrationError(f"{where}: total timeout exceeds {MAX_TOTAL_TIMEOUT_S} s")
    if task.total_timeout_s < MIN_TOTAL_TIMEOUT_S:
        raise RegistrationError(
            f"{where}: total timeout below {MIN_TOTAL_TIMEOUT_S:g} s (a reservation's "
            f"lock wait plus one attempt second); such a task could never send")
    if task.daily_cap is None:
        raise RegistrationError(f"{where}: daily_cap is required (an integer >= 1 or UNLIMITED)")
    if task.daily_cap is not UNLIMITED and not _is_count(task.daily_cap):
        raise RegistrationError(f"{where}: daily_cap must be an integer >= 1 or UNLIMITED")
    shared = task.cap_shared_with
    if not isinstance(shared, tuple):
        raise RegistrationError(f"{where}: cap_shared_with must be a tuple")
    for other in shared:
        if not isinstance(other, str) or not _NAME_RE.match(other) or other == name:
            raise RegistrationError(f"{where}: bad cap_shared_with entry {other!r}")
    if len(set(shared)) != len(shared):
        raise RegistrationError(f"{where}: repeated cap_shared_with entry")
    if shared and task.daily_cap is UNLIMITED:
        raise RegistrationError(f"{where}: a shared count needs a daily_cap")
    if type(task.interactive) is not bool:
        raise RegistrationError(f"{where}: interactive must be True or False")
    if task.model_setting is not None:
        if not isinstance(task.model_setting, str) or task.model_setting not in MODEL_SETTINGS:
            raise RegistrationError(
                f"{where}: model_setting must be None or one of {sorted(MODEL_SETTINGS)}")
        if task.model_setting == "nutrition" and task.role != "fast":
            raise RegistrationError(f'{where}: model_setting "nutrition" needs role "fast"')


# ------------------------------------------------------------------ registry


class Registry:
    """Registered tasks by name. The application uses the module's REGISTRY;
    tests may build their own."""

    def __init__(self) -> None:
        self._tasks: dict[str, Task] = {}

    def register(self, task: Task) -> Task:
        # Freeze first, then validate and store that same object: each
        # declared mapping is read exactly once, so neither a later edit of
        # the declaring module's dicts nor a mapping that answers differently
        # on a second read can change what was validated.
        if not isinstance(task, Task):
            raise RegistrationError("register() takes a Task")
        frozen = _freeze(task)
        validate_task(frozen)
        if frozen.name in self._tasks:
            raise RegistrationError(f"task {frozen.name}: already registered")
        # A shared daily count (Task.cap_shared_with) is one group: every
        # registered task in it, or naming this one, must name the same
        # tasks and have the same daily_cap.
        group = set(frozen.cap_tasks)
        for other in self._tasks.values():
            if other.name in group or frozen.name in other.cap_shared_with:
                if set(other.cap_tasks) != group or other.daily_cap != frozen.daily_cap:
                    raise RegistrationError(
                        f"task {frozen.name}: its shared daily count disagrees with "
                        f"task {other.name} (same tasks and daily_cap required)")
        self._tasks[frozen.name] = frozen
        return frozen

    def get(self, name: str) -> Task:
        try:
            return self._tasks[name]
        except KeyError:
            raise UnknownTask(name) from None

    def tasks(self) -> tuple[Task, ...]:
        return tuple(self._tasks[n] for n in sorted(self._tasks))

    def generic_manifest(self) -> dict[str, dict[str, Any]]:
        """Each generic task with its role, input fields and their origins,
        and daily_cap: what the frozen manifest test compares with §3.5."""
        return {
            t.name: {
                "role": t.role,
                "inputs": {f: s.origin for f, s in t.inputs.items()},
                "needs": t.needs,
                "daily_cap": t.daily_cap,
            }
            for t in self.tasks()
            if t.privacy == GENERIC
        }


def _freeze_json(value: Any) -> Any:
    """A read-only deep copy: mappings become MappingProxyType, lists
    tuples."""
    if isinstance(value, Mapping):
        return MappingProxyType({k: _freeze_json(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(v) for v in value)
    return value


def _thaw(value: Any) -> Any:
    """A plain deep copy (dicts and lists) of a frozen or plain schema."""
    if isinstance(value, Mapping):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_thaw(v) for v in value]
    return value


def _freeze(task: Task) -> Task:
    """The task with its declared containers copied once, read-only.
    Containers of the wrong type are left for validate_task to reject."""
    changes: dict[str, Any] = {}
    if isinstance(task.inputs, Mapping):
        changes["inputs"] = MappingProxyType(dict(task.inputs))
    if isinstance(task.output_schema, Mapping):
        changes["output_schema"] = _freeze_json(task.output_schema)
    if isinstance(task.needs, tuple):
        changes["needs"] = tuple(task.needs)
    if isinstance(task.cap_shared_with, tuple):
        changes["cap_shared_with"] = tuple(task.cap_shared_with)
    return dataclasses.replace(task, **changes)


REGISTRY = Registry()


def register(task: Task) -> Task:
    """Register `task` in REGISTRY (used by `ai/tasks/*.py` at import)."""
    return REGISTRY.register(task)


_builtin_loaded = False


def _load_builtin() -> None:
    global _builtin_loaded
    if not _builtin_loaded:
        importlib.import_module("ai.tasks")
        _builtin_loaded = True


def get(name: str) -> Task:
    """The registered task `name` (raises UnknownTask)."""
    _load_builtin()
    return REGISTRY.get(name)


def tasks() -> tuple[Task, ...]:
    _load_builtin()
    return REGISTRY.tasks()


def generic_manifest() -> dict[str, dict[str, Any]]:
    _load_builtin()
    return REGISTRY.generic_manifest()
