"""The registered tasks (final plan §3.5). Importing this package registers
each of them in `ai.registry.REGISTRY`; `ai.registry.get()` imports it on
first use.

Release 1: recipe_import_page, translate_terms, recipe_generate (all
generic). recipe_generate_local (personal) arrives in Release 3.
"""
from ai.tasks import recipe_generate, recipe_import_page, translate_terms  # noqa: F401
