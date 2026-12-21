import io
import json
import re
from http.client import IncompleteRead
from urllib.error import HTTPError, URLError

import pytest

from autodata_ingestion.openai_terra import OpenAIResponseError, OpenAITerraClient, OpenAITransportError


def completion(content, *, finish="stop", refusal=None):
    return json.dumps({
        "choices": [{"finish_reason": finish, "message": {"content": content, "refusal": refusal}}],
        "usage": {"prompt_tokens": 12, "completion_tokens": 34, "total_tokens": 46},
    }).encode()


def test_terra_uses_only_the_openai_key_and_fixed_rewrite_settings(monkeypatch):
    monkeypatch.delenv("AUTODATA_LIFECYCLE_TEST", raising=False)
    monkeypatch.delenv("AUTODATA_TEST_OPENAI_URL", raising=False)
    monkeypatch.setenv("INCEPTION_API_KEY", "old")
    monkeypatch.setenv("INCEPTION_API_BASE_URL", "https://wrong.test/")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="OPENAI_API_KEY"):
        OpenAITerraClient.from_environment()

    monkeypatch.setenv("OPENAI_API_KEY", "fixture")
    requests = []
    prompt = "Check 35 N·m."
    result = {"replacements": [{"text": "35 N·m"}]}

    def transport(request, timeout):
        requests.append(request)
        assert timeout == 60
        assert request.full_url == "https://api.openai.com/v1/chat/completions"
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == "Bearer fixture"
        assert json.loads(request.data) == {
            "model": "gpt-6.1-terra",
            "store": False,
            "max_completion_tokens": 32768,
            "reasoning_effort": "none",
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "developer", "content": "Return only valid JSON."},
                {"role": "user", "content": prompt},
            ],
        }
        return io.BytesIO(completion(json.dumps(result)))

    client = OpenAITerraClient.from_environment(transport=transport)
    assert (client.provider, client._model) == ("openai", "gpt-6.1-terra")
    assert client.complete_json(prompt) == result
    assert len(requests) == 1


@pytest.fixture
def first_draft():
    from autodata_ingestion.article_document import _number_blocks
    from autodata_ingestion.procedure_rewrite_auto import build_auto_prompt
    from test_procedure_rewrite_full import document

    source = document()
    source["blocks"].append({
        "type": "ordered_list", "evidence_ids": ["fixture"],
        "items": ["Remove the cover.", {"text": "Inspect the cable.", "blocks": [
            {"type": "paragraph", "text": "Clean the terminals.", "evidence_ids": ["fixture"]},
        ]}],
    })
    _number_blocks(source["blocks"], "12345678-1234-4123-8123-123456789abc")
    prompt = build_auto_prompt(source, context={}, include_unique_tokens=True)
    return source, prompt


def test_terra_constrains_first_draft_ids_without_repairing_the_reply(first_draft):
    from autodata_ingestion.procedure_rewrite_full import render_full

    source, prompt = first_draft
    slots = json.loads(prompt)["slots"]
    first, second, nested = slots
    assert first["block_id"] == second["block_id"]
    assert nested["block_id"] == first["block_id"] + ":item:0002:block:0001"
    truncated = first["block_id"].replace("-4123", "")
    reply = {"introduction": "This article covers cable inspection.", "replacements": [
        {"block_id": slot["block_id"], "path": slot["path"], "action": "rewrite", "text": "Check it.", "reason": ""}
        for slot in slots
    ]}
    reply["replacements"][0]["block_id"] = truncated

    def transport(request, timeout):
        payload = json.loads(request.data)
        assert payload["messages"][-1]["content"] == prompt
        formatting = payload["response_format"]
        assert formatting["type"] == "json_schema" and formatting["json_schema"]["strict"] is True
        schema = formatting["json_schema"]["schema"]
        assert schema["additionalProperties"] is False
        assert schema["required"] == ["introduction", "replacements"]
        replacements = schema["properties"]["replacements"]
        assert replacements["minItems"] == replacements["maxItems"] == len(slots)
        row = replacements["items"]
        assert row["additionalProperties"] is False
        assert row["required"] == ["block_id", "path", "action", "text", "reason"]
        assert all(row["properties"][key]["type"] == "string" for key in row["required"])
        assert row["properties"]["action"]["enum"] == ["rewrite", "retain"]
        pattern = row["properties"]["block_id"]["pattern"]
        assert not re.search(pattern, truncated)
        encoded_format = json.dumps(formatting)
        assert first["block_id"].split(":")[0] not in encoded_format
        for slot in slots:
            assert re.search(pattern, slot["block_id"])
            assert all(slot[key] not in encoded_format for key in ("block_id", "path", "text"))
        return io.BytesIO(completion(json.dumps(reply)))

    raw = OpenAITerraClient(api_key="fixture", transport=transport).complete_json(prompt)
    assert raw == reply
    with pytest.raises(ValueError, match="REWRITE_SLOT_MISMATCH"):
        render_full(source, raw)


