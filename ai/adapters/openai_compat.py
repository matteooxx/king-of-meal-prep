"""OpenAI-compatible adapter (final plan §3.1, §3.2; Release 2 step 2): a
pure request builder and reply parser for `POST {base_url}/chat/completions`,
and a free probe, `GET {base_url}/models`. No I/O: `ai/transport.py` sends
what the builders return and hands the parsed JSON body back to the
parsers.

Decision 17 (Step 0): there is no native Ollama adapter. A local server is
reached through its OpenAI-compatible API, a base URL ending in `/v1`
(Ollama, llama.cpp's llama-server, LM Studio, vLLM, or a hosted service).
The base URL is used as stored (e.g. "http://10.0.0.1:8080/v1" or
"https://llm-gw.example/v1"); the path is joined without doubling a slash.

Field names checked on 2026-12-10 against OpenAI's API reference
(developers.openai.com/api/reference/resources/chat/subresources/completions/
methods/create.md): request `messages`, `model`, `max_tokens` (deprecated
in favour of `max_completion_tokens` and "not compatible with o-series
models"; Ollama 0.40.21 reads only `max_tokens`), `temperature`, `stream`,
`response_format` {type: json_schema, json_schema: {name (a-z, A-Z, 0-9,
_ and -, at most 64), schema, strict}} or {type: json_object}; reply
`choices[].message.content` (string or null), `choices[].message.refusal`,
`choices[].finish_reason` (stop, length, tool_calls, content_filter,
function_call), `usage.prompt_tokens` / `usage.completion_tokens`. Ollama's
side checked in its v0.40.21 source (openai/openai.go): `response_format`
json_object -> format "json", json_schema -> format = the schema (`name`
and `strict` ignored), any other type ignored; `max_tokens` ->
`num_predict`; `finish_reason` from done_reason ("stop", "length");
`usage.prompt_tokens` = the prompt tokens the runner evaluated, cached ones
included; `/v1/models` lists `{"object": "list", "data": [{"id": ...}]}`.

Request (`build_request`): a system message (the task's fixed text, plus
the rung's schema instruction) and a user message (the data); no system
message when there is no system text. `temperature` TEMPERATURE (0.4, the
same as gemini.py), `max_tokens` from the task, `stream` false. The key, when
one is set, goes in `Authorization: Bearer <key>` and nowhere else; a local
server needs none, so no key means no Authorization header.

Structured-output ladder (§3.2), one builder parameter `rung`, best first
(RUNGS). Which rung a provider supports is remembered by the router per
provider (and its settings) for the process lifetime (ai/router.py,
"Structured-output ladder"); this module only builds the rung it is given:
- "json_schema": `response_format` {type: json_schema, json_schema: {name,
  strict: true, schema: to_strict_schema(schema)}}. The fastest rung in
  Step 0 (Ollama: a grammar from the schema).
- "json_object": `response_format` {type: json_object}, and the schema
  stated in the system text (OpenAI's JSON mode needs the word "JSON" in
  the messages; the instruction carries it).
- "prompt": no `response_format`; the schema stated in the system text.
JSON mode and strict mode both produce an object, so on those two rungs a
schema whose root is not a plain object (translate_terms' array) is wrapped
as {"result": <the schema>} (`wraps`); the system text says so, and
`parse_response(..., unwrap=True)` hands back the inner value as the reply
text. The "prompt" rung never wraps.

Strict-mode transform (`to_strict_schema`), total over what
`ai.schema.check_schema` accepts. OpenAI's rules (structured-outputs guide,
"Supported schemas", read 2026-12-10): the root must be an object (not
anyOf); every object needs `additionalProperties: false` and every
property listed in `required`; a field is made optional by a type union
with "null"; supported keywords: string `pattern`, `format`; number
`multipleOf`, `maximum`, `exclusiveMaximum`, `minimum`, `exclusiveMinimum`;
array `minItems`, `maxItems`; plus enum, anyOf, description; an
unsupported schema with `strict: true` is an error. So:
- `type` T -> T; [T] -> T; [T, "null"] (either order) -> [T, "null"];
- objects: properties converted in declaration order, `required` = every
  property, `additionalProperties: false`. A property our schema leaves
  optional becomes required as it is (nullable only if ours is): stricter
  about presence, but every value the strict schema allows, ours accepts;
- `items`, `enum` (null members kept: JSON Schema's enum applies to null
  too, as in ours and in OpenAI's own nullable-enum example),
  `description`, `minimum`, `maximum`, `minItems`, `maxItems` kept as they
  are (the same bounds as ours: translate_terms' exact length steers the
  model);
- `minLength`, `maxLength` dropped (not in the supported string keywords);
  ai.schema enforces them locally, like every other rule.
The converted schema only steers the model: every reply is validated by
ai.schema and the task's check afterwards.

Errors (`error_code`, the transport's `refine`; it is called only for a
non-200 that the transport maps to `bad_request`, i.e. a 4xx other than
401/403/404/429). Only fixed tokens and fixed phrases are compared; no text
from the body is returned, stored or logged. For a 4xx (400-499):
- "context_truncated", the prompt is longer than the server's context
  window, when `error.code` is "context_length_exceeded" (OpenAI),
  `error.type` is "exceed_context_size_error" (llama.cpp's llama-server),
  or the error message contains one of CONTEXT_PHRASES (Ollama 0.40.21:
  "the prompt is longer than the context length ..." on its own prompt
  path, and llama-server's "request (N tokens) exceeds the available
  context size (C tokens) ..." passed through on its native chat path,
  both as 400 invalid_request_error; vLLM's "maximum context length");
- otherwise "format_unsupported", the server rejected the rung, when
  `error.param` is "response_format" or starts with "response_format." or
  "response_format[" (OpenAI), or an error message (`error.message`, an
  `error` string, a top-level `message` or `detail` string) contains
  "response_format" (llama-server: 'response_format type must be one of
  "text", "json_object" or "json_schema" ...'; LM Studio rejects
  json_object as "'response_format.type' must be ..."), or a pydantic-style
  `detail` list has an entry whose `loc` names "response_format" (422 from
  FastAPI-based servers). Known false positive: a server that echoes the
  whole request in an error message makes any 4xx look like a rung
  rejection; the router then only steps down a rung;
- anything else: None (the transport's `bad_request` stands).
Ollama itself never rejects a rung: it ignores unknown types and the
`strict` flag.

Context window (`parse_response(..., context_limit=n)`). A reply is
refused as `context_truncated` (invalid_output, breaker None, its token
counts kept) when
  R1  usage.prompt_tokens >= n            the prompt filled the window, or
  R2  prompt_tokens + completion_tokens > n   the window overflowed while
                                          generating (a context shift
                                          dropped prompt tokens).
With n None (the default) neither rule applies. What Ollama 0.40.21 does
with an over-long request through /v1 (its source: llm/llama_server.go
completionPromptForRequest and contextShiftPromptLimit, server/sched.go,
llama.cpp b12973 tools/server/server-context.cpp) is one of:
- a model on llama-server's native chat path: 400, "request (N tokens)
  exceeds the available context size" -> context_truncated via error_code;
- a model on Ollama's own prompt path with a vision projector (context
  shift off): 400, "the prompt is longer than the context length ..." ->
  context_truncated via error_code;
- a text-only model on Ollama's own prompt path (context shift on, the
  /v1 default; /v1 cannot ask for `truncate: false`): the prompt is
  SILENTLY cut to num_ctx - max((num_ctx - num_keep)/2, 1) tokens (num_keep
  4, plus 1 when the tokenizer adds BOS: about 2,051 of 4,096), and
  `usage.prompt_tokens` reports the cut length. Neither R1 nor R2 can see
  that, and no other field of the reply shows it: a KNOWN GAP of this
  adapter (and of any rule on usage alone). R1 catches the older Go
  runners (pre llama-server), which cut a prompt to exactly num_ctx.
- a prompt that fits but whose reply overflows the window: with context
  shift on, generation continues after dropping half the window (R2
  catches it); with it off, generation stops: finish "length" ->
  max_tokens.
n is the provider's context figure (store.Provider.context_tokens, R2.4):
the owner's figure, else 4,096 for a private-class provider (Ollama's
default num_ctx, measured on the gateway in Step 0; Ollama raises its
default with the GPU's memory - 32,768 from 23 GiB, 262,144 from 47 GiB -
so it is a per-provider setting, not a constant) and None for a hosted one
(hosted APIs refuse an over-long prompt with a 400, which error_code maps,
rather than truncating it). Because the silent cut above cannot be seen in
a reply, the router also refuses to SEND a prompt whose estimated size
(prompt_bytes) cannot fit n (ai/router.py, "Size check").

Probe (`build_probe_request` / `parse_probe`): `GET {base_url}/models`,
with the bearer header when a key is set, and an empty body. It
generates nothing and spends no tokens (§3.2, review #18: "openai_compat
probe must be free"). It proves the server answers, the key (401/403
otherwise), and that every configured model id is listed; a model that is
not listed is "misconfigured", as a missing Gemini model is (404).
Ollama lists a model pulled without a tag as "<name>:latest" (Step 0:
"assistant:latest"), and resolves a request for "<name>" to
"<name>:latest" itself, so a configured id with no tag (no ":" after its
last "/") also matches "<id>:latest". The reverse is not matched: a server
that lists "x" may refuse "x:latest".

Standard library and ai.* only; no household imports.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Mapping

from ai.adapters import HTTPRequest, ProviderError, Reply
from ai.schema import InvalidOutput, check_schema, extract_json

__all__ = [
    "CONTEXT_PHRASES",
    "RUNGS",
    "SCHEMA_INSTRUCTION",
    "TEMPERATURE",
    "WRAP_INSTRUCTION",
    "WRAP_KEY",
    "build_probe_request",
    "build_request",
    "build_task_request",
    "chat_url",
    "error_code",
    "models_url",
    "parse_probe",
    "parse_response",
    "prompt_bytes",
    "to_strict_schema",
    "valid_model",
    "wraps",
]

TEMPERATURE = 0.4  # parity with gemini.py (the 3.1 client's value)

# The structured-output ladder, best rung first (§3.2).
RUNGS = ("json_schema", "json_object", "prompt")

# The property a non-object root is wrapped in on the json_schema and
# json_object rungs.
WRAP_KEY = "result"

# Appended to the system text on the json_object and prompt rungs, followed
# by the schema as JSON (fixed text: no household or typed data).
SCHEMA_INSTRUCTION = (
    "Reply with one JSON value and nothing else: no prose, no markdown "
    "fences. It must conform to this JSON Schema:\n"
)
# Appended to the system text when the root is wrapped.
WRAP_INSTRUCTION = (
    'Put your whole answer in a JSON object as the value of its "'
    + WRAP_KEY + '" field: {"' + WRAP_KEY + '": <answer>}.'
)

# Lower-case phrases of a 4xx error message that mean "the prompt does not
# fit the context window" (sources in the module docstring).
CONTEXT_PHRASES = (
    "exceeds the available context size",   # llama.cpp llama-server (via Ollama)
    "is longer than the context length",    # Ollama 0.40.21, own prompt path
    "is larger than the max context size",  # llama.cpp llama-server
    "maximum context length",               # vLLM / OpenAI wording
)

# A model id goes into the JSON body (not a URL): letters, digits and
# . _ - : / @ (gpt-4o-mini, llama3.1:8b, org/model, ft:gpt-4o:org::id).
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,255}\Z")
# A key goes into a header: visible ASCII, no spaces.
_KEY_RE = re.compile(r"[!-~]{1,512}\Z")
# The base URL as stored: http(s), no whitespace or control characters, no
# query or fragment (the transport refuses user info, queries and fragments
# again, and the boundary classifies the host).
_BASE_RE = re.compile(r"https?://[!-~]+\Z", re.IGNORECASE)
# OpenAI: json_schema.name is a-z, A-Z, 0-9, _ and -, at most 64.
_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")

_OK_FINISH = frozenset({"stop"})
_TRUNCATED_FINISH = frozenset({"length"})
_BLOCKED_FINISH = frozenset({"content_filter"})


# ------------------------------------------------------------------ schema

def to_strict_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Our schema subset -> an OpenAI strict-mode JSON Schema (rules in the
    module docstring). A root that is not a plain object is wrapped as
    {"result": ...}. Raises SchemaError for a schema outside the subset."""
    check_schema(schema)
    converted = _strict(schema)
    if wraps(schema):
        return {
            "type": "object",
            "properties": {WRAP_KEY: converted},
            "required": [WRAP_KEY],
            "additionalProperties": False,
        }
    return converted


