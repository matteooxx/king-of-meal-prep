"""R1.4: ai/adapters/gemini.py, the pure Gemini request builder and reply
parser (final plan §3.1, §3.2).

- to_gemini_schema: one case per construct check_schema accepts, a
  property test over random schemas of the subset (the result is a
  well-formed Gemini Schema, or None, and never refuses a value our
  validator accepts), and the exact native schema of the three real tasks
  via task.schema_for;
- build_request: URL, key header (and the key nowhere else), body fields;
- parse_response / error_code: every reply shape maps to a Reply or to a
  fixed error code, and no error carries reply text.
Transport and end-to-end tests are in tests/test_z_ai_transport.py."""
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
from pathlib import Path

from ai.adapters import CODES, HTTPRequest, ProviderError, Reply
from ai.adapters import gemini as G
from ai.registry import InputError
from ai.schema import SchemaError, check_schema, validate
from ai.tasks import recipe_generate as GEN
from ai.tasks import recipe_import_page as PAGE
from ai.tasks import translate_terms as TR

ROOT = Path(__file__).resolve().parent.parent

KEY = "AIzaKEY-SENTINEL-7f3a9c"  # fake fixture  gitleaks:allow
PROMPT_SENTINEL = "PROMPT-SENTINEL-51b2"
MODEL = "gemini-2.5-flash"

SLOTS = ["breakfast", "lunch", "dinner", "snack"]

# The native schemas the three tasks send (rules in ai/adapters/gemini.py).
EXPECTED_GENERATE = {
    "type": "OBJECT",
    "properties": {
        "name": {"type": "STRING"},
        "servings": {"type": "INTEGER", "nullable": True},
        "total_time_min": {"type": "INTEGER", "nullable": True},
        "active_time_min": {"type": "INTEGER", "nullable": True},
        "cuisine": {"type": "STRING", "nullable": True},
        "meal_slot": {"type": "STRING", "nullable": True, "format": "enum", "enum": SLOTS},
        "ingredients": {"type": "ARRAY", "items": {"type": "STRING"}},
        "steps": {"type": "ARRAY", "items": {"type": "STRING"}},
        "notes": {"type": "STRING", "nullable": True},
    },
    "propertyOrdering": ["name", "servings", "total_time_min", "active_time_min",
                         "cuisine", "meal_slot", "ingredients", "steps", "notes"],
    "required": ["name", "ingredients", "steps"],
}
EXPECTED_IMPORT = {
    "type": "OBJECT",
    "properties": {
        "name": {"type": "STRING", "nullable": True},
        "servings": {"type": "INTEGER", "nullable": True},
        # Owner decision A (R1.7): times are numbers, rounded by the check.
        "total_time_min": {"type": "NUMBER", "nullable": True},
        "active_time_min": {"type": "NUMBER", "nullable": True},
        "ingredients": {"type": "ARRAY", "items": {"type": "STRING"}},
        "steps": {"type": "ARRAY", "items": {"type": "STRING"}},
        "cuisine": {"type": "STRING", "nullable": True},
        "notes": {"type": "STRING", "nullable": True},
    },
    "propertyOrdering": ["name", "servings", "total_time_min", "active_time_min",
                         "ingredients", "steps", "cuisine", "notes"],
    "required": ["name", "ingredients", "steps"],
}
EXPECTED_TRANSLATE = {"type": "ARRAY", "items": {"type": "STRING"}}

TASK_CASES = (
    (GEN.TASK, {"request": f"a quick pasta {PROMPT_SENTINEL}"}, EXPECTED_GENERATE),
    (PAGE.TASK, {"page_text": f"Pancakes. 200 g flour. Mix. {PROMPT_SENTINEL}"}, EXPECTED_IMPORT),
    (TR.TASK, {"terms": ["leek", f"onion {PROMPT_SENTINEL}"]}, EXPECTED_TRANSLATE),
)


def conv(schema):
    return G.to_gemini_schema(schema)


# ------------------------------------------------ a model of Gemini's form

_G_KEYS = {"type", "nullable", "description", "format", "enum", "properties",
           "propertyOrdering", "required", "items"}
_G_TYPES = {"OBJECT", "ARRAY", "STRING", "INTEGER", "NUMBER", "BOOLEAN"}


