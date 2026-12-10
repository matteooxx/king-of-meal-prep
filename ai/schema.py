"""Model output: JSON extraction and a validator for a JSON-schema subset.

Final plan §3.1 (choice C7) and §3.2: every structured reply is extracted
and validated here before a task's own `check` sees it, whatever the
provider did natively. What passes is saved (for example in the
`translations` cache), so this module errs on the side of rejecting.

Public surface:

    extract_json(text) -> value         reply text -> parsed JSON value
    check_schema(schema) -> None        raise SchemaError on a bad schema
    validate(value, schema) -> None     raise InvalidOutput on a bad value
    parse_reply(text, schema) -> value  extract_json + validate
    InvalidOutput(reason, path)         the only error for bad output
    SchemaError                         a programming error in a schema

Supported keywords (anything else, including `$ref`, `oneOf`, `anyOf`,
`allOf`, `not`, `additionalProperties`, `pattern`, `format`, `const`, is a
SchemaError):

    type         required in every schema: one of object, array, string,
                 integer, number, boolean, null; or a list that is either
                 [T] or [T, "null"] (either order) with T one non-null type.
                 [T, "null"] is how a nullable field is written, since there
                 is no anyOf; wider unions are refused so every schema maps
                 to Gemini's `type` + `nullable`.
    enum         non-empty list of distinct scalars, each of a declared type;
                 it applies to every value, null included: a nullable enum
                 accepts null only if null is one of its members
    properties   object only (required when type includes object):
                 name -> schema
    required     object only: names, each declared in `properties`
    items        array only (required when type includes array): one schema
                 applied to every element
    minItems, maxItems     array only, integers >= 0
    minLength, maxLength   string only, integers >= 0, counted in Unicode
                           code points (len(str)), not bytes
    minimum, maximum       integer/number only, finite numbers, inclusive
    description            annotation only (providers may receive it); no
                           effect on validation

Semantics:
- `integer` accepts int and integral finite floats (2.0); rejects bool.
- `number` accepts int and finite float; rejects bool, NaN and infinities.
- Lone surrogates (they cannot be stored as UTF-8 in SQLite) are rejected
  everywhere: extract_json refuses a reply with one in any string value or
  object key, declared or not (reason invalid_string, path `$`, since the
  path may only name schema properties); validate refuses one in any
  declared string value (with its path).
- enum comparison is type-strict: true does not equal 1.
- `additionalProperties` is not in the subset: the plan's C7 list does not
  name it and none of the three R1 tasks needs it. Undeclared properties
  are accepted and not looked at (JSON Schema's default); callers read only
  declared keys.
- The validator never converts or strips anything: it returns None or
  raises.

Limits on a reply (pathological input):
- MAX_REPLY_CHARS = 262144 characters (256 Ki), checked before any parsing.
  The largest R1 reply (a generated recipe) is a few KB.
- MAX_DEPTH = 32 levels of nested arrays/objects, checked by a scan before
  the JSON decoder runs (so it cannot hit Python's recursion limit). R1
  replies nest at most 2 levels. Schemas are held to the same depth.
- NaN, Infinity, numbers that overflow to infinity and duplicate object
  keys are rejected while parsing.

Errors never contain reply text: InvalidOutput carries only a fixed reason
code and a JSON path built from schema property names and array indexes
(e.g. `$.ingredients[2]`). Later steps map it to the `invalid_output` code.

Standard library only; no I/O; no household imports (`db`, `app`,
`settings`).
"""
from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping

__all__ = [
    "MAX_DEPTH",
    "MAX_REPLY_CHARS",
    "REASONS",
    "InvalidOutput",
    "SchemaError",
    "check_schema",
    "extract_json",
    "parse_reply",
    "validate",
]

MAX_REPLY_CHARS = 256 * 1024
MAX_DEPTH = 32

TYPE_NAMES = frozenset(
    {"object", "array", "string", "integer", "number", "boolean", "null"}
)

# keyword -> the types it applies to (None: any type)
_KEYWORDS: dict[str, frozenset[str] | None] = {
    "type": None,
    "enum": None,
    "description": None,
    "properties": frozenset({"object"}),
    "required": frozenset({"object"}),
    "items": frozenset({"array"}),
    "minItems": frozenset({"array"}),
    "maxItems": frozenset({"array"}),
    "minLength": frozenset({"string"}),
    "maxLength": frozenset({"string"}),
    "minimum": frozenset({"integer", "number"}),
    "maximum": frozenset({"integer", "number"}),
}

