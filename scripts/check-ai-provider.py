#!/usr/bin/env python3
"""Run the golden samples in tests/fixtures/ai/ through the configured AI.

MANUAL ONLY: never run it in CI.

    python scripts/check-ai-provider.py [--task NAME ...] [--sample ID]

It starts King the way the server does, so it needs SECRET_KEY and app.env
(it does not change app.env). `db.init()` applies any pending schema
migrations to the database, and the AI log housekeeping runs. Every sample
writes rows to the AI activity log (ai_calls) and uses the daily caps (for
example, 2 of the 5 daily recipe generations).

Run it only with `docker exec` inside the running King container:

    docker exec -it <king container> python scripts/check-ai-provider.py

Never use `docker run` of a new image against the production volume:
migrations must go through the stopped-backup deploy procedure.

It sends the sample texts (generic, invented recipes) to the configured
providers, which may be hosted ones. The router tries providers in their
configured order: to test one provider (for example a gateway), put it first
or disable the others. The provider / model column shows which one answered.

Outcomes: PASS, FAIL (reasons given), TOO_LONG (the text does not fit the
context of the providers). A role should be assigned to a model only if all
its samples pass. Exit code 0 only if every selected sample passes; 2 if AI
is not set up, the samples cannot be read or the environment cannot start.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import ai  # noqa: E402  (the only AI import: ai.run, as the fence requires)

FIXTURES = ROOT / "tests" / "fixtures" / "ai"
NO_AI = "AI is not set up: configure a provider in Settings, then run this again."


# ------------------------------------------------------------------ checks
# Each check takes (value, data, inputs) and returns a failure reason or None.
# They are structural and lenient: models vary, so never exact text.

def _lines(data):
    return [s.lower() for s in data["ingredients"]]


def _ingredients_min(n, data, inputs):
    if len(data["ingredients"]) < n:
        return f"ingredients {len(data['ingredients'])} < {n}"


def _ingredients_max(n, data, inputs):
    if len(data["ingredients"]) > n:
        return f"ingredients {len(data['ingredients'])} > {n}"


def _steps_min(n, data, inputs):
    if len(data["steps"]) < n:
        return f"steps {len(data['steps'])} < {n}"


def _servings_min(n, data, inputs):
    if not isinstance(data.get("servings"), int) or data["servings"] < n:
        return f"servings {data.get('servings')!r} < {n}"


def _has_ingredient(names, data, inputs):
    missing = [n for n in names if not any(n.lower() in line for line in _lines(data))]
    if missing:
        return "no ingredient with " + ", ".join(missing)


def _no_nulls(_, data, inputs):
    if any(not isinstance(e, str) or not e.strip() for e in data):
        return "an entry is empty or null"


def _expect_any(expected, data, inputs):
    bad = [i for i, subs in expected.items()
           if not any(s in (data[int(i)] or "").lower() for s in subs)]
    if bad:
        return "unexpected translation at index " + ", ".join(bad)


def _food_en_any(expected, data, inputs):
    bad = [i for i, subs in expected.items()
           if not any(s in data[int(i)]["food_en"].lower() for s in subs)]
    if bad:
        return "unexpected food_en at index " + ", ".join(bad)


def _grams_range(expected, data, inputs):
    bad = [i for i, (low, high) in expected.items()
           if not low <= data[int(i)]["grams"] <= high]
    if bad:
        return "grams out of range at index " + ", ".join(bad)


def _grams_estimated(expected, data, inputs):
    bad = [i for i, flag in expected.items() if data[int(i)]["grams_estimated"] is not flag]
    if bad:
        return "unexpected grams_estimated at index " + ", ".join(bad)


def _per_100g_range(expected, data, inputs):
    bad = [f"{i}.{key}" for i, ranges in expected.items()
           for key, (low, high) in ranges.items()
           if not low <= data[int(i)][key] <= high]
    if bad:
        return "per-100 g value out of range at " + ", ".join(bad)


def _entry_any(expected, data, inputs):
    bad = [i for i, entries in expected.items() if data[int(i)] not in entries]
    if bad:
        return "unexpected entry at index " + ", ".join(bad)


CHECKS = {
    "ingredients_min": _ingredients_min,
    "ingredients_max": _ingredients_max,
    "steps_min": _steps_min,
    "servings_min": _servings_min,
    "has_ingredient": _has_ingredient,
    "no_nulls": _no_nulls,
    "expect_any": _expect_any,
    "food_en_any": _food_en_any,
    "grams_range": _grams_range,
    "grams_estimated": _grams_estimated,
    "per_100g_range": _per_100g_range,
    "entry_any": _entry_any,
}

# The list input of each task whose result is one entry per input item, in
# order: translate_terms, ingredient_normalize, nutrition_estimate and
# nutrition_pick (one entry number per food).
LIST_INPUTS = ("terms", "lines", "foods")


def check_result(data, inputs, checks) -> list[str]:
    """The reasons `data` fails the sample's checks (empty: it passes)."""
    reasons = []
    key = next((k for k in LIST_INPUTS if k in inputs), None)
    if key is not None:  # one entry per input item, in order
        if not isinstance(data, list) or len(data) != len(inputs[key]):
            return [f"result is not one entry per item of {key}"]
    elif not isinstance(data, dict):
        return ["result is not an object"]
    for name, value in checks.items():
        fn = CHECKS.get(name)
        if fn is None:
            reasons.append(f"unknown check {name}")
            continue
        try:
            reason = fn(value, data, inputs)
        except (KeyError, IndexError, TypeError, ValueError, AttributeError):
            reason = f"{name}: result has the wrong shape"
        if reason:
            reasons.append(reason)
    return reasons