def test_first_draft_schema_requires_exact_profile_shape_and_standard_ids_throughout(first_draft):
    from autodata_ingestion.openai_terra import _response_format

    _, prompt = first_draft
    task = json.loads(prompt)
    generic = {"type": "json_object"}
    assert _response_format(json.dumps({**task, "profile_version": "full-prose-auto-v2"})) == generic
    other_shape = {**task["response_shape"], "other": "string"}
    assert _response_format(json.dumps({**task, "response_shape": other_shape})) == generic
    assert _response_format(json.dumps({**task, "slots": []})) == generic
    nested = task["slots"][-1]["block_id"]
    for block_id in (None, "p0", nested.replace("-4123", ""), nested + ":row:0001:cell:0001"):
        task["slots"][-1]["block_id"] = block_id
        assert _response_format(json.dumps(task)) == generic


@pytest.mark.parametrize(("field", "count", "introduction"), [
    ("passages", 3, False), ("passages", 3, True), ("statements", 3, False), ("passages", 4, False),
])
def test_terra_requires_numbered_edits_and_exact_batch_sizes(field, count, introduction):
    source = "Check the seal for damage."
    shape = {"rewrites": [{"slot": 1 if field == "passages" else "integer", "candidates": ["string"] * count}]}
    rows = [{"slot": slot, "source": source} for slot in range(1, 10)]
    reply = {"rewrites": [{"slot": row["slot"], "candidates": ["Inspect the seal."] * count} for row in rows]}
    if introduction:
        shape["introduction"] = "string"
        reply["introduction"] = "This procedure covers seal inspection."
    prompt = json.dumps({field: rows, "response_shape": shape})

    def transport(request, timeout):
        payload = json.loads(request.data)
        assert payload["messages"][-1]["content"] == prompt and payload["store"] is False
        formatting = payload["response_format"]
        assert formatting["type"] == "json_schema" and formatting["json_schema"]["strict"] is True
        assert source not in json.dumps(formatting)
        schema = formatting["json_schema"]["schema"]
        assert set(schema["properties"]) == set(schema["required"]) == set(shape)
        assert schema["additionalProperties"] is False
        rewrites = schema["properties"]["rewrites"]
        assert rewrites["minItems"] == rewrites["maxItems"] == len(rows)
        row = rewrites["items"]
        assert row["additionalProperties"] is False and row["required"] == ["slot", "candidates"]
        assert row["properties"]["slot"] == {"type": "integer", "minimum": 1, "maximum": len(rows)}
        assert row["properties"]["candidates"] == {
            "type": "array", "items": {"type": "string"}, "minItems": count, "maxItems": count,
        }
        return io.BytesIO(completion(json.dumps(reply)))

    assert OpenAITerraClient(api_key="fixture", transport=transport).complete_json(prompt) == reply


def test_terra_does_not_infer_a_slot_from_reply_order():
    from autodata_ingestion.procedure_rewrite_correction import _variants

    prompt = json.dumps({
        "passages": [{"slot": 1, "source": "Inspect the seal."}],
        "response_shape": {"rewrites": [{"slot": 1, "candidates": ["string"] * 3}]},
    })
    missing_slot = {"rewrites": [{"candidates": ["Check the seal."] * 3}]}
    replies = iter([io.BytesIO(completion(json.dumps(missing_slot)))])
    client = OpenAITerraClient(api_key="fixture", transport=lambda *args, **kwargs: next(replies))
    with pytest.raises(ValueError, match="REWRITE_CORRECTION_RESPONSE_INVALID"):
        _variants(client.complete_json(prompt), [None], 3)


@pytest.mark.parametrize("task", [
    {"response_shape": {"introduction": "string", "replacements": []}, "slots": []},
    {"passages": [{"slot": 1}], "response_shape": {"rewrites": [{"slot": 1, "candidates": ["string"]}]}},
    {"passages": [{"slot": 1}], "response_shape": {"rewrites": [], "other": "string"}},
])
def test_other_terra_tasks_keep_their_existing_response_format(task):
    def transport(request, timeout):
        assert json.loads(request.data)["response_format"] == {"type": "json_object"}
        return io.BytesIO(completion("{}"))

    assert OpenAITerraClient(api_key="fixture", transport=transport).complete_json(json.dumps(task)) == {}


def test_prompt_limit_measures_bytes_before_dispatch():
    client = OpenAITerraClient(api_key="fixture", transport=lambda *a, **k: pytest.fail("unexpected dispatch"))
    for invalid in (" ", "é" * (100 * 1024 + 1)):
        with pytest.raises(ValueError, match="REWRITE_INPUT_LIMIT"):
            client.complete_json(invalid)


