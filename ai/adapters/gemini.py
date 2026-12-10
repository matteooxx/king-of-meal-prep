"""Gemini adapter (final plan §3.1, §3.2): a pure request builder and reply
parser for `models/{model}:generateContent`. No I/O: `ai/transport.py`
sends what `build_request` returns and hands the parsed JSON body back to
`parse_response`.

Conventions kept from the 3.1 client (llm.py, gone in 3.2): base URL
`https://generativelanguage.googleapis.com/v1beta`, path
`/models/{model}:generateContent`, POST, key in the `x-goog-api-key`
header (never in the URL), `temperature` 0.4. New in 3.2: system text in
`systemInstruction`, `responseMimeType: application/json` and a native
`responseSchema` (the structured-output rung for Gemini, §3.2), and
`maxOutputTokens` from the task.

Field names checked on 2026-12-09 against Google's documentation:
- request body (`contents`, `systemInstruction` as a text-only Content,
  `generationConfig`), GenerationConfig (`responseMimeType` with
  `application/json`, `maxOutputTokens`, `temperature`), the Schema object
  (Type enum STRING/NUMBER/INTEGER/BOOLEAN/ARRAY/OBJECT/NULL, `nullable`,
  `enum` "of Type.STRING with enum format", `format`, `propertyOrdering`),
  Candidate.finishReason and promptFeedback.blockReason values:
  https://aistudio.google.com/api-reference/generate-content/generate-content
  (ai.google.dev/api/generate-content redirects there);
- which Schema fields structured output honours (anyOf, enum, format,
  items, maximum, maxItems, minimum, minItems, nullable, properties,
  description, propertyOrdering, required; unsupported ones are ignored),
  enums "only non-empty string elements", complex schemas (long array
  limits, many min/max bounds, ...) answered with 400 INVALID_ARGUMENT,
  and properties generated alphabetically unless `propertyOrdering` is set:
  https://docs.cloud.google.com/gemini/platform/models/capabilities/control-generated-output
- 401 for a missing/invalid key, 403 permission denied, 404 model not
  found, 429: https://aistudio.google.com/docs/api-errors

Schema conversion (`to_gemini_schema`), total over what
`ai.schema.check_schema` accepts. The native schema only steers the model;
`ai.schema` validates every reply locally afterwards, so the converted
schema may be looser than ours but never stricter:
- `type` T -> the upper-case Type name; [T] -> T; [T, "null"] ->
  T + `nullable: true`;
- `properties` -> converted one by one, plus `propertyOrdering` in
  declaration order (the prompts describe the fields in that order);
  `required` copied when not empty; `items` converted;
- `enum` on a string type -> `format: "enum"` and the string members; a
  null member is dropped (the type list already set `nullable`). The enum
  is dropped (not narrowed) when it would be empty or holds "" (Google
  answers 400), and on any non-string type (Gemini enums are strings only);
- `description` kept (an annotation Gemini accepts and may use);
- `minimum`, `maximum`, `minItems`, `maxItems`, `minLength`, `maxLength`
  dropped: Google lists bounds and long array limits among the causes of
  400 "schema too complex", and lengths are not honoured; ai.schema
  enforces them all;
- a schema Gemini cannot state at all — an object with no properties, or
  the bare `null` type — makes the whole conversion return None: the
  request then asks for JSON (`responseMimeType`) without a
  `responseSchema`, the next rung of the ladder, which is always valid.

The manual Test of a provider (§3.2: "Plan B's manual Test button stays";
a passing Test clears `misconfigured`) is `build_probe_request` /
`parse_probe`: a POST to `models/{model}:countTokens` with a fixed text.
It proves the key and that the model exists (401/403/404 otherwise) and
spends no generation tokens; no household or typed text is ever sent.

Standard library and ai.* only; no household imports.
"""
from __future__ import annotations

import json
import re
from typing import Any, Mapping

from ai.adapters import HTTPRequest, ProviderError, Reply
from ai.schema import check_schema

__all__ = [
    "API_BASE",
    "KEY_HEADER",
    "TEMPERATURE",
    "PROBE_TEXT",
    "build_probe_request",
    "build_request",
    "build_task_request",
    "error_code",
    "parse_probe",
    "parse_response",
    "to_gemini_schema",
    "valid_model",
]

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
KEY_HEADER = "x-goog-api-key"
TEMPERATURE = 0.4  # the 3.1 client's generationConfig

# A model id goes into the URL path: letters, digits, '.', '-', '_' only
# (gemini-2.5-flash), so it can never add a path segment, a query or a
# fragment.
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
# A key goes into a header: visible ASCII, no spaces (Google keys are
# [A-Za-z0-9_-]); anything else cannot be a valid key.
_KEY_RE = re.compile(r"[!-~]{1,512}\Z")
# The manual Test's fixed text (countTokens): never household or typed text.
PROBE_TEXT = "ping"

_TYPE = {
    "object": "OBJECT",
    "array": "ARRAY",
    "string": "STRING",
    "integer": "INTEGER",
    "number": "NUMBER",
    "boolean": "BOOLEAN",
}