# Fixed reason codes carried by InvalidOutput.
REASONS = frozenset({
    "not_text",          # the reply is not a str
    "too_large",         # longer than MAX_REPLY_CHARS
    "too_deep",          # nested deeper than MAX_DEPTH
    "no_json",           # nothing that looks like JSON
    "invalid_json",      # JSON-looking text that does not parse
    "non_finite_number", # NaN, Infinity, or a number overflowing to inf
    "duplicate_key",     # an object repeats a key
    "wrong_type",
    "not_in_enum",
    "missing_required",
    "too_short",         # minLength
    "too_long",          # maxLength
    "too_few_items",     # minItems
    "too_many_items",    # maxItems
    "below_minimum",
    "above_maximum",
    "invalid_string",    # lone surrogate
})


class InvalidOutput(ValueError):
    """Model output that is not acceptable JSON for the schema.

    `reason` is one of REASONS; `path` is a JSON path such as
    `$.ingredients[2]`. Neither contains text from the reply."""

    def __init__(self, reason: str, path: str = "$") -> None:
        if reason not in REASONS:  # programming error, not bad output
            raise SchemaError(f"unknown InvalidOutput reason {reason!r}")
        self.reason = reason
        self.path = path
        super().__init__(f"{reason} at {path}")


class SchemaError(Exception):
    """The schema itself is outside the supported subset (a code bug)."""


# ---------------------------------------------------------------- extraction

def _reject_constant(name: str) -> Any:
    raise InvalidOutput("non_finite_number")


def _finite_float(s: str) -> float:
    f = float(s)
    if not math.isfinite(f):
        raise InvalidOutput("non_finite_number")
    return f


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise InvalidOutput("duplicate_key")
        out[k] = v
    return out


_DECODER = json.JSONDecoder(
    object_pairs_hook=_no_duplicates,
    parse_constant=_reject_constant,
    parse_float=_finite_float,
)

# A fence: ``` + info string to end of line, then content up to the next ```.
_FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)


def _check_depth(s: str, start: int) -> None:
    """Scan the JSON value starting at s[start] and raise too_deep if its
    arrays/objects nest deeper than MAX_DEPTH. Stops at the end of the first
    value, so brackets in trailing prose do not count."""
    depth = 0
    in_str = False
    esc = False
    for i in range(start, len(s)):
        c = s[i]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c == "[" or c == "{":
            depth += 1
            if depth > MAX_DEPTH:
                raise InvalidOutput("too_deep")
        elif c == "]" or c == "}":
            depth -= 1
            if depth <= 0:
                return


_FAILED = object()


def _decode(s: str, start: int, whole: bool) -> Any:
    """Decode one JSON value at s[start]; with `whole`, nothing but
    whitespace may follow it. Returns _FAILED if it does not parse."""
    _check_depth(s, start)
    try:
        value, end = _DECODER.raw_decode(s, start)
    except InvalidOutput:
        raise
    except (ValueError, RecursionError):
        # JSONDecodeError, or int() refusing a huge digit string
        return _FAILED
    if whole and s[end:].strip():
        return _FAILED
    return value


def extract_json(text: Any) -> Any:
    """Parse the JSON value in a model reply.

    Tried in order:
    1. the whole reply (surrounding whitespace ignored) is one JSON value;
    2. a fenced block: the first ```json block, else the first unlabelled
       ``` block; its content must be exactly one JSON value (other labels
       such as ```python are skipped);
    3. prose around unfenced JSON: the value starting at the first `{` or
       `[`; text after it is ignored.

    Raises InvalidOutput (not_text, too_large, too_deep, no_json,
    invalid_json, non_finite_number, duplicate_key, invalid_string)."""
    value = _extract(text)
    _check_text(value)
    return value


def _check_text(value: Any) -> None:
    """Raise invalid_string if any string or key in `value` holds a lone
    surrogate. Depth is already bounded by _check_depth."""
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidOutput("invalid_string") from None
    elif isinstance(value, list):
        for v in value:
            _check_text(v)
    elif isinstance(value, dict):
        for k, v in value.items():
            _check_text(k)
            _check_text(v)


