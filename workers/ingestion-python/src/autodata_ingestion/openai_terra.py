"""Single-attempt OpenAI Terra transport for AutoData ingestion and Workshop rewrites."""

from __future__ import annotations

import json
import os
import re
from http.client import HTTPException
from time import monotonic
from typing import Any, Mapping, NoReturn, Protocol
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener, urlopen

from .article_lifecycle_types import AUTOMATIC_REWRITE_PROFILE

OPENAI_MODEL = "gpt-6.1-terra"
OPENAI_MAX_TOKENS = 32768
OPENAI_API_TIMEOUT_SECONDS = 60
_WIRE_LIMIT = 1024 * 1024


class JsonTransport(Protocol):
    def __call__(self, request: Request, timeout: float) -> Any:
        ...


_RESPONSE_STAGES = frozenset({"transport", "wire", "envelope_json", "envelope", "finish", "content_json", "content"})
_FINISH_REASONS = frozenset({"stop", "length", "tool_calls", "function_call", "content_filter"})


def safe_response_diagnostics(values: Mapping[str, Any]) -> dict[str, str | int]:
    """Only enum strings and bounded counters may cross the failure boundary."""
    result: dict[str, str | int] = {}
    for key in ("max_output_tokens", "raw_bytes", "content_bytes", "json_position", "json_line",
                "json_column", "prompt_tokens", "completion_tokens", "total_tokens", "elapsed_ms"):
        value = values.get(key)
        if type(value) is int and 0 <= value <= 1_000_000_000:
            result[key] = value
    if isinstance(values.get("stage"), str) and values["stage"] in _RESPONSE_STAGES:
        result["stage"] = values["stage"]
    result["model"] = OPENAI_MODEL
    finish = values.get("finish_reason")
    if finish is not None:
        result["finish_reason"] = finish if isinstance(finish, str) and finish in _FINISH_REASONS else "other"
    status = values.get("http_status")
    if type(status) is int and 100 <= status <= 599:
        result["http_status"] = status
    return result


def _decode_response_json(raw: Any) -> tuple[Any, dict[str, int] | None]:
    # Return positions only. Raising outside the decoder's except block avoids
    # retaining JSONDecodeError.doc through an exception context.
    try:
        return json.loads(raw), None
    except json.JSONDecodeError as error:
        positions = {"json_position": error.pos, "json_line": error.lineno, "json_column": error.colno}
    except UnicodeDecodeError:
        positions = {}
    return None, positions


class OpenAIResponseError(ValueError):
    """Only an internal failure code and bounded counters cross the worker boundary."""

    def __init__(self, code: str, diagnostics: Mapping[str, Any]):
        if code not in {
            "OPENAI_WIRE_LIMIT", "OPENAI_ENVELOPE_JSON_INVALID", "OPENAI_ENVELOPE_INVALID",
            "OPENAI_OUTPUT_TRUNCATED", "OPENAI_FINISH_INVALID", "OPENAI_CONTENT_INVALID",
            "OPENAI_CONTENT_JSON_INVALID", "OPENAI_CONTENT_NOT_OBJECT", "OPENAI_REFUSAL",
        }:
            raise ValueError("unsupported OpenAI response failure code")
        self.code = code
        self.diagnostics = safe_response_diagnostics(diagnostics)
        super().__init__(code)


def _insufficient_quota(error: HTTPError) -> bool:
    # OpenAI uses 429 for both rate limiting and an exhausted account.
    try:
        payload = json.loads(error.read(8192))
    except (OSError, HTTPException, ValueError, RecursionError):
        return False
    detail = payload.get("error") if isinstance(payload, dict) else None
    return isinstance(detail, dict) and "insufficient_quota" in (detail.get("code"), detail.get("type"))


class OpenAITransportError(OSError):
    def __init__(self, error: OSError | HTTPException, diagnostics: Mapping[str, Any]):
        values = {**diagnostics, "stage": "transport"}
        if isinstance(error, HTTPError):
            values["http_status"] = error.code
            with error:
                exhausted = error.code == 429 and _insufficient_quota(error)
            self.code = "OPENAI_INSUFFICIENT_QUOTA" if exhausted else "OPENAI_HTTP_ERROR"
        elif isinstance(error.reason if isinstance(error, URLError) else error, TimeoutError):
            self.code = "OPENAI_TIMEOUT"
        else:
            self.code = "OPENAI_CONNECTION_ERROR"
        self.diagnostics = safe_response_diagnostics(values)
        super().__init__(self.code)


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_FIRST_DRAFT_BLOCK_ID = re.compile(
    r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
    r":block:[0-9]{4}(:item:[0-9]{4}:block:[0-9]{4})*$"
)
_FIRST_DRAFT_SHAPE = {"introduction": "string", "replacements": [
    {"block_id": "string", "path": "string", "action": "rewrite|retain", "text": "string", "reason": "string"},
]}