def assert_gemini_form(tc: unittest.TestCase, g, where="$"):
    """`g` is a Schema object Gemini accepts (documented subset, string
    enums only and non-empty, non-empty object properties)."""
    tc.assertIsInstance(g, dict, where)
    tc.assertLessEqual(set(g), _G_KEYS, where)
    tc.assertIn(g["type"], _G_TYPES, where)
    if "nullable" in g:
        tc.assertIs(g["nullable"], True, where)
    if "description" in g:
        tc.assertIsInstance(g["description"], str, where)
    tc.assertEqual("format" in g, "enum" in g, where)
    if "enum" in g:
        tc.assertEqual(g["type"], "STRING", where)
        tc.assertEqual(g["format"], "enum", where)
        tc.assertTrue(g["enum"], where)
        for m in g["enum"]:
            tc.assertIsInstance(m, str, where)
            tc.assertTrue(m, where)
    tc.assertEqual("properties" in g, g["type"] == "OBJECT", where)
    if g["type"] == "OBJECT":
        tc.assertTrue(g["properties"], where)
        tc.assertEqual(g["propertyOrdering"], list(g["properties"]), where)
        if "required" in g:
            tc.assertTrue(g["required"], where)
            tc.assertLessEqual(set(g["required"]), set(g["properties"]), where)
        for k, sub in g["properties"].items():
            assert_gemini_form(tc, sub, f"{where}.{k}")
    else:
        tc.assertNotIn("propertyOrdering", g, where)
        tc.assertNotIn("required", g, where)
    tc.assertEqual("items" in g, g["type"] == "ARRAY", where)
    if g["type"] == "ARRAY":
        assert_gemini_form(tc, g["items"], f"{where}[]")


def gemini_accepts(value, g) -> bool:
    """Whether a value conforms to a Gemini Schema object (OpenAPI 3.0
    semantics of the fields we emit)."""
    if value is None:
        return g.get("nullable") is True
    t = g["type"]
    if t == "BOOLEAN":
        ok = type(value) is bool
    elif t == "STRING":
        ok = isinstance(value, str)
    elif t == "INTEGER":
        ok = type(value) is int or (type(value) is float and value.is_integer())
    elif t == "NUMBER":
        ok = type(value) in (int, float)
    elif t == "ARRAY":
        ok = isinstance(value, list) and all(gemini_accepts(v, g["items"]) for v in value)
    else:
        ok = isinstance(value, dict) and all(
            k in value for k in g.get("required", [])
        ) and all(gemini_accepts(value[k], sub)
                  for k, sub in g["properties"].items() if k in value)
    if ok and "enum" in g:
        ok = value in g["enum"]
    return ok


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


def random_valid(rng: random.Random, s: dict):
    """A value our validator accepts for `s` (asserted by the caller)."""
    names = [s["type"]] if isinstance(s["type"], str) else s["type"]
    if "enum" in s:
        return rng.choice(s["enum"])
    if "null" in names and (len(names) == 1 or rng.random() < 0.3):
        return None
    t = [n for n in names if n != "null"][0]
    if t == "string":
        lo, hi = s.get("minLength", 0), s.get("maxLength", 6)
        return "z" * rng.randint(lo, hi)
    if t == "integer":
        v = rng.randint(int(s.get("minimum", -9)), int(s.get("maximum", 9)))
        return float(v) if rng.random() < 0.2 else v
    if t == "number":
        return rng.uniform(s.get("minimum", -9), s.get("maximum", 9))
    if t == "boolean":
        return rng.random() < 0.5
    if t == "array":
        lo, hi = s.get("minItems", 0), s.get("maxItems", 3)
        return [random_valid(rng, s["items"]) for _ in range(rng.randint(lo, hi))]
    req = set(s.get("required", []))
    return {k: random_valid(rng, sub) for k, sub in s["properties"].items()
            if k in req or rng.random() < 0.5}


# ---------------------------------------------------------------- schemas