def _extract(text: Any) -> Any:
    if not isinstance(text, str):
        raise InvalidOutput("not_text")
    if len(text) > MAX_REPLY_CHARS:
        raise InvalidOutput("too_large")
    stripped = text.strip()
    if not stripped:
        raise InvalidOutput("no_json")

    # 1. the whole reply
    value = _decode(stripped, 0, whole=True)
    if value is not _FAILED:
        return value

    # 2. fenced blocks
    labelled = unlabelled = None
    for m in _FENCE_RE.finditer(stripped):
        info = m.group(1).strip().lower()
        if info == "json" and labelled is None:
            labelled = m.group(2)
        elif info == "" and unlabelled is None:
            unlabelled = m.group(2)
    fenced = labelled if labelled is not None else unlabelled
    if fenced is not None:
        content = fenced.strip()
        if not content:
            raise InvalidOutput("no_json")
        value = _decode(content, 0, whole=True)
        if value is _FAILED:
            raise InvalidOutput("invalid_json")
        return value

    # 3. prose around unfenced JSON
    starts = [i for i in (stripped.find("{"), stripped.find("[")) if i >= 0]
    if not starts:
        raise InvalidOutput("no_json")
    value = _decode(stripped, min(starts), whole=False)
    if value is _FAILED:
        raise InvalidOutput("invalid_json")
    return value


# ------------------------------------------------------------ schema checking

def _is_count(v: Any) -> bool:
    return type(v) is int and v >= 0


def _is_bound(v: Any) -> bool:
    return (type(v) is int or type(v) is float) and math.isfinite(v)


def _types_of(schema: Mapping[str, Any], where: str) -> frozenset[str]:
    if "type" not in schema:
        raise SchemaError(f"{where}: 'type' is required")
    t = schema["type"]
    names = [t] if isinstance(t, str) else t
    if not isinstance(names, list) or not names:
        raise SchemaError(f"{where}: 'type' must be a name or a non-empty list")
    for n in names:
        if not isinstance(n, str) or n not in TYPE_NAMES:
            raise SchemaError(f"{where}: unknown type {n!r}")
    if len(names) > 2 or (len(names) == 2 and (
            names.count("null") != 1)):
        raise SchemaError(
            f"{where}: a type list must be [T] or [T, 'null'], not {names!r}"
        )
    return frozenset(names)


def _check(schema: Any, where: str, depth: int) -> None:
    if depth > MAX_DEPTH:
        raise SchemaError(f"{where}: schema nested deeper than {MAX_DEPTH}")
    if not isinstance(schema, Mapping):
        raise SchemaError(f"{where}: a schema must be a dict")
    for key in schema:
        if key not in _KEYWORDS:
            raise SchemaError(f"{where}: unsupported keyword {key!r}")
    types = _types_of(schema, where)
    for key in schema:
        applies = _KEYWORDS[key]
        if applies is not None and not (applies & types):
            raise SchemaError(
                f"{where}: {key!r} needs type {'/'.join(sorted(applies))}"
            )

    if "description" in schema and not isinstance(schema["description"], str):
        raise SchemaError(f"{where}: 'description' must be a string")

    if "object" in types:
        props = schema.get("properties")
        if not isinstance(props, Mapping):
            raise SchemaError(f"{where}: an object needs 'properties' (a dict)")
        for name, sub in props.items():
            if not isinstance(name, str):
                raise SchemaError(f"{where}: property names must be strings")
            _check(sub, f"{where}.properties.{name}", depth + 1)
        req = schema.get("required", [])
        if not isinstance(req, list) or not all(isinstance(r, str) for r in req):
            raise SchemaError(f"{where}: 'required' must be a list of names")
        if len(set(req)) != len(req):
            raise SchemaError(f"{where}: repeated name in 'required'")
        for r in req:
            if r not in props:
                raise SchemaError(f"{where}: required {r!r} is not in 'properties'")

    if "array" in types:
        if "items" not in schema:
            raise SchemaError(f"{where}: an array needs 'items'")
        _check(schema["items"], f"{where}.items", depth + 1)

    for lo, hi in (("minItems", "maxItems"), ("minLength", "maxLength")):
        for k in (lo, hi):
            if k in schema and not _is_count(schema[k]):
                raise SchemaError(f"{where}: {k!r} must be an integer >= 0")
        if lo in schema and hi in schema and schema[lo] > schema[hi]:
            raise SchemaError(f"{where}: {lo!r} > {hi!r}")
    for k in ("minimum", "maximum"):
        if k in schema and not _is_bound(schema[k]):
            raise SchemaError(f"{where}: {k!r} must be a finite number")
    if ("minimum" in schema and "maximum" in schema
            and schema["minimum"] > schema["maximum"]):
        raise SchemaError(f"{where}: 'minimum' > 'maximum'")

    if "enum" in schema:
        members = schema["enum"]
        if not isinstance(members, list) or not members:
            raise SchemaError(f"{where}: 'enum' must be a non-empty list")
        for i, m in enumerate(members):
            if not (m is None or isinstance(m, (str, bool, int, float))):
                raise SchemaError(f"{where}: enum members must be scalars")
            if not _has_type(m, types):
                raise SchemaError(f"{where}: enum member {i} is not of type {sorted(types)}")
            if any(_same(m, other) for other in members[:i]):
                raise SchemaError(f"{where}: repeated enum member {i}")


