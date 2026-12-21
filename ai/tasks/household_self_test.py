"""household_self_test: "Test with household data" (final plan Release 3
step 4).

A personal task: it needs the `pantry_snapshot` block, so the router reads
the pantry only after this attempt's local verification and sends it only
to a confirmed local provider's LocalEndpoint, like any personal task. The
route `app.py:ai_local_self_test` runs it through
`Router.self_test(provider_id)`, which tries that one provider and checks
the answer against the true count of the block the attempt built
(ai.personal.item_count); the count never leaves the router.

The prompt: the fixed question is the system text; the user text is the
block exactly as built, nothing added, so what is sent can be compared byte
for byte with GET /api/ai/context-preview (R3.4 Check).

Output: {"count": <whole number>}. The model's answer is checked by the
router and never shown: the route answers a fixed sentence.
"""
from __future__ import annotations

from typing import Any, Mapping

from ai.registry import PERSONAL, Prompt, Task, register

NAME = "household_self_test"
NEED = "pantry_snapshot"

SYSTEM = (
    "The user message is a pantry list in JSON Lines: each line is one item, "
    'except a line {"truncated":true}, which is not an item. An empty message '
    "is an empty list. How many items are in the list? Answer with the number "
    'only, as JSON: {"count": <number>}.'
)


def build(inputs: Mapping[str, Any], context: Mapping[str, str]) -> Prompt:
    return Prompt(system=SYSTEM, user=context[NEED])


OUTPUT_SCHEMA = {
    "type": "object",
    # ai.personal.CAPS: the block holds at most 100 rows.
    "properties": {"count": {"type": "integer", "minimum": 0, "maximum": 1000}},
    "required": ["count"],
}

register(Task(
    name=NAME,
    privacy=PERSONAL,
    role="fast",
    inputs={},
    needs=(NEED,),
    output_schema=OUTPUT_SCHEMA,
    build=build,
    max_output_tokens=128,
    attempt_timeout_s=30,
    total_timeout_s=90,
    daily_cap=20,            # a manual check: 20 runs a UTC day
    interactive=True,
))