def wraps(schema: Mapping[str, Any], rung: str = "json_schema") -> bool:
    """Whether a request on `rung` wraps this schema's root: on the
    json_schema and json_object rungs, a root that is not a plain object
    (any other type, or a nullable object)."""
    if rung not in RUNGS:
        raise ValueError(f"unknown rung {rung!r}")
    if rung == "prompt":
        return False
    t = schema.get("type")
    return not (t == "object" or t == ["object"])


def _strict(schema: Mapping[str, Any]) -> dict[str, Any]:
    t = schema["type"]
    names = [t] if isinstance(t, str) else list(t)
    concrete = [n for n in names if n != "null"]
    if not concrete:
        out_type: Any = "null"
    elif "null" in names:
        out_type = [concrete[0], "null"]
    else:
        out_type = concrete[0]
    out: dict[str, Any] = {"type": out_type}
    if "description" in schema:
        out["description"] = schema["description"]
    if "enum" in schema:
        out["enum"] = list(schema["enum"])
    base = concrete[0] if concrete else "null"
    if base == "object":
        props = schema["properties"]
        out["properties"] = {name: _strict(sub) for name, sub in props.items()}
        out["required"] = list(props)
        out["additionalProperties"] = False
    elif base == "array":
        out["items"] = _strict(schema["items"])
        for k in ("minItems", "maxItems"):
            if k in schema:
                out[k] = schema[k]
    elif base in ("integer", "number"):
        for k in ("minimum", "maximum"):
            if k in schema:
                out[k] = schema[k]
    # string: minLength / maxLength are dropped (ai.schema enforces them)
    return out