class SchemaConversionTests(unittest.TestCase):
    def test_each_type(self):
        for ours, theirs in (("object", "OBJECT"), ("array", "ARRAY"),
                             ("string", "STRING"), ("integer", "INTEGER"),
                             ("number", "NUMBER"), ("boolean", "BOOLEAN")):
            s = {"type": ours}
            if ours == "object":
                s["properties"] = {"a": {"type": "string"}}
            if ours == "array":
                s["items"] = {"type": "string"}
            with self.subTest(ours):
                self.assertEqual(conv(s)["type"], theirs)
                self.assertNotIn("nullable", conv(s))

    def test_single_item_type_list(self):
        self.assertEqual(conv({"type": ["integer"]}), {"type": "INTEGER"})

    def test_nullable_type_list_either_order(self):
        for t in (["integer", "null"], ["null", "integer"]):
            with self.subTest(t):
                self.assertEqual(conv({"type": t}), {"type": "INTEGER", "nullable": True})
        self.assertEqual(
            conv({"type": ["array", "null"], "items": {"type": ["string", "null"]}}),
            {"type": "ARRAY", "nullable": True,
             "items": {"type": "STRING", "nullable": True}},
        )
        self.assertEqual(
            conv({"type": ["object", "null"], "properties": {"a": {"type": "boolean"}}}),
            {"type": "OBJECT", "nullable": True, "properties": {"a": {"type": "BOOLEAN"}},
             "propertyOrdering": ["a"]},
        )

    def test_string_enum(self):
        self.assertEqual(
            conv({"type": "string", "enum": ["a", "b"]}),
            {"type": "STRING", "format": "enum", "enum": ["a", "b"]},
        )

    def test_nullable_enum_with_null_member(self):
        # recipe_generate.meal_slot: null leaves the enum, nullable stays
        self.assertEqual(
            conv({"type": ["string", "null"], "enum": ["a", None, "b"]}),
            {"type": "STRING", "nullable": True, "format": "enum", "enum": ["a", "b"]},
        )

    def test_enum_of_only_null_is_dropped(self):
        self.assertEqual(conv({"type": ["string", "null"], "enum": [None]}),
                         {"type": "STRING", "nullable": True})

    def test_enum_with_empty_string_is_dropped(self):
        # Google answers 400 to an empty enum string
        self.assertEqual(conv({"type": "string", "enum": ["a", ""]}), {"type": "STRING"})

    def test_non_string_enums_are_dropped(self):
        for s, t in (({"type": "integer", "enum": [1, 2]}, "INTEGER"),
                     ({"type": "number", "enum": [1.5]}, "NUMBER"),
                     ({"type": "boolean", "enum": [True]}, "BOOLEAN"),
                     ({"type": ["integer", "null"], "enum": [1, None]}, "INTEGER")):
            with self.subTest(s):
                out = conv(s)
                self.assertEqual(out["type"], t)
                self.assertNotIn("enum", out)
                self.assertNotIn("format", out)

    def test_integer_and_boolean_enums_are_dropped_whole(self):
        # Gemini enums are strings only: never stringified, never kept
        for s in ({"type": "integer", "enum": [0, 1, 7]},
                  {"type": "boolean", "enum": [True, False]},
                  {"type": ["boolean", "null"], "enum": [False, None]}):
            with self.subTest(s):
                out = conv(s)
                self.assertEqual(set(out) - {"nullable"}, {"type"})

    def test_description_is_kept(self):
        self.assertEqual(
            conv({"type": "object", "description": "a recipe",
                  "properties": {"a": {"type": "string", "description": "title"}}}),
            {"type": "OBJECT", "description": "a recipe",
             "properties": {"a": {"type": "STRING", "description": "title"}},
             "propertyOrdering": ["a"]},
        )

    def test_bounds_are_dropped(self):
        self.assertEqual(conv({"type": "string", "minLength": 1, "maxLength": 9}),
                         {"type": "STRING"})
        self.assertEqual(conv({"type": "integer", "minimum": 0, "maximum": 9}),
                         {"type": "INTEGER"})
        self.assertEqual(conv({"type": "number", "minimum": 0.5, "maximum": 9}),
                         {"type": "NUMBER"})
        self.assertEqual(
            conv({"type": "array", "items": {"type": "string"},
                  "minItems": 2, "maxItems": 2}),
            {"type": "ARRAY", "items": {"type": "STRING"}},
        )

    def test_object_properties_order_and_required(self):
        s = {"type": "object",
             "properties": {"z": {"type": "string"}, "a": {"type": "integer"},
                            "m": {"type": "boolean"}},
             "required": ["m", "z"]}
        out = conv(s)
        self.assertEqual(list(out["properties"]), ["z", "a", "m"])
        self.assertEqual(out["propertyOrdering"], ["z", "a", "m"])
        self.assertEqual(out["required"], ["m", "z"])
        self.assertNotIn("required", conv({"type": "object", "required": [],
                                           "properties": {"a": {"type": "string"}}}))

    def test_nested_arrays_and_objects(self):
        s = {"type": "array", "items": {
            "type": "object",
            "properties": {"tags": {"type": "array", "items": {"type": "string"}}},
            "required": ["tags"]}}
        self.assertEqual(conv(s), {"type": "ARRAY", "items": {
            "type": "OBJECT",
            "properties": {"tags": {"type": "ARRAY", "items": {"type": "STRING"}}},
            "propertyOrdering": ["tags"], "required": ["tags"]}})

    def test_inexpressible_schemas_give_none(self):
        for s in ({"type": "object", "properties": {}},
                  {"type": ["object", "null"], "properties": {}},
                  {"type": "null"},
                  {"type": ["null"]},
                  {"type": "null", "enum": [None]},
                  {"type": "array", "items": {"type": "object", "properties": {}}},
                  {"type": "object", "properties": {"a": {"type": "null"}}}):
            with self.subTest(s):
                self.assertIsNone(conv(s))

    def test_outside_the_subset_raises(self):
        for s in ({"type": "string", "pattern": "x"},
                  {"type": ["string", "integer"]},
                  {"oneOf": []},
                  {"type": "object"}):
            with self.subTest(s), self.assertRaises(SchemaError):
                conv(s)

    def test_input_is_not_mutated(self):
        s = copy.deepcopy(GEN.OUTPUT_SCHEMA)
        conv(s)
        self.assertEqual(s, GEN.OUTPUT_SCHEMA)

    def test_random_schemas_convert_to_gemini_form_never_stricter(self):
        rng = random.Random(20261209)
        converted = none = 0
        for i in range(600):
            s = random_schema(rng)
            g = conv(s)
            if g is None:
                none += 1
                continue
            converted += 1
            assert_gemini_form(self, g, f"schema {i}")
            for _ in range(8):
                v = random_valid(rng, s)
                validate(v, s)  # the generator is right
                self.assertTrue(gemini_accepts(v, g), f"schema {i}: {s!r} value {v!r}")
        self.assertGreater(converted, 300)
        self.assertGreater(none, 10)

    def test_real_task_schemas(self):
        for task, inputs, expected in TASK_CASES:
            with self.subTest(task.name):
                g = conv(task.schema_for(inputs))
                self.assertEqual(g, expected)
                assert_gemini_form(self, g)