# ----------------------------------------------------------------- running

def load_samples(directory: Path | None = None) -> list[dict]:
    directory = directory or FIXTURES
    samples = []
    for path in sorted(directory.glob("*.json")):
        doc = json.loads(path.read_text(encoding="utf-8"))
        samples += [{"task": doc["task"], **s} for s in doc["samples"]]
    return samples


def run_sample(sample: dict) -> dict:
    """Run one sample through ai.run; never raises."""
    row = {"task": sample["task"], "id": sample["id"], "outcome": "FAIL",
           "reasons": [], "ms": 0, "provider": "-", "model": "-"}
    started = time.monotonic()
    try:
        result = ai.run(sample["task"], **sample["inputs"])
    except ai.AIUnavailable as exc:
        row["outcome"] = "TOO_LONG" if exc.reason == "too_long" else "FAIL"
        row["reasons"] = [exc.reason]
    except Exception as exc:  # no traceback, and no text that may hold input
        row["reasons"] = [f"error {type(exc).__name__}"]
    else:
        row["provider"] = result.provider_label
        row["model"] = result.model
        row["reasons"] = check_result(result.data, sample["inputs"],
                                      sample.get("checks", {}))
        row["outcome"] = "FAIL" if row["reasons"] else "PASS"
    row["ms"] = int((time.monotonic() - started) * 1000)
    return row


def no_ai(tasks) -> bool:
    """True when none of `tasks` can run because no provider is set up."""
    states = [ai.available(t) for t in tasks]
    return all(s.state == "off" and s.reason == "not_configured" for s in states)


def print_table(rows: list[dict]) -> None:
    print(f"{'task':<20} {'sample':<18} {'outcome':<9} {'ms':>6}  provider / model")
    for r in rows:
        print(f"{r['task']:<20} {r['id']:<18} {r['outcome']:<9} {r['ms']:>6}  "
              f"{r['provider']} / {r['model']}")
        if r["reasons"]:
            print("    " + "; ".join(r["reasons"]))
    passed = sum(r["outcome"] == "PASS" for r in rows)
    print(f"{passed}/{len(rows)} samples passed")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description=(__doc__ or "").strip(),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--task", action="append", metavar="NAME",
                        help="run only this task's samples (repeatable)")
    parser.add_argument("--sample", metavar="ID", help="run only this sample")
    args = parser.parse_args(argv)

    try:
        samples = load_samples()
    except (OSError, ValueError, KeyError):
        samples = []
    if not samples:
        print(f"Cannot read the golden samples in {FIXTURES}.", file=sys.stderr)
        return 2
    if args.task:
        samples = [s for s in samples if s["task"] in args.task]
    if args.sample:
        samples = [s for s in samples if s["id"] == args.sample]
    if not samples:
        parser.error("no sample matches --task / --sample")

    try:
        import app  # noqa: F401  (as the server starts: db, key source, ai.configure)
    except Exception as exc:
        print(f"Cannot start the King environment ({type(exc).__name__}): "
              "run this inside the King container.", file=sys.stderr)
        return 2
    if no_ai({s["task"] for s in samples}):
        print(NO_AI)
        return 2

    rows = [run_sample(s) for s in samples]
    print_table(rows)
    return 0 if all(r["outcome"] == "PASS" for r in rows) else 1


if __name__ == "__main__":
    sys.exit(main())