# ----------------------------------------------------------------- request

def _join(base_url: Any, path: str) -> str:
    """`base_url` + "/" + `path`, one slash between them. A base URL that
    cannot be valid raises ProviderError("misconfigured")."""
    if not isinstance(base_url, str) or not _BASE_RE.match(base_url):
        raise ProviderError("misconfigured")
    if "?" in base_url or "#" in base_url:
        raise ProviderError("misconfigured")
    base = base_url.rstrip("/")
    if base.lower() in ("http:", "https:"):  # "http:///" and the like
        raise ProviderError("misconfigured")
    return f"{base}/{path}"


def chat_url(base_url: str) -> str:
    """{base_url}/chat/completions."""
    return _join(base_url, "chat/completions")


def models_url(base_url: str) -> str:
    """{base_url}/models."""
    return _join(base_url, "models")


def valid_model(model: Any) -> bool:
    """Whether `model` can be a model id in a request body."""
    return isinstance(model, str) and bool(_MODEL_RE.match(model))


def _headers(key: str | None, *, body: bool) -> dict[str, str]:
    """Accept (and Content-Type for a body), plus the bearer header when a
    key is set. A key that cannot be valid raises misconfigured."""
    headers = {"Accept": "application/json"}
    if body:
        headers["Content-Type"] = "application/json"
    if key is not None and key != "":
        if not isinstance(key, str) or not _KEY_RE.match(key):
            raise ProviderError("misconfigured")
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"))