# ---------------------------------------------------------------- request

class BuildRequestTests(unittest.TestCase):
    def build(self, **kw):
        args = dict(model=MODEL, key=KEY, system="SYS", user="USER",
                    schema={"type": "string"}, max_output_tokens=2048)
        args.update(kw)
        return G.build_request(**args)

    def test_url_and_headers(self):
        r = self.build()
        self.assertIsInstance(r, HTTPRequest)
        self.assertEqual(r.method, "POST")
        self.assertEqual(
            r.url,
            "https://generativelanguage.googleapis.com/v1beta/models/"
            "gemini-2.5-flash:generateContent",
        )
        self.assertEqual(r.headers["x-goog-api-key"], KEY)
        self.assertEqual(r.headers["Content-Type"], "application/json")

    def test_key_only_in_the_header(self):
        r = self.build()
        self.assertNotIn("?", r.url)
        self.assertNotIn(KEY, r.url)
        self.assertNotIn(KEY.encode(), r.body)
        others = {k: v for k, v in r.headers.items() if k != "x-goog-api-key"}
        self.assertNotIn(KEY, json.dumps(others))
        self.assertNotIn(KEY, repr(r))
        self.assertNotIn("USER", repr(r))

    def test_headers_are_read_only(self):
        r = self.build()
        with self.assertRaises(TypeError):
            r.headers["x-goog-api-key"] = "other"

    def test_body_fields(self):
        body = json.loads(self.build(max_output_tokens=777).body)
        self.assertEqual(set(body), {"contents", "systemInstruction", "generationConfig"})
        self.assertEqual(body["contents"], [{"role": "user", "parts": [{"text": "USER"}]}])
        self.assertEqual(body["systemInstruction"], {"parts": [{"text": "SYS"}]})
        self.assertEqual(body["generationConfig"], {
            "temperature": 0.4,
            "maxOutputTokens": 777,
            "responseMimeType": "application/json",
            "responseSchema": {"type": "STRING"},
        })

    def test_no_system_text_no_system_instruction(self):
        body = json.loads(self.build(system="").body)
        self.assertNotIn("systemInstruction", body)

    def test_inexpressible_schema_asks_for_json_without_schema(self):
        cfg = json.loads(self.build(schema={"type": "object", "properties": {}}).body)[
            "generationConfig"]
        self.assertEqual(cfg["responseMimeType"], "application/json")
        self.assertNotIn("responseSchema", cfg)

    def test_unicode_prompt_round_trips(self):
        body = json.loads(self.build(user="porro è già 🍝").body)
        self.assertEqual(body["contents"][0]["parts"][0]["text"], "porro è già 🍝")

    def test_bad_model_ids_are_misconfigured(self):
        for model in ("", "../models/x", "a/b", "m?key=1", "m#f", "m:generate",
                      " gemini", "gemini\n", None, 7, "x" * 200):
            with self.subTest(model=model), self.assertRaises(ProviderError) as cm:
                self.build(model=model)
            self.assertEqual(cm.exception.code, "misconfigured")

    def test_bad_keys_are_misconfigured(self):
        for key in ("", "a b", "k\r\nX-Evil: 1", "kè", None, b"bytes"):
            with self.subTest(key=key), self.assertRaises(ProviderError) as cm:
                self.build(key=key)
            self.assertEqual(cm.exception.code, "misconfigured")
            self.assertNotIn("X-Evil", str(cm.exception))

    def test_task_requests(self):
        for task, inputs, expected in TASK_CASES:
            with self.subTest(task.name):
                r = G.build_task_request(task, inputs, model=MODEL, key=KEY)
                body = json.loads(r.body)
                prompt = task.prompt(inputs)
                self.assertEqual(body["systemInstruction"]["parts"][0]["text"], prompt.system)
                self.assertEqual(body["contents"][0]["parts"][0]["text"], prompt.user)
                cfg = body["generationConfig"]
                self.assertEqual(cfg["maxOutputTokens"], task.max_output_tokens)
                self.assertEqual(cfg["responseMimeType"], "application/json")
                self.assertEqual(cfg["responseSchema"], expected)
                self.assertNotIn(KEY.encode(), r.body)

    def test_translate_schema_follows_inputs_not_output_schema(self):
        # schema_for narrows the array to len(terms); bounds stay local, so
        # the native schema is the same, but it is built from schema_for
        seen = []
        real = TR.TASK.schema_for

        class Spy:
            def __getattr__(self, name):
                return getattr(TR.TASK, name)

            def schema_for(self, inputs):
                s = real(inputs)
                seen.append(s)
                return s
        G.build_task_request(Spy(), {"terms": ["a", "b", "c"]}, model=MODEL, key=KEY)
        self.assertEqual(seen[0]["minItems"], 3)
        self.assertEqual(seen[0]["maxItems"], 3)

    def test_task_inputs_are_checked(self):
        with self.assertRaises(InputError):
            G.build_task_request(GEN.TASK, {"request": "x", "extra": "y"},
                                 model=MODEL, key=KEY)