def _first_draft_format(slots: Any) -> dict[str, Any]:
    # Constrain only the ID syntax. The worker checks exact IDs and paths in
    # source order, including list items that share a block ID.
    if not isinstance(slots, list) or not slots or not all(
        isinstance(slot, dict) and isinstance(slot.get("block_id"), str)
        and _FIRST_DRAFT_BLOCK_ID.fullmatch(slot["block_id"]) for slot in slots
    ):
        return {"type": "json_object"}
    fields = {
        "block_id": {"type": "string", "pattern": _FIRST_DRAFT_BLOCK_ID.pattern},
        "path": {"type": "string"},
        "action": {"type": "string", "enum": ["rewrite", "retain"]},
        "text": {"type": "string"},
        "reason": {"type": "string"},
    }
    row = {"type": "object", "additionalProperties": False, "properties": fields, "required": list(fields)}
    return _strict_format("workshop_first_draft", {
        "introduction": {"type": "string"},
        "replacements": {"type": "array", "items": row, "minItems": len(slots), "maxItems": len(slots)},
    })


def _response_format(prompt: str) -> dict[str, Any]:
    """Use strict schemas for recognized first drafts and numbered edits."""
    generic = {"type": "json_object"}
    try:
        task = json.loads(prompt)
    except (ValueError, RecursionError):
        return generic
    if not isinstance(task, dict):
        return generic
    shape = task.get("response_shape")
    if task.get("profile_version") == AUTOMATIC_REWRITE_PROFILE and shape == _FIRST_DRAFT_SHAPE:
        return _first_draft_format(task.get("slots"))
    rows = task.get("passages", task.get("statements"))
    if not isinstance(rows, list) or not rows or not isinstance(shape, dict):
        return generic
    example = shape.get("rewrites")
    if not isinstance(example, list) or len(example) != 1 or not isinstance(example[0], dict):
        return generic
    candidates = example[0].get("candidates")
    if (candidates not in (["string"] * 3, ["string"] * 4)
            or set(example[0]) != {"slot", "candidates"} or set(shape) - {"rewrites", "introduction"}
            or example[0]["slot"] not in (1, "integer")):
        return generic

    # Only the two array lengths depend on the task. Keep source material out
    # of the schema. The worker independently verifies slot order and facts.
    row = {
        "type": "object", "additionalProperties": False, "required": ["slot", "candidates"],
        "properties": {
            "slot": {"type": "integer", "minimum": 1, "maximum": len(rows)},
            "candidates": {
                "type": "array", "items": {"type": "string"},
                "minItems": len(candidates), "maxItems": len(candidates),
            },
        },
    }
    properties = {
        "rewrites": {"type": "array", "items": row, "minItems": len(rows), "maxItems": len(rows)},
    }
    if "introduction" in shape:
        properties["introduction"] = {"type": "string"}
    return _strict_format("workshop_rewrites", properties)


def _strict_format(name: str, properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": name, "strict": True,
            "schema": {
                "type": "object", "additionalProperties": False,
                "properties": properties, "required": list(properties),
            },
        },
    }