def build_request(
    *,
    base_url: str,
    model: str,
    key: str | None,
    system: str,
    user: str,
    schema: Mapping[str, Any],
    max_output_tokens: int,
    rung: str = "json_schema",
    schema_name: str = "output",
) -> HTTPRequest:
    """The chat/completions request for one rung of the ladder. A base URL,
    model id or key that cannot be valid raises
    ProviderError("misconfigured") before anything is sent; `key` None or
    "" sends no Authorization header."""
    url = chat_url(base_url)
    if not valid_model(model):
        raise ProviderError("misconfigured")
    headers = _headers(key, body=True)
    if not isinstance(system, str) or not isinstance(user, str):
        raise TypeError("system and user must be str")
    if type(max_output_tokens) is not int or max_output_tokens < 1:
        raise ValueError("max_output_tokens must be a positive int")
    if rung not in RUNGS:
        raise ValueError(f"unknown rung {rung!r}")
    if not isinstance(schema_name, str) or not _NAME_RE.match(schema_name):
        raise ValueError("schema_name must be 1-64 of A-Z a-z 0-9 _ -")
    check_schema(schema)

    wrapped = wraps(schema, rung)
    extra: list[str] = []
    body: dict[str, Any] = {"model": model}
    if rung == "json_schema":
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": schema_name, "strict": True,
                            "schema": to_strict_schema(schema)},
        }
    else:
        described: Mapping[str, Any] = schema
        if wrapped:
            described = {"type": "object", "properties": {WRAP_KEY: schema},
                         "required": [WRAP_KEY]}
        extra.append(SCHEMA_INSTRUCTION + _dumps(described))
        if rung == "json_object":
            body["response_format"] = {"type": "json_object"}
    if wrapped:
        extra.append(WRAP_INSTRUCTION)

    system_text = "\n\n".join([system] + extra) if system else "\n\n".join(extra)
    messages = []
    if system_text:
        messages.append({"role": "system", "content": system_text})
    messages.append({"role": "user", "content": user})
    body["messages"] = messages
    body["max_tokens"] = max_output_tokens
    body["temperature"] = TEMPERATURE
    body["stream"] = False

    return HTTPRequest(url=url, headers=headers, body=_dumps(body).encode("utf-8"))