# ------------------------------------------------------------------ reply

UPSTREAM = "UPSTREAM-SENTINEL-c0de"


def reply(text="{}", finish="STOP", **extra):
    data = {
        "candidates": [{"content": {"role": "model", "parts": [{"text": text}]},
                        "finishReason": finish}],
        "usageMetadata": {"promptTokenCount": 11, "candidatesTokenCount": 7,
                          "totalTokenCount": 30, "thoughtsTokenCount": 12},
    }
    data.update(extra)
    return data


class ParseResponseTests(unittest.TestCase):
    def code(self, data):
        with self.assertRaises(ProviderError) as cm:
            G.parse_response(data)
        e = cm.exception
        for s in (str(e), repr(e), repr(e.args)):
            self.assertNotIn(UPSTREAM, s)
        return e.code

    def test_ok(self):
        r = G.parse_response(reply('{"a": 1}'))
        self.assertIsInstance(r, Reply)
        self.assertEqual(r.text, '{"a": 1}')
        self.assertEqual((r.input_tokens, r.output_tokens), (11, 7))
        self.assertEqual(r.finish_reason, "STOP")
        self.assertNotIn('"a"', repr(r))

    def test_parts_are_joined_and_thoughts_skipped(self):
        data = reply()
        data["candidates"][0]["content"]["parts"] = [
            {"text": "thinking " + UPSTREAM, "thought": True},
            {"text": '{"a":'}, {"inlineData": {}}, {"text": " 1}"}]
        self.assertEqual(G.parse_response(data).text, '{"a": 1}')

    def test_missing_finish_and_usage(self):
        data = reply()
        del data["candidates"][0]["finishReason"]
        del data["usageMetadata"]
        r = G.parse_response(data)
        self.assertEqual((r.input_tokens, r.output_tokens, r.finish_reason),
                         (None, None, None))

    def test_bad_token_counts_are_dropped(self):
        data = reply()
        data["usageMetadata"] = {"promptTokenCount": True, "candidatesTokenCount": -1}
        r = G.parse_response(data)
        self.assertEqual((r.input_tokens, r.output_tokens), (None, None))
        data["usageMetadata"] = UPSTREAM
        self.assertIsNone(G.parse_response(data).input_tokens)

    def test_prompt_blocked(self):
        self.assertEqual(self.code({"promptFeedback": {"blockReason": "SAFETY"}}), "blocked")
        self.assertEqual(self.code({"promptFeedback": {"blockReason": UPSTREAM},
                                    "candidates": []}), "blocked")

    def test_blocked_finish_reasons(self):
        for f in ("SAFETY", "RECITATION", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII",
                  "LANGUAGE", "IMAGE_SAFETY"):
            with self.subTest(f):
                self.assertEqual(self.code(reply(UPSTREAM, f)), "blocked")

    def test_max_tokens(self):
        self.assertEqual(self.code(reply('{"name": "' + UPSTREAM, "MAX_TOKENS")), "max_tokens")
        self.assertEqual(self.code(reply("{", "CONTINUATION")), "max_tokens")

    def test_other_finish_reasons(self):
        for f in ("OTHER", "MALFORMED_RESPONSE", "UNEXPECTED_TOOL_CALL", UPSTREAM):
            with self.subTest(f):
                self.assertEqual(self.code(reply("{}", f)), "unexpected_finish")

    def test_empty(self):
        self.assertEqual(self.code({}), "empty_reply")
        self.assertEqual(self.code({"candidates": []}), "empty_reply")
        self.assertEqual(self.code(reply("   \n")), "empty_reply")
        self.assertEqual(self.code({"candidates": [{"finishReason": "STOP"}]}), "empty_reply")
        self.assertEqual(self.code({"candidates": [{"content": {}}]}), "empty_reply")
        data = reply()
        data["candidates"][0]["content"]["parts"] = [{"text": UPSTREAM, "thought": True}]
        self.assertEqual(self.code(data), "empty_reply")

    def test_malformed(self):
        for data in (None, [], UPSTREAM, 3,
                     {"candidates": UPSTREAM},
                     {"candidates": [UPSTREAM]},
                     {"candidates": [{"content": UPSTREAM}]},
                     {"candidates": [{"content": {"parts": UPSTREAM}}]},
                     {"candidates": [{"content": {"parts": [UPSTREAM]}}]},
                     {"candidates": [{"content": {"parts": [{"text": 5}]}}]},
                     {"candidates": [{"finishReason": 3, "content": {"parts": []}}]},
                     {"promptFeedback": UPSTREAM, "candidates": []}):
            with self.subTest(data=data):
                self.assertEqual(self.code(data), "malformed_response")

    def test_every_code_used_is_in_the_table(self):
        for code in ("blocked", "max_tokens", "unexpected_finish", "empty_reply",
                     "malformed_response", "misconfigured"):
            self.assertIn(code, CODES)


