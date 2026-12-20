"""Loopback-only Source Connector v1 fixture; no live upstreams or credentials."""

import base64
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from threading import Thread, Lock
import time
from urllib.parse import unquote, urlsplit, parse_qs
from uuid import uuid4


class ConnectorFixture:
    def __init__(self, provider):
        self.provider = provider
        self.source_revision = "revision-1"
        self.token = "fixture-" + provider
        self.resources = {}
        self.calls = []
        self.resolution_requests = []
        self.pages = []
        self.candidates = [
            {"opaque_ref": "vehicle:fixture", "label": "Fixture car", "confidence": 1}
        ]
        self.error = None
        self.delays = {}
        self.active = 0
        self.max_active = 0
        self.lock = Lock()

    def body(
        self, payload, media_type="text/html", ref="body", kind="article", assets=(), *, asset_bindings=(),
    ):
        self.resources[ref] = (payload, media_type, kind, list(assets), list(asset_bindings))

    def envelope(self, **fields):
        return {
            "request_id": str(uuid4()),
            "provider": self.provider,
            "source_revision": self.source_revision,
            "fetched_at": datetime.now(timezone.utc).isoformat(),
            "source_locator": "fixture://" + self.provider,
            **fields,
        }

    def response(self, path, request_payload=None):
        self.calls.append(path)
        parsed = urlsplit(path)
        if self.error:
            return self.error, {}
        if parsed.path.startswith("/v1/resources/"):
            ref = unquote(parsed.path[len("/v1/resources/") :])
            if ref not in self.resources:
                return 404, {}
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                time.sleep(self.delays.get(ref, 0))
            finally:
                with self.lock:
                    self.active -= 1
            payload, media, kind, assets, bindings = self.resources[ref]
            content = (
                {"content_base64": base64.b64encode(payload).decode()}
                if kind in ("asset", "binary")
                else {"content": payload.decode()}
            )
            return 200, self.envelope(
                kind=kind,
                media_type=media,
                sha256=sha256(payload).hexdigest(),
                **content,
                **({"asset_bindings": bindings} if bindings else {}),
                **(
                    {"asset_resource_refs": assets}
                    if kind in ("article", "text", "labor")
                    else {}
                )
            )
        if parsed.path == "/v1/vehicle-resolutions":
            self.resolution_requests.append(request_payload)
            return 200, self.envelope(
                selector=request_payload,
                candidates=self.candidates,
            )
        if parsed.path.endswith("/articles"):
            cursor = parse_qs(parsed.query).get("cursor", ["0"])[0]
            page = (
                self.pages[int(cursor)]
                if self.pages
                else {"complete": True, "articles": []}
            )
            return 200, self.envelope(**page)
        return 404, {}


@contextmanager
def serve_connector(provider):
    fixture = ConnectorFixture(provider)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.request_payload = json.loads(
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
            )
            self.do_GET()

        def do_GET(self):
            status, body = (
                fixture.response(self.path, getattr(self, "request_payload", None))
                if self.headers.get("Authorization") == "Bearer " + fixture.token
                else (401, {})
            )
            raw = json.dumps(body, indent=1).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except BrokenPipeError:
                pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    fixture.url = "http://127.0.0.1:" + str(server.server_port)
    try:
        yield fixture
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@contextmanager
def serve_model():
    """Chat Completions loopback server with deterministic conservative output."""
    class ModelFixture:
        calls=0
        mode="valid"
        delay=0
        prompts=[]
    fixture=ModelFixture()
    fixture.prompts=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            payload=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.headers.get("Authorization")!="Bearer fixture-model":
                self.send_error(401);return
            prompt=json.loads(payload["messages"][-1]["content"])
            fixture.calls+=1;fixture.prompts.append(prompt)
            time.sleep(fixture.delay)
            if fixture.mode=="transport":self.send_error(503);return
            slots=prompt["slots"]
            response={"replacements":[{**slot,"text":slot["text"] if fixture.mode=="unchanged" else slot["text"].replace("Remove","Take off").replace("Install","Fit").replace("Discard","Toss")} for slot in slots]}
            if str(prompt.get("prompt_version", "")).startswith("full-prose-auto-prompt-"):
                def replacement(slot):
                    text = slot["text"]
                    retained = slot.get("required_action") in ("retain", "rewrite_or_retain")
                    rewritten = {
                        "Inspect the alignment marks before removing the pump.": "Check the pump alignment marks before removal.",
                        "Remove the pump.": "Take off the pump.",
                        "Remove the refreshed pump.": "Lift off the refreshed pump.",
                        "Remove the cover while the ignition is off.": "With the ignition off, take the cover off.",
                        "Inspect the seal.": "Check the seal.",
                        "Inspect the gasket.": "Check the gasket.",
                        "Install the replacement.": "Fit the replacement unit.",
                        "Install a new oil seal after the flange is dry.": "After the flange has dried, fit the replacement oil seal into place.",
                    }.get(text, text)
                    return {
                        "block_id": slot["block_id"],
                        "path": slot["path"],
                        "action": "retain" if retained else "rewrite",
                        "text": text if retained or fixture.mode == "unchanged" else rewritten,
                        "reason": "Preserve the source wording." if retained else "",
                    }
                response = {
                    "introduction": "This procedure covers pump removal.",
                    "replacements": [replacement(slot) for slot in slots],
                }
            if fixture.mode=="unsafe" and response["replacements"]:response["replacements"][0]["text"]="Install an invented component."
            raw=json.dumps({"choices":[{"finish_reason":"stop","message":{"content":json.dumps(response)}}]}).encode()
            self.send_response(200);self.send_header("Content-Type","application/json");self.send_header("Content-Length",str(len(raw)));self.end_headers()
            try:self.wfile.write(raw)
            except BrokenPipeError:pass
    server=ThreadingHTTPServer(("127.0.0.1",0),Handler)
    thread=Thread(target=server.serve_forever,daemon=True);thread.start()
    fixture.url=f"http://127.0.0.1:{server.server_port}/v1"
    try:yield fixture
    finally:server.shutdown();server.server_close();thread.join()
