"""R2.2: ai/adapters/openai_compat.py, the pure OpenAI-compatible request
builder and reply parser (final plan §3.1, §3.2; Decision 17).

- to_strict_schema: one case per construct check_schema accepts, a
  property test over random schemas of the subset (the result is in
  OpenAI's strict form and never refuses a complete value our validator
  accepts), and the exact strict schema of the three real tasks via
  task.schema_for;
- build_request: URL joining, bearer header (and the key nowhere else),
  the body of each ladder rung, root wrapping and its round trip;
- parse_response: finish reasons, usage, refusals, empty and malformed
  replies, the context-window rules; error_code: rung rejections and
  context overflows map to fixed codes, nothing else is refined;
- the probe: GET {base}/models with an empty body, model listing match and
  miss (":latest");
- purity: standard library and ai.* only, no URL constants.
No network: replies are fixtures; one test sends through ai.transport over
httpx.MockTransport. Generic example hosts only (docs/PUBLIC-GIT.md)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # every test module fences the test database first

import ast
import copy
import json
import random
import unittest

import httpx

from ai import boundary as B
from ai.adapters import CODES, HTTPRequest, ProviderError, Reply
from ai.adapters import openai_compat as O
from ai.registry import GENERIC, InputError, InvalidOutput
from ai.schema import SchemaError, check_schema, validate
from ai.tasks import recipe_generate as GEN
from ai.tasks import recipe_import_page as PAGE
from ai.tasks import translate_terms as TR
from ai.transport import Timeouts, send

ROOT = Path(__file__).resolve().parent.parent

KEY = "sk-KEY-SENTINEL-4e1d9b"  # fake fixture  gitleaks:allow
PROMPT_SENTINEL = "PROMPT-SENTINEL-77ac"
UPSTREAM = "UPSTREAM-SENTINEL-9f0e"
BASE = "http://10.0.0.1:8080/v1"
HOSTED = "https://llm-gw.example/v1"
MODEL = "assistant"

SLOTS = ["breakfast", "lunch", "dinner", "snack"]

# The strict schemas the three tasks send on the json_schema rung.
EXPECTED_GENERATE = {
    "type": "object",
    "properties": {
        "name": {"type": "string"},
        "servings": {"type": ["integer", "null"], "minimum": 0, "maximum": 1000},
        "total_time_min": {"type": ["integer", "null"], "minimum": 0, "maximum": 10000},
        "active_time_min": {"type": ["integer", "null"], "minimum": 0, "maximum": 10000},
        "cuisine": {"type": ["string", "null"]},
        "meal_slot": {"type": ["string", "null"], "enum": SLOTS + [None]},
        "ingredients": {"type": "array", "items": {"type": "string"}, "maxItems": 200},
        "steps": {"type": "array", "items": {"type": "string"}, "maxItems": 100},
        "notes": {"type": ["string", "null"]},
    },
    "required": ["name", "servings", "total_time_min", "active_time_min", "cuisine",
                 "meal_slot", "ingredients", "steps", "notes"],
    "additionalProperties": False,
}
_N = PAGE.NUMBER_CEILING
EXPECTED_IMPORT = {
    "type": "object",
    "properties": {
        "name": {"type": ["string", "null"]},
        "servings": {"type": ["integer", "null"], "minimum": -_N, "maximum": _N},
        "total_time_min": {"type": ["number", "null"], "minimum": -_N, "maximum": _N},
        "active_time_min": {"type": ["number", "null"], "minimum": -_N, "maximum": _N},
        "ingredients": {"type": "array", "items": {"type": "string"},
                        "maxItems": PAGE.LIST_CEILING},
        "steps": {"type": "array", "items": {"type": "string"},
                  "maxItems": PAGE.LIST_CEILING},
        "cuisine": {"type": ["string", "null"]},
        "notes": {"type": ["string", "null"]},
    },
    "required": ["name", "servings", "total_time_min", "active_time_min",
                 "ingredients", "steps", "cuisine", "notes"],
    "additionalProperties": False,
}
# translate_terms for two terms: the array root wrapped, its length fitted.
EXPECTED_TRANSLATE = {
    "type": "object",
    "properties": {"result": {"type": "array", "items": {"type": "string"},
                              "minItems": 2, "maxItems": 2}},
    "required": ["result"],
    "additionalProperties": False,
}

TASK_CASES = (
    (GEN.TASK, {"request": f"a quick pasta {PROMPT_SENTINEL}"}, EXPECTED_GENERATE),
    (PAGE.TASK, {"page_text": f"Pancakes. 200 g flour. Mix. {PROMPT_SENTINEL}"},
     EXPECTED_IMPORT),
    (TR.TASK, {"terms": ["leek", f"onion {PROMPT_SENTINEL}"]}, EXPECTED_TRANSLATE),
)


def strict(schema):
    return O.to_strict_schema(schema)


# ------------------------------------------- a model of OpenAI's strict form

_S_KEYS = {"type", "description", "enum", "properties", "required",
           "additionalProperties", "items", "minItems", "maxItems",
           "minimum", "maximum"}
_S_TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}


def _type_names(s):
    return [s["type"]] if isinstance(s["type"], str) else list(s["type"])


def assert_strict_form(tc: unittest.TestCase, s, where="$", root=True):
    """`s` is in OpenAI's strict subset (structured-outputs guide,
    "Supported schemas"): an object root; every object closed and every
    property required; only supported keywords; a type, or [T, "null"]."""
    tc.assertIsInstance(s, dict, where)
    tc.assertLessEqual(set(s), _S_KEYS, where)
    names = _type_names(s)
    if root:
        tc.assertEqual(s["type"], "object", where)
    if isinstance(s["type"], list):
        tc.assertEqual(len(names), 2, where)
        tc.assertEqual(names[1], "null", where)
        tc.assertNotEqual(names[0], "null", where)
    for n in names:
        tc.assertIn(n, _S_TYPES, where)
    base = names[0]
    tc.assertEqual("properties" in s, base == "object", where)
    if base == "object":
        tc.assertIs(s["additionalProperties"], False, where)
        tc.assertEqual(s["required"], list(s["properties"]), where)
        for k, sub in s["properties"].items():
            assert_strict_form(tc, sub, f"{where}.{k}", root=False)
    else:
        tc.assertNotIn("required", s, where)
        tc.assertNotIn("additionalProperties", s, where)
    tc.assertEqual("items" in s, base == "array", where)
    if base == "array":
        assert_strict_form(tc, s["items"], f"{where}[]", root=False)
    for k in ("minItems", "maxItems"):
        if k in s:
            tc.assertEqual(base, "array", where)
    for k in ("minimum", "maximum"):
        if k in s:
            tc.assertIn(base, ("integer", "number"), where)


def _is_type(v, t):
    if t == "null":
        return v is None
    if t == "boolean":
        return type(v) is bool
    if t == "string":
        return isinstance(v, str)
    if t == "integer":
        return type(v) is int or (type(v) is float and v.is_integer())
    if t == "number":
        return type(v) in (int, float)
    if t == "array":
        return isinstance(v, list)
    return isinstance(v, dict)


def strict_accepts(v, s) -> bool:
    """JSON Schema semantics of the keywords the strict form uses."""
    if not any(_is_type(v, t) for t in _type_names(s)):
        return False
    if "enum" in s and not any(type(v) is type(m) and v == m for m in s["enum"]):
        return False
    if isinstance(v, dict):
        if set(v) != set(s["required"]) or set(v) - set(s["properties"]):
            return False  # every property present, none other
        return all(strict_accepts(v[k], sub) for k, sub in s["properties"].items())
    if isinstance(v, list):
        if len(v) < s.get("minItems", 0) or len(v) > s.get("maxItems", len(v)):
            return False
        return all(strict_accepts(x, s["items"]) for x in v)
    if v is not None and type(v) is not bool and isinstance(v, (int, float)):
        return s.get("minimum", v) <= v <= s.get("maximum", v)
    return True


# --------------------------------------------- random schemas of the subset

_SCALARS = ["string", "integer", "number", "boolean", "null"]


def random_schema(rng: random.Random, depth: int = 0) -> dict:
    t = rng.choice(_SCALARS + ["object", "array"] * (2 if depth < 3 else 0))
    nullable = t != "null" and rng.random() < 0.35
    if nullable:
        type_field = rng.choice([[t, "null"], ["null", t]])
    else:
        type_field = rng.choice([t, [t]])
    s: dict = {"type": type_field}
    if rng.random() < 0.2:
        s["description"] = "about this field"
    if t == "object":
        props = {f"p{i}_{depth}": random_schema(rng, depth + 1)
                 for i in range(rng.randint(0, 3))}
        s["properties"] = props
        if props and rng.random() < 0.6:
            s["required"] = rng.sample(list(props), rng.randint(1, len(props)))
    elif t == "array":
        s["items"] = random_schema(rng, depth + 1)
        if rng.random() < 0.4:
            s["minItems"] = rng.randint(0, 2)
            s["maxItems"] = s["minItems"] + rng.randint(0, 3)
    elif t == "string":
        if rng.random() < 0.4:
            members = rng.sample(["a", "b", "", "dinner", "x y"], rng.randint(1, 3))
            if nullable and rng.random() < 0.6:
                members.append(None)
            s["enum"] = members
        elif rng.random() < 0.5:
            s["minLength"] = rng.randint(0, 2)
            s["maxLength"] = s["minLength"] + rng.randint(0, 5)
    elif t in ("integer", "number"):
        if rng.random() < 0.3:
            s["enum"] = rng.sample([0, 1, 2, 5], rng.randint(1, 3)) + (
                [None] if nullable and rng.random() < 0.5 else [])
        elif rng.random() < 0.5:
            s["minimum"] = rng.randint(-5, 0)
            s["maximum"] = rng.randint(0, 5)
    elif t == "boolean":
        if rng.random() < 0.3:
            s["enum"] = [rng.choice([True, False])]
    elif t == "null":
        if rng.random() < 0.3:
            s["enum"] = [None]
    check_schema(s)
    return s


def random_complete(rng: random.Random, s: dict):
    """A value our validator accepts for `s`, with every declared property
    present (what a strict-mode reply holds)."""
    names = _type_names(s)
    if "enum" in s:
        return rng.choice(s["enum"])
    if "null" in names and (len(names) == 1 or rng.random() < 0.3):
        return None
    t = [n for n in names if n != "null"][0]
    if t == "string":
        return "z" * rng.randint(s.get("minLength", 0), s.get("maxLength", 6))
    if t == "integer":
        v = rng.randint(int(s.get("minimum", -9)), int(s.get("maximum", 9)))
        return float(v) if rng.random() < 0.2 else v
    if t == "number":
        return rng.uniform(s.get("minimum", -9), s.get("maximum", 9))
    if t == "boolean":
        return rng.random() < 0.5
    if t == "array":
        n = rng.randint(s.get("minItems", 0), s.get("maxItems", 3))
        return [random_complete(rng, s["items"]) for _ in range(n)]
    return {k: random_complete(rng, sub) for k, sub in s["properties"].items()}


# ---------------------------------------------------------------- schemas

class StrictSchemaTests(unittest.TestCase):
    def test_each_scalar_type_is_wrapped_at_the_root(self):
        for t in ("string", "integer", "number", "boolean", "null"):
            with self.subTest(t):
                self.assertEqual(strict({"type": t}), {
                    "type": "object", "properties": {"result": {"type": t}},
                    "required": ["result"], "additionalProperties": False})

    def test_type_lists(self):
        obj = lambda sub: strict({"type": "object", "properties": {"a": sub}})
        self.assertEqual(obj({"type": ["string"]})["properties"]["a"], {"type": "string"})
        for t in (["integer", "null"], ["null", "integer"]):
            with self.subTest(t):
                self.assertEqual(obj({"type": t})["properties"]["a"],
                                 {"type": ["integer", "null"]})
        self.assertEqual(obj({"type": ["null"]})["properties"]["a"], {"type": "null"})

    def test_object_root_closed_and_every_property_required(self):
        s = strict({"type": "object",
                    "properties": {"b": {"type": "string"}, "a": {"type": "integer"}},
                    "required": ["a"]})
        self.assertEqual(s, {
            "type": "object",
            "properties": {"b": {"type": "string"}, "a": {"type": "integer"}},
            "required": ["b", "a"],  # declaration order, all of them
            "additionalProperties": False,
        })
        self.assertEqual(list(s["properties"]), ["b", "a"])

    def test_empty_object(self):
        self.assertEqual(strict({"type": "object", "properties": {}}), {
            "type": "object", "properties": {}, "required": [],
            "additionalProperties": False})

    def test_nested_objects_and_arrays_of_objects(self):
        item = {"type": "object", "properties": {"q": {"type": ["number", "null"]},
                                                 "n": {"type": "string", "maxLength": 9}},
                "required": ["n"]}
        s = strict({"type": "object", "properties": {
            "inner": {"type": ["object", "null"],
                      "properties": {"x": {"type": "boolean"}}},
            "rows": {"type": "array", "items": item, "minItems": 1, "maxItems": 4},
        }})
        self.assertEqual(s["properties"]["inner"], {
            "type": ["object", "null"], "properties": {"x": {"type": "boolean"}},
            "required": ["x"], "additionalProperties": False})
        self.assertEqual(s["properties"]["rows"], {
            "type": "array", "minItems": 1, "maxItems": 4,
            "items": {"type": "object",
                      "properties": {"q": {"type": ["number", "null"]},
                                     "n": {"type": "string"}},
                      "required": ["q", "n"], "additionalProperties": False}})
        assert_strict_form(self, s)

    def test_array_root_and_nullable_object_root_are_wrapped(self):
        arr = {"type": "array", "items": {"type": "string"}, "maxItems": 3}
        self.assertEqual(strict(arr)["properties"]["result"],
                         {"type": "array", "items": {"type": "string"}, "maxItems": 3})
        nob = {"type": ["object", "null"], "properties": {"a": {"type": "string"}}}
        s = strict(nob)
        self.assertEqual(s["required"], ["result"])
        self.assertEqual(s["properties"]["result"]["type"], ["object", "null"])
        self.assertTrue(O.wraps(arr) and O.wraps(nob))
        self.assertFalse(O.wraps({"type": "object", "properties": {}}))
        self.assertFalse(O.wraps({"type": ["object"], "properties": {}}))

    def test_enums_kept_with_their_null_member(self):
        sub = {"type": ["string", "null"], "enum": ["a", "b", None]}
        s = strict({"type": "object", "properties": {"e": sub}})
        self.assertEqual(s["properties"]["e"], sub)
        ints = {"type": "integer", "enum": [1, 2]}
        self.assertEqual(strict({"type": "object", "properties": {"i": ints}})
                         ["properties"]["i"], ints)

    def test_bounds_kept_except_string_lengths(self):
        s = strict({"type": "object", "properties": {
            "s": {"type": "string", "minLength": 1, "maxLength": 5},
            "i": {"type": "integer", "minimum": 0, "maximum": 9},
            "n": {"type": "number", "minimum": -1.5, "maximum": 2.5},
            "a": {"type": "array", "items": {"type": "string"},
                  "minItems": 2, "maxItems": 2},
        }})["properties"]
        self.assertEqual(s["s"], {"type": "string"})
        self.assertEqual(s["i"], {"type": "integer", "minimum": 0, "maximum": 9})
        self.assertEqual(s["n"], {"type": "number", "minimum": -1.5, "maximum": 2.5})
        self.assertEqual(s["a"]["minItems"], 2)
        self.assertEqual(s["a"]["maxItems"], 2)

    def test_description_is_kept(self):
        s = strict({"type": "object", "description": "d0",
                    "properties": {"a": {"type": "string", "description": "d1"}}})
        self.assertEqual(s["description"], "d0")
        self.assertEqual(s["properties"]["a"]["description"], "d1")

    def test_outside_the_subset_raises(self):
        for bad in ({"type": "object", "properties": {}, "additionalProperties": True},
                    {"type": "string", "pattern": "x"},
                    {"type": ["string", "integer"]},
                    {"anyOf": []}):
            with self.subTest(bad=bad), self.assertRaises(SchemaError):
                strict(bad)

    def test_input_is_not_mutated(self):
        for task, inputs, _ in TASK_CASES:
            s = task.schema_for(inputs)
            before = copy.deepcopy(s)
            strict(s)
            self.assertEqual(s, before)

    def test_strict_refuses_what_strict_mode_must(self):
        s = strict({"type": "object", "properties": {
            "a": {"type": "string"},
            "e": {"type": ["string", "null"], "enum": ["x", None]}}})
        self.assertTrue(strict_accepts({"a": "", "e": None}, s))
        self.assertFalse(strict_accepts({"a": ""}, s))                   # missing
        self.assertFalse(strict_accepts({"a": "", "e": "x", "z": 1}, s))  # extra
        self.assertFalse(strict_accepts({"a": None, "e": "x"}, s))        # not nullable
        self.assertFalse(strict_accepts({"a": "", "e": "y"}, s))          # enum

    def test_random_schemas_strict_form_never_refuses_a_complete_valid_value(self):
        rng = random.Random(20261210)
        wrapped = 0
        for i in range(600):
            s = random_schema(rng)
            st = strict(s)
            assert_strict_form(self, st, f"schema {i}")
            if O.wraps(s):
                wrapped += 1
            for _ in range(8):
                v = random_complete(rng, s)
                validate(v, s)  # the generator is right
                sent = {"result": v} if O.wraps(s) else v
                self.assertTrue(strict_accepts(sent, st), f"schema {i}: {s!r} value {v!r}")
        self.assertGreater(wrapped, 200)
        self.assertLess(wrapped, 600)

    def test_real_task_schemas(self):
        for task, inputs, expected in TASK_CASES:
            with self.subTest(task.name):
                s = strict(task.schema_for(inputs))
                self.assertEqual(s, expected)
                assert_strict_form(self, s)
                self.assertNotIn("maxLength", json.dumps(s))


# ---------------------------------------------------------------- request

def body_of(r: HTTPRequest) -> dict:
    return json.loads(r.body)


class BuildRequestTests(unittest.TestCase):
    OBJ = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    ARR = {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3}

    def build(self, **kw):
        args = dict(base_url=BASE, model=MODEL, key=KEY, system="SYS", user="USER",
                    schema=self.OBJ, max_output_tokens=2048)
        args.update(kw)
        return O.build_request(**args)

    def test_url_method_and_headers(self):
        r = self.build()
        self.assertIsInstance(r, HTTPRequest)
        self.assertEqual(r.method, "POST")
        self.assertEqual(r.url, "http://10.0.0.1:8080/v1/chat/completions")
        self.assertEqual(r.headers["Authorization"], f"Bearer {KEY}")
        self.assertEqual(r.headers["Content-Type"], "application/json")
        self.assertEqual(r.headers["Accept"], "application/json")

    def test_base_url_joining(self):
        for base, url in (
                (BASE, "http://10.0.0.1:8080/v1/chat/completions"),
                (BASE + "/", "http://10.0.0.1:8080/v1/chat/completions"),
                (BASE + "///", "http://10.0.0.1:8080/v1/chat/completions"),
                (HOSTED, "https://llm-gw.example/v1/chat/completions"),
                (HOSTED + "/", "https://llm-gw.example/v1/chat/completions"),
                ("http://llm-gw.example:11434", "http://llm-gw.example:11434/chat/completions")):
            with self.subTest(base=base):
                self.assertEqual(self.build(base_url=base).url, url)
                self.assertNotIn("//chat", self.build(base_url=base).url)

    def test_bad_base_urls_are_misconfigured(self):
        for base in (None, "", 7, "ftp://llm-gw.example/v1", "llm-gw.example/v1",
                     "http://", "http:///", "https:////", "http://a b/v1",
                     "http://llm-gw.example/v1?x=1", "http://llm-gw.example/v1#f",
                     "http://llm-gw.example/v1\n", "http://llm-gw.example/vè"):
            with self.subTest(base=base), self.assertRaises(ProviderError) as cm:
                self.build(base_url=base)
            self.assertEqual(cm.exception.code, "misconfigured")

    def test_no_key_no_authorization_header(self):
        for key in (None, ""):
            with self.subTest(key=key):
                r = self.build(key=key)
                self.assertNotIn("Authorization", r.headers)
                self.assertNotIn("authorization", {k.lower() for k in r.headers})
                self.assertEqual(body_of(r)["model"], MODEL)

    def test_key_only_in_the_header(self):
        for rung in O.RUNGS:
            for schema in (self.OBJ, self.ARR):
                with self.subTest(rung=rung, schema=schema["type"]):
                    r = self.build(rung=rung, schema=schema)
                    self.assertNotIn(KEY, r.url)
                    self.assertNotIn(KEY.encode(), r.body)
                    others = {k: v for k, v in r.headers.items() if k != "Authorization"}
                    self.assertNotIn(KEY, json.dumps(others))
                    self.assertNotIn(KEY, repr(r))
                    self.assertNotIn("USER", repr(r))

    def test_headers_are_read_only(self):
        with self.assertRaises(TypeError):
            self.build().headers["Authorization"] = "Bearer other"

    def test_bad_keys_are_misconfigured(self):
        for key in ("a b", "k\r\nX-Evil: 1", "kè", b"bytes", 7, "x" * 513):
            with self.subTest(key=key), self.assertRaises(ProviderError) as cm:
                self.build(key=key)
            self.assertEqual(cm.exception.code, "misconfigured")
            self.assertNotIn("X-Evil", str(cm.exception))

    def test_bad_model_ids_are_misconfigured(self):
        for model in ("", " assistant", "assistant\n", "a b", "m\"x", None, 7,
                      "x" * 257, "-lead"):
            with self.subTest(model=model), self.assertRaises(ProviderError) as cm:
                self.build(model=model)
            self.assertEqual(cm.exception.code, "misconfigured")
        for model in ("assistant", "assistant:latest", "gemma3:4b", "org/model-7b",
                      "gpt-4o-mini", "ft:gpt-4o:org::id1", "llama3.1:8b"):
            self.assertEqual(body_of(self.build(model=model))["model"], model)

    def test_json_schema_rung_body(self):
        self.assertEqual(body_of(self.build(max_output_tokens=777)), {
            "model": MODEL,
            "response_format": {"type": "json_schema", "json_schema": {
                "name": "output", "strict": True,
                "schema": {"type": "object", "properties": {"a": {"type": "string"}},
                           "required": ["a"], "additionalProperties": False}}},
            "messages": [{"role": "system", "content": "SYS"},
                         {"role": "user", "content": "USER"}],
            "max_tokens": 777,
            "temperature": 0.4,
            "stream": False,
        })

    def test_json_object_rung_body(self):
        body = body_of(self.build(rung="json_object"))
        self.assertEqual(body["response_format"], {"type": "json_object"})
        self.assertEqual(body["messages"], [
            {"role": "system",
             "content": "SYS\n\n" + O.SCHEMA_INSTRUCTION + json.dumps(
                 self.OBJ, separators=(",", ":"))},
            {"role": "user", "content": "USER"}])
        self.assertIn("JSON", body["messages"][0]["content"])  # JSON mode needs the word
        self.assertEqual((body["max_tokens"], body["temperature"], body["stream"]),
                         (2048, 0.4, False))

    def test_prompt_rung_body(self):
        body = body_of(self.build(rung="prompt"))
        self.assertNotIn("response_format", body)
        self.assertEqual(body["messages"][0]["content"],
                         "SYS\n\n" + O.SCHEMA_INSTRUCTION
                         + json.dumps(self.OBJ, separators=(",", ":")))
        self.assertEqual(set(body), {"model", "messages", "max_tokens", "temperature",
                                     "stream"})

    def test_wrapping_per_rung(self):
        js = body_of(self.build(schema=self.ARR))
        self.assertEqual(js["response_format"]["json_schema"]["schema"],
                         strict(self.ARR))
        self.assertEqual(js["messages"][0]["content"], "SYS\n\n" + O.WRAP_INSTRUCTION)

        jo = body_of(self.build(schema=self.ARR, rung="json_object"))
        described = {"type": "object", "properties": {"result": self.ARR},
                     "required": ["result"]}
        self.assertEqual(jo["messages"][0]["content"],
                         "SYS\n\n" + O.SCHEMA_INSTRUCTION
                         + json.dumps(described, separators=(",", ":"))
                         + "\n\n" + O.WRAP_INSTRUCTION)

        pr = body_of(self.build(schema=self.ARR, rung="prompt"))
        self.assertEqual(pr["messages"][0]["content"],
                         "SYS\n\n" + O.SCHEMA_INSTRUCTION
                         + json.dumps(self.ARR, separators=(",", ":")))
        self.assertEqual([O.wraps(self.ARR, r) for r in O.RUNGS], [True, True, False])

    def test_no_system_text(self):
        body = body_of(self.build(system=""))
        self.assertEqual(body["messages"], [{"role": "user", "content": "USER"}])
        body = body_of(self.build(system="", rung="prompt"))
        self.assertEqual(body["messages"][0], {
            "role": "system",
            "content": O.SCHEMA_INSTRUCTION + json.dumps(self.OBJ, separators=(",", ":"))})

    def test_unicode_prompt_round_trips(self):
        body = body_of(self.build(user="porro è già 🍝"))
        self.assertEqual(body["messages"][1]["content"], "porro è già 🍝")

    def test_programming_errors(self):
        for kw in ({"rung": "grammar"}, {"rung": None}, {"max_output_tokens": 0},
                   {"max_output_tokens": True}, {"schema_name": "a b"},
                   {"schema_name": "x" * 65}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.build(**kw)
        with self.assertRaises(TypeError):
            self.build(user=None)
        with self.assertRaises(SchemaError):
            self.build(schema={"type": "string", "pattern": "x"})
        with self.assertRaises(ValueError):
            O.wraps(self.OBJ, "grammar")

    def test_task_requests_every_rung(self):
        for task, inputs, expected in TASK_CASES:
            for rung in O.RUNGS:
                with self.subTest(task=task.name, rung=rung):
                    r = O.build_task_request(task, inputs, base_url=BASE, model=MODEL,
                                             key=KEY, rung=rung)
                    body = body_of(r)
                    prompt = task.prompt(inputs)
                    system = body["messages"][0]["content"]
                    self.assertTrue(system.startswith(prompt.system))
                    self.assertEqual(body["messages"][1],
                                     {"role": "user", "content": prompt.user})
                    self.assertEqual(body["max_tokens"], task.max_output_tokens)
                    self.assertNotIn(KEY.encode(), r.body)
                    if rung == "json_schema":
                        js = body["response_format"]["json_schema"]
                        self.assertEqual(js["name"], task.name)
                        self.assertEqual(js["schema"], expected)
                        self.assertIs(js["strict"], True)

    def test_translate_schema_follows_inputs_not_output_schema(self):
        seen = []
        real = TR.TASK.schema_for

        class Spy:
            def __getattr__(self, name):
                return getattr(TR.TASK, name)

            def schema_for(self, inputs):
                s = real(inputs)
                seen.append(s)
                return s
        r = O.build_task_request(Spy(), {"terms": ["a", "b", "c"]}, base_url=BASE,
                                 model=MODEL, key=None)
        self.assertEqual(seen[0]["minItems"], 3)
        sent = body_of(r)["response_format"]["json_schema"]["schema"]
        self.assertEqual(sent["properties"]["result"]["minItems"], 3)
        self.assertEqual(sent["properties"]["result"]["maxItems"], 3)

    def test_task_inputs_are_checked(self):
        with self.assertRaises(InputError):
            O.build_task_request(GEN.TASK, {"request": "x", "extra": "y"},
                                 base_url=BASE, model=MODEL, key=KEY)


# ------------------------------------------------------------------ reply

def reply(content='{"a": 1}', finish="stop", prompt=11, completion=7, **message):
    msg = {"role": "assistant", "content": content}
    msg.update(message)
    return {
        "id": "chatcmpl-1", "object": "chat.completion", "model": MODEL,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion,
                  "total_tokens": (prompt or 0) + (completion or 0)},
    }


class ParseResponseTests(unittest.TestCase):
    def error(self, data, **kw):
        with self.assertRaises(ProviderError) as cm:
            O.parse_response(data, **kw)
        e = cm.exception
        for s in (str(e), repr(e), repr(e.args)):
            self.assertNotIn(UPSTREAM, s)
        return e

    def code(self, data, **kw):
        return self.error(data, **kw).code

    def test_ok(self):
        r = O.parse_response(reply('{"a": 1}'))
        self.assertIsInstance(r, Reply)
        self.assertEqual(r.text, '{"a": 1}')
        self.assertEqual((r.input_tokens, r.output_tokens), (11, 7))
        self.assertEqual(r.finish_reason, "stop")
        self.assertNotIn('"a"', repr(r))

    def test_missing_finish_and_usage(self):
        data = reply()
        del data["choices"][0]["finish_reason"]
        del data["usage"]
        r = O.parse_response(data)
        self.assertEqual((r.input_tokens, r.output_tokens, r.finish_reason),
                         (None, None, None))
        data["choices"][0]["finish_reason"] = None
        self.assertEqual(O.parse_response(data).text, '{"a": 1}')

    def test_bad_token_counts_are_dropped(self):
        data = reply()
        data["usage"] = {"prompt_tokens": True, "completion_tokens": -1}
        r = O.parse_response(data)
        self.assertEqual((r.input_tokens, r.output_tokens), (None, None))
        data["usage"] = {"prompt_tokens": "11", "completion_tokens": 7.0}
        r = O.parse_response(data)
        self.assertEqual((r.input_tokens, r.output_tokens), (None, None))
        data["usage"] = UPSTREAM
        self.assertIsNone(O.parse_response(data).input_tokens)

    def test_length_is_max_tokens(self):
        e = self.error(reply('{"name": "' + UPSTREAM, "length"))
        self.assertEqual(e.code, "max_tokens")
        self.assertEqual((e.status, e.breaker), ("invalid_output", None))
        self.assertEqual((e.input_tokens, e.output_tokens), (11, 7))

    def test_content_filter_and_refusal_are_blocked(self):
        self.assertEqual(self.code(reply(None, "content_filter")), "blocked")
        self.assertEqual(self.code(reply("{}", "content_filter")), "blocked")
        e = self.error(reply(None, "stop", refusal="I can't " + UPSTREAM))
        self.assertEqual(e.code, "blocked")
        self.assertEqual((e.input_tokens, e.output_tokens), (11, 7))
        # a refusal with content still is a refusal
        self.assertEqual(self.code(reply("{}", "stop", refusal=UPSTREAM)), "blocked")
        # no refusal: null or empty
        self.assertEqual(O.parse_response(reply("{}", refusal=None)).text, "{}")
        self.assertEqual(O.parse_response(reply("{}", refusal="")).text, "{}")

    def test_other_finish_reasons(self):
        for f in ("tool_calls", "function_call", "stop_sequence", UPSTREAM, ""):
            with self.subTest(f):
                self.assertEqual(self.code(reply("{}", f)), "unexpected_finish")

    def test_content_parts(self):
        parts = [{"type": "text", "text": '{"a":'}, {"type": "image_url"},
                 {"type": "text", "text": " 1}"}]
        self.assertEqual(O.parse_response(reply(parts)).text, '{"a": 1}')
        self.assertEqual(self.code(reply([{"type": "refusal", "refusal": UPSTREAM}])),
                         "blocked")
        self.assertEqual(self.code(reply([{"type": "image_url"}])), "empty_reply")
        self.assertEqual(self.code(reply([])), "empty_reply")

    def test_empty(self):
        self.assertEqual(self.code({}), "empty_reply")
        self.assertEqual(self.code({"choices": []}), "empty_reply")
        self.assertEqual(self.code(reply("   \n")), "empty_reply")
        self.assertEqual(self.code(reply("")), "empty_reply")
        self.assertEqual(self.code(reply(None)), "empty_reply")
        self.assertEqual(self.code({"choices": [{"finish_reason": "stop"}]}), "empty_reply")
        self.assertEqual(self.code({"choices": [{"message": {}}]}), "empty_reply")
        e = self.error(reply(""))
        self.assertEqual((e.status, e.input_tokens, e.output_tokens),
                         ("invalid_output", 11, 7))

    def test_malformed(self):
        for data in (None, [], UPSTREAM, 3,
                     {"choices": UPSTREAM},
                     {"choices": [UPSTREAM]},
                     {"choices": [{"message": UPSTREAM}]},
                     {"choices": [{"message": {"content": 5}}]},
                     {"choices": [{"message": {"content": {"text": UPSTREAM}}}]},
                     {"choices": [{"message": {"content": [UPSTREAM]}}]},
                     {"choices": [{"message": {"content": [{"type": "text", "text": 5}]}}]},
                     {"choices": [{"message": {"content": "{}", "refusal": 5}}]},
                     {"choices": [{"message": {"content": "{}"}, "finish_reason": 3}]}):
            with self.subTest(data=data):
                self.assertEqual(self.code(data), "malformed_response")

    def test_every_code_used_is_in_the_table(self):
        self.assertEqual(CODES["context_truncated"], ("invalid_output", None))
        self.assertEqual(CODES["format_unsupported"], ("error", None))
        for code in ("blocked", "max_tokens", "unexpected_finish", "empty_reply",
                     "malformed_response", "misconfigured"):
            self.assertIn(code, CODES)


class ContextLimitTests(unittest.TestCase):
    LIMIT = 4096

    def parse(self, prompt, completion=7, limit=LIMIT, finish="stop"):
        return O.parse_response(reply("{}", finish, prompt, completion),
                                context_limit=limit)

    def truncated(self, prompt, completion=7, limit=LIMIT, finish="stop"):
        with self.assertRaises(ProviderError) as cm:
            self.parse(prompt, completion, limit, finish)
        e = cm.exception
        self.assertEqual((e.code, e.status, e.breaker),
                         ("context_truncated", "invalid_output", None))
        self.assertEqual((e.input_tokens, e.output_tokens), (prompt, completion))

    def test_prompt_reaching_the_limit(self):
        self.truncated(4096, 0)       # at
        self.truncated(4097, 0)       # above
        self.truncated(10 ** 6, 0)
        self.assertEqual(self.parse(4095, 0).input_tokens, 4095)  # just below

    def test_prompt_plus_reply_overflowing_the_window(self):
        self.truncated(4000, 97)      # 4,097 > 4,096
        self.assertEqual(self.parse(4000, 96).output_tokens, 96)  # exactly full
        self.assertEqual(self.parse(4095, 1).text, "{}")

    def test_never_without_a_limit(self):
        for prompt, completion in ((4096, 0), (10 ** 6, 10 ** 6), (4000, 97)):
            r = O.parse_response(reply("{}", "stop", prompt, completion))
            self.assertEqual(r.input_tokens, prompt)
            r = O.parse_response(reply("{}", "stop", prompt, completion),
                                 context_limit=None)
            self.assertEqual(r.input_tokens, prompt)

    def test_no_counts_no_verdict(self):
        data = reply("{}")
        del data["usage"]
        self.assertEqual(O.parse_response(data, context_limit=1).text, "{}")
        data = reply("{}", "stop", 4095, None)
        self.assertEqual(O.parse_response(data, context_limit=4096).text, "{}")

    def test_other_limits(self):
        self.truncated(8192, 0, limit=8192)
        self.assertEqual(self.parse(8191, 1, limit=8192).text, "{}")
        self.truncated(1, 0, limit=1)

    def test_precedence(self):
        # the window explains a cut reply: context_truncated, not max_tokens
        self.truncated(4000, 200, finish="length")
        # a refusal stays a refusal
        with self.assertRaises(ProviderError) as cm:
            self.parse(5000, 7, finish="content_filter")
        self.assertEqual(cm.exception.code, "blocked")

    def test_bad_limits_are_programming_errors(self):
        for limit in (0, -1, True, 4096.0, "4096"):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                O.parse_response(reply(), context_limit=limit)


class UnwrapTests(unittest.TestCase):
    INPUTS = {"terms": ["leek", "onion"]}

    def unwrap(self, content):
        return O.parse_response(reply(content), unwrap=True).text

    def test_wrapped_array_round_trip_through_the_task(self):
        for rung in ("json_schema", "json_object"):
            with self.subTest(rung=rung):
                self.assertTrue(O.wraps(TR.TASK.schema_for(self.INPUTS), rung))
                r = O.parse_response(reply('{"result": ["porro", "cipolla"]}'),
                                     unwrap=O.wraps(TR.TASK.schema_for(self.INPUTS), rung))
                self.assertEqual(json.loads(r.text), ["porro", "cipolla"])
                self.assertEqual(TR.TASK.parse(r.text, self.INPUTS), ["porro", "cipolla"])
                self.assertEqual((r.input_tokens, r.output_tokens), (11, 7))

    def test_prompt_rung_takes_the_bare_array(self):
        self.assertFalse(O.wraps(TR.TASK.schema_for(self.INPUTS), "prompt"))
        r = O.parse_response(reply('["porro", "cipolla"]'), unwrap=False)
        self.assertEqual(TR.TASK.parse(r.text, self.INPUTS), ["porro", "cipolla"])

    def test_object_tasks_are_never_unwrapped(self):
        for task, inputs, _ in TASK_CASES[:2]:
            for rung in O.RUNGS:
                self.assertFalse(O.wraps(task.schema_for(inputs), rung))
        text = '{"result": 1, "name": "x"}'
        self.assertEqual(O.parse_response(reply(text)).text, text)

    def test_values_survive_unwrapping(self):
        value = [{"q": 2.5, "n": "porro è già 🍝", "z": None, "b": True, "i": 10 ** 20},
                 [], "a\"b\\c\n"]
        out = self.unwrap(json.dumps({"result": value}))
        self.assertEqual(json.loads(out), value)

    def test_fenced_and_prose_replies_are_unwrapped(self):
        self.assertEqual(json.loads(self.unwrap('```json\n{"result": ["a"]}\n```')), ["a"])
        self.assertEqual(json.loads(self.unwrap('Sure: {"result": ["a"]} done')), ["a"])

    def test_extra_keys_are_ignored_like_undeclared_keys(self):
        self.assertEqual(json.loads(self.unwrap('{"result": ["a"], "note": "x"}')), ["a"])

    def test_other_replies_pass_unchanged_for_the_task_to_judge(self):
        for content in ('["porro", "cipolla"]', '{"items": ["a"]}', "not json " + UPSTREAM,
                        '{"result": ["a"], "result": ["b"]}', "[1, 2"):
            with self.subTest(content=content):
                self.assertEqual(self.unwrap(content), content)
        # the bare array is still a valid answer
        self.assertEqual(TR.TASK.parse(self.unwrap('["porro", "cipolla"]'), self.INPUTS),
                         ["porro", "cipolla"])
        # a wrong key is refused by the task, not hidden
        with self.assertRaises(InvalidOutput):
            TR.TASK.parse(self.unwrap('{"items": ["porro", "cipolla"]}'), self.INPUTS)
        with self.assertRaises(InvalidOutput):
            TR.TASK.parse(self.unwrap('{"result": ["a"], "result": ["b"]}'), self.INPUTS)

    def test_wrapped_null_and_wrong_length_reach_validation(self):
        with self.assertRaises(InvalidOutput):
            TR.TASK.parse(self.unwrap('{"result": null}'), self.INPUTS)
        with self.assertRaises(InvalidOutput):
            TR.TASK.parse(self.unwrap('{"result": ["porro"]}'), self.INPUTS)


# ----------------------------------------------------------------- errors

class ErrorCodeTests(unittest.TestCase):
    def test_rung_rejections(self):
        for status, body in (
                # OpenAI: the parameter named
                (400, {"error": {"message": UPSTREAM, "type": "invalid_request_error",
                                 "param": "response_format", "code": None}}),
                (400, {"error": {"message": UPSTREAM,
                                 "param": "response_format.json_schema.schema"}}),
                (400, {"error": {"message": UPSTREAM, "param": "response_format[type]"}}),
                # llama.cpp llama-server
                (400, {"error": {"code": 400, "type": "invalid_request_error",
                                 "message": 'response_format type must be one of "text", '
                                            '"json_object" or "json_schema", but got: x'}}),
                # LM Studio style: the error is a string
                (400, {"error": "'response_format.type' must be 'json_schema' or 'text'"}),
                # top-level message / detail strings
                (400, {"message": "Unsupported Response_Format: json_schema"}),
                (422, {"detail": "response_format is not supported"}),
                # pydantic / FastAPI validation errors
                (422, {"detail": [{"loc": ["body", "response_format", "type"],
                                   "msg": UPSTREAM, "type": "literal_error"}]})):
            with self.subTest(body=body):
                self.assertEqual(O.error_code(status, body), "format_unsupported")

    def test_context_overflows(self):
        for body in (
                {"error": {"message": UPSTREAM, "type": "invalid_request_error",
                           "param": "messages", "code": "context_length_exceeded"}},
                {"error": {"code": 400, "message": UPSTREAM,
                           "type": "exceed_context_size_error"}},
                # Ollama 0.40.21 /v1 (both paths, as Ollama wraps them)
                {"error": {"message": "the prompt is longer than the context length "
                                      "currently available to the model; shorten the "
                                      "prompt, adjust the context length in settings, or "
                                      "use a model with a longer context length",
                           "type": "invalid_request_error", "param": None, "code": None}},
                {"error": {"message": "request (5120 tokens) exceeds the available context "
                                      "size (4096 tokens), try increasing it",
                           "type": "invalid_request_error", "param": None, "code": None}},
                {"error": {"message": "input (5120 tokens) is larger than the max context "
                                      "size (4096 tokens). skipping"}},
                {"error": {"message": "This model's maximum context length is 4096 tokens. "
                                      "However, you requested 5120 tokens."}},
                # a context overflow that also names response_format
                {"error": {"message": "request exceeds the available context size",
                           "param": "response_format"}}):
            with self.subTest(body=body):
                self.assertEqual(O.error_code(400, body), "context_truncated")

    def test_other_bodies_keep_the_mapping(self):
        for body in (None, UPSTREAM, [], 3, {}, {"error": UPSTREAM}, {"error": None},
                     {"error": {"message": UPSTREAM, "param": "messages"}},
                     {"error": {"message": UPSTREAM, "param": "response_formats"}},
                     {"error": {"message": UPSTREAM, "code": "invalid_value"}},
                     {"error": {"message": ["response_format"]}},
                     {"detail": [{"loc": ["body", "messages"], "msg": UPSTREAM}]},
                     {"detail": [UPSTREAM, {"loc": "response_format"}]},
                     {"message": 5, "detail": None}):
            with self.subTest(body=body):
                self.assertIsNone(O.error_code(400, body))

    def test_only_4xx_is_refined(self):
        body = {"error": {"param": "response_format", "message": "response_format"}}
        for status in (200, 302, 399, 500, 503, None, "400", 400.0):
            with self.subTest(status=status):
                self.assertIsNone(O.error_code(status, body))
        for status in (400, 413, 422, 499):
            self.assertEqual(O.error_code(status, body), "format_unsupported")

    def test_results_are_codes(self):
        for code in ("format_unsupported", "context_truncated"):
            self.assertIn(code, CODES)


class _Body(httpx.SyncByteStream):
    """An unread body, as from a real connection (httpx.Response(json=...)
    would be pre-read, which the transport's streaming reader refuses)."""

    def __init__(self, data: bytes):
        self.data = data

    def __iter__(self):
        yield self.data


def streamed(status: int, payload) -> httpx.Response:
    return httpx.Response(status, headers={"Content-Type": "application/json"},
                          stream=_Body(json.dumps(payload).encode()))


class TransportPlumbingTests(unittest.TestCase):
    """The built request is what goes on the wire, and error_code refines a
    400 through ai.transport (httpx.MockTransport: no network)."""

    def send(self, request, handler):
        return send(request, privacy=GENERIC,
                    timeouts=Timeouts(connect=2, read=5, total=5),
                    endpoint=B.classify_url(BASE),  # a literal: no lookup
                    refine=O.error_code, transport=httpx.MockTransport(handler))

    def test_request_on_the_wire_and_reply(self):
        seen = []

        def handler(req):
            seen.append(req)
            return streamed(200, reply('{"result": ["porro", "cipolla"]}'))
        r = O.build_task_request(TR.TASK, {"terms": ["leek", "onion"]}, base_url=BASE + "/",
                                 model=MODEL, key=KEY)
        data = self.send(r, handler)
        req = seen[0]
        self.assertEqual(str(req.url), "http://10.0.0.1:8080/v1/chat/completions")
        self.assertEqual(req.method, "POST")
        self.assertEqual(req.headers["authorization"], f"Bearer {KEY}")
        self.assertEqual(json.loads(req.content)["model"], MODEL)
        out = O.parse_response(data, unwrap=True, context_limit=4096)
        self.assertEqual(TR.TASK.parse(out.text, {"terms": ["leek", "onion"]}),
                         ["porro", "cipolla"])

    def test_no_key_no_header_on_the_wire(self):
        seen = []

        def handler(req):
            seen.append(req)
            return streamed(200, reply())
        self.send(O.build_request(base_url=BASE, model=MODEL, key=None, system="S",
                                  user="U", schema={"type": "object", "properties": {}},
                                  max_output_tokens=8), handler)
        self.assertNotIn("authorization", seen[0].headers)

    def test_rung_rejection_and_overflow_through_the_transport(self):
        r = O.build_request(base_url=BASE, model=MODEL, key=None, system="S", user="U",
                            schema={"type": "object", "properties": {}},
                            max_output_tokens=8)
        for body, code in (
                ({"error": {"message": UPSTREAM, "param": "response_format"}},
                 "format_unsupported"),
                ({"error": {"message": "the prompt is longer than the context length "
                                       + UPSTREAM}}, "context_truncated"),
                ({"error": {"message": UPSTREAM}}, "bad_request")):
            with self.subTest(code=code):
                with self.assertRaises(ProviderError) as cm:
                    self.send(r, lambda req, body=body: streamed(400, body))
                self.assertEqual((cm.exception.code, cm.exception.http_status), (code, 400))
                self.assertNotIn(UPSTREAM, str(cm.exception))


# ------------------------------------------------------------------ probe

def model_list(*ids):
    return {"object": "list",
            "data": [{"id": i, "object": "model", "created": 0, "owned_by": "library"}
                     for i in ids]}


class ProbeTests(unittest.TestCase):
    def test_probe_request(self):
        r = O.build_probe_request(base_url=BASE, key=KEY)
        self.assertEqual(r.method, "GET")
        self.assertEqual(r.url, "http://10.0.0.1:8080/v1/models")
        self.assertEqual(r.body, b"")
        self.assertEqual(dict(r.headers), {"Accept": "application/json",
                                           "Authorization": f"Bearer {KEY}"})
        self.assertNotIn(KEY, r.url)
        self.assertNotIn(KEY, repr(r))

    def test_probe_without_key_and_joining(self):
        for base in (BASE, BASE + "/", BASE + "//"):
            for key in (None, ""):
                with self.subTest(base=base, key=key):
                    r = O.build_probe_request(base_url=base, key=key)
                    self.assertEqual(r.url, "http://10.0.0.1:8080/v1/models")
                    self.assertEqual(dict(r.headers), {"Accept": "application/json"})
                    self.assertEqual(r.body, b"")
        self.assertEqual(O.build_probe_request(base_url=HOSTED, key=None).url,
                         "https://llm-gw.example/v1/models")

    def test_probe_refuses_bad_settings(self):
        for kw in ({"base_url": "ftp://llm-gw.example/v1", "key": None},
                   {"base_url": BASE + "?k=1", "key": None},
                   {"base_url": BASE, "key": "a b"},
                   {"base_url": BASE, "key": "k\r\nX: 1"}):
            with self.subTest(kw=kw), self.assertRaises(ProviderError) as cm:
                O.build_probe_request(**kw)
            self.assertEqual(cm.exception.code, "misconfigured")

    def test_listed_models_pass(self):
        listing = model_list("assistant:latest", "gemma3:4b", "org/coder:latest",
                             "registry.example:5000/ns/m:latest", "gpt-4o-mini")
        for models in (["assistant"], ["assistant:latest"], ["gemma3:4b"],
                       ["assistant", "gemma3:4b"], ["org/coder"],
                       ["registry.example:5000/ns/m"], ["gpt-4o-mini"], []):
            with self.subTest(models=models):
                self.assertIsNone(O.parse_probe(listing, models))

    def test_missing_models_are_misconfigured(self):
        listing = model_list("assistant:latest", "gemma3:4b", "plain")
        for models in (["gemma3"],                # another tag is not "latest"
                       ["gemma3:4b:latest"],
                       ["plain:latest"],          # no reverse matching
                       ["Assistant"],             # exact case
                       ["assistant", "missing"],  # every model is needed
                       ["assistant:7b"], [None], [""]):
            with self.subTest(models=models), self.assertRaises(ProviderError) as cm:
                O.parse_probe(listing, models)
            self.assertEqual(cm.exception.code, "misconfigured")
        with self.assertRaises(ProviderError) as cm:
            O.parse_probe(model_list(), ["assistant"])
        self.assertEqual(cm.exception.code, "misconfigured")

    def test_malformed_listings(self):
        for data in (None, [], UPSTREAM, {}, {"data": UPSTREAM}, {"data": [UPSTREAM]},
                     {"data": [{"name": "assistant"}]}, {"data": [{"id": 5}]},
                     {"models": [{"id": "assistant"}]}):
            with self.subTest(data=data), self.assertRaises(ProviderError) as cm:
                O.parse_probe(data, ["assistant"])
            self.assertEqual(cm.exception.code, "malformed_response")
            self.assertNotIn(UPSTREAM, str(cm.exception))


# ----------------------------------------------------------------- purity

class AdapterPurityTests(unittest.TestCase):
    PATH = ROOT / "ai" / "adapters" / "openai_compat.py"
    ALLOWED = {"__future__", "json", "re", "typing", "ai.adapters", "ai.schema"}

    def test_imports_only_the_standard_library_and_ai(self):
        tree = ast.parse(self.PATH.read_text(encoding="utf-8"))
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                found.add(node.module)
            elif isinstance(node, ast.Name):
                self.assertNotIn(node.id, {"__import__", "eval", "exec", "compile", "open"})
        self.assertLessEqual(found, self.ALLOWED)

    def test_no_url_constants(self):
        # tests/test_z_ai_boundary.py fences the hosts of adapters' URL
        # constants (module-level string assignments); this adapter has none:
        # every base URL is the owner's.
        for node in ast.parse(self.PATH.read_text(encoding="utf-8")).body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                v = node.value
                if isinstance(v, ast.Constant) and isinstance(v.value, str):
                    self.assertNotIn("://", v.value)


if __name__ == "__main__":
    unittest.main()