# Candidate.finishReason values that mean the content was withheld.
_BLOCKED_FINISH = frozenset({
    "SAFETY", "RECITATION", "LANGUAGE", "BLOCKLIST", "PROHIBITED_CONTENT",
    "SPII", "IMAGE_SAFETY", "IMAGE_PROHIBITED_CONTENT", "IMAGE_RECITATION",
    "ESCALATION", "PUP_LIMITED_DISABLED",
})
# Cut before the end: the JSON is incomplete.
_TRUNCATED_FINISH = frozenset({"MAX_TOKENS", "CONTINUATION"})
# A normal end (absent counts too).
_OK_FINISH = frozenset({"STOP", "FINISH_REASON_UNSPECIFIED"})
_OTHER_FINISH = frozenset({
    "OTHER", "MALFORMED_FUNCTION_CALL", "IMAGE_OTHER", "NO_IMAGE",
    "UNEXPECTED_TOOL_CALL", "TOO_MANY_TOOL_CALLS", "MISSING_THOUGHT_SIGNATURE",
    "MALFORMED_RESPONSE",
})
_KNOWN_FINISH = _BLOCKED_FINISH | _TRUNCATED_FINISH | _OK_FINISH | _OTHER_FINISH


# ------------------------------------------------------------------ schema

class _Inexpressible(Exception):
    pass


def to_gemini_schema(schema: Mapping[str, Any]) -> dict[str, Any] | None:
    """Our schema subset -> Gemini's Schema object (rules in the module
    docstring), or None when Gemini cannot state it. Raises SchemaError
    for a schema outside the subset."""
    check_schema(schema)
    try:
        return _convert(schema)
    except _Inexpressible:
        return None


def _convert(schema: Mapping[str, Any]) -> dict[str, Any]:
    t = schema["type"]
    names = [t] if isinstance(t, str) else list(t)
    nullable = "null" in names
    concrete = [n for n in names if n != "null"]
    if not concrete:  # the bare null type
        raise _Inexpressible
    base = concrete[0]
    out: dict[str, Any] = {"type": _TYPE[base]}
    if nullable:
        out["nullable"] = True
    if "description" in schema:
        out["description"] = schema["description"]

    if base == "string" and "enum" in schema:
        members = [m for m in schema["enum"] if m is not None]
        if members and all(isinstance(m, str) and m for m in members):
            out["format"] = "enum"
            out["enum"] = members

    if base == "object":
        props = schema["properties"]
        if not props:
            raise _Inexpressible
        out["properties"] = {name: _convert(sub) for name, sub in props.items()}
        out["propertyOrdering"] = list(props)
        required = list(schema.get("required", []))
        if required:
            out["required"] = required
    elif base == "array":
        out["items"] = _convert(schema["items"])
    return out


# ----------------------------------------------------------------- request