def build_task_request(task: Any, inputs: Mapping[str, Any], *, base_url: str,
                       model: str, key: str | None,
                       rung: str = "json_schema",
                       max_output_tokens: int | None = None) -> HTTPRequest:
    """build_request for a registered task: its prompt for these inputs
    (inputs checked by the task), its schema for these inputs
    (`task.schema_for`, narrowed by fit_schema), its token limit (or
    `max_output_tokens`, the router's output budget for a provider with a
    small window, never above the task's), and its name as the json_schema
    name. Parse the reply with
    `parse_response(data, unwrap=wraps(task.schema_for(inputs), rung))`."""
    limit = task.max_output_tokens
    if max_output_tokens is not None:
        if type(max_output_tokens) is not int or not 1 <= max_output_tokens <= limit:
            raise ValueError("max_output_tokens must be 1..the task's max_output_tokens")
        limit = max_output_tokens
    prompt = task.prompt(inputs)
    return build_request(
        base_url=base_url,
        model=model,
        key=key,
        system=prompt.system,
        user=prompt.user,
        schema=task.schema_for(inputs),
        max_output_tokens=limit,
        rung=rung,
        schema_name=task.name,
    )


def prompt_bytes(request: HTTPRequest) -> int:
    """The size of the prompt a request built here gives the model: the
    UTF-8 bytes of its messages' text (system and user, the rung's schema
    instruction included). The `response_format` schema is not counted: a
    server turns it into a grammar, not prompt tokens. For a body that is
    not such a request, the whole body's length (never an under-count).
    For the router's size check before sending (R2.5)."""
    whole = len(request.body)
    try:
        body = json.loads(request.body)
    except (TypeError, ValueError):
        return whole
    messages = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(messages, list) or not messages:
        return whole
    total = 0
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            return whole
        total += len(content.encode("utf-8"))
    return total


def build_probe_request(*, base_url: str, key: str | None) -> HTTPRequest:
    """The manual Test: GET {base_url}/models, empty body, the bearer
    header when a key is set. Raises ProviderError("misconfigured") for a
    base URL or key that cannot be valid."""
    url = models_url(base_url)
    return HTTPRequest(url=url, headers=_headers(key, body=False), body=b"",
                       method="GET")


def _listed(model: str, ids: set[str]) -> bool:
    if model in ids:
        return True
    tail = model.rsplit("/", 1)[-1]
    return ":" not in tail and f"{model}:latest" in ids


def parse_probe(data: Any, models: Iterable[str]) -> None:
    """Accept a model list (`{"data": [{"id": ...}, ...]}`) that names every
    model of `models` (module docstring: ":latest"); a model that is not
    listed is ProviderError("misconfigured"), a body of another shape
    "malformed_response". Nothing from the body is kept."""
    wanted = list(models)
    if not isinstance(data, dict):
        raise ProviderError("malformed_response")
    entries = data.get("data")
    if not isinstance(entries, list):
        raise ProviderError("malformed_response")
    ids: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            raise ProviderError("malformed_response")
        ids.add(entry["id"])
    for model in wanted:
        if not isinstance(model, str) or not _listed(model, ids):
            raise ProviderError("misconfigured")


# ------------------------------------------------------------------- reply

def _count(value: Any) -> int | None:
    if type(value) is int and value >= 0:
        return value
    return None