class OpenAITerraClient:
    provider = "openai"
    _model = OPENAI_MODEL
    _endpoint = "https://api.openai.com/v1/chat/completions"

    def __init__(
        self, *, api_key: str, transport: JsonTransport = urlopen,
        timeout_seconds: float = OPENAI_API_TIMEOUT_SECONDS,
    ) -> None:
        self._api_key = api_key.strip()
        if not self._api_key or not self._api_key.isascii() or not self._api_key.isprintable():
            raise ValueError("OPENAI_API_KEY is required")
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    @classmethod
    def from_environment(
        cls, *, transport: JsonTransport = urlopen, timeout_seconds: float = OPENAI_API_TIMEOUT_SECONDS,
    ) -> OpenAITerraClient:
        api_key = os.getenv("OPENAI_API_KEY", "")
        fixture_url = os.getenv("AUTODATA_TEST_OPENAI_URL", "")
        if os.getenv("AUTODATA_LIFECYCLE_TEST") == "1":
            port = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", fixture_url)
            if api_key != "fixture-model" or not port or int(port[1]) > 65535:
                raise ValueError("invalid OpenAI lifecycle fixture configuration")
            if transport is urlopen:
                transport = build_opener(ProxyHandler({}), _NoRedirects()).open
            client = cls(api_key=api_key, transport=transport, timeout_seconds=timeout_seconds)
            client._endpoint = fixture_url + "/chat/completions"
            return client
        if fixture_url or api_key.strip() == "fixture-model":
            raise ValueError("OpenAI fixture requires AUTODATA_LIFECYCLE_TEST=1")
        return cls(api_key=api_key, transport=transport, timeout_seconds=timeout_seconds)

    def complete_json(self, prompt: str, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        if not prompt.strip() or len(prompt.encode()) > 200 * 1024:
            raise ValueError("REWRITE_INPUT_LIMIT")
        payload = {
            "model": self._model,
            "store": False,
            "max_completion_tokens": OPENAI_MAX_TOKENS,
            "reasoning_effort": "none",
            "response_format": _response_format(prompt),
            "messages": [
                {"role": "developer", "content": "Return only valid JSON."},
                {"role": "user", "content": prompt},
            ],
        }
        request = Request(
            self._endpoint,
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        request.add_unredirected_header("Authorization", f"Bearer {self._api_key}")
        started = monotonic()
        diagnostics: dict[str, Any] = {"max_output_tokens": OPENAI_MAX_TOKENS}
        failure = None
        try:
            timeout = self._timeout_seconds if timeout_seconds is None else timeout_seconds
            with self._transport(request, timeout=timeout) as response:
                diagnostics["http_status"] = getattr(response, "status", None)
                raw = response.read(_WIRE_LIMIT + 1)
        except (OSError, HTTPException) as error:
            diagnostics["elapsed_ms"] = int((monotonic() - started) * 1000)
            failure = OpenAITransportError(error, diagnostics)
        # Don't chain exceptions containing the original URL, headers, or response.
        if failure is not None:
            raise failure

        diagnostics["elapsed_ms"] = int((monotonic() - started) * 1000)
        diagnostics["raw_bytes"] = len(raw)

        def reject(code: str, stage: str) -> NoReturn:
            raise OpenAIResponseError(code, {**diagnostics, "stage": stage})

        def decode(value: bytes | str, code: str, stage: str) -> Any:
            try:
                data, positions = _decode_response_json(value)
            except (ValueError, RecursionError):
                positions = {}
            if positions is not None:
                diagnostics.update(positions)
                reject(code, stage)
            return data

        if len(raw) > _WIRE_LIMIT:
            reject("OPENAI_WIRE_LIMIT", "wire")
        envelope = decode(raw, "OPENAI_ENVELOPE_JSON_INVALID", "envelope_json")
        choices = envelope.get("choices") if isinstance(envelope, dict) else None
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            reject("OPENAI_ENVELOPE_INVALID", "envelope")
        choice = choices[0]
        finish = choice.get("finish_reason")
        diagnostics["finish_reason"] = finish
        usage = envelope.get("usage")
        if isinstance(usage, dict):
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                diagnostics[key] = usage.get(key)
        if finish == "length":
            reject("OPENAI_OUTPUT_TRUNCATED", "finish")
        if finish != "stop":
            reject("OPENAI_FINISH_INVALID", "finish")
        message = choice.get("message")
        if not isinstance(message, dict):
            reject("OPENAI_ENVELOPE_INVALID", "envelope")
        if message.get("refusal"):
            reject("OPENAI_REFUSAL", "content")
        content = message.get("content")
        if not isinstance(content, str):
            reject("OPENAI_CONTENT_INVALID", "content")
        diagnostics["content_bytes"] = len(content.encode(errors="replace"))
        result = decode(content, "OPENAI_CONTENT_JSON_INVALID", "content_json")
        if not isinstance(result, dict):
            reject("OPENAI_CONTENT_NOT_OBJECT", "content")
        # Reject nonfinite numbers and lone surrogates before saving a candidate.
        try:
            json.dumps(result, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, RecursionError):
            pass
        else:
            return result
        reject("OPENAI_CONTENT_JSON_INVALID", "content_json")