@pytest.mark.parametrize(("raw", "code"), [
    (b" " * (1024 * 1024 + 1), "OPENAI_WIRE_LIMIT"),
    (b'{"private":', "OPENAI_ENVELOPE_JSON_INVALID"),
    (b'{"replacements":[]}', "OPENAI_ENVELOPE_INVALID"),
    (b'{"choices":[null]}', "OPENAI_ENVELOPE_INVALID"),
    (completion("{}", finish="length"), "OPENAI_OUTPUT_TRUNCATED"),
    (completion("{}", finish="private"), "OPENAI_FINISH_INVALID"),
    (completion("{}", refusal="private"), "OPENAI_REFUSAL"),
    (completion(None), "OPENAI_CONTENT_INVALID"),
    (completion("private"), "OPENAI_CONTENT_JSON_INVALID"),
    (completion('{"value":NaN}'), "OPENAI_CONTENT_JSON_INVALID"),
    (completion('{"value":"\\ud800"}'), "OPENAI_CONTENT_JSON_INVALID"),
    (completion("[]"), "OPENAI_CONTENT_NOT_OBJECT"),
])
def test_invalid_responses_never_return_drafts_or_log_content(raw, code):
    client = OpenAITerraClient(api_key="private", transport=lambda *a, **k: io.BytesIO(raw))
    with pytest.raises(OpenAIResponseError) as caught:
        client.complete_json("private")
    error = caught.value
    assert error.code == code
    assert error.diagnostics["model"] == "gpt-6.1-terra"
    assert error.diagnostics["raw_bytes"] == len(raw)
    assert error.diagnostics["max_output_tokens"] == 32768
    assert error.__context__ is error.__cause__ is None
    assert "private" not in str(error) + json.dumps(vars(error))
    if code == "OPENAI_OUTPUT_TRUNCATED":
        assert error.diagnostics["total_tokens"] == 46
        assert error.diagnostics["finish_reason"] == "length"


def http_error(status, body):
    return HTTPError("https://example.test/private", status, "private", {}, io.BytesIO(body))


@pytest.mark.parametrize(("original", "code", "status"), [
    (http_error(429, b'{"error":{"code":"insufficient_quota","message":"private"}}'),
     "OPENAI_INSUFFICIENT_QUOTA", 429),
    (http_error(429, b'{"error":{"type":"insufficient_quota"}}'), "OPENAI_INSUFFICIENT_QUOTA", 429),
    (http_error(429, b'{"error":{"code":"rate_limit_exceeded"}}'), "OPENAI_HTTP_ERROR", 429),
    (http_error(429, b"private"), "OPENAI_HTTP_ERROR", 429),
    (http_error(401, b"private"), "OPENAI_HTTP_ERROR", 401),
    (URLError(TimeoutError("private")), "OPENAI_TIMEOUT", None),
    (IncompleteRead(b"private"), "OPENAI_CONNECTION_ERROR", None),
])
def test_transport_failure_is_single_attempt_and_content_free(original, code, status):
    calls = []

    def unavailable(request, timeout):
        calls.append(request)
        raise original

    client = OpenAITerraClient(api_key="private", transport=unavailable)
    with pytest.raises(OpenAITransportError) as caught:
        client.complete_json("private")
    error = caught.value
    assert len(calls) == 1
    assert error.code == code
    assert error.diagnostics["stage"] == "transport"
    assert error.diagnostics.get("http_status") == status
    assert error.__context__ is error.__cause__ is None
    assert "private" not in str(error) + json.dumps(vars(error))


def test_lifecycle_requests_only_use_the_loopback_fixture(monkeypatch):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    requests = []

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append((self.path, self.headers.get("Authorization")))
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(completion('{"ok":true}'))

    with ThreadingHTTPServer(("127.0.0.1", 0), Model) as server:
        monkeypatch.setenv("AUTODATA_LIFECYCLE_TEST", "1")
        monkeypatch.setenv("OPENAI_API_KEY", "fixture-model")
        monkeypatch.setenv("AUTODATA_TEST_OPENAI_URL", f"http://127.0.0.1:{server.server_port}/v1")
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            assert OpenAITerraClient.from_environment().complete_json("fixture") == {"ok": True}
        finally:
            server.shutdown()
            thread.join()
    assert requests == [("/v1/chat/completions", "Bearer fixture-model")]


@pytest.mark.parametrize(("flag", "key", "url"), [
    ("1", "private", "http://127.0.0.1:1234/v1"),
    ("1", "fixture-model", ""),
    ("1", "fixture-model", "https://api.openai.com/v1"),
    ("1", "fixture-model", "http://127.0.0.1:1234@wrong.test/v1"),
    ("1", "fixture-model", "http://127.0.0.1:65536/v1"),
    ("0", "fixture-model", ""),
    ("0", "private", "http://127.0.0.1:1234/v1"),
])
def test_lifecycle_rejects_mixed_settings_before_dispatch(monkeypatch, flag, key, url):
    monkeypatch.setenv("AUTODATA_LIFECYCLE_TEST", flag)
    monkeypatch.setenv("OPENAI_API_KEY", key)
    monkeypatch.setenv("AUTODATA_TEST_OPENAI_URL", url)
    with pytest.raises(ValueError, match="fixture"):
        OpenAITerraClient.from_environment()