def parse_response(data: Any, *, unwrap: bool = False,
                   context_limit: int | None = None) -> Reply:
    """A chat/completions reply body (parsed JSON) -> Reply, or
    ProviderError: blocked, context_truncated, max_tokens,
    unexpected_finish, empty_reply, malformed_response. Only the first
    choice is read. `unwrap` (wraps(schema, rung) of the request): the
    reply text becomes the JSON of its "result" value; a reply that is not
    such an object is passed on unchanged, for the task's validation to
    judge. `context_limit`: the provider's context window in tokens, or
    None (module docstring, rules R1 and R2)."""
    if context_limit is not None and (type(context_limit) is not int
                                      or context_limit < 1):
        raise ValueError("context_limit must be a positive int or None")
    if not isinstance(data, dict):
        raise ProviderError("malformed_response")

    usage = data.get("usage")
    if not isinstance(usage, dict):
        usage = {}
    tokens = {"input_tokens": _count(usage.get("prompt_tokens")),
              "output_tokens": _count(usage.get("completion_tokens"))}

    choices = data.get("choices")
    if choices is None:
        raise ProviderError("empty_reply", **tokens)
    if not isinstance(choices, list):
        raise ProviderError("malformed_response")
    if not choices:
        raise ProviderError("empty_reply", **tokens)
    first = choices[0]
    if not isinstance(first, dict):
        raise ProviderError("malformed_response")
    finish = first.get("finish_reason")
    if finish is not None and not isinstance(finish, str):
        raise ProviderError("malformed_response")
    message = first.get("message")
    if message is not None and not isinstance(message, dict):
        raise ProviderError("malformed_response")
    message = message or {}

    refusal = message.get("refusal")
    if refusal is not None and not isinstance(refusal, str):
        raise ProviderError("malformed_response")
    if refusal or finish in _BLOCKED_FINISH:
        raise ProviderError("blocked", **tokens)

    if context_limit is not None:
        prompt_t, output_t = tokens["input_tokens"], tokens["output_tokens"]
        if prompt_t is not None and (
                prompt_t >= context_limit
                or (output_t is not None and prompt_t + output_t > context_limit)):
            raise ProviderError("context_truncated", **tokens)

    if finish in _TRUNCATED_FINISH:
        raise ProviderError("max_tokens", **tokens)
    if finish is not None and finish not in _OK_FINISH:
        raise ProviderError("unexpected_finish", **tokens)

    content = message.get("content")
    if content is None:
        raise ProviderError("empty_reply", **tokens)
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        texts: list[str] = []
        for part in content:
            if not isinstance(part, dict):
                raise ProviderError("malformed_response")
            kind = part.get("type")
            if kind == "refusal":
                raise ProviderError("blocked", **tokens)
            if kind == "text":
                if not isinstance(part.get("text"), str):
                    raise ProviderError("malformed_response")
                texts.append(part["text"])
        text = "".join(texts)
    else:
        raise ProviderError("malformed_response")
    if not text.strip():
        raise ProviderError("empty_reply", **tokens)

    if unwrap:
        text = _unwrap(text)

    return Reply(
        text=text,
        input_tokens=tokens["input_tokens"],
        output_tokens=tokens["output_tokens"],
        finish_reason=finish if finish in _OK_FINISH else None,
    )


def _unwrap(text: str) -> str:
    """The JSON of the "result" value of an object reply; any other reply
    unchanged (the task's own parse then refuses it, with the reply's token
    counts recorded)."""
    try:
        value = extract_json(text)
    except InvalidOutput:
        return text
    if isinstance(value, dict) and WRAP_KEY in value:
        return _dumps(value[WRAP_KEY])
    return text


# ------------------------------------------------------------------ errors

def _messages(data: Mapping[str, Any], err: Any) -> list[str]:
    out = []
    if isinstance(err, dict) and isinstance(err.get("message"), str):
        out.append(err["message"])
    if isinstance(err, str):
        out.append(err)
    for k in ("message", "detail"):
        if isinstance(data.get(k), str):
            out.append(data[k])
    return [m.lower() for m in out]


def _names_response_format(param: Any) -> bool:
    return isinstance(param, str) and (
        param == "response_format" or param.startswith("response_format.")
        or param.startswith("response_format["))


def error_code(http_status: int, data: Any) -> str | None:
    """Refine the transport's `bad_request` from the parsed JSON body of a
    4xx (rules in the module docstring): "context_truncated",
    "format_unsupported", or None to keep the transport's code. Only fixed
    tokens and phrases are compared; nothing from the body is returned."""
    if type(http_status) is not int or not 400 <= http_status < 500:
        return None
    if not isinstance(data, dict):
        return None
    err = data.get("error")
    messages = _messages(data, err)

    if isinstance(err, dict) and (err.get("code") == "context_length_exceeded"
                                  or err.get("type") == "exceed_context_size_error"):
        return "context_truncated"
    if any(p in m for m in messages for p in CONTEXT_PHRASES):
        return "context_truncated"

    if isinstance(err, dict) and _names_response_format(err.get("param")):
        return "format_unsupported"
    if any("response_format" in m for m in messages):
        return "format_unsupported"
    detail = data.get("detail")
    if isinstance(detail, list):
        for entry in detail:
            loc = entry.get("loc") if isinstance(entry, dict) else None
            if isinstance(loc, list) and "response_format" in loc:
                return "format_unsupported"
    return None