def build_request(
    *,
    model: str,
    key: str,
    system: str,
    user: str,
    schema: Mapping[str, Any],
    max_output_tokens: int,
) -> HTTPRequest:
    """The generateContent request. A model id or key that cannot be valid
    raises ProviderError("misconfigured") before anything is sent."""
    if not isinstance(model, str) or not _MODEL_RE.match(model):
        raise ProviderError("misconfigured")
    if not isinstance(key, str) or not _KEY_RE.match(key):
        raise ProviderError("misconfigured")
    if not isinstance(system, str) or not isinstance(user, str):
        raise TypeError("system and user must be str")
    if type(max_output_tokens) is not int or max_output_tokens < 1:
        raise ValueError("max_output_tokens must be a positive int")

    generation_config: dict[str, Any] = {
        "temperature": TEMPERATURE,
        "maxOutputTokens": max_output_tokens,
        "responseMimeType": "application/json",
    }
    native = to_gemini_schema(schema)
    if native is not None:
        generation_config["responseSchema"] = native

    body: dict[str, Any] = {
        "contents": [{"role": "user", "parts": [{"text": user}]}],
        "generationConfig": generation_config,
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": system}]}

    return HTTPRequest(
        url=f"{API_BASE}/models/{model}:generateContent",
        headers={
            KEY_HEADER: key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        body=json.dumps(body, ensure_ascii=False, allow_nan=False,
                        separators=(",", ":")).encode("utf-8"),
    )


def build_task_request(task: Any, inputs: Mapping[str, Any], *, model: str,
                       key: str) -> HTTPRequest:
    """build_request for a registered task: its prompt for these inputs
    (inputs checked by the task), its schema for these inputs
    (`task.schema_for`, narrowed by fit_schema) and its token limit."""
    prompt = task.prompt(inputs)
    return build_request(
        model=model,
        key=key,
        system=prompt.system,
        user=prompt.user,
        schema=task.schema_for(inputs),
        max_output_tokens=task.max_output_tokens,
    )


def valid_model(model: Any) -> bool:
    """Whether `model` can be a Gemini model id in a request path."""
    return isinstance(model, str) and bool(_MODEL_RE.match(model))


def build_probe_request(*, model: str, key: str) -> HTTPRequest:
    """The manual Test: `models/{model}:countTokens` for the fixed
    PROBE_TEXT. A model id or key that cannot be valid raises
    ProviderError("misconfigured") before anything is sent."""
    if not valid_model(model):
        raise ProviderError("misconfigured")
    if not isinstance(key, str) or not _KEY_RE.match(key):
        raise ProviderError("misconfigured")
    body = {"contents": [{"role": "user", "parts": [{"text": PROBE_TEXT}]}]}
    return HTTPRequest(
        url=f"{API_BASE}/models/{model}:countTokens",
        headers={
            KEY_HEADER: key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        body=json.dumps(body, separators=(",", ":")).encode("utf-8"),
    )


def parse_probe(data: Any) -> None:
    """Accept a countTokens reply (`{"totalTokens": n}`); anything else is
    ProviderError("malformed_response"). Nothing from the body is kept."""
    if not isinstance(data, dict) or _count(data.get("totalTokens")) is None:
        raise ProviderError("malformed_response")


# ------------------------------------------------------------------- reply

def _count(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def parse_response(data: Any) -> Reply:
    """A generateContent reply body (parsed JSON) -> Reply, or
    ProviderError: blocked, max_tokens, unexpected_finish, empty_reply,
    malformed_response. Only the first candidate is read."""
    if not isinstance(data, dict):
        raise ProviderError("malformed_response")

    usage = data.get("usageMetadata")
    if not isinstance(usage, dict):
        usage = {}
    # As the 3.1 client recorded them: the prompt's and the answer's tokens
    # (thinking not included). Also carried by a refusal of a reply that
    # arrived (blocked, max_tokens, unexpected_finish, empty_reply), so the
    # attempt's row records what the provider counted.
    tokens = {"input_tokens": _count(usage.get("promptTokenCount")),
              "output_tokens": _count(usage.get("candidatesTokenCount"))}

    feedback = data.get("promptFeedback")
    if feedback is not None and not isinstance(feedback, dict):
        raise ProviderError("malformed_response")
    if feedback and feedback.get("blockReason") not in (None, "", "BLOCK_REASON_UNSPECIFIED"):
        raise ProviderError("blocked", **tokens)

    candidates = data.get("candidates")
    if candidates is None:
        raise ProviderError("empty_reply", **tokens)
    if not isinstance(candidates, list):
        raise ProviderError("malformed_response")
    if not candidates:
        raise ProviderError("empty_reply", **tokens)
    first = candidates[0]
    if not isinstance(first, dict):
        raise ProviderError("malformed_response")

    finish = first.get("finishReason")
    if finish is not None and not isinstance(finish, str):
        raise ProviderError("malformed_response")
    if finish in _BLOCKED_FINISH:
        raise ProviderError("blocked", **tokens)
    if finish in _TRUNCATED_FINISH:
        raise ProviderError("max_tokens", **tokens)
    if finish is not None and finish not in _OK_FINISH:
        raise ProviderError("unexpected_finish", **tokens)

    content = first.get("content")
    if content is None:
        raise ProviderError("empty_reply", **tokens)
    if not isinstance(content, dict):
        raise ProviderError("malformed_response")
    parts = content.get("parts")
    if parts is None:
        raise ProviderError("empty_reply", **tokens)
    if not isinstance(parts, list):
        raise ProviderError("malformed_response")
    texts: list[str] = []
    for part in parts:
        if not isinstance(part, dict):
            raise ProviderError("malformed_response")
        if part.get("thought") is True:  # a thinking summary, not the answer
            continue
        if "text" in part:
            if not isinstance(part["text"], str):
                raise ProviderError("malformed_response")
            texts.append(part["text"])
    text = "".join(texts)
    if not text.strip():
        raise ProviderError("empty_reply", **tokens)

    return Reply(
        text=text,
        input_tokens=tokens["input_tokens"],
        output_tokens=tokens["output_tokens"],
        finish_reason=finish if finish in _KNOWN_FINISH else None,
    )


def error_code(http_status: int, data: Any) -> str | None:
    """Refine the transport's mapping of a non-200 reply from its parsed
    JSON body (`{"error": {"status": ..., "details": [{"reason": ...}]}}`).
    Only fixed tokens are compared; nothing from the body is returned.
    Google has answered a bad key with 400 INVALID_ARGUMENT and reason
    API_KEY_INVALID: that is `misconfigured`, like a 401. None keeps the
    transport's mapping."""
    if not isinstance(data, dict):
        return None
    err = data.get("error")
    if not isinstance(err, dict):
        return None
    if err.get("status") in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
        return "misconfigured"
    details = err.get("details")
    if isinstance(details, list):
        for d in details:
            if isinstance(d, dict) and d.get("reason") in (
                    "API_KEY_INVALID", "API_KEY_SERVICE_BLOCKED"):
                return "misconfigured"
    return None