def check_schema(schema: Mapping[str, Any]) -> None:
    """Raise SchemaError unless `schema` uses only the supported subset
    correctly (see the module docstring)."""
    _check(schema, "$", 0)


# ---------------------------------------------------------------- validation

_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def _child(path: str, name: str) -> str:
    if _IDENT_RE.match(name):
        return f"{path}.{name}"
    return f"{path}[{json.dumps(name)}]"


def _matches(value: Any, t: str) -> bool:
    if t == "null":
        return value is None
    if t == "boolean":
        return type(value) is bool
    if t == "string":
        return isinstance(value, str)
    if t == "integer":
        if type(value) is int:
            return True
        return type(value) is float and math.isfinite(value) and value.is_integer()
    if t == "number":
        if type(value) is int:
            return True
        return type(value) is float and math.isfinite(value)
    if t == "array":
        return isinstance(value, list)
    if t == "object":
        return isinstance(value, dict)
    raise SchemaError(f"unknown type {t!r}")


def _has_type(value: Any, types: frozenset[str]) -> bool:
    return any(_matches(value, t) for t in types)


def _same(a: Any, b: Any) -> bool:
    """Type-strict JSON equality for enum members (true != 1, 1 == 1.0)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    num = (int, float)
    if isinstance(a, num) and isinstance(b, num):
        return a == b
    return type(a) is type(b) and a == b


def _validate(value: Any, schema: Mapping[str, Any], path: str) -> None:
    types = _types_of(schema, path)
    if not _has_type(value, types):
        raise InvalidOutput("wrong_type", path)

    if "enum" in schema and not any(_same(value, m) for m in schema["enum"]):
        raise InvalidOutput("not_in_enum", path)

    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise InvalidOutput("invalid_string", path) from None
        n = len(value)
        if "minLength" in schema and n < schema["minLength"]:
            raise InvalidOutput("too_short", path)
        if "maxLength" in schema and n > schema["maxLength"]:
            raise InvalidOutput("too_long", path)

    elif type(value) is not bool and isinstance(value, (int, float)):
        if "minimum" in schema and value < schema["minimum"]:
            raise InvalidOutput("below_minimum", path)
        if "maximum" in schema and value > schema["maximum"]:
            raise InvalidOutput("above_maximum", path)

    elif isinstance(value, list):
        n = len(value)
        if "minItems" in schema and n < schema["minItems"]:
            raise InvalidOutput("too_few_items", path)
        if "maxItems" in schema and n > schema["maxItems"]:
            raise InvalidOutput("too_many_items", path)
        items = schema["items"]
        for i, element in enumerate(value):
            _validate(element, items, f"{path}[{i}]")

    elif isinstance(value, dict):
        props = schema["properties"]
        for name in schema.get("required", []):
            if name not in value:
                raise InvalidOutput("missing_required", _child(path, name))
        for name, sub in props.items():
            if name in value:
                _validate(value[name], sub, _child(path, name))


def validate(value: Any, schema: Mapping[str, Any]) -> None:
    """Raise InvalidOutput (with reason and path) unless `value` conforms to
    `schema`. The schema is checked first, so an unsupported keyword raises
    SchemaError here even if nobody called check_schema."""
    check_schema(schema)
    _validate(value, schema, "$")


def parse_reply(text: Any, schema: Mapping[str, Any]) -> Any:
    """extract_json(text), validated against `schema`; returns the value."""
    check_schema(schema)
    value = extract_json(text)
    _validate(value, schema, "$")
    return value