class ErrorCodeTests(unittest.TestCase):
    def test_bad_key_reply(self):
        body = {"error": {"code": 400, "message": UPSTREAM, "status": "INVALID_ARGUMENT",
                          "details": [{"@type": "type.googleapis.com/google.rpc.ErrorInfo",
                                       "reason": "API_KEY_INVALID"}]}}
        self.assertEqual(G.error_code(400, body), "misconfigured")

    def test_unauthenticated_status(self):
        self.assertEqual(G.error_code(400, {"error": {"status": "UNAUTHENTICATED"}}),
                         "misconfigured")

    def test_permission_denied_status(self):
        self.assertEqual(G.error_code(400, {"error": {"status": "PERMISSION_DENIED"}}),
                         "misconfigured")

    def test_other_bodies_keep_the_mapping(self):
        for body in (None, UPSTREAM, [], {"error": UPSTREAM},
                     {"error": {"status": "INVALID_ARGUMENT", "message": UPSTREAM}},
                     {"error": {"details": UPSTREAM}},
                     {"error": {"details": [{"reason": UPSTREAM}]}}):
            with self.subTest(body=body):
                self.assertIsNone(G.error_code(400, body))


class AdapterPurityTests(unittest.TestCase):
    """Adapters are pure: no network or file modules (§3.1); within ai/ only
    ai/transport.py imports httpx or a socket module, except that
    ai/boundary.py (§3.3, R2.1) resolves names and parses URLs: it may
    import `socket` and `urllib.parse`, and uses only the name-resolution
    part of `socket` (it never opens a connection)."""

    NET = {"httpx", "socket", "ssl", "urllib", "http", "requests", "httpcore",
           "aiohttp", "asyncio", "subprocess"}
    NET_ALLOWED = {"ai/boundary.py": {"socket", "urllib"}}
    BOUNDARY_SOCKET = {"getaddrinfo", "gaierror", "AF_INET", "AF_INET6", "AF_UNSPEC",
                       "SOCK_STREAM", "IPPROTO_TCP", "EAI_NONAME", "EAI_NODATA"}
    # Every module ai/boundary.py may import (full dotted names; no
    # relative imports). Anything else (smtplib, ftplib, xmlrpc, os,
    # importlib, ...) fails, as do the builtins that import or run code.
    BOUNDARY_IMPORTS = {"__future__", "ipaddress", "re", "socket", "threading",
                        "dataclasses", "typing", "urllib.parse"}
    BOUNDARY_BANNED_NAMES = {"__import__", "eval", "exec", "compile"}

    def imports(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    yield a.name.split(".")[0]
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                yield node.module.split(".")[0]

    def test_only_transport_imports_network_modules(self):
        files = sorted((ROOT / "ai").rglob("*.py"))
        self.assertIn(ROOT / "ai" / "adapters" / "gemini.py", files)
        for path in files:
            if path == ROOT / "ai" / "transport.py":
                continue
            rel = path.relative_to(ROOT).as_posix()
            with self.subTest(rel):
                net = self.NET - self.NET_ALLOWED.get(rel, set())
                self.assertFalse(set(self.imports(path)) & net)

    def test_boundary_only_resolves_names(self):
        tree = ast.parse((ROOT / "ai" / "boundary.py").read_text(encoding="utf-8"))
        used = set()  # the `socket` names that are the base of an allowed attribute
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.assertIn(a.name, self.BOUNDARY_IMPORTS, f"line {node.lineno}")
                    if a.name == "socket":
                        self.assertIsNone(a.asname, f"line {node.lineno}")
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, f"line {node.lineno}")
                self.assertIn(node.module, self.BOUNDARY_IMPORTS, f"line {node.lineno}")
                if node.module == "socket":  # names only through `socket.`
                    self.fail(f"line {node.lineno}: from socket import ...")
            elif isinstance(node, ast.Name) and node.id in self.BOUNDARY_BANNED_NAMES:
                self.fail(f"line {node.lineno}: {node.id}")
            elif (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                  and node.value.id == "socket"):
                self.assertIn(node.attr, self.BOUNDARY_SOCKET)
                used.add(id(node.value))
        bare = [n.lineno for n in ast.walk(tree)
                if isinstance(n, ast.Name) and n.id == "socket" and id(n) not in used]
        self.assertEqual(bare, [])  # no getattr(socket, ...), no aliasing

    def test_no_household_imports(self):
        household = {"db", "app", "settings", "config", "recipes", "pantry",
                     "planner", "i18n", "llm", "errors"}
        for name in ("ai/adapters/__init__.py", "ai/adapters/gemini.py", "ai/transport.py"):
            with self.subTest(name):
                self.assertFalse(set(self.imports(ROOT / name)) & household)


if __name__ == "__main__":
    unittest.main()
