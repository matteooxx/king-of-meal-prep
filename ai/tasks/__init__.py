"""The registered tasks (final plan §3.5). Importing this package registers
each of them in `ai.registry.REGISTRY`; `ai.registry.get()` imports it on
first use.

Release 1: recipe_import_page, translate_terms, recipe_generate (all
generic). Release 3: household_self_test (personal, R3.4, "Test with
household data"); recipe_generate_local (personal, R3.6), registered by
the recipe_generate module next to the generic task it mirrors.
"""
from ai.tasks import (household_self_test, recipe_generate,  # noqa: F401
                      recipe_import_page, translate_terms)
