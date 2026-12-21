"""recipe_generate and recipe_generate_local: a recipe from a typed request
(final plan §3.5; Release 3 step 6).

Called by the route `app.py:recipe_generate`, whose 5-per-day check is now
this task's `daily_cap`. The prompt is the route's pre-3.2.0
`schema_prompt`, moved verbatim: the instructions are the system text, the
"User request: ..." line is the user text, so `Prompt.text()` equals the
old prompt byte for byte (checked in R1.3 against the old call site).

The request is typed by the user into the AI request field: generic data
(Decision 1). `recipe_generate_local` (R3.6, owner H3) is the same task
registered as personal: the route runs it instead when the owner's switch
`ai_generate_local_only` is on, so the request goes only to a local AI the
owner confirmed. It is LOCAL_TASK below, made from TASK with only its
name, its privacy class and its shared count changed: the same prompt
builder, schema, inputs, check and limits (the same objects), no `needs`.
Two registered tasks keep the class fixed at registration (§3.5); both
count against one 5-per-day total (cap_shared_with).

Output, after schema validation: the old route returned the reply wholesale
(`"proposal": d`); now only the declared keys are returned, every one of
them present:
- name, ingredients and steps are required; ingredient and step lines are
  stripped and blank ones dropped; a blank name is `blank`, no ingredients
  or no steps is `incomplete` (invalid output: the user asked for a recipe);
- servings: null, absent or 0 -> 2 (the prompt's default);
- times null or ints; meal_slot one of the four slots or None; cuisine and
  notes stripped, blank -> None.
"""
from __future__ import annotations

import dataclasses
from typing import Any, Mapping

from ai.registry import (GENERIC, PERSONAL, TYPED, CheckFailed, Prompt, Spec, Task,
                         register)

NAME = "recipe_generate"
LOCAL_NAME = "recipe_generate_local"

# app.py recipe_generate: text(body["prompt"], max_length=2000)
REQUEST_MAX = 2000

SYSTEM = (
    "Generate a single recipe matching this user request. Return ONLY valid "
    "JSON, no prose, no markdown fences. Schema:\n"
    "{\n"
    '  "name": "string",\n'
    '  "servings": <integer, default 2>,\n'
    '  "total_time_min": <integer>,\n'
    '  "active_time_min": <integer>,\n'
    '  "cuisine": "<string>",\n'
    '  "meal_slot": "breakfast|lunch|dinner|snack",\n'
    '  "ingredients": ["<qty unit name>", ...],\n'
    '  "steps": ["<step text>", ...],\n'
    '  "notes": "<short string or null>"\n'
    "}\n"
    "Rules: ingredients in 'qty unit name' format (e.g. '400 g chicken thigh'); "
    "no nutrition data; cooking-realistic times; concise steps."
)


def build(inputs: Mapping[str, Any]) -> Prompt:
    return Prompt(system=SYSTEM, user=f"User request: {inputs['request']}")


SLOTS = ["breakfast", "lunch", "dinner", "snack"]  # meal_service.SLOTS

# Bounds as in recipe_import_page (recipe save limits, app.py _LIMITS).
OUTPUT_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "minLength": 1, "maxLength": 200},
        "servings": {"type": ["integer", "null"], "minimum": 0, "maximum": 1000},
        "total_time_min": {"type": ["integer", "null"], "minimum": 0, "maximum": 10000},
        "active_time_min": {"type": ["integer", "null"], "minimum": 0, "maximum": 10000},
        "cuisine": {"type": ["string", "null"], "maxLength": 60},
        "meal_slot": {"type": ["string", "null"], "enum": SLOTS + [None]},
        "ingredients": {
            "type": "array",
            "items": {"type": "string", "maxLength": 500},
            "maxItems": 200,
        },
        "steps": {
            "type": "array",
            "items": {"type": "string", "maxLength": 2000},
            "maxItems": 100,
        },
        "notes": {"type": ["string", "null"], "maxLength": 5000},
    },
    "required": ["name", "ingredients", "steps"],
}


def _lines(values: Any) -> list[str]:
    return [s.strip() for s in values or [] if s.strip()]


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    return value.strip() or None


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(value)


def check(data: Mapping[str, Any], inputs: Mapping[str, Any]) -> dict[str, Any]:
    name = data["name"].strip()
    if not name:
        raise CheckFailed("blank", "$.name")
    ingredients = _lines(data["ingredients"])
    if not ingredients:
        raise CheckFailed("incomplete", "$.ingredients")
    steps = _lines(data["steps"])
    if not steps:
        raise CheckFailed("incomplete", "$.steps")
    return {
        "name": name,
        "servings": int(data.get("servings") or 2),
        "total_time_min": _optional_int(data.get("total_time_min")),
        "active_time_min": _optional_int(data.get("active_time_min")),
        "cuisine": _optional_text(data.get("cuisine")),
        "meal_slot": data.get("meal_slot"),
        "ingredients": ingredients,
        "steps": steps,
        "notes": _optional_text(data.get("notes")),
    }


TASK = register(Task(
    name=NAME,
    privacy=GENERIC,
    role="quality",
    inputs={"request": Spec("text", max=REQUEST_MAX, origin=TYPED)},
    output_schema=OUTPUT_SCHEMA,
    build=build,
    check=check,
    max_output_tokens=2048,  # the 3.1 Gemini client's generationConfig
    # R2.5 ("Riduci la riserva"): a generated recipe is all written prose
    # (Step 0: 11 ingredients, 8 steps); 1,024 holds a full one. Never
    # binding at a 4,096 window (the longest request leaves ~2,900 room);
    # it matters only for a smaller context figure.
    min_output_tokens=1024,
    attempt_timeout_s=30,    # the 3.1 Gemini client's timeout
    total_timeout_s=90,
    daily_cap=5,             # today's limit (app.py recipe_generate)
    cap_shared_with=(LOCAL_NAME,),  # one 5-per-day total with the local task
    interactive=True,
))

# R3.6 [owner H3]: the same task, personal. Only the name, the class and
# the shared count differ; everything else is TASK's own (registered) value.
LOCAL_TASK = register(dataclasses.replace(
    TASK,
    name=LOCAL_NAME,
    privacy=PERSONAL,
    cap_shared_with=(NAME,),
))
