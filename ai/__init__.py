"""Pluggable AI layer (final plan §3).

Public surface (§3.1), for feature code:

    ai.run(task, **inputs) -> AIResult       blocking, deadline-bound
    ai.run(task, allow_hosted=False, **inputs)  the same, private providers
                                             only (no hosted provider is
                                             sent to or reserved)
    ai.available(task) -> Availability       no network I/O
    ai.available(task, allow_hosted=False)   the same, private providers only
    ai.registered_tasks() -> tuple[Task, ...]  the registered tasks
    ai.configure(key_source=fn)              where provider keys come from
                                             (fn: Provider -> key or None)
    AIResult      data, task, privacy, provider_label, provider_kind,
                  locality, model, run_id, duration_ms
    AIUnavailable(UserMessage, RuntimeError) with `reason` (one of
                  ai.router.REASONS) and a fixed sentence as `message`

`ai.run` raises RuntimeError inside a db transaction (§3.4) and InputError
(ai.registry) for undeclared or oversized inputs. The rules are in
`ai/router.py`.

The router (and with it `ai.store`, hence `db`) is imported on first use,
not when the package is imported: `ai.schema`, `ai.registry` and the task
modules stay free of household imports. Nothing in `ai/` imports household
modules (`db`, `app`, `settings`) except `ai.store` and `ai.personal`
(the household blocks, imported only by the router), which import `db` as
the import fence of §3.3 allows (only `ai/store.py` and `ai/personal.py`
may).
"""
from __future__ import annotations

from typing import Any

__all__ = ["AIResult", "AIUnavailable", "Availability", "available",
           "configure", "registered_tasks", "run"]

_LAZY = frozenset({"AIResult", "AIUnavailable", "Availability"})


def run(task: str, /, *, allow_hosted: bool = True, **inputs: Any):
    """Run registered task `task` with its declared inputs (§3.1).
    `allow_hosted=False` drops every hosted provider from the candidates
    (ai/router.py, step 3); no task input may be called `allow_hosted`
    (ai.registry.RESERVED_INPUTS)."""
    from ai import router
    return router.run(task, allow_hosted=allow_hosted, **inputs)


def available(task: str, *, allow_hosted: bool = True):
    """Whether `task` can be tried now (§3.4): `ready`, `offline` or `off`.
    `allow_hosted=False`: whether it can be tried on a private provider,
    the candidates `run(..., allow_hosted=False)` would have."""
    from ai import router
    return router.available(task, allow_hosted=allow_hosted)


def registered_tasks():
    """The registered tasks (ai.registry.Task), in registration order: for
    the status and activity routes, which list every task."""
    from ai import registry
    return registry.tasks()


def configure(*, key_source) -> None:
    """Set where the default router gets provider keys (ai.router.configure);
    until called, no provider has a key and AI is `not_configured`."""
    from ai import router
    router.configure(key_source=key_source)


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        from ai import router
        return getattr(router, name)
    raise AttributeError(f"module 'ai' has no attribute {name!r}")
