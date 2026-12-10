"""R1.2: ai/schema.py, the JSON extractor and the validator for the C7
JSON-schema subset (final plan §3.1, §3.2). One accept and one reject case
per keyword; fenced-JSON extraction; a list where an object is required is
rejected; reply size and nesting caps."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _db_guard import data_dir  # noqa: E402  (tests/_db_guard.py)

_DATA = data_dir()  # every test module fences the test database first

import ast
import math
import unittest
from pathlib import Path

from ai import schema as S
from ai.schema import InvalidOutput, SchemaError, extract_json, parse_reply, validate

ROOT = Path(__file__).resolve().parent.parent


def obj(properties: dict, required: list | None = None) -> dict:
    out = {"type": "object", "properties": properties}
    if required is not None:
        out["required"] = required
    return out


RECIPE = obj(
    {
        "name": {"type": ["string", "null"], "maxLength": 200},
        "servings": {"type": "integer", "minimum": 1, "maximum": 100},
        "total_time_min": {"type": ["integer", "null"], "minimum": 0},
        "meal_slot": {"type": "string",
                      "enum": ["breakfast", "lunch", "dinner", "snack"]},
        "ingredients": {"type": "array", "maxItems": 100,
                        "items": {"type": "string", "maxLength": 300}},
        "steps": {"type": "array", "items": {"type": "string"}},
        "notes": {"type": ["string", "null"]},
    },
    ["name", "ingredients", "steps"],
)


def translations(n: int) -> dict:
    return {"type": "array", "minItems": n, "maxItems": n,
            "items": {"type": "string", "minLength": 1, "maxLength": 120}}


class ValidatorCase(unittest.TestCase):
    def accepts(self, value, schema):
        validate(value, schema)  # must not raise

    def rejects(self, value, schema, reason, path="$"):
        with self.assertRaises(InvalidOutput) as cm:
            validate(value, schema)
        self.assertEqual((cm.exception.reason, cm.exception.path), (reason, path))
        return cm.exception


class TypeKeywordTests(ValidatorCase):
    def test_object(self):
        self.accepts({}, obj({}))
        self.rejects("x", obj({}), "wrong_type")

    def test_list_where_object_required_is_rejected(self):
        self.rejects([{"name": "x"}], RECIPE, "wrong_type")
        with self.assertRaises(InvalidOutput) as cm:
            parse_reply('[{"name": "x", "ingredients": [], "steps": []}]', RECIPE)
        self.assertEqual(cm.exception.reason, "wrong_type")
        nested = obj({"inner": obj({})})
        self.rejects({"inner": []}, nested, "wrong_type", "$.inner")

    def test_array(self):
        s = {"type": "array", "items": {"type": "integer"}}
        self.accepts([1, 2], s)
        self.rejects({"0": 1}, s, "wrong_type")

    def test_string(self):
        self.accepts("pasta", {"type": "string"})
        self.rejects(5, {"type": "string"}, "wrong_type")

    def test_integer(self):
        self.accepts(3, {"type": "integer"})
        self.accepts(2.0, {"type": "integer"})
        self.rejects(2.5, {"type": "integer"}, "wrong_type")
        self.rejects("3", {"type": "integer"}, "wrong_type")

    def test_bool_is_not_an_integer_or_a_number(self):
        self.rejects(True, {"type": "integer"}, "wrong_type")
        self.rejects(False, {"type": "number"}, "wrong_type")

    def test_number(self):
        self.accepts(2.5, {"type": "number"})
        self.accepts(7, {"type": "number"})
        self.rejects("2.5", {"type": "number"}, "wrong_type")
        for bad in (math.nan, math.inf, -math.inf):
            self.rejects(bad, {"type": "number"}, "wrong_type")
            self.rejects(bad, {"type": "integer"}, "wrong_type")

    def test_boolean(self):
        self.accepts(False, {"type": "boolean"})
        self.rejects(0, {"type": "boolean"}, "wrong_type")

    def test_null(self):
        self.accepts(None, {"type": "null"})
        self.rejects("", {"type": "null"}, "wrong_type")

    def test_type_list_is_how_a_field_is_nullable(self):
        s = {"type": ["integer", "null"]}
        self.accepts(None, s)
        self.accepts(30, s)
        self.rejects("30", s, "wrong_type")


class KeywordTests(ValidatorCase):
    def test_enum(self):
        s = {"type": "string", "enum": ["lunch", "dinner"]}
        self.accepts("lunch", s)
        self.rejects("brunch", s, "not_in_enum")

    def test_enum_is_type_strict(self):
        s = {"type": "integer", "enum": [1]}
        self.accepts(1, s)
        self.accepts(1.0, s)
        self.rejects(True, s, "wrong_type")
        # type lists cannot mix bool and numbers any more, so the strict
        # comparison is defence in depth; check it directly
        self.assertFalse(S._same(True, 1))
        self.assertFalse(S._same(0, False))
        self.assertTrue(S._same(1, 1.0))

    def test_enum_applies_to_null_of_a_nullable_enum(self):
        s = {"type": ["string", "null"], "enum": ["lunch", "dinner"]}
        self.accepts("lunch", s)
        self.rejects(None, s, "not_in_enum")
        with_null = {"type": ["null", "string"], "enum": ["lunch", None]}
        self.accepts(None, with_null)
        self.accepts("lunch", with_null)
        self.rejects("dinner", with_null, "not_in_enum")

    def test_properties_validates_declared_properties(self):
        s = obj({"servings": {"type": "integer"}})
        self.accepts({"servings": 2}, s)
        self.accepts({}, s)  # not required
        self.rejects({"servings": "2"}, s, "wrong_type", "$.servings")

    def test_undeclared_properties_are_accepted(self):
        # additionalProperties is not in the subset: extra keys pass and
        # are never read by callers.
        self.accepts({"servings": 2, "image": [1, {"x": None}]},
                     obj({"servings": {"type": "integer"}}))

    def test_required(self):
        s = obj({"name": {"type": "string"}}, ["name"])
        self.accepts({"name": "x"}, s)
        self.rejects({}, s, "missing_required", "$.name")
        # null is present, not missing; the type decides
        self.rejects({"name": None}, s, "wrong_type", "$.name")

    def test_items(self):
        s = {"type": "array", "items": {"type": "string"}}
        self.accepts(["a", "b"], s)
        self.accepts([], s)
        self.rejects(["a", 2], s, "wrong_type", "$[1]")

    def test_min_items(self):
        s = {"type": "array", "minItems": 2, "items": {"type": "string"}}
        self.accepts(["a", "b"], s)
        self.rejects(["a"], s, "too_few_items")

    def test_max_items(self):
        s = {"type": "array", "maxItems": 2, "items": {"type": "string"}}
        self.accepts(["a", "b"], s)
        self.rejects(["a", "b", "c"], s, "too_many_items")

    def test_min_length_counts_characters(self):
        s = {"type": "string", "minLength": 5}
        self.accepts("caffè", s)  # 5 characters, 6 bytes
        self.rejects("cafè", s, "too_short")  # 4 characters, 5 bytes

    def test_max_length_counts_characters(self):
        s = {"type": "string", "maxLength": 5}
        self.accepts("caffè", s)
        self.accepts("🍝🍝🍝🍝🍝", s)  # 5 characters, 20 bytes
        self.rejects("caffèx", s, "too_long")

    def test_minimum(self):
        s = {"type": "integer", "minimum": 1}
        self.accepts(1, s)
        self.rejects(0, s, "below_minimum")

    def test_maximum(self):
        s = {"type": "number", "maximum": 1.5}
        self.accepts(1.5, s)
        self.rejects(1.6, s, "above_maximum")

    def test_description_is_an_annotation(self):
        self.accepts("x", {"type": "string", "description": "a name"})

    def test_length_bounds_do_not_apply_to_null_of_a_nullable_string(self):
        self.accepts(None, {"type": ["string", "null"], "minLength": 1})

    def test_lone_surrogate_is_rejected(self):
        self.rejects("ab\ud800", {"type": "string"}, "invalid_string")
        self.rejects({"a": ["x", "\udc00"]},
                     obj({"a": {"type": "array", "items": {"type": "string"}}}),
                     "invalid_string", "$.a[1]")

    def test_nested_path_in_the_error(self):
        s = obj({
            "ingredients": {"type": "array", "items": obj(
                {"qty": {"type": "number", "minimum": 0}}, ["qty"])},
        })
        good = {"ingredients": [{"qty": 1}, {"qty": 2.5}, {"qty": 3}]}
        self.accepts(good, s)
        bad = {"ingredients": [{"qty": 1}, {"qty": 2.5}, {"qty": "lots"}]}
        self.rejects(bad, s, "wrong_type", "$.ingredients[2].qty")
        self.rejects({"ingredients": [{"qty": 1}, {}, {}]}, s,
                     "missing_required", "$.ingredients[1].qty")
        odd = obj({"two words": {"type": "string"}})
        self.rejects({"two words": 1}, odd, "wrong_type", '$["two words"]')


class SchemaCheckTests(unittest.TestCase):
    def bad(self, schema):
        with self.assertRaises(SchemaError):
            S.check_schema(schema)
        with self.assertRaises(SchemaError):  # validate checks it too
            validate(None, schema)

    def test_unsupported_keywords_are_programming_errors(self):
        for key, val in (
            ("$ref", "#/defs/x"),
            ("oneOf", [{"type": "string"}]),
            ("anyOf", [{"type": "string"}]),
            ("allOf", [{"type": "string"}]),
            ("not", {"type": "null"}),
            ("pattern", "^a"),
            ("format", "email"),
            ("const", "x"),
            ("minlength", 1),  # misspelled
            ("nullable", True),  # Gemini's spelling; use a type list
        ):
            with self.subTest(key=key):
                self.bad({"type": "string", key: val})
        self.bad(obj({}) | {"additionalProperties": False})
        # deep inside a schema too
        self.bad(obj({"a": {"type": "array",
                            "items": {"type": "string", "oneOf": []}}}))

    def test_type_is_required_and_must_be_known(self):
        self.bad({"enum": ["a"]})
        self.bad({"type": "float"})
        self.bad({"type": []})
        self.bad({"type": ["string", "string"]})

    def test_type_list_is_one_type_optionally_nullable(self):
        for ok in (["string"], ["null"], ["integer", "null"], ["null", "array"]):
            with self.subTest(type=ok):
                s = {"type": ok}
                if "array" in ok:
                    s["items"] = {"type": "string"}
                S.check_schema(s)
        for bad in (["string", "integer"], ["integer", "number"],
                    ["string", "integer", "null"], ["null", "null"]):
            with self.subTest(type=bad):
                self.bad({"type": bad})

    def test_description_must_be_a_string(self):
        S.check_schema({"type": "string", "description": "a name"})
        self.bad({"type": "string", "description": 5})
        self.bad({"type": "string", "description": None})

    def test_keywords_must_fit_the_type(self):
        self.bad({"type": "integer", "minLength": 1})
        self.bad({"type": "string", "minimum": 1})
        self.bad({"type": "string", "items": {"type": "string"}})
        self.bad({"type": "array", "items": {"type": "string"},
                  "required": []})

    def test_required_only_on_objects_and_only_declared_names(self):
        self.bad({"type": "string", "required": ["a"]})
        self.bad(obj({"a": {"type": "string"}}, ["b"]))
        self.bad(obj({"a": {"type": "string"}}, ["a", "a"]))
        self.bad(obj({"a": {"type": "string"}}) | {"required": "a"})

    def test_containers_declare_their_contents(self):
        self.bad({"type": "array"})
        self.bad({"type": "object"})

    def test_bounds_are_well_formed(self):
        self.bad({"type": "string", "minLength": -1})
        self.bad({"type": "string", "maxLength": True})
        self.bad({"type": "string", "maxLength": 2.0})
        self.bad({"type": "array", "items": {"type": "string"},
                  "minItems": 3, "maxItems": 2})
        self.bad({"type": "number", "minimum": math.nan})
        self.bad({"type": "number", "minimum": 2, "maximum": 1})
        self.bad({"type": "number", "maximum": False})

    def test_enum_is_well_formed(self):
        self.bad({"type": "string", "enum": []})
        self.bad({"type": "string", "enum": "abc"})
        self.bad({"type": "string", "enum": ["a", 1]})
        self.bad({"type": "string", "enum": ["a", "a"]})
        self.bad({"type": ["array"], "items": {"type": "string"},
                  "enum": [["a"]]})

    def test_schema_depth_is_capped(self):
        s: dict = {"type": "string"}
        for _ in range(S.MAX_DEPTH + 1):
            s = {"type": "array", "items": s}
        self.bad(s)

    def test_real_task_schemas_pass(self):
        S.check_schema(RECIPE)
        S.check_schema(translations(3))


class ExtractTests(unittest.TestCase):
    def test_plain_json(self):
        self.assertEqual(extract_json(' {"a": [1, 2]}\n'), {"a": [1, 2]})
        self.assertEqual(extract_json('["uno", "due"]'), ["uno", "due"])

    def test_json_fence_with_prose_around(self):
        reply = ('Sure! Here is the recipe:\n\n```json\n'
                 '{"name": "Pasta", "steps": ["boil"]}\n```\n\nEnjoy [1].')
        self.assertEqual(extract_json(reply),
                         {"name": "Pasta", "steps": ["boil"]})

    def test_plain_fence_with_prose_around(self):
        # the bracket in the prose would derail a first-bracket search
        reply = 'Translations [IT]:\n```\n["pollo", "aglio"]\n```\nDone.'
        self.assertEqual(extract_json(reply), ["pollo", "aglio"])

    def test_fence_label_is_case_insensitive_and_json_wins(self):
        reply = ('```\n{"example": true}\n```\nreal one:\n'
                 '```JSON\n{"real": true}\n```')
        self.assertEqual(extract_json(reply), {"real": True})

    def test_other_fence_labels_are_skipped(self):
        reply = '```python\nprint(1)\n```\n```\n[1]\n```'
        self.assertEqual(extract_json(reply), [1])

    def test_unfenced_json_with_prose_around(self):
        reply = 'Here it is: {"name": "Soup"} hope this {helps}.'
        self.assertEqual(extract_json(reply), {"name": "Soup"})

    def test_first_fence_of_a_kind_wins(self):
        two_json = '```json\n{"n": 1}\n```\nor\n```json\n{"n": 2}\n```'
        self.assertEqual(extract_json(two_json), {"n": 1})
        two_plain = 'A [x]:\n```\n[1]\n```\nB:\n```\n[2]\n```'
        self.assertEqual(extract_json(two_plain), [1])

    def test_unfenced_array_with_prose_around(self):
        self.assertEqual(extract_json('Translations: ["a","b"] done.'),
                         ["a", "b"])

    def test_empty_fence(self):
        for reply in ("```json\n\n```", "Here:\n```\n   \n```"):
            with self.subTest(reply=reply), self.assertRaises(InvalidOutput) as cm:
                extract_json(reply)
            self.assertEqual(cm.exception.reason, "no_json")

    def test_lone_surrogates_rejected_anywhere_in_the_reply(self):
        for reply in ('["ok", "\\ud800"]',
                      '{"undeclared": {"deep": ["\\udfff"]}}',
                      '{"\\ud800": 1}',
                      '```json\n{"k\\udc00": "v"}\n```'):
            with self.subTest(reply=reply), self.assertRaises(InvalidOutput) as cm:
                extract_json(reply)
            self.assertEqual((cm.exception.reason, cm.exception.path),
                             ("invalid_string", "$"))
        # a valid surrogate pair is one character, not an error
        self.assertEqual(extract_json('["\\ud83c\\udf5d"]'), ["\U0001F35D"])

    def test_unclosed_fence_falls_back_to_the_json_inside(self):
        self.assertEqual(extract_json('```json\n{"a": 1}\n'), {"a": 1})

    def test_no_json(self):
        for reply in ("", "   ", "I cannot help with that."):
            with self.subTest(reply=reply), self.assertRaises(InvalidOutput) as cm:
                extract_json(reply)
            self.assertEqual(cm.exception.reason, "no_json")

    def test_invalid_json(self):
        for reply in ('{"name": "Pasta", "steps": ["boil"',  # truncated
                      "```json\n{'a': 1}\n```",
                      "```json\n{\"a\": 1} trailing\n```",
                      "Result: {name: 'x'}"):
            with self.subTest(reply=reply), self.assertRaises(InvalidOutput) as cm:
                extract_json(reply)
            self.assertEqual(cm.exception.reason, "invalid_json")

    def test_not_text(self):
        for reply in (None, b'{"a": 1}', {"a": 1}):
            with self.assertRaises(InvalidOutput) as cm:
                extract_json(reply)
            self.assertEqual(cm.exception.reason, "not_text")

    def test_non_finite_numbers_are_rejected(self):
        for reply in ('{"a": NaN}', "[Infinity]", "[-Infinity]", '{"a": 1e999}'):
            with self.subTest(reply=reply), self.assertRaises(InvalidOutput) as cm:
                extract_json(reply)
            self.assertEqual(cm.exception.reason, "non_finite_number")

    def test_duplicate_keys_are_rejected(self):
        with self.assertRaises(InvalidOutput) as cm:
            extract_json('{"name": "a", "name": "b"}')
        self.assertEqual(cm.exception.reason, "duplicate_key")


class LimitTests(unittest.TestCase):
    def reason(self, reply):
        with self.assertRaises(InvalidOutput) as cm:
            extract_json(reply)
        return cm.exception.reason

    def test_reply_size_cap(self):
        at_cap = '["' + "a" * (S.MAX_REPLY_CHARS - 4) + '"]'
        self.assertEqual(len(at_cap), S.MAX_REPLY_CHARS)
        self.assertEqual(len(extract_json(at_cap)[0]), S.MAX_REPLY_CHARS - 4)
        self.assertEqual(self.reason(at_cap + " "), "too_large")

    def test_nesting_cap(self):
        ok = "[" * S.MAX_DEPTH + "]" * S.MAX_DEPTH
        self.assertIsInstance(extract_json(ok), list)
        deep = "[" * (S.MAX_DEPTH + 1) + "]" * (S.MAX_DEPTH + 1)
        self.assertEqual(self.reason(deep), "too_deep")
        self.assertEqual(self.reason("```json\n" + deep + "\n```"), "too_deep")
        self.assertEqual(self.reason("Here: " + deep), "too_deep")

    def test_brackets_in_strings_do_not_count_towards_depth(self):
        value = extract_json('["' + "[" * 100 + '"]')
        self.assertEqual(value, ["[" * 100])

    def test_escaped_quote_does_not_end_the_string_for_the_depth_scan(self):
        inner = 'say \\"' + "[" * 40 + '\\" ok'
        value = extract_json('["' + inner + '"]')
        self.assertEqual(value, ['say "' + "[" * 40 + '" ok'])
        # an escaped backslash before the closing quote does end it
        self.assertEqual(extract_json('["a\\\\", ["b"]]'), ["a\\", ["b"]])

    def test_pathological_nesting_is_rejected_not_crashed(self):
        self.assertEqual(self.reason("[" * 200_000), "too_deep")
        self.assertEqual(self.reason('{"a":' * 50_000), "too_deep")


class ParseReplyTests(unittest.TestCase):
    def test_recipe_reply_accepted(self):
        reply = ('```json\n{"name": "Risotto", "servings": 2, '
                 '"total_time_min": null, "meal_slot": "dinner", '
                 '"ingredients": ["300 g rice"], "steps": ["Stir."], '
                 '"notes": null, "cuisine": "italian"}\n```')
        data = parse_reply(reply, RECIPE)
        self.assertEqual(data["name"], "Risotto")

    def test_not_a_recipe_shape_is_accepted(self):
        # The import prompt's "not a recipe" fallback must still validate
        parse_reply('{"name": null, "ingredients": [], "steps": []}', RECIPE)

    def test_translation_length_is_fixed_by_the_schema(self):
        self.assertEqual(parse_reply('["pollo", "aglio"]', translations(2)),
                         ["pollo", "aglio"])
        for reply, reason in (('["pollo"]', "too_few_items"),
                              ('["pollo", "aglio", "x"]', "too_many_items"),
                              ('["pollo", ""]', "too_short"),
                              ('["pollo", null]', "wrong_type"),
                              ('{"chicken": "pollo"}', "wrong_type")):
            with self.subTest(reply=reply), self.assertRaises(InvalidOutput) as cm:
                parse_reply(reply, translations(2))
            self.assertEqual(cm.exception.reason, reason)

    def test_bool_servings_rejected(self):
        with self.assertRaises(InvalidOutput) as cm:
            parse_reply('{"name": "x", "servings": true, '
                        '"ingredients": [], "steps": []}', RECIPE)
        self.assertEqual((cm.exception.reason, cm.exception.path),
                         ("wrong_type", "$.servings"))

    def test_bad_schema_raises_before_the_reply_is_read(self):
        with self.assertRaises(SchemaError):
            parse_reply(None, {"type": "string", "oneOf": []})

    def test_errors_never_echo_the_reply(self):
        secret = "SENTINEL-IGNORE-PREVIOUS-INSTRUCTIONS"
        for reply in (f'{{"name": "{secret}", "ingredients": "{secret}", "steps": []}}',
                      f'{secret} {{"name": 1',
                      secret * 10_000,
                      f'["{secret}"]'):
            with self.assertRaises(InvalidOutput) as cm:
                parse_reply(reply, RECIPE)
            e = cm.exception
            self.assertNotIn("SENTINEL", str(e) + repr(e) + e.path)
            self.assertIn(e.reason, S.REASONS)
            self.assertLess(len(str(e)), 80)


class PurityTests(unittest.TestCase):
    def test_ai_schema_imports_only_the_standard_library(self):
        allowed = {"__future__", "json", "math", "re", "typing"}
        # R1.6: ai/__init__.py also imports `ai.router`, lazily (inside the
        # functions), so `import ai.schema` still loads no household module
        # (tests/test_z_ai_router.py ImportFenceTests).
        per_file = {"schema.py": allowed, "__init__.py": allowed | {"ai"}}
        for name, allowed in per_file.items():
            tree = ast.parse((ROOT / "ai" / name).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    mods = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    mods = [node.module or ""]
                else:
                    continue
                for mod in mods:
                    self.assertIn(mod.split(".")[0], allowed, f"ai/{name}")


if __name__ == "__main__":
    unittest.main()
